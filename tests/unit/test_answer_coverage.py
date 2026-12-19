from __future__ import annotations

import io
from typing import Any

import pytest
from docx import Document
from openpyxl import load_workbook

from src.shared.schemas import CatalogReference, FieldValue, Status, TenderSummary
from src.templates.docx_parser import parse_docx_form
from src.templates.xlsx_parser import ParsedXlsxTemplate
from src.writers.coverage import (
    TemplateCoverage,
    combine,
    docx_coverage,
    format_percent,
    is_substantive,
    xlsx_coverage,
)
from src.writers.docx_writer import write_docx_form
from src.writers.summary_report import summary_report_bytes
from src.writers.xlsx_writer import write_xlsx
from tests.unit import test_docx_writer as docx_helpers
from tests.unit import test_xlsx_writer as xlsx_helpers


def _xlsx_coverage(
    template: bytes, parsed: ParsedXlsxTemplate, values: list[FieldValue]
) -> TemplateCoverage:
    result = write_xlsx(template, parsed, values)
    return xlsx_coverage(parsed, values, result.written)


def test_xlsx_counts_line_item_slots_and_only_written_answers() -> None:
    template, parsed = xlsx_helpers._template()
    values = xlsx_helpers._values(parsed)
    coverage = _xlsx_coverage(template, parsed, values)

    # 4 header fields + 4 per-item fields x 2 items + 2 accessory fields x 2 items; prefilled
    # cells (Currency, Orifice PSV-1) are not slots.
    assert coverage.required == sum(
        len(parsed.slots[f.field_id]) if f.per_line_item else 1 for f in parsed.schema.fields
    )
    # Written answers: Offer reference (extracted), Set pressure PSV-1 (extracted), Orifice PSV-2
    # (suggested), Outlet size PSV-1 is a retained marker, Colour and Weight (extracted).
    # Payment terms: the VTA marker stays; Validity is a conflict; PSV-2 not_specified and VTC
    # and the manufacturer-decision draft are placeholders.
    assert (coverage.extracted, coverage.suggested, coverage.profile) == (4, 1, 0)
    assert coverage.answered == 5
    assert coverage.skipped == len(parsed.skipped)
    assert coverage.percent is not None and coverage.percent < 100


def test_xlsx_values_the_writer_rejects_are_not_answered() -> None:
    template, parsed = xlsx_helpers._template()
    pressure = xlsx_helpers._fid(parsed, "Set pressure (barg)")

    def value(unit: str | None, key: str) -> FieldValue:
        return FieldValue(
            field_id=pressure, line_item_key=key, value="10", unit=unit, status=Status.EXTRACTED,
            source_document="d.pdf", page=1, quote="10", quote_verified=True,
        )  # fmt: skip

    values = [value("psig", "PSV-1"), value("barg", "PSV-2")]
    coverage = _xlsx_coverage(template, parsed, values)
    assert coverage.extracted == 1  # the unit mismatch is refused by the writer

    # A value that clashes with a prefilled cell is refused too.
    orifice = xlsx_helpers._fid(parsed, "Orifice")
    parsed.slots[orifice]["PSV-1"] = "B10"
    clash = FieldValue(
        field_id=orifice, line_item_key="PSV-1", value="K", status=Status.PROFILE,
        profile_reference="p",
    )  # fmt: skip
    assert _xlsx_coverage(template, parsed, [clash]).answered == 0


def test_xlsx_placeholder_and_decision_values_do_not_count() -> None:
    template, parsed = xlsx_helpers._template()
    fluid = xlsx_helpers._fid(parsed, "Fluid")
    values = [
        FieldValue(field_id=fluid, line_item_key="PSV-1", value="[TBD]",
                   status=Status.MANUFACTURER_DECISION),
        FieldValue(field_id=fluid, line_item_key="PSV-2", value="____", status=Status.PROFILE,
                   profile_reference="p"),
    ]  # fmt: skip
    assert _xlsx_coverage(template, parsed, values).answered == 0


def test_xlsx_value_that_is_only_a_placeholder_once_control_characters_are_stripped() -> None:
    template, parsed = xlsx_helpers._template()
    fluid = xlsx_helpers._fid(parsed, "Fluid")
    values = [
        FieldValue(field_id=fluid, line_item_key="PSV-1", value="[TBD]\x00", status=Status.PROFILE,
                   profile_reference="p"),
        FieldValue(field_id=fluid, line_item_key="PSV-2", value="Steam\x00", status=Status.PROFILE,
                   profile_reference="p"),
    ]  # fmt: skip
    result = write_xlsx(template, parsed, values)
    sheet = load_workbook(io.BytesIO(result.content))["Quote"]
    assert sheet[parsed.slots[fluid]["PSV-1"]].value == "[TBD]"
    assert sheet[parsed.slots[fluid]["PSV-2"]].value == "Steam"
    coverage = xlsx_coverage(parsed, values, result.written)
    assert (coverage.profile, coverage.answered) == (1, 1)


