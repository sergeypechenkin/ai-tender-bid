"""RSP-01 tests: Contractor form answering (fakes and synthetic fixtures only; no live Azure)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from openpyxl import load_workbook

from src.commercial.model import ModelResponse
from src.extraction.fields import ModelOutputError, marker_value
from src.response.answers import DRAFT_HEADING, FormAnswers, Proposal, Proposals, answer_form
from src.response.deviations import docx_row_headers
from src.shared.config import Settings
from src.shared.profile import parse_profile
from src.shared.schemas import (
    TBD,
    CatalogReference,
    DraftDeviation,
    FieldSchema,
    FieldValue,
    Status,
    TenderSummary,
)
from src.templates.docx_parser import parse_docx_form
from src.templates.xlsx_parser import parse_xlsx_template
from src.writers.docx_writer import write_docx_form
from src.writers.xlsx_writer import write_xlsx

FIX = Path(__file__).parent.parent / "fixtures"
B_DIR, A_DIR = FIX / "package_b_docx_form", FIX / "package_a_xlsx_quote"
SETTINGS = Settings(embedding_dimensions=4)
PROFILE = parse_profile((FIX / "manufacturer_profile.yaml").read_text(encoding="utf-8"))


class FakeModel:
    """Points each open field to what a faithful model would; records every call."""

    def __init__(self, pointers: dict[str, dict[str, Any]] | None = None, raw: str | None = None):
        self.pointers = pointers or {}
        self.raw = raw
        self.payloads: list[dict[str, Any]] = []

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        payload = json.loads(user)
        self.payloads.append(payload)
        if self.raw is not None:
            return ModelResponse(self.raw)
        proposals = [
            Proposal(
                field_id=f["field_id"],
                line_item_key=None,
                summary_id=None,
                value=None,
                unit=None,
                profile_attribute=None,
            ).model_copy(update=self.pointers.get(f["field_id"], {}))
            for f in payload["fields"]
        ]
        return ModelResponse(Proposals(proposals=proposals).model_dump_json(), 10, 5)


def _summary() -> TenderSummary:
    data = json.loads((B_DIR / "expected.json").read_text(encoding="utf-8"))["summary"]
    return TenderSummary.model_validate(data)


def _draft(kind: str = "deviation", n: int = 1, clause: str | None = "4.2") -> DraftDeviation:
    return DraftDeviation(
        kind=kind,  # type: ignore[arg-type]
        title=f"Draft {n}",
        draft_text=f"Propose an alternative for point {n}.",
        clause_reference=clause,
        source_document="tender_conditions_rev1.docx",
        locator=f"paragraph:{n}",
        quote="Warranty period is 24 months from commissioning.",
    )


def _not_specified(schema: FieldSchema) -> list[FieldValue]:
    return [
        FieldValue(field_id=f.field_id, status=Status.NOT_SPECIFIED)
        for f in schema.fields
        if not f.per_line_item
    ]


def _by_id(answers: FormAnswers) -> dict[str, FieldValue]:
    return {v.field_id: v for v in answers.values}


async def _docx_answers(
    model: FakeModel,
    template: bytes,
    drafts: list[DraftDeviation],
    *,
    values: list[FieldValue] | None = None,
    profile: Any = PROFILE,
) -> tuple[Any, FormAnswers]:
    parse = parse_docx_form(template, "bid")
    answers = await answer_form(
        schema=parse.schema,
        values=values if values is not None else _not_specified(parse.schema),
        summary=_summary(),
        drafts=drafts,
        profile=profile,
        model=model,
        settings=SETTINGS,
        row_headers=docx_row_headers(template, parse.schema),
    )
    return parse, answers


def _id_of(model: FakeModel, label: str) -> str:
    return str(next(i["id"] for i in model.payloads[0]["summary_items"] if i["label"] == label))


async def test_docx_every_item_answered_and_written_in_place() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    material = FieldValue(
        field_id="q_are_material_certificates_to_en_10204_3_1",
        value="Yes",
        status=Status.EXTRACTED,
        source_document="tender_conditions_rev1.docx",
        locator="paragraph:9",
        quote=(
            "Material certificates to EN 10204 3.1 are required for all pressure-retaining parts."
        ),
        quote_verified=True,
    )
    markers = {m.field_id: marker_value((m.field_id, None), m.text) for m in parse.markers}
    values = [
        markers.get(v.field_id, material if v.field_id == material.field_id else v)
        for v in _not_specified(parse.schema)
    ]
    model = FakeModel()
    # First call only reveals the summary ids; the pointers are set from the real payload.
    await _docx_answers(model, template, [], values=values)
    model.pointers = {
        "company_name": {"profile_attribute": "legal_name"},
        "contact_name": {"profile_attribute": "contact_name"},
        "contact_email": {"profile_attribute": "contact_email"},
        "q_does_the_manufacturer_hold_iso_9001": {"profile_attribute": "quality_certifications"},
        "q_can_the_manufacturer_comply_with_the_24_month": {
            "summary_id": _id_of(model, "Warranty"),
            "profile_attribute": "standard_warranty",
            "value": "Yes",
        },
    }
    drafts = [_draft("deviation", 1), _draft("clarification", 2, clause=None)]
    parse, answers = await _docx_answers(model, template, drafts, values=values)
    got = _by_id(answers)

    assert [v.field_id for v in answers.values] == [f.field_id for f in parse.schema.fields]
    assert got["company_name"].status is Status.PROFILE
    assert got["company_name"].value == "Fixture Manufacturer Ltd"
    assert got["contact_email"].profile_reference == "manufacturer_profile.contact_email"
    assert got["q_does_the_manufacturer_hold_iso_9001"].value == "Yes"
    assert got["q_does_the_manufacturer_hold_iso_9001"].status is Status.PROFILE
    assert got["valves_in_scope"].status is Status.NOT_SPECIFIED
    assert got["q_are_spare_parts_for_two_years_of_operation"].status is Status.NOT_SPECIFIED
    assert got["q_are_material_certificates_to_en_10204_3_1"] == material
    assert got["q_is_the_manufacturer_able_to_provide_fire_safe"].status is Status.VTA

    commit = got["q_can_the_manufacturer_comply_with_the_24_month"]
    assert commit.status is Status.MANUFACTURER_DECISION
    assert commit.value is not None and commit.value.startswith(DRAFT_HEADING)
    assert commit.value != "Yes"  # the model's "Yes" is never used
    assert "24 months from commissioning" in commit.value
    assert "standard_warranty = 12 months from delivery" in commit.value
    assert commit.source_document == "sources/tender_conditions_rev1.docx"

    rows = [got["rows_deviations_row_1"], got["rows_deviations_row_2"]]
    assert all(r.status is Status.MANUFACTURER_DECISION for r in rows)
    first = (rows[0].value or "").split("\t")
    assert first[0] == "Draft 1" and first[1] == "4.2"
    assert first[2].startswith("[DRAFT - deviation]")
    assert "tender_conditions_rev1.docx, paragraph:1" in first[3]
    assert (rows[1].value or "").split("\t")[1] == "[not stated]"
    assert not answers.issues

    out = write_docx_form(template, parse, answers.values).content
    original, filled = Document(io.BytesIO(template)), Document(io.BytesIO(out))
    for before, after in zip(original.tables, filled.tables[: len(original.tables)], strict=True):
        assert [len(r.cells) for r in before.rows] == [len(r.cells) for r in after.rows]
        for r_before, r_after in zip(before.rows, after.rows, strict=True):
            for c_before, c_after in zip(r_before.cells, r_after.cells, strict=True):
                assert c_after.text.startswith(c_before.text)  # original text is never replaced
    questionnaire = filled.tables[1]
    assert questionnaire.rows[4].cells[3].text.startswith("VTA")
    assert questionnaire.rows[2].cells[3].text.startswith("DRAFT - Manufacturer decision")
    assert questionnaire.rows[2].cells[1].text == questionnaire.rows[2].cells[2].text == ""
    assert filled.tables[3].rows[1].cells[2].text.startswith("[DRAFT - deviation]")
    assert filled.tables[0].rows[0].cells[1].text == "Fixture Manufacturer Ltd"


async def test_missing_profile_keeps_tbd_as_manufacturer_decision() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    model = FakeModel({"company_name": {"profile_attribute": "legal_name"}})
    _, answers = await _docx_answers(model, template, [], profile=None)
    company = _by_id(answers)["company_name"]
    assert (company.status, company.value) == (Status.MANUFACTURER_DECISION, TBD)


async def test_no_drafts_leaves_rows_undeclared() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    _, answers = await _docx_answers(FakeModel(), template, [])
    rows = [v for v in answers.values if v.field_id.startswith("rows_deviations")]
    assert len(rows) == 2
    assert all(r.status is Status.MANUFACTURER_DECISION and r.value is None for r in rows)
    assert all("No deviation is declared" in (r.notes or "") for r in rows)


async def test_drafts_that_do_not_fit_are_reported() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    drafts = [_draft("deviation", n) for n in (1, 2, 3)]
    _, answers = await _docx_answers(FakeModel(), template, drafts)
    last = _by_id(answers)["rows_deviations_row_2"]
    assert "1 more draft(s) did not fit the form: Draft 3" in (last.notes or "")


async def test_summary_value_must_be_in_its_quote() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    probe = FakeModel()
    await _docx_answers(probe, template, [])
    ids = {i["label"]: i["id"] for i in probe.payloads[0]["summary_items"]}
    model = FakeModel(
        {
            # Faithful: the quote states it and the question is not about the Manufacturer.
            "q_are_material_certificates_to_en_10204_3_1": {
                "summary_id": ids["Material certificates"],
                "value": "Yes",
            },
            # Invented number: not in the quote.
            "submission_of_drawings": {
                "summary_id": ids["Tender validity"],
                "value": "6",
                "unit": "weeks",
            },
            # Liquidated damages are context only, never an answer value.
            "valves_in_scope": {"summary_id": ids["Liquidated damages"], "value": "10%"},
            "contact_name": {"profile_attribute": "not_a_profile_field"},
        }
    )
    _, answers = await _docx_answers(model, template, [])
    got = _by_id(answers)
    ok = got["q_are_material_certificates_to_en_10204_3_1"]
    assert ok.status is Status.EXTRACTED and ok.value == "Yes" and ok.quote_verified
    assert ok.locator == "paragraph:9"
    for rejected in ("submission_of_drawings", "valves_in_scope", "contact_name"):
        assert got[rejected].status is Status.NOT_SPECIFIED
    assert [i.code for i in answers.issues] == ["proposal_rejected"]
    assert answers.token_usage[0].prompt_version == "1"


async def test_profile_and_suggestions_never_override_package_values() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    extracted = FieldValue(
        field_id="company_name",
        value="Name from tender",
        status=Status.EXTRACTED,
        source_document="d.docx",
        locator="paragraph:1",
        quote="Name from tender",
        quote_verified=True,
    )
    values = [extracted] + [v for v in _not_specified(parse.schema) if v.field_id != "company_name"]
    ref = CatalogReference(document="catalog.pdf", page=2)
    suggestions = [
        FieldValue(
            field_id="contact_name",
            value="Catalog name",
            status=Status.SUGGESTED,
            catalog_reference=ref,
        ),
        FieldValue(
            field_id="q_can_the_manufacturer_comply_with_the_24_month",
            value="Yes",
            status=Status.SUGGESTED,
            catalog_reference=ref,
        ),
    ]
    order = {f.field_id: n for n, f in enumerate(parse.schema.fields)}
    values.sort(key=lambda v: order[v.field_id])
    model = FakeModel({"company_name": {"profile_attribute": "legal_name"}})
    answers = await answer_form(
        schema=parse.schema,
        values=values,
        summary=_summary(),
        drafts=[],
        profile=PROFILE,
        model=model,
        settings=SETTINGS,
        suggestions=suggestions,
    )
    got = _by_id(answers)
    assert got["company_name"] == extracted
    assert got["contact_name"].status is Status.SUGGESTED
    # A commitment is never answered from a catalog suggestion.
    assert (
        got["q_can_the_manufacturer_comply_with_the_24_month"].status
        is Status.MANUFACTURER_DECISION
    )
    assert "company_name" not in {f["field_id"] for f in model.payloads[0]["fields"]}


async def test_summary_conflict_is_reported_with_all_candidates() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    model = FakeModel({"delivery_of_goods": {"summary_id": "C1"}})
    _, answers = await _docx_answers(model, template, [])
    delivery = _by_id(answers)["delivery_of_goods"]
    assert delivery.status is Status.CONFLICT and delivery.value is None
    assert [c.value for c in delivery.candidates] == ["30", "34"]
    assert "Recommendation only" in (delivery.notes or "")


async def test_invalid_model_output_raises() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    with pytest.raises(ModelOutputError):
        await _docx_answers(FakeModel(raw="{not json"), template, [])


async def test_unknown_or_duplicate_values_are_refused() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    unknown = [FieldValue(field_id="nope", status=Status.NOT_SPECIFIED)]
    with pytest.raises(ValueError, match="unknown slot"):
        await _docx_answers(FakeModel(), template, [], values=unknown)
    twice = [FieldValue(field_id="company_name", status=Status.NOT_SPECIFIED)] * 2
    with pytest.raises(ValueError, match="duplicate"):
        await _docx_answers(FakeModel(), template, [], values=twice)
    assert parse.schema.fields


async def test_xlsx_quote_every_slot_answered_and_written() -> None:
    template = (A_DIR / "template" / "quote_template.xlsx").read_bytes()
    parsed = parse_xlsx_template(template, "quote")
    model = FakeModel(
        {
            "manufacturer_name": {"profile_attribute": "legal_name"},
            "payment_terms": {"profile_attribute": "standard_payment_terms"},
            "quote_validity": {"profile_attribute": "standard_quote_validity_days"},
            "bank_details": {"profile_attribute": "bank_details"},
        }
    )
    answers = await answer_form(
        schema=parsed.schema,
        values=[],
        summary=TenderSummary(),
        drafts=[],
        profile=PROFILE,
        model=model,
        settings=SETTINGS,
    )
    slots = sum(
        len(parsed.schema.line_items) if f.per_line_item else 1 for f in parsed.schema.fields
    )
    assert len(answers.values) == slots
    got = {(v.field_id, v.line_item_key): v for v in answers.values}
    assert got[("bank_details", None)].status is Status.MANUFACTURER_DECISION
    assert got[("bank_details", None)].value == TBD
    assert got[("quote_validity", None)].value == "60"
    assert got[("set_pressure", "PSV-101")].status is Status.NOT_SPECIFIED
    assert all(f["field_id"] != "set_pressure" for f in model.payloads[0]["fields"])

    out = write_xlsx(template, parsed, answers.values)
    sheet = load_workbook(io.BytesIO(out.content))["Quote"]
    assert sheet["B5"].value == "Fixture Manufacturer Ltd"
    assert sheet["B12"].value == TBD
    assert "Sources & Issues" in load_workbook(io.BytesIO(out.content)).sheetnames


async def test_single_deviation_field_collects_unplaced_drafts() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    schema = parse.schema.model_copy(
        update={"fields": [f for f in parse.schema.fields if not f.field_id.startswith("rows_")]}
    )
    single = parse.schema.fields[0].model_copy(
        update={
            "field_id": "deviations",
            "label": "List any deviations",
            "location": "table1/row1/col2",
        }
    )
    schema = schema.model_copy(update={"fields": [*schema.fields, single]})
    answers = await answer_form(
        schema=schema,
        values=[],
        summary=TenderSummary(),
        drafts=[_draft("deviation", 1), _draft("clarification", 2)],
        profile=PROFILE,
        model=FakeModel(),
        settings=SETTINGS,
    )
    value = _by_id(answers)["deviations"]
    assert value.status is Status.MANUFACTURER_DECISION
    assert (value.value or "").count("[DRAFT - ") == 2
    assert "tender_conditions_rev1.docx, paragraph:1" in (value.value or "")
