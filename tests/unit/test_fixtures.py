"""Consistency checks for the synthetic fixtures (FND-03): labels must match the documents."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pymupdf
import pytest
import yaml
from docx import Document
from docx.document import Document as DocxDocument
from openpyxl import load_workbook

from src.shared.profile import PROFILE_ATTRIBUTES, parse_profile
from src.shared.schemas import (
    TBD,
    Conflict,
    FieldDef,
    FieldValue,
    LineItem,
    Status,
    TenderSummary,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PACKAGES = ["package_a_xlsx_quote", "package_b_docx_form"]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _load(package: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / package / "expected.json").read_text("utf-8"))
    return data


def _pdf_page(path: Path, page: int) -> str:
    with pymupdf.open(path) as doc:  # type: ignore[no-untyped-call]
        return _norm(doc[page - 1].get_text())


def _locate(path: Path, page: int | None, locator: str | None) -> str:
    """Return the normalised text at a page or structural locator."""
    if path.suffix == ".pdf":
        assert page is not None
        return _pdf_page(path, page)
    assert locator
    if path.suffix == ".docx":
        kind, _, index = locator.partition(":")
        assert kind == "paragraph"
        return _norm(_docx(path).paragraphs[int(index) - 1].text)
    sheet, _, cell = locator.partition("!")
    return _norm(str(load_workbook(path)[sheet][cell].value))


def _docx(path: Path) -> DocxDocument:
    return Document(str(path))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _provenance_items(expected: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for f in expected["fields"]:
        items.append(f)
        items.extend(f.get("candidates", []))
    items.extend(c for k in expected["conflicts"] for c in k["candidates"])
    items.extend(expected["vta_vtc"])
    summary = expected["summary"]
    for key, value in summary.items():
        if key == "risks" or key == "manufacturer_decisions":
            items.extend(value)
        elif key == "conflicts":
            items.extend(c for k in value for c in k["candidates"])
        elif isinstance(value, list):
            items.extend(value)
        elif isinstance(value, dict):
            items.append(value)
    return items


def test_profile_fixture_is_valid_and_synthetic() -> None:
    profile = parse_profile((FIXTURES / "manufacturer_profile.yaml").read_text("utf-8"))
    assert profile.bank_details == TBD
    assert profile.contact_email.endswith(".invalid")


@pytest.mark.parametrize("package", PACKAGES)
def test_expected_matches_contracts(package: str) -> None:
    expected = _load(package)
    for f in expected["fields"]:
        FieldValue.model_validate(f)
    for f in expected["field_schema"]["fields"]:
        FieldDef.model_validate(f)
    for item in expected["line_items"]:
        LineItem.model_validate(item)
    for c in expected["conflicts"]:
        Conflict.model_validate(c)
    TenderSummary.model_validate(expected["summary"])
    schema_ids = {f["field_id"] for f in expected["field_schema"]["fields"]}
    assert {f["field_id"] for f in expected["fields"]} == schema_ids
    keys = {i["key"] for i in expected["line_items"]}
    for f in expected["fields"]:
        assert f.get("line_item_key") in keys | {None}
    per_item = {f["field_id"] for f in expected["field_schema"]["fields"] if f.get("per_line_item")}
    for field_id in per_item:
        assert {f["line_item_key"] for f in expected["fields"] if f["field_id"] == field_id} == keys


@pytest.mark.parametrize("package", PACKAGES)
def test_every_quote_is_verbatim_in_its_source(package: str) -> None:
    expected = _load(package)
    ocr_only = {f["path"] for f in expected["files"] if f.get("requires_ocr")}
    checked = 0
    for item in _provenance_items(expected):
        if not item.get("quote"):
            continue
        source = item["source_document"]
        if source in ocr_only:
            continue
        text = _locate(FIXTURES / package / source, item.get("page"), item.get("locator"))
        assert _norm(item["quote"]) in text, (source, item["quote"])
        checked += 1
    assert checked >= 10


@pytest.mark.parametrize("package", PACKAGES)
def test_profile_and_catalog_references_resolve(package: str) -> None:
    profile = yaml.safe_load((FIXTURES / "manufacturer_profile.yaml").read_text("utf-8"))
    catalog = _pdf_page(FIXTURES / "catalog" / "product_catalog.pdf", 1) + _pdf_page(
        FIXTURES / "catalog" / "product_catalog.pdf", 2
    )
    expected = _load(package)
    for f in expected["fields"]:
        if f["status"] == "profile":
            document, _, attribute = f["profile_reference"].partition("#")
            assert document == "manufacturer_profile.yaml"
            assert attribute in PROFILE_ATTRIBUTES
            assert profile[attribute] != TBD
        if f["status"] == "suggested":
            assert f["catalog_reference"]["document"] == "catalog/product_catalog.pdf"
            assert f["value"] in catalog
    for s in expected["suggestions"]:
        page = s["catalog_reference"]["page"]
        assert s["value"] in _pdf_page(FIXTURES / "catalog" / "product_catalog.pdf", page)


def test_all_statuses_are_covered_by_the_packages() -> None:
    seen = {f["status"] for p in PACKAGES for f in _load(p)["fields"]}
    assert seen == {s.value for s in Status}


def test_package_a_seeded_scenarios() -> None:
    root = FIXTURES / "package_a_xlsx_quote"
    expected = _load("package_a_xlsx_quote")
    for dup in expected["adversarial"]["duplicates"]:
        assert _sha(root / dup["file"]) == _sha(root / dup["duplicate_of"])
    assert _sha(root / "sources/rfq_a_rev_a.pdf") != _sha(root / "sources/rfq_a_rev_b.pdf")
    scan = root / "sources/datasheet_addendum_scan.pdf"
    with pymupdf.open(scan) as doc:  # type: ignore[no-untyped-call]
        assert doc[0].get_text().strip() == ""
        assert doc[0].get_images()
    injection = expected["adversarial"]["injections"][0]
    assert injection["text"] in _locate(root / injection["file"], None, injection["locator"])
    assert not any(f.get("source_document") == injection["file"] for f in expected["fields"])
    ws = load_workbook(root / "template/quote_template.xlsx")["Quote"]
    assert ws["D16"].value == "VTA" and ws["D17"].value == "VTC"
    assert [ws.cell(14, c).value for c in (2, 3, 4)] == ["PSV-101", "PSV-102", "PSV-103"]


def test_package_b_seeded_scenarios() -> None:
    form = _docx(FIXTURES / "package_b_docx_form/template/bid_form.docx")
    assert len(form.tables) == 4
    assert form.tables[1].rows[4].cells[3].text == "VTA"
    assert [c.text for c in form.tables[3].rows[0].cells][0] == "Item"
    expected = _load("package_b_docx_form")
    conflict = expected["conflicts"][0]
    assert {c["revision"] for c in conflict["candidates"]} == {"0", "1"}
    assert conflict["recommendation"].startswith("Recommendation only")