def test_docx_counts_choice_once_and_skips_withheld_marker_values() -> None:
    parsed = parse_docx_form(docx_helpers.FIXTURE, "tpl-1")
    plain = docx_helpers._id(parsed, "table1/row1/col2")
    choice = docx_helpers._id(parsed, "table2/row5/col2:3")  # the VTA marker stays operative
    open_choice = docx_helpers._id(parsed, "table2/row2/col2:3")
    values = [
        docx_helpers._extracted(plain, "Acme Valves"),
        FieldValue(
            field_id=choice,
            value="Yes",
            status=Status.SUGGESTED,
            catalog_reference=CatalogReference(document="catalog.xlsx", locator="Sheet1!B4"),
        ),
        docx_helpers._extracted(open_choice, "Yes"),
        FieldValue(field_id=docx_helpers._id(parsed, "table3/row2/col2"),
                   status=Status.MANUFACTURER_DECISION),
    ]  # fmt: skip
    result = write_docx_form(docx_helpers.FIXTURE, parsed, values)
    coverage = docx_coverage(docx_helpers.FIXTURE.read_bytes(), parsed, values, result.written)
    assert coverage.required == len(parsed.schema.fields)
    assert (coverage.extracted, coverage.suggested) == (2, 0)
    assert coverage.skipped == len(parsed.skipped)


def test_docx_prefilled_choice_leaves_the_denominator_but_open_and_refused_slots_stay() -> None:
    parsed = parse_docx_form(docx_helpers.FIXTURE, "tpl-1")
    data, p = docx_helpers._modified(
        parsed, lambda d: d.tables[1].cell(1, 2).paragraphs[0].add_run("X")
    )
    prefilled = docx_helpers._id(p, "table2/row2/col2:3")
    open_choice = docx_helpers._id(p, "table2/row3/col2:3")
    values = [
        docx_helpers._extracted(prefilled, "Yes"),
        docx_helpers._extracted(open_choice, "Yes"),
    ]
    result = write_docx_form(data, p, values)
    coverage = docx_coverage(data, p, values, result.written)
    assert coverage.required == len(p.schema.fields) - 1
    assert coverage.skipped == len(p.skipped) + 1
    assert coverage.extracted == 1


def test_docx_choice_holding_only_placeholders_stays_required() -> None:
    parsed = parse_docx_form(docx_helpers.FIXTURE, "tpl-1")
    row = docx_helpers._id(parsed, "table2/row2/col2:3")

    def mark(doc: Any) -> None:
        for cell, text in zip(doc.tables[1].rows[1].cells[1:3], ("____", "[TBD]"), strict=True):
            cell.paragraphs[0].add_run(text)

    data, p = docx_helpers._modified(parsed, mark)
    values = [docx_helpers._extracted(row, "Yes")]
    result = write_docx_form(data, p, values)
    coverage = docx_coverage(data, p, values, result.written)
    assert row not in result.written
    assert coverage.required == len(p.schema.fields)
    assert coverage.skipped == len(p.skipped)


def test_docx_row_with_a_prefilled_cell_stays_required_when_the_writer_refuses_it() -> None:
    parsed = parse_docx_form(docx_helpers.FIXTURE, "tpl-1")
    data, p = docx_helpers._modified(
        parsed, lambda d: d.tables[3].cell(1, 2).paragraphs[0].add_run("Pre")
    )
    row = docx_helpers._id(p, "table4/row2/col1:4")
    values = [docx_helpers._extracted(row, "1\t2\t3\t4")]
    result = write_docx_form(data, p, values)
    coverage = docx_coverage(data, p, values, result.written)
    assert (coverage.required, coverage.answered) == (len(p.schema.fields), 0)


def test_zero_slots_is_not_applicable_and_package_totals_sum_slot_counts() -> None:
    empty = TemplateCoverage()
    assert empty.percent is None and format_percent(empty) == "N/A"
    big = TemplateCoverage(required=90, extracted=90)
    small = TemplateCoverage(required=10, extracted=0)
    total = combine([big, small, empty])
    assert (total.required, total.answered, format_percent(total)) == (100, 90, "90.0%")
    # rounded down so an incomplete form never reads as complete
    assert format_percent(TemplateCoverage(required=10000, extracted=9999)) == "99.9%"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, False),
        ("", False),
        ("  ", False),
        ("____", False),
        ("-", False),
        ("[TBD]", False),
        ("VTA", False),
        ("[Not specified]", False),
        ("[TBD]\t[Not specified]\t____\tVTC", False),
        ("[TBD]\t12 mm\t____\tVTC", True),
        ("N/A", True),
        ("0", True),
        ("Yes", True),
    ],
)
def test_is_substantive(text: str | None, expected: bool) -> None:
    assert is_substantive(text) is expected


def test_report_shows_per_template_and_package_coverage() -> None:
    summary = TenderSummary()
    content = summary_report_bytes(
        summary,
        coverage=[
            ("Form A", TemplateCoverage(required=4, extracted=2, suggested=1, skipped=3)),
            ("Form B", TemplateCoverage()),
        ],
    )
    doc = Document(io.BytesIO(content))
    assert "Answer coverage" in [p.text for p in doc.paragraphs]
    rows = [[c.text for c in r.cells] for r in doc.tables[0].rows]
    assert rows[0][1] == "Detected required slots"
    assert rows[1] == ["Form A", "4", "3", "2", "1", "0", "75.0%", "3", ""]
    assert rows[2][6] == "N/A" and "No required slots detected" in rows[2][8]
    assert rows[3] == ["Package total", "4", "3", "2", "1", "0", "75.0%", "3", ""]

    without = Document(io.BytesIO(summary_report_bytes(summary)))
    assert "Answer coverage" not in [p.text for p in without.paragraphs]
