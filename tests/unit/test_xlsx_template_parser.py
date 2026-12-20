from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Border, Font, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from src.shared.schemas import ExpectedType
from src.templates.xlsx_parser import (
    ParsedXlsxTemplate,
    TemplateParseError,
    is_tag_identifier,
    parse_location,
    parse_xlsx_template,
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
    schema = parse_xlsx_template(PACKAGE_A / "template" / "quote_template.xlsx", "tpl-a").schema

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
    parsed = parse_xlsx_template(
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
    parsed = parse_xlsx_template(_second_shape(), "tpl-b")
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
    schema = parse_xlsx_template(_to_bytes(wb), "tpl-c").schema
    ids = [f.field_id for f in schema.fields]
    assert len(set(ids)) == len(ids)
    assert {"remarks", "two_remarks"} <= set(ids)
    assert [i.key for i in schema.line_items] == ["1", "2"]
    assert [i.label for i in schema.line_items] == ["Item 1", "Item 2"]


def test_workbook_without_fields_and_invalid_input() -> None:
    wb = Workbook()
    assert parse_xlsx_template(_to_bytes(wb), "empty").schema.fields == []
    with pytest.raises(TemplateParseError):
        parse_xlsx_template(b"not a workbook", "bad")


def test_prefilled_cells_are_reported_not_silently_dropped() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["B1"] = "Offer number", "OFF-1"  # prefilled by the Contractor
    ws["A2"], ws["B2"] = "Remarks", "____"  # blank-looking input box is still fillable
    ws["A3"], ws["B3"] = "Notes", "TBD"  # real text, even a placeholder word, is prefilled
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-d")
    assert [f.label for f in parsed.schema.fields] == ["Remarks"]
    assert {(s.label, s.location) for s in parsed.skipped} == {
        ("Offer number", "Sheet!B1"),
        ("Notes", "Sheet!B3"),
    }


def test_numbered_valve_columns_use_the_adjacent_parameter_labels() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["B1"], ws["B2"] = "Technical datasheet", "Request for quotation"
    ws["B1"].font, ws["B2"].font = Font(size=18), Font(size=16)
    ws["B4"], ws["C4"] = "Offer number", None
    ws["B4"].font, ws["C4"].border = Font(size=16), BOX
    ws.append(["Valve characteristics", "Details", "Valve 1", "Valve 2"])
    ws.append([None, "Set pressure (barg)", None, "VTA"])
    ws.append([None, "Body material", None, "Prefilled"])
    for row in ws.iter_rows(min_row=6, max_row=7, min_col=3, max_col=4):
        for cell in row:
            cell.border = BOX

    parsed = parse_xlsx_template(_to_bytes(wb), "t")
    fields = {f.label: f for f in parsed.schema.fields}
    assert set(fields) == {"Offer number", "Set pressure (barg)", "Body material"}
    assert [item.key for item in parsed.schema.line_items] == ["Valve 1", "Valve 2"]
    pressure = fields["Set pressure (barg)"]
    assert parsed.slots[pressure.field_id] == {"Valve 1": "C6", "Valve 2": "D6"}
    assert parsed.slots[fields["Body material"].field_id] == {"Valve 1": "C7"}
    assert not is_tag_identifier("Valve 1")
    assert is_tag_identifier("VALVE-1")


def test_equipment_tag_note_is_scoped_to_its_numbered_header_and_grid() -> None:
    wb = Workbook()
    for name, tag in (("Grid A", "PSV-101"), ("Grid B", "PSV-201")):
        ws = wb.create_sheet(name)
        ws.append(["Parameter", "Valve 1", "Valve 2", "Valve 3", "Valve 4"])
        ws.append(["Set pressure (barg)", None, None, None, None])
        ws.append(["Body material", None, None, None, None])
        for row in ws.iter_rows(min_row=2, min_col=2):
            for cell in row:
                cell.border = BOX
        ws["B1"].comment = Comment(f"Equipment tag: {tag}", "Manufacturer")
        ws["C1"].comment = Comment("Equipment tag: PSV-102", "Manufacturer")
        ws["D1"].comment = Comment("Equipment tag: psv-102", "Manufacturer")
        ws["E1"].comment = Comment("Equipment tag: PSV-103 or PSV-104", "Manufacturer")
    parsed = parse_xlsx_template(_to_bytes(wb), "t")
    assert {key: (tag.identifier, tag.location) for key, tag in parsed.item_tags.items()} == {
        "'Grid A'!A1:E1:Valve 1": ("PSV-101", "'Grid A'!B1"),
        "'Grid B'!A1:E1:Valve 1": ("PSV-201", "'Grid B'!B1"),
    }
    assert len(parsed.warnings) == 6
    assert {warning.code for warning in parsed.warnings} == {"template_item_tag_note"}


def test_partially_prefilled_item_range_keeps_prefilled_cells_out_of_slots() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, h in zip("ABC", ["Parameter", "PSV-1", "PSV-2"], strict=True):
        ws[f"{col}1"] = h
        ws[f"{col}1"].font = BOLD
    ws["A2"], ws["B2"], ws["C2"] = "Orifice", "J", None
    ws["A3"], ws["B3"], ws["C3"] = "Fluid", "Gas", "Steam"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-e")
    orifice = next(f for f in parsed.schema.fields if f.label == "Orifice")
    assert parsed.slots[orifice.field_id] == {"PSV-2": "C2"}  # B2 is never writable
    assert [f.label for f in parsed.schema.fields] == ["Orifice"]
    assert [(s.label, s.location) for s in parsed.skipped] == [("Fluid", "Sheet!B3:C3")]


def test_independent_tables_with_equal_keys_get_distinct_item_identities() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "A"
    other = wb.create_sheet("B")
    # sheet A: items as columns with a duplicate key; sheet B: items as rows reusing "X-1"
    for col, h in zip("ABCD", ["Parameter", "X-1", "X-1", "X-2"], strict=True):
        ws[f"{col}1"] = h
        ws[f"{col}1"].font = BOLD
    ws["A2"] = "Size"
    for col, h in zip("ABC", ["Tag", "Colour", "Weight (kg)"], strict=True):
        other[f"{col}1"] = h
        other[f"{col}1"].font = BOLD
    other["A2"], other["A3"] = "X-1", "X-9"
    for r in (2, 3):
        other[f"B{r}"].border = BOX
        other[f"C{r}"].border = BOX
    data = _to_bytes(wb)
    parsed = parse_xlsx_template(data, "tpl-f")
    by_label = {f.label: f for f in parsed.schema.fields}
    size = parsed.slots[by_label["Size"].field_id]
    colour = parsed.slots[by_label["Colour"].field_id]

    # shared display key "X-1" is table-qualified; unique keys stay plain
    assert size == {"A!A1:D1:X-1": "B2", "X-1 #2": "C2", "X-2": "D2"}
    assert colour == {"B!A1:C1:X-1": "B2", "X-9": "B3"}
    keys = [i.key for i in parsed.schema.line_items]
    assert len(set(keys)) == len(keys)
    # schema and slots use exactly the same identities, and re-parsing is stable
    assert {k for m in parsed.slots.values() for k in m} <= set(keys)
    assert parse_xlsx_template(data, "tpl-f").schema == parsed.schema
    labels = [i.label for i in parsed.schema.line_items]
    assert "X-1 [A!A1:D1]" in labels and "X-1 [B!A1:C1]" in labels


def test_single_table_keys_stay_plain() -> None:
    parsed = parse_xlsx_template(PACKAGE_A / "template" / "quote_template.xlsx", "tpl-a")
    assert [i.key for i in parsed.schema.line_items] == ["PSV-101", "PSV-102", "PSV-103"]


def repeated_grids_workbook() -> bytes:
    """Two stacked technical grids: plain titles, unbolded headers, section titles in column A."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Technical"
    row = 1
    for title, sections in (
        ("Process data", [("Process", ["Pressure", "Temperature"])]),
        ("Mechanical data", [("Connection", ["Inlet size", "Material"]), ("Notes", ["Remarks"])]),
    ):
        ws.cell(row, 1, title)  # a plain title: not bold, not boxed
        for col, head in enumerate(["Section", "Parameter", "Item 1", "Item 2", "Item 3"], 1):
            ws.cell(row + 1, col, head)
        row += 2
        for section, labels in sections:
            for index, label in enumerate(labels):
                if index == 0:
                    ws.cell(row, 1, section)
                ws.cell(row, 2, label)
                for col in (3, 4, 5):
                    ws.cell(row, col).border = BOX
                row += 1
    return _to_bytes(wb)


def test_repeated_technical_grids_yield_slots_and_no_title_targets() -> None:
    parsed = parse_xlsx_template(repeated_grids_workbook(), "tpl-g")
    schema = parsed.schema
    assert [f.label for f in schema.fields] == [
        "Pressure",
        "Temperature",
        "Inlet size",
        "Material",
        "Remarks",
    ]
    ids = [f.field_id for f in schema.fields]
    assert len(set(ids)) == len(ids)
    assert [s.title for s in schema.sections] == ["Process", "Connection", "Notes"]
    by_label = {f.label: f for f in schema.fields}
    assert by_label["Pressure"].section_id != by_label["Inlet size"].section_id

    # the two grids reuse "Item N": identities are table-qualified, never shared
    first_grid, second_grid = "Technical!A2:E2", "Technical!A6:E6"
    assert parsed.slots[by_label["Pressure"].field_id] == {
        f"{first_grid}:Item {n}": f"{col}3" for n, col in enumerate("CDE", 1)
    }
    assert parsed.slots[by_label["Material"].field_id] == {
        f"{second_grid}:Item {n}": f"{col}8" for n, col in enumerate("CDE", 1)
    }
    keys = [i.key for i in schema.line_items]
    assert len(set(keys)) == len(keys) == 6

    # titles and the label cells beside them never become targets
    cells = {cell for slots in parsed.slots.values() for cell in slots.values()}
    assert cells.isdisjoint({"A1", "B1", "A2", "B2", "A5", "B5", "A6", "B6"})
    assert all(c[0] in "CDE" for c in cells)
    assert not parsed.warnings


def test_repeated_grid_workbook_is_unchanged_by_parsing_and_stable() -> None:
    data = repeated_grids_workbook()
    assert parse_xlsx_template(data, "tpl-g") == parse_xlsx_template(data, "tpl-g")


def test_grid_without_label_column_is_reported_not_silently_dropped() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Section", "Item 1", "Item 2"], 1):
        ws.cell(1, col, head)
    for r in (2, 3, 4):
        for col in (2, 3):
            ws.cell(r, col).border = BOX
    ws["A2"] = "Only one title in the whole column"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-h")
    assert parsed.schema.fields == []
    assert [w.location for w in parsed.warnings] == ["Sheet!A1:C1"]
    assert "blank cell" in parsed.warnings[0].message


def test_unboxed_line_before_a_repeated_header_is_reported_not_guessed() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in (1, 4):
        for col, head in enumerate(["Parameter", "Item 1", "Item 2"], 1):
            ws.cell(r, col, head)
    ws["A2"], ws["A3"] = "Pressure", "Material"  # no borders anywhere in the grid
    for r in (5, 6):
        ws.cell(r, 1, f"Other {r}")
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-j")
    by_label = {f.label: f.field_id for f in parsed.schema.fields}
    assert {"Pressure", "Other 5", "Other 6"} == set(by_label)
    assert sorted(parsed.slots[by_label["Pressure"]].values()) == ["B2", "C2"]
    assert sorted(parsed.slots[by_label["Other 6"]].values()) == ["B6", "C6"]
    assert [w.location for w in parsed.warnings] == ["Sheet!A3"]


def test_numbered_row_oriented_table_keeps_row_keys_and_response_columns() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Item", "Description", "Qty", "Price"], 1):
        ws.cell(1, col, head).font = BOLD
    for r, text in ((2, "Alpha part"), (3, "Beta part"), (4, "Gamma part")):
        ws.cell(r, 1, r - 1)
        ws.cell(r, 2, text)
        for col in (3, 4):
            ws.cell(r, col).border = BOX
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-k")
    assert [f.label for f in parsed.schema.fields] == ["Qty", "Price"]
    assert [i.key for i in parsed.schema.line_items] == ["1", "2", "3"]
    assert not parsed.warnings


def test_tied_label_columns_are_reported_not_guessed() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Block", "Name", "Item 1", "Item 2"], 1):
        ws.cell(1, col, head)  # no header word says which of the two filled columns is the label
    for r, (section, label) in enumerate([("Process", "Pressure"), ("Mechanical", "Weight")], 2):
        ws.cell(r, 1, section)
        ws.cell(r, 2, label)
        for col in (3, 4):
            ws.cell(r, col).border = BOX
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-l")
    assert parsed.schema.fields == []
    assert [w.location for w in parsed.warnings] == ["Sheet!A1:D1"]
    assert "equally likely" in parsed.warnings[0].message


def _grid(ws: Worksheet, top: int, heads: list[str], labels: list[str]) -> None:
    for col, head in enumerate(heads, 1):
        ws.cell(top, col, head)
    for r, label in enumerate(labels, top + 1):
        ws.cell(r, 1, label)
        for col in range(2, len(heads) + 1):
            ws.cell(r, col).border = BOX


def _cells(parsed: ParsedXlsxTemplate, label: str) -> list[str]:
    ids = [f.field_id for f in parsed.schema.fields if f.label == label]
    return sorted(cell for fid in ids for cell in parsed.slots[fid].values())


def test_repeated_header_with_fewer_items_keeps_each_grids_own_columns() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    _grid(ws, 1, ["Parameter", "Item 1", "Item 2", "Item 3"], ["Pressure", "Flow"])
    _grid(ws, 4, ["Parameter", "Item 1", "Item 2"], ["Weight", "Length"])
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-m")
    assert [f.label for f in parsed.schema.fields] == ["Pressure", "Flow", "Weight", "Length"]
    assert _cells(parsed, "Pressure") == ["B2", "C2", "D2"]
    assert _cells(parsed, "Weight") == ["B5", "C5"]
    assert _cells(parsed, "Length") == ["B6", "C6"]
    assert {t.key for t in parsed.schema.line_items} == {
        "Sheet!A1:D1:Item 1",
        "Sheet!A1:D1:Item 2",
        "Item 3",  # only the first grid has it, so it needs no qualification
        "Sheet!A4:C4:Item 1",
        "Sheet!A4:C4:Item 2",
    }
    all_cells = {c for slots in parsed.slots.values() for c in slots.values()}
    assert not all_cells & {"A4", "B4", "C4", "D4", "D5", "D6"}
    assert not parsed.warnings


def test_indistinguishable_title_or_last_field_is_reported_not_guessed() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    _grid(ws, 1, ["Parameter", "Item 1", "Item 2"], ["Pressure", "Flow"])
    ws["A4"] = "Mechanical data"  # a title, or an unboxed last field: the layout cannot say
    _grid(ws, 5, ["Parameter", "Item 1", "Item 2"], ["Weight", "Length"])
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-n")
    assert [f.label for f in parsed.schema.fields] == ["Pressure", "Flow", "Weight", "Length"]
    assert _cells(parsed, "Weight") == ["B6", "C6"]
    cells = {c for slots in parsed.slots.values() for c in slots.values()}
    assert not cells & {"A4", "B4", "C4"}
    assert [w.location for w in parsed.warnings] == ["Sheet!A4"]
    assert "title" in parsed.warnings[0].message


def test_title_left_of_the_label_column_is_not_ambiguous() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for top, title in ((1, "Process data"), (5, "Mechanical data")):
        ws.cell(top, 1, title)
        for col, head in enumerate(["Section", "Parameter", "Item 1", "Item 2"], 1):
            ws.cell(top + 1, col, head)
        for r in (top + 2, top + 3):
            if r == top + 2:
                ws.cell(r, 1, "Process")  # a section title on the first row of its group
            ws.cell(r, 2, f"Field {r}")
            for col in (3, 4):
                ws.cell(r, col).border = BOX
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-o")
    assert len(parsed.schema.fields) == 4
    assert not parsed.warnings


def test_boxed_last_field_before_a_repeated_header_keeps_its_slots() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    _grid(ws, 1, ["Parameter", "Item 1", "Item 2"], ["Pressure", "Flow"])
    ws["A4"] = "Weight"
    ws["B4"].border = BOX
    ws["C4"].border = BOX
    _grid(ws, 5, ["Parameter", "Item 1", "Item 2"], ["Length"])
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-p")
    assert _cells(parsed, "Weight") == ["B4", "C4"]
    assert _cells(parsed, "Length") == ["B6", "C6"]
    assert not parsed.warnings


def test_repeated_field_names_keep_their_valid_targets() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    _grid(ws, 1, ["Parameter", "Item 1", "Item 2"], ["Pressure", "Pressure", "Pressure"])
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-q")
    assert [f.label for f in parsed.schema.fields] == ["Pressure"] * 3
    assert len({f.field_id for f in parsed.schema.fields}) == 3
    assert _cells(parsed, "Pressure") == ["B2", "B3", "B4", "C2", "C3", "C4"]
    assert not parsed.warnings


def test_prefilled_existing_value_column_is_not_promoted_to_labels() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Parameter", "Existing value", "Required value"], 1):
        ws.cell(1, col, head)
    for r, existing in ((2, "Steel"), (3, "Iron"), (4, "Bronze")):
        ws.cell(r, 1, "Material")
        ws.cell(r, 2, existing)
        ws.cell(r, 3).border = BOX
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-r")
    assert [f.label for f in parsed.schema.fields] == ["Material"] * 3
    assert sorted(c for s in parsed.slots.values() for c in s.values()) == ["C2", "C3", "C4"]
    assert not parsed.warnings


def test_repeated_header_with_a_prefilled_first_row_keeps_the_grids_item_keys() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    _grid(ws, 1, ["Parameter", "Item 1", "Item 2"], ["Pressure", "Flow"])
    for col, head in enumerate(["Parameter", "Item 1", "Item 2"], 1):
        ws.cell(4, col, head)
    ws["A5"], ws["B5"], ws["C5"] = "Material", "Steel", "Iron"
    ws["A6"] = "Length"
    ws["B6"].border = BOX
    ws["C6"].border = BOX
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-s")
    assert _cells(parsed, "Length") == ["B6", "C6"]
    assert "Material" not in [f.label for f in parsed.schema.fields]
    assert [s.label for s in parsed.skipped] == ["Material"]
    assert {i.key for i in parsed.schema.line_items} == {
        "Sheet!A1:C1:Item 1",
        "Sheet!A1:C1:Item 2",
        "Sheet!A4:C4:Item 1",
        "Sheet!A4:C4:Item 2",
    }
    length = next(f for f in parsed.schema.fields if f.label == "Length")
    assert set(parsed.slots[length.field_id]) == {"Sheet!A4:C4:Item 1", "Sheet!A4:C4:Item 2"}
    assert not parsed.warnings


def test_fully_prefilled_grid_is_not_a_warning() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Parameter", "Item 1", "Item 2"], 1):
        ws.cell(1, col, head).font = BOLD
    ws["A2"], ws["B2"], ws["C2"] = "Fluid", "Gas", "Steam"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-i")
    assert parsed.warnings == []
    assert "Fluid" in [s.label for s in parsed.skipped]


def test_oversized_sheets_are_rejected_not_truncated() -> None:
    from src.templates.xlsx_parser import MAX_COLS, MAX_ROWS

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["B1"] = "Tag", "Value"
    ws[f"A{MAX_ROWS + 1}"] = "Late field"
    with pytest.raises(TemplateParseError, match="rows"):
        parse_xlsx_template(_to_bytes(wb), "tall")

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.cell(row=1, column=MAX_COLS + 1, value="Far field")
    with pytest.raises(TemplateParseError, match="columns"):
        parse_xlsx_template(_to_bytes(wb), "wide")


def test_huge_merged_range_is_rejected() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = "Title"
    ws.merge_cells("A1:Z5000")
    with pytest.raises(TemplateParseError):
        parse_xlsx_template(_to_bytes(wb), "merge")


def _box(ws: Worksheet, r: int, cols: range) -> None:
    for col in cols:
        ws.cell(r, col).border = BOX


def _all_cells(parsed: ParsedXlsxTemplate) -> set[str]:
    return {c for slots in parsed.slots.values() for c in slots.values()}


@pytest.mark.parametrize("unit_populated", [False, True])
def test_unit_column_is_context_not_a_response(unit_populated: bool) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Section", "Parameter", "Unit", "Item 1", "Item 2"], 1):
        ws.cell(1, col, head)
    for r, label in ((2, "Pressure"), (3, "Flow")):
        ws.cell(r, 2, label)
        if unit_populated or r == 2:
            ws.cell(r, 3, "bar")
        _box(ws, r, range(3, 6))
    ws["A2"] = "Process"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-u")
    assert [f.label for f in parsed.schema.fields] == ["Pressure", "Flow"]
    assert _all_cells(parsed) == {"D2", "E2", "D3", "E3"}
    assert not parsed.warnings


def test_scalar_before_a_header_without_a_body_keeps_its_response_cell() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = "Offer number"
    for col, head in enumerate(["Alpha", "Beta", "Gamma"], 1):
        ws.cell(2, col, head)  # three text cells and an empty row after them: not a grid header
    ws["A5"] = "Valid until"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-v")
    assert {f.label: f.location for f in parsed.schema.fields}["Offer number"] == "Sheet!B1"


def test_plain_single_item_grids_are_detected_but_scalar_rows_are_not() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["B1"] = "Parameter", "Item 1"
    ws["A2"], ws["A3"] = "Pressure", "Flow"
    ws["A5"], ws["B5"] = "Parameter", "Item 1"
    ws["A6"], ws["A7"] = "Weight", "Length"
    ws["A9"], ws["B9"] = "Document no", "A-1234"
    ws["A10"] = "Revision"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-w")
    assert _cells(parsed, "Pressure") == ["B2"]
    assert _cells(parsed, "Length") == ["B7"]
    revision = next(f for f in parsed.schema.fields if f.label == "Revision")
    assert not revision.per_line_item and revision.location == "Sheet!B10"
    assert "B1" not in _all_cells(parsed) and "B5" not in _all_cells(parsed)


def test_title_above_a_repeated_header_with_a_prefilled_first_row_is_never_a_field() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    _grid(ws, 1, ["Parameter", "Item 1", "Item 2"], ["Pressure", "Flow"])
    ws["A4"] = "Mechanical data"
    for col, head in enumerate(["Parameter", "Item 1", "Item 2"], 1):
        ws.cell(5, col, head)
    ws["A6"], ws["B6"], ws["C6"] = "Weight", "Steel", "Iron"
    ws["A7"] = "Length"
    _box(ws, 7, range(2, 4))
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-x")
    assert "Mechanical data" not in [f.label for f in parsed.schema.fields]
    assert not _all_cells(parsed) & {"B4", "C4"}
    assert _cells(parsed, "Length") == ["B7", "C7"]
    assert [w.location for w in parsed.warnings] == ["Sheet!A4"]  # title or field: reported


def test_one_row_borderless_grid_before_a_repeated_header_keeps_its_field() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in (1, 3):
        for col, head in enumerate(["Parameter", "Item 1", "Item 2"], 1):
            ws.cell(r, col, head)
    ws["A2"], ws["A4"] = "Pressure", "Weight"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-y")
    assert _cells(parsed, "Pressure") == ["B2", "C2"]
    assert _cells(parsed, "Weight") == ["B4", "C4"]
    assert not _all_cells(parsed) & {"B3", "C3"}


def test_label_column_with_a_blank_header_cell_is_found() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in ((1, "Section"), (3, "Item 1"), (4, "Item 2")):
        ws.cell(1, col, head)
    ws["A2"], ws["B2"], ws["B3"] = "Process", "Pressure", "Flow"
    for r in (2, 3):
        _box(ws, r, range(3, 5))
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-z")
    assert [f.label for f in parsed.schema.fields] == ["Pressure", "Flow"]
    assert _all_cells(parsed) == {"C2", "D2", "C3", "D3"}
    assert not parsed.warnings


def test_placeholder_cells_do_not_count_as_label_text() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Parameter", "Minimum", "Maximum"], 1):
        ws.cell(1, col, head)
    for r, label in ((2, "Pressure"), (3, "Temperature")):
        ws.cell(r, 1, label)
        ws.cell(r, 2, "____")
        ws.cell(r, 3, "...")
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-aa")
    assert [f.label for f in parsed.schema.fields] == ["Pressure", "Temperature"]
    assert _all_cells(parsed) == {"B2", "C2", "B3", "C3"}


def test_blank_context_column_does_not_make_a_completed_grid_a_warning() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    heads = ["Section", "Subsection", "Parameter", "Item 1", "Item 2"]
    for col, head in enumerate(heads, 1):
        ws.cell(1, col, head)
    ws["A2"], ws["C2"] = "Process", "Pressure"
    _box(ws, 2, range(4, 6))
    for col, head in enumerate(heads, 1):
        ws.cell(4, col, head)
    ws["A5"], ws["C5"], ws["D5"], ws["E5"] = "Process", "Weight", "10", "12"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-ab")
    assert _cells(parsed, "Pressure") == ["D2", "E2"]
    assert [s.label for s in parsed.skipped] == ["Weight"]
    assert not parsed.warnings


def test_a_context_title_repeated_within_a_grid_is_one_section() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for top, titles in ((1, ["Process", "Process"]), (5, ["Connection", "Connection"])):
        for col, head in enumerate(["Section", "Parameter", "Item 1", "Item 2"], 1):
            ws.cell(top, col, head)
        for r, (title, label) in enumerate(
            zip(titles, ["Pressure", "Temperature"], strict=True), top + 1
        ):
            ws.cell(r, 1, title)
            ws.cell(r, 2, label)
            _box(ws, r, range(3, 5))
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-ac")
    assert [s.title for s in parsed.schema.sections] == ["Process", "Connection"]
    assert len({f.section_id for f in parsed.schema.fields}) == 2


def test_only_tag_like_headers_are_identifiers_the_source_can_use() -> None:
    assert is_tag_identifier("PSV-301") and is_tag_identifier("V1")
    assert not any(is_tag_identifier(x) for x in ("Item 1", "Minimum", "Maximum", "2", "No. 3"))

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for top in (1, 5):
        for col, head in enumerate(["Parameter", "Minimum", "Maximum"], 1):
            ws.cell(top, col, head)
        for r, label in ((top + 1, "Pressure"), (top + 2, "Flow")):
            ws.cell(r, 1, label)
            _box(ws, r, range(2, 4))
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-ad")
    keys = [i.key for i in parsed.schema.line_items]
    assert keys == [
        "Sheet!A1:C1:Minimum",
        "Sheet!A1:C1:Maximum",
        "Sheet!A5:C5:Minimum",
        "Sheet!A5:C5:Maximum",
    ]
