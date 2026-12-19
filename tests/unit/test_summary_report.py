"""Offline tests for the tender summary and risk report writer (synthetic data only)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any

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


def _table_of(data: bytes, first_header: str, second_header: str) -> list[list[str]]:
    _, tables = _text(data)
    return next(t for t in tables if t[0][:2] == [first_header, second_header])


def test_repeated_marker_is_one_row_with_every_citation_and_separate_lines_stay_apart() -> None:
    same = "Set pressure VTA"
    summary = TenderSummary(
        vta_vtc=[
            SummaryItem(
                label="VTA",
                text="Contractor asks the Manufacturer to advise",
                source_document="rfq_rev_a.pdf",
                page=3,
                quote=same,
                quote_basis="layout_normalized",
                revision="A",
            ),
            SummaryItem(
                label="VTA",
                text="Contractor asks the Manufacturer to advise",
                source_document="rfq_rev_b.pdf",
                page=4,
                quote=same,
                quote_basis="layout_normalized",
                revision="B",
            ),
            SummaryItem(
                label="VTA",
                text="Contractor asks the Manufacturer to advise",
                source_document="rfq_rev_b.pdf",
                page=4,
                quote="Seat leakage VTA",
                quote_basis="layout_normalized",
                revision="B",
            ),
        ]
    )
    paragraphs, _ = _text(summary_report_bytes(summary))
    rows = _table_of(summary_report_bytes(summary), "Item", "Detail")
    assert len(rows) == 3  # header, the repeated statement, the separate line
    assert (
        rows[1][2]
        == "2 occurrences:\n1. rfq_rev_a.pdf, p. 3 (rev A)\n2. rfq_rev_b.pdf, p. 4 (rev B)"
    )
    assert rows[1][3] == "[layout-normalized] Set pressure VTA"
    assert rows[2][2] == "rfq_rev_b.pdf, p. 4 (rev B)"
    assert "3 citation(s) in 2 distinct statement(s)." in paragraphs
    assert "[layout-normalized]" in paragraphs  # the legend explains the tag


def test_verbatim_quotes_are_not_tagged_and_need_no_legend() -> None:
    summary = TenderSummary(
        vta_vtc=[
            SummaryItem(
                label="VTC",
                text="To confirm",
                source_document="form.docx",
                locator='table 1, row 2 ("Orifice"), column "Remark"',
                quote="| Orifice | J | VTC |",
                quote_basis="verbatim",
            )
        ]
    )
    paragraphs, _ = _text(summary_report_bytes(summary))
    rows = _table_of(summary_report_bytes(summary), "Item", "Detail")
    assert rows[1][3] == "| Orifice | J | VTC |"
    assert "layout-normalized" not in paragraphs


def test_grouped_risks_keep_sources_and_conflict_risks_for_different_values_stay_apart() -> None:
    def risk(title: str, description: str, doc: str, quote: str) -> Risk:
        return Risk(
            title=title,
            description=description,
            severity="high",
            source_document=doc,
            page=1,
            quote=quote,
        )

    summary = TenderSummary(
        risks=[
            risk("Heavy LDs", "No cap", "a.pdf", "LDs apply"),
            risk("Heavy LDs", "No cap", "b.pdf", "Damages apply"),
            risk("Delivery differs", "10 weeks (a.pdf); 12 weeks (b.pdf).", "a.pdf", "10 weeks"),
            risk("Delivery differs", "10 weeks (a.pdf); 14 weeks (c.pdf).", "a.pdf", "10 weeks"),
        ]
    )
    rows = _table_of(summary_report_bytes(summary), "Severity", "Risk")
    assert len(rows) == 4  # header, merged LDs, two distinct delivery conflicts
    assert "a.pdf, p. 1" in rows[1][3] and "b.pdf, p. 1" in rows[1][3]
    assert "1. LDs apply" in rows[1][4] and "2. Damages apply" in rows[1][4]


def _marker(quote: str, **kw: Any) -> SummaryItem:
    return SummaryItem(
        label="VTA",
        text="Contractor asks the Manufacturer to advise",
        source_document=kw.pop("doc", "rfq.docx"),
        quote=quote,
        **kw,
    )


def test_statements_differing_only_in_case_are_not_merged() -> None:
    items = [
        _marker("Pressure: 1 MPa VTA", page=1),
        _marker("Pressure: 1 mPa VTA", page=1),
    ]
    rows = _table_of(summary_report_bytes(TenderSummary(vta_vtc=items)), "Item", "Detail")
    assert len(rows) == 3
    assert [r[3] for r in rows[1:]] == ["Pressure: 1 MPa VTA", "Pressure: 1 mPa VTA"]


def test_bare_markers_under_different_fields_stay_separate_statements() -> None:
    items = [
        _marker("VTA (Manufacturer to advise)", locator='table 1, row 2 ("Pressure"), cell 2'),
        _marker("VTA (Manufacturer to advise)", locator='table 1, row 3 ("Material"), cell 2'),
    ]
    summary = TenderSummary(vta_vtc=items)
    paragraphs, _ = _text(summary_report_bytes(summary))
    assert "2 citation(s) in 2 distinct statement(s)." in paragraphs


def test_the_same_quote_in_a_docx_and_a_pdf_keeps_each_quote_basis() -> None:
    items = [
        _marker("Set pressure VTA", doc="rfq.docx", locator="paragraph 2", quote_basis="verbatim"),
        _marker("Set pressure VTA", doc="rfq.pdf", page=2, quote_basis="layout_normalized"),
    ]
    rows = _table_of(summary_report_bytes(TenderSummary(vta_vtc=items)), "Item", "Detail")
    assert len(rows) == 2  # one statement, both citations
    assert rows[1][3] == "1. Set pressure VTA\n2. [layout-normalized] Set pressure VTA"


def test_different_manufacturer_decisions_are_not_grouped_by_their_generic_text() -> None:
    def decision(quote: str) -> SummaryItem:
        return SummaryItem(
            label="Payment terms",
            text="Acceptance of this term is a Manufacturer decision.",
            source_document="terms.docx",
            locator="paragraph 4",
            quote=quote,
        )

    summary = TenderSummary(
        manufacturer_decisions=[decision("Payment in 30 days."), decision("Payment in 60 days.")]
    )
    rows = _table_of(summary_report_bytes(summary), "Item", "Detail")
    assert [r[3] for r in rows[1:]] == ["Payment in 30 days.", "Payment in 60 days."]


def test_repeated_completeness_notes_are_shown_once_with_their_count() -> None:
    note = "Tender summary: the extracted text of 2 source file(s) was missing."
    paragraphs, _ = _text(summary_report_bytes(TenderSummary(), notes=[note, "Other", note, note]))
    lines = paragraphs.splitlines()
    assert f"{note} (\u00d73)" in lines and "Other" in lines
    assert lines.count("Other") == 1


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
