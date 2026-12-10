from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import Border, Font, Side
from openpyxl.worksheet.datavalidation import DataValidation

from src.shared.schemas import ExpectedType
from src.templates.xlsx_parser import (
    TemplateParseError,
    parse_location,
    parse_xlsx_template,
    parse_xlsx_template_with_slots,
)

PACKAGE_A = Path(__file__).parents[1] / "fixtures" / "package_a_xlsx_quote"
BOLD = Font(bold=True)
BOX = Border(*(Side(style="thin"),) * 4)


def _to_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_fixture_matches_hand_labelled_schema() -> None:
    expected = json.loads((PACKAGE_A / "expected.json").read_text(encoding="utf-8"))
    schema = parse_xlsx_template(PACKAGE_A / "template" / "quote_template.xlsx", "tpl-a")

    got = [
        (f.label, f.location, f.expected_type.value, f.unit_hint, f.per_line_item)
        for f in schema.fields
    ]
    want = [
        (
            f["label"],
            f["location"],
            f.get("expected_type", "text"),
            f.get("unit_hint"),
            f.get("per_line_item", False),
        )
        for f in expected["field_schema"]["fields"]
    ]
    assert got == want
    assert [s.title for s in schema.sections] == ["Header", "Line items", "Certification"]
    assert [i.key for i in schema.line_items] == ["PSV-101", "PSV-102", "PSV-103"]
    # sections are assigned like the labels
    by_label = {f.label: f.section_id for f in schema.fields}
    assert by_label["Set pressure (barg)"] == "line_items"
    assert by_label["ISO 9001 certificate"] == "certification"
    assert len({f.field_id for f in schema.fields}) == len(schema.fields)


def test_fixture_marker_cells_stay_inside_item_ranges() -> None:
    parsed = parse_xlsx_template_with_slots(
        (PACKAGE_A / "template" / "quote_template.xlsx").read_bytes(), "tpl-a"
    )
    orifice = next(f for f in parsed.schema.fields if f.label == "Orifice")
    assert orifice.location == "Quote!B16:D16"  # D16 holds the VTA marker
    assert parsed.slots[orifice.field_id] == {"PSV-101": "B16", "PSV-102": "C16", "PSV-103": "D16"}


def _second_shape() -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Bid Sheet"
    ws.merge_cells("B1:F1")
    ws["B1"] = "Priced Offer"
    ws["B1"].font = BOLD
    ws["B3"] = "Project details"
    ws["B3"].font = BOLD
    ws.merge_cells("B4:C4")
    ws["B4"] = "Offer number:"
    ws.merge_cells("D4:F4")
    ws["B5"] = "Contractor reference"
    ws["C5"] = "Prefilled by Contractor"
    ws["B6"] = "Submission date"
    ws["C6"].number_format = "yyyy-mm-dd"
    ws["B7"] = "Fully compliant (Yes/No)"
    ws["B8"] = "Currency"
    dv = DataValidation(type="list", formula1='"EUR,USD,GBP"')
    ws.add_data_validation(dv)
    dv.add("C8")
    ws["B9"] = "Please complete every cell below and return the workbook by the due date."

    headers = ["Item", "Description", "Qty", "Unit price (EUR)", "Lead time (weeks)", "Total"]
    for i, h in enumerate(headers, start=2):
        ws.cell(row=11, column=i, value=h).font = BOLD
    for n in range(1, 5):
        row = 11 + n
        ws.cell(row=row, column=2, value=f"Item {n}")
        ws.cell(row=row, column=3, value=f"Prefilled description {n}")
        ws.cell(row=row, column=7, value=f"=D{row}*E{row}")
        for col in range(2, 8):
            ws.cell(row=row, column=col).border = BOX

    notes = wb.create_sheet("Notes")
    notes["A1"] = "General instructions for the Contractor are described here in detail."
    hidden = wb.create_sheet("Hidden")
    hidden["A1"] = "Secret"
    hidden["B1"] = None
    hidden.sheet_state = "hidden"
    return _to_bytes(wb)


def test_second_shape_is_inferred_without_hard_coded_fields() -> None:
    parsed = parse_xlsx_template_with_slots(_second_shape(), "tpl-b")
    schema = parsed.schema
    fields = {f.label: f for f in schema.fields}

    assert list(fields) == [
        "Offer number",
        "Submission date",
        "Fully compliant (Yes/No)",
        "Currency",
        "Qty",
        "Unit price (EUR)",
        "Lead time (weeks)",
    ]
    # merged label and merged value range: value cell is the top-left of the value merge
    assert fields["Offer number"].location == "'Bid Sheet'!D4"
    # prefilled value cell and the note row are not fields; formula and prefilled columns skipped
    assert "Contractor reference" not in fields and "Description" not in fields
    assert "Total" not in fields
    assert fields["Submission date"].expected_type is ExpectedType.DATE
    assert fields["Fully compliant (Yes/No)"].expected_type is ExpectedType.BOOLEAN
    assert fields["Currency"].expected_type is ExpectedType.CHOICE
    assert fields["Qty"].expected_type is ExpectedType.NUMBER
    assert fields["Unit price (EUR)"].unit_hint == "EUR"
    assert fields["Lead time (weeks)"].unit_hint == "weeks"
    # items are rows here: ranges run down a column
    assert fields["Qty"].location == "'Bid Sheet'!D12:D15"
    assert fields["Qty"].per_line_item and not fields["Currency"].per_line_item
    assert [i.key for i in schema.line_items] == ["Item 1", "Item 2", "Item 3", "Item 4"]
    assert parsed.slots[fields["Qty"].field_id]["Item 3"] == "D14"
    assert [s.title for s in schema.sections] == ["Project details", "Line items"]
    assert fields["Qty"].section_id == "line_items"
    assert fields["Offer number"].section_id == "project_details"


def test_location_round_trip_and_quoting() -> None:
    assert parse_location("Quote!B15:D15") == ("Quote", 2, 15, 4, 15)
    assert parse_location("'Bid Sheet'!D4") == ("Bid Sheet", 4, 4, 4, 4)
    with pytest.raises(ValueError):
        parse_location("D4")


def test_numbered_slots_and_duplicate_labels_across_sheets() -> None:
    wb = Workbook()
    first = wb.active
    assert first is not None
    first.title = "One"
    second = wb.create_sheet("Two")
    for ws in (first, second):
        ws["A1"] = "Remarks"
    # item slots without keys: bordered empty rows under a header
    first["A3"], first["B3"], first["C3"] = "Ref", "Name", "Price"
    for c in ("A3", "B3", "C3"):
        first[c].font = BOLD
    for r in (4, 5):
        for col in "ABC":
            first[f"{col}{r}"].border = BOX
    schema = parse_xlsx_template(_to_bytes(wb), "tpl-c")
    ids = [f.field_id for f in schema.fields]
    assert len(set(ids)) == len(ids)
    assert {"remarks", "two_remarks"} <= set(ids)
    assert [i.key for i in schema.line_items] == ["1", "2"]
    assert [i.label for i in schema.line_items] == ["Item 1", "Item 2"]


def test_workbook_without_fields_and_invalid_input() -> None:
    wb = Workbook()
    assert parse_xlsx_template(_to_bytes(wb), "empty").fields == []
    with pytest.raises(TemplateParseError):
        parse_xlsx_template(b"not a workbook", "bad")
