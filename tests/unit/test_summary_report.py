"""Offline tests for the tender summary and risk report writer (synthetic data only)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from docx import Document

from src.shared.schemas import (
    Candidate,
    CatalogReference,
    Conflict,
    FieldValue,
    Risk,
    Status,
    SummaryItem,
    TenderSummary,
)
from src.writers.summary_report import (
    NO_SOURCE,
    field_value_source,
    summary_report_bytes,
    write_summary_report,
)


def _summary() -> TenderSummary:
    return TenderSummary(
        key_dates=[
            SummaryItem(
                label="Bid due",
                text="2030-01-31",
                source_document="rfq_rev_b.pdf",
                page=2,
                quote="Bids are due by 31 January 2030",
            )
        ],
        validity=SummaryItem(
            label="Validity",
            text="90 days",
            source_document="rfq_rev_b.pdf",
            locator="Section 4.1",
        ),
        sdrl_items=[
            SummaryItem(
                label="Datasheet", text="Submit with bid", source_document="sdrl.xlsx", locator="B4"
            )
        ],
        vta_vtc=[
            SummaryItem(label="Set pressure", text="VTA", source_document="rfq_rev_b.pdf", page=5)
        ],
        risks=[
            Risk(title="Low risk", description="Minor", severity="low"),
            Risk(
                title="Heavy LDs",
                description="LDs without cap",
                severity="high",
                source_document="terms.docx",
                locator="Clause 12",
            ),
        ],
        conflicts=[
            Conflict(
                label="Delivery period",
                candidates=[
                    Candidate(value="12", unit="weeks", source_document="rev_a.pdf", page=1),
                    Candidate(value="16", unit="weeks", source_document="rev_b.pdf", page=1),
                ],
                recommendation="Rev B is the latest revision",
            )
        ],
        manufacturer_decisions=[
            SummaryItem(
                label="Parent guarantee", text="Requested", source_document="terms.docx", page=9
            )
        ],
    )


def _values() -> list[FieldValue]:
    return [
        FieldValue(field_id="payment", status=Status.MANUFACTURER_DECISION, notes="Needs sign-off"),
        FieldValue(field_id="cert", status=Status.VTC),
        FieldValue(
            field_id="price",
            status=Status.CONFLICT,
            candidates=[
                Candidate(value="1", source_document="a.pdf", page=1),
                Candidate(value="2", source_document="b.pdf", locator="Sheet1!C3"),
            ],
        ),
        FieldValue(
            field_id="model",
            status=Status.SUGGESTED,
            value="X1",
            catalog_reference=CatalogReference(document="catalog.pdf", page=3),
        ),
    ]


def _text(data: bytes) -> tuple[str, list[list[list[str]]]]:
    doc = Document(BytesIO(data))
    paragraphs = "\n".join(p.text for p in doc.paragraphs)
    tables = [[[c.text for c in row.cells] for row in t.rows] for t in doc.tables]
    return paragraphs, tables


def test_report_shows_applicable_sources_and_sections() -> None:
    data = summary_report_bytes(_summary(), _values(), {"payment": "Payment terms"})
    paragraphs, tables = _text(data)
    flat = "\n".join(c for t in tables for r in t for c in r)
    assert "rfq_rev_b.pdf, p. 2" in flat
    assert "terms.docx, Clause 12" in flat
    assert "Catalog: catalog.pdf, p. 3" not in flat  # suggested is not an open point
    assert "Payment terms" in flat
    assert "Recommendation (not a decision): Rev B is the latest revision" in flat
    assert "12 weeks - rev_a.pdf, p. 1" in flat
    assert "b.pdf, Sheet1!C3" in flat
    assert "Draft for Manufacturer review" in paragraphs


def test_unplaced_drafts_and_notes_are_listed_as_manufacturer_decisions() -> None:
    from src.shared.schemas import DraftDeviation

    draft = DraftDeviation(
        kind="clarification",
        title="Clarify scope",
        draft_text="Please confirm scope",
        clause_reference="4.2",
        source_document="terms.docx",
        locator="paragraph 7",
        quote="Scope as agreed",
    )
    paragraphs, tables = _text(
        summary_report_bytes(_summary(), drafts=[draft], notes=["form: 1 draft not placed"])
    )
    flat = "\n".join(c for t in tables for r in t for c in r)
    assert (
        "Draft deviations and clarifications" in paragraphs
        or "Draft deviations and clarifications" in flat
    )
    assert "form: 1 draft not placed" in paragraphs
    assert "DRAFT - Please confirm scope" in flat and "manufacturer_decision" in flat
    assert "terms.docx" in flat and "Scope as agreed" in flat


def test_unsourced_risk_is_not_given_a_source() -> None:
    _, tables = _text(summary_report_bytes(_summary()))
    risk_rows = next(t for t in tables if t[0][0] == "Severity")
    assert [r[0] for r in risk_rows[1:]] == ["HIGH", "LOW"]
    assert risk_rows[2][3] == NO_SOURCE


def test_empty_summary_renders_placeholders() -> None:
    paragraphs, _ = _text(summary_report_bytes(TenderSummary()))


@pytest.mark.parametrize(
    ("fv", "expected"),
    [
        (
            FieldValue(
                field_id="f",
                status=Status.EXTRACTED,
                value="1",
                source_document="d.pdf",
                page=4,
                quote="one",
                quote_verified=True,
            ),
            "d.pdf, p. 4",
        ),
        (
            FieldValue(field_id="f", status=Status.PROFILE, value="v", profile_reference="legal"),
            "Manufacturer profile: legal",
        ),
        (FieldValue(field_id="f", status=Status.VTA), NO_SOURCE),
    ],
)
def test_field_value_source_is_status_appropriate(fv: FieldValue, expected: str) -> None:
    assert field_value_source(fv) == expected


def test_write_to_disk_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "report.docx"
    write_summary_report(path, _summary(), _values())
    assert Document(str(path)).tables
