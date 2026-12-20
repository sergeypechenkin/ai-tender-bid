from __future__ import annotations

import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Border, Font, PatternFill, Side

from src.shared.schemas import STATUS_COLOURS, Candidate, CatalogReference, FieldValue, Status
from src.templates.xlsx_parser import ParsedXlsxTemplate, parse_xlsx_template
from src.writers.xlsx_writer import (
    SOURCES_SHEET,
    XlsxWriteError,
    write_xlsx,
)

PACKAGE_A = Path(__file__).parents[1] / "fixtures" / "package_a_xlsx_quote"
BOLD = Font(bold=True)
BOX = Border(*(Side(style="thin"),) * 4)
PREFILL_FILL = PatternFill("solid", start_color="DDEBF7", end_color="DDEBF7")


def _bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _template() -> tuple[bytes, ParsedXlsxTemplate]:
    """Header fields (one prefilled, one VTA), a partly prefilled table, a second table."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Quote"
    ws["A1"] = "Quote form"
    ws["A1"].font = BOLD
    ws.merge_cells("A1:D1")
    ws["A3"], ws["B3"] = "Offer reference", None
    ws["A4"], ws["B4"] = "Payment terms", "VTA"
    ws["A5"], ws["B5"] = "Currency", "EUR"  # prefilled by the Contractor
    ws["A6"], ws["B6"] = "Validity (days)", None
    for col, h in zip("ABC", ["Parameter", "PSV-1", "PSV-2"], strict=True):
        ws[f"{col}8"] = h
        ws[f"{col}8"].font = BOLD
    ws["A9"], ws["B9"], ws["C9"] = "Set pressure (barg)", None, None
    ws["A10"], ws["B10"], ws["C10"] = "Orifice", "J", None  # partial prefill
    ws["A11"], ws["B11"], ws["C11"] = "Outlet size", "VTA", None
    ws["A12"], ws["B12"], ws["C12"] = "Fluid", None, None
    for r in (9, 10, 11, 12):
        for col in "BC":
            ws[f"{col}{r}"].border = BOX
    ws["B10"].fill = PREFILL_FILL
    ws["A14"], ws["B14"] = "Total weight (kg)", "=SUM(B15:C15)"
    ws["B15"], ws["C15"] = 3, 4
    for col, h in zip("ABC", ["Tag", "Colour", "Weight (kg)"], strict=True):
        ws[f"{col}17"] = h
        ws[f"{col}17"].font = BOLD
    ws["A18"], ws["A19"] = "ACC-1", "ACC-2"
    for r in (18, 19):
        ws[f"B{r}"].border = BOX
        ws[f"C{r}"].border = BOX
    ws.column_dimensions["A"].width = 30
    ws.freeze_panes = "A2"
    ws["B3"].comment = Comment("Contractor note", "C")
    ws["B10"].comment = Comment("Prefill note", "C")
    other = wb.create_sheet("Notes")
    other["A1"] = "Keep"
    data = _bytes(wb)
    return data, parse_xlsx_template(data, "tpl")


def _fid(parsed: ParsedXlsxTemplate, label: str) -> str:
    return next(f.field_id for f in parsed.schema.fields if f.label == label)


def _values(parsed: ParsedXlsxTemplate) -> list[FieldValue]:
    keys = {i.label: i.key for i in parsed.schema.line_items}
    return [
        FieldValue(
            field_id=_fid(parsed, "Offer reference"),
            value="=RFQ-1",  # must stay text, never become a formula
            status=Status.EXTRACTED,
            source_document="rfq.pdf",
            page=3,
            quote="Offer =RFQ-1",
            quote_verified=True,
        ),
        FieldValue(
            field_id=_fid(parsed, "Payment terms"),
            value="30 days net",
            status=Status.PROFILE,
            profile_reference="profile.standard_payment_terms",
        ),
        FieldValue(field_id=_fid(parsed, "Validity (days)"), status=Status.CONFLICT, candidates=[
            Candidate(value="90", source_document="rev_a.pdf", page=1, revision="A"),
            Candidate(value="120", source_document="rev_b.pdf", page=1, revision="B"),
        ]),
        FieldValue(
            field_id=_fid(parsed, "Set pressure (barg)"),
            line_item_key="PSV-1",
            value="12.5",
            status=Status.EXTRACTED,
            source_document="rfq.pdf",
            locator="Table 2",
            quote="12.5 barg",
            quote_verified=True,
        ),
        FieldValue(field_id=_fid(parsed, "Set pressure (barg)"), line_item_key="PSV-2",
                   status=Status.NOT_SPECIFIED),
        FieldValue(field_id=_fid(parsed, "Orifice"), line_item_key="PSV-2", value="L",
                   status=Status.SUGGESTED,
                   catalog_reference=CatalogReference(document="catalog.pdf", page=2)),
        FieldValue(field_id=_fid(parsed, "Outlet size"), line_item_key="PSV-1", value="6",
                   unit="inch", status=Status.SUGGESTED,
                   catalog_reference=CatalogReference(document="catalog.pdf", page=1)),
        FieldValue(field_id=_fid(parsed, "Outlet size"), line_item_key="PSV-2",
                   status=Status.VTC),
        FieldValue(field_id=_fid(parsed, "Fluid"), line_item_key="PSV-1",
                   value="[TBD]", status=Status.MANUFACTURER_DECISION),
        FieldValue(field_id=_fid(parsed, "Colour"), line_item_key=keys["ACC-1"], value="Red",
                   status=Status.EXTRACTED, source_document="spec.docx", locator="table1/row2/col2",
                   quote="Red", quote_verified=True),
        FieldValue(field_id=_fid(parsed, "Weight (kg)"), line_item_key=keys["ACC-2"],
                   value="7.5", status=Status.EXTRACTED, source_document="spec.docx",
                   locator="paragraph:4", quote="7.5 kg", quote_verified=True),
    ]  # fmt: skip


def _snapshot(wb: Workbook, skip: set[tuple[str, str]]) -> dict[str, object]:
    snap: dict[str, object] = {}
    for ws in wb.worksheets:
        if ws.title == SOURCES_SHEET:
            continue
        snap[ws.title] = {
            "dims": ws.dimensions,
            "merged": sorted(str(r) for r in ws.merged_cells.ranges),
            "freeze": ws.freeze_panes,
            "widths": {k: v.width for k, v in ws.column_dimensions.items()},
            "cells": {
                c.coordinate: (c.value, c.font.b, c.border.left.style, c.number_format)
                for row in ws.iter_rows()
                for c in row
                if (ws.title, c.coordinate) not in skip
            },
        }
    return snap


def test_round_trip_preserves_structure_and_writes_slots() -> None:
    template, parsed = _template()
    result = write_xlsx(template, parsed, _values(parsed))

    before, after = load_workbook(io.BytesIO(template)), load_workbook(io.BytesIO(result.content))
    assert after.sheetnames == [*before.sheetnames, SOURCES_SHEET]
    touched = {("Quote", c) for c in ("B3", "B4", "B6", "B9", "C9", "C10", "B11", "C11", "B12")}
    touched |= {("Quote", "B18"), ("Quote", "C19")}
    assert _snapshot(before, touched) == _snapshot(after, touched)

    q = after["Quote"]
    assert q["B14"].value == "=SUM(B15:C15)"  # formula untouched
    assert q["B3"].value == "=RFQ-1" and q["B3"].data_type == "s"
    assert q["B4"].value == "VTA"  # marker preserved, profile value is recorded in the comment
    assert q["B5"].value == "EUR" and q["B5"].comment is None  # untouched prefill
    assert q["B9"].value == 12.5  # NUMBER field written as a number
    assert q["B10"].value == "J" and q["B10"].fill.start_color.rgb.endswith("DDEBF7")
    assert q["C10"].value == "L"
    assert q["B11"].value == "VTA"
    assert q["C11"].value == "VTC"
    assert q["B12"].value == "[TBD]"
    assert q["B18"].value == "Red" and q["C19"].value == 7.5
    assert q["B6"].value is None and q["C9"].value is None  # conflict / not_specified stay empty
    assert q.merged_cells.ranges and q.freeze_panes == "A2"

    # per-slot colour from the single status mapping
    assert q["B3"].fill.start_color.rgb.endswith(STATUS_COLOURS[Status.EXTRACTED])
    assert q["C10"].fill.start_color.rgb.endswith(STATUS_COLOURS[Status.SUGGESTED])
    assert q["B6"].fill.start_color.rgb.endswith(STATUS_COLOURS[Status.CONFLICT])
    assert q["C9"].fill.start_color.rgb.endswith(STATUS_COLOURS[Status.NOT_SPECIFIED])
    assert q["B12"].fill.start_color.rgb.endswith(STATUS_COLOURS[Status.MANUFACTURER_DECISION])
    assert not q["A3"].fill.start_color.rgb.endswith(STATUS_COLOURS[Status.EXTRACTED])


def test_provenance_comments_match_status() -> None:
    template, parsed = _template()
    q = load_workbook(io.BytesIO(write_xlsx(template, parsed, _values(parsed)).content))["Quote"]

    assert "Source: rfq.pdf" in q["B3"].comment.text
    assert "page 3" in q["B3"].comment.text and 'Quote: "Offer =RFQ-1"' in q["B3"].comment.text
    assert "Locator" not in q["B3"].comment.text
    assert "Profile reference: profile.standard_payment_terms" in q["B4"].comment.text
    assert "marker preserved" in q["B4"].comment.text
    assert "Catalog reference: catalog.pdf, page 2" in q["C10"].comment.text
    assert "Source:" not in q["C10"].comment.text  # no invented document source
    assert "Candidate 1: 90 (rev_a.pdf, page 1, revision A)" in q["B6"].comment.text
    assert "Candidate 2: 120 (rev_b.pdf, page 1, revision B)" in q["B6"].comment.text
    assert "Status: vtc" in q["C11"].comment.text
    assert "Status: not_specified" in q["C9"].comment.text
    assert "table1/row2/col2" in q["B18"].comment.text


def test_sources_sheet_lists_every_value_with_legend() -> None:
    template, parsed = _template()
    values = _values(parsed)
    wb = load_workbook(io.BytesIO(write_xlsx(template, parsed, values).content))
    ws = wb[SOURCES_SHEET]
    legend = {ws.cell(r, 1).value: ws.cell(r, 1).fill.start_color.rgb[-6:] for r in range(2, 10)}
    assert legend == {s.value: c for s, c in STATUS_COLOURS.items()}

    header = next(r for r in range(1, 20) if ws.cell(r, 1).value == "Location")
    rows = [
        {ws.cell(header, c).value: ws.cell(r, c).value for c in range(1, 18)}
        for r in range(header + 1, ws.max_row + 1)
    ]
    assert len(rows) == len(values)
    by_loc = {r["Location"]: r for r in rows}
    assert by_loc["Quote!B3"]["Source document"] == "rfq.pdf"
    assert by_loc["Quote!B3"]["Value"] == "=RFQ-1" and ws.cell(header + 1, 5).data_type == "s"
    assert by_loc["Quote!C10"]["Catalog reference"] == "catalog.pdf, page 2"
    assert str(by_loc["Quote!B6"]["Candidates"]).count("[") == 2
    assert by_loc["Quote!B4"]["Written to cell"] == "no"
    assert str(by_loc["Quote!B11"]["Issue"]).startswith("VTA marker preserved")
    assert by_loc["Quote!B11"]["Written to cell"] == "no"


def test_dropped_finding_reason_codes_fill_the_issue_column() -> None:
    template, parsed = _template()
    dropped = FieldValue(
        field_id=_fid(parsed, "Fluid"),
        line_item_key="PSV-2",
        status=Status.NOT_SPECIFIED,
        notes="2 proposed finding(s) dropped: not verified (item_not_named, unit_mismatch).",
        rejected_reasons=["item_not_named", "unit_mismatch"],  # type: ignore[list-item]
    )
    ws = load_workbook(io.BytesIO(write_xlsx(template, parsed, [dropped]).content))[SOURCES_SHEET]
    header = next(r for r in range(1, 20) if ws.cell(r, 1).value == "Location")
    issue_col = next(c for c in range(1, 20) if ws.cell(header, c).value == "Issue")
    assert ws.cell(header + 1, issue_col).value == (
        "Dropped finding(s): item_not_named, unit_mismatch"
    )


def test_catalog_blob_path_is_stored_but_the_sheet_shows_the_plain_file_name() -> None:
    template, parsed = _template()
    path = "6773156c77cf4fc9adc420cee8f2405b/product_catalog.pdf"
    suggested = FieldValue(
        field_id=_fid(parsed, "Orifice"),
        line_item_key="PSV-2",
        value="L",
        status=Status.SUGGESTED,
        catalog_reference=CatalogReference(document=path, page=2),
    )
    unexplained = FieldValue(
        field_id=_fid(parsed, "Set pressure (barg)"),
        line_item_key="PSV-2",
        status=Status.NOT_SPECIFIED,
        rejected_reasons=["no_basis_to_look_up"],  # type: ignore[list-item]
    )
    result = write_xlsx(template, parsed, [suggested, unexplained])
    wb = load_workbook(io.BytesIO(result.content))
    assert suggested.catalog_reference is not None and suggested.catalog_reference.document == path
    ws = wb[SOURCES_SHEET]
    header = next(r for r in range(1, 20) if ws.cell(r, 1).value == "Location")
    cols = {ws.cell(header, c).value: c for c in range(1, 20)}
    rows = {ws.cell(r, 1).value: r for r in range(header + 1, ws.max_row + 1)}
    first, second = (ws.cell(r, 1).value for r in range(header + 1, header + 3))
    ref = ws.cell(rows[first], cols["Catalog reference"]).value
    assert ref == "product_catalog.pdf, page 2"
    cell = wb["Quote"][str(first).split("!")[1]]
    assert cell.comment is not None and "Catalog reference: product_catalog.pdf, page 2" in (
        cell.comment.text
    )
    assert path not in cell.comment.text

    notes = ws.cell(rows[second], cols["Notes"]).value
    assert str(notes).startswith("No catalog suggestion: ")
    assert ws.cell(rows[second], cols["Issue"]).value is None  # nothing was dropped
    other = wb["Quote"][str(second).split("!")[1]]
    assert other.comment is not None and "Notes: No catalog suggestion: " in other.comment.text


def test_refused_cells_stay_completely_unchanged() -> None:
    template, parsed = _template()
    orifice = _fid(parsed, "Orifice")
    # force clashes with a prefilled cell (B10) and a formula cell (B14) via stale-looking slots
    parsed.slots[orifice]["PSV-1"] = "B10"
    parsed.slots[_fid(parsed, "Fluid")]["PSV-2"] = "B14"
    values = [
        FieldValue(field_id=orifice, line_item_key="PSV-1", value="K", status=Status.PROFILE,
                   profile_reference="p"),
        FieldValue(field_id=_fid(parsed, "Fluid"), line_item_key="PSV-2",
                   status=Status.NOT_SPECIFIED),
    ]  # fmt: skip
    result = write_xlsx(template, parsed, values)
    before = load_workbook(io.BytesIO(template))["Quote"]
    after = load_workbook(io.BytesIO(result.content))["Quote"]
    for ref in ("B10", "B14"):
        assert after[ref].value == before[ref].value
        assert after[ref].fill.start_color.rgb == before[ref].fill.start_color.rgb
        assert (after[ref].comment.text if after[ref].comment else None) == (
            before[ref].comment.text if before[ref].comment else None
        )
    assert after["B14"].value == "=SUM(B15:C15)"
    assert sorted(i.location for i in result.issues) == ["Quote!B10", "Quote!B14"]
    assert all("not overwritten" in i.message for i in result.issues)
    rows = [
        r
        for r in load_workbook(io.BytesIO(result.content))[SOURCES_SHEET].iter_rows(
            values_only=True
        )
    ]
    assert sum(1 for r in rows if r[0] in ("Quote!B10", "Quote!B14") and r[6] == "no") == 2


def test_existing_comment_is_kept_and_duplicates_or_unknown_slots_fail() -> None:
    template, parsed = _template()
    one = _values(parsed)[0]
    q = load_workbook(io.BytesIO(write_xlsx(template, parsed, [one]).content))["Quote"]
    assert q["B3"].comment.text.startswith("Contractor note\n---\nStatus: extracted")

    with pytest.raises(XlsxWriteError, match="duplicate"):
        write_xlsx(template, parsed, [one, one])
    with pytest.raises(XlsxWriteError, match="unknown field_id"):
        write_xlsx(template, parsed, [one.model_copy(update={"field_id": "nope"})])
    with pytest.raises(XlsxWriteError, match="no slot"):
        write_xlsx(
            template, parsed, [_values(parsed)[3].model_copy(update={"line_item_key": "PSV-9"})]
        )
    with pytest.raises(XlsxWriteError, match="not a per-line-item"):
        write_xlsx(template, parsed, [one.model_copy(update={"line_item_key": "PSV-1"})])


def test_values_without_a_slot_are_reported_on_the_sources_sheet_not_written() -> None:
    template, parsed = _template()
    values = _values(parsed)
    missing = values[3].model_copy(update={"line_item_key": "PSV-9"})
    result = write_xlsx(template, parsed, values[:3], [missing])
    assert [
        i.message
        for i in result.issues
        if "no slot" in i.location.lower() or "No writable" in i.message
    ]
    sheet = load_workbook(io.BytesIO(result.content))["Sources & Issues"]
    rows = [r for r in sheet.iter_rows(values_only=True) if r and "No writable slot" in str(r[-1])]
    assert len(rows) == 1 and rows[0][3] == "extracted" and rows[0][6] == "no"
    with pytest.raises(XlsxWriteError, match="unknown field_id"):
        write_xlsx(template, parsed, [], [missing.model_copy(update={"field_id": "nope"})])


def test_grid_without_slots_is_listed_on_the_sources_sheet() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Section", "Item 1", "Item 2"], 1):
        ws.cell(1, col, head)
    ws["A2"] = "Lone title"
    for r in (2, 3, 4):
        ws.cell(r, 2).border = Border(*(Side(style="thin"),) * 4)
    template = _bytes(wb)
    parsed = parse_xlsx_template(template, "tpl-w")
    assert parsed.warnings
    sheet = load_workbook(io.BytesIO(write_xlsx(template, parsed, []).content))[SOURCES_SHEET]
    rows = [r for r in sheet.iter_rows(values_only=True) if r and r[1] == "(response grid)"]
    message = rows[0][-1]
    assert [r[0] for r in rows] == ["Sheet!A1:C1"]
    assert isinstance(message, str) and "no fillable slot" in message


def test_stale_schema_for_a_different_workbook_is_rejected() -> None:
    template, parsed = _template()
    wb = load_workbook(io.BytesIO(template))
    wb["Quote"]["A3"] = "Something else"  # same layout, different workbook
    with pytest.raises(XlsxWriteError, match="hash mismatch"):
        write_xlsx(_bytes(wb), parsed, _values(parsed)[:1])


def test_unit_mismatch_is_reported_never_written_with_the_wrong_label() -> None:
    template, parsed = _template()
    pressure = _fid(parsed, "Set pressure (barg)")

    def value(unit: str | None, key: str) -> FieldValue:
        return FieldValue(
            field_id=pressure, line_item_key=key, value="10", unit=unit, status=Status.EXTRACTED,
            source_document="d.pdf", page=1, quote="10", quote_verified=True,
        )  # fmt: skip

    result = write_xlsx(template, parsed, [value("psig", "PSV-1"), value("BARG", "PSV-2")])
    q = load_workbook(io.BytesIO(result.content))["Quote"]
    assert q["B9"].value is None and q["B9"].comment is None  # untouched
    assert [i.location for i in result.issues] == ["Quote!B9"]
    assert "unit mismatch" in result.issues[0].message
    assert q["C9"].value == 10  # same unit (case-insensitive) is written plain

    unitless = write_xlsx(template, parsed, [value(None, "PSV-1")])
    assert load_workbook(io.BytesIO(unitless.content))["Quote"]["B9"].value == 10
    # a field without a unit hint keeps the unit visible in the cell
    colour = FieldValue(field_id=_fid(parsed, "Colour"), line_item_key="ACC-1", value="5",
                        unit="mm", status=Status.PROFILE, profile_reference="p")  # fmt: skip
    out = write_xlsx(template, parsed, [colour])
    assert load_workbook(io.BytesIO(out.content))["Quote"]["B18"].value == "5 mm"


def test_marker_disagreement_is_reported_not_presented_as_original() -> None:
    template, parsed = _template()
    outlet = _fid(parsed, "Outlet size")  # PSV-1 cell holds VTA
    vtc = FieldValue(field_id=outlet, line_item_key="PSV-1", status=Status.VTC)
    vta = FieldValue(field_id=outlet, line_item_key="PSV-1", status=Status.VTA)
    bad = write_xlsx(template, parsed, [vtc])
    q = load_workbook(io.BytesIO(bad.content))["Quote"]
    assert q["B11"].value == "VTA"
    assert q["B11"].comment.text.startswith("Status: vta (original Contractor marker preserved)")
    assert "Proposed status (not written): vtc" in q["B11"].comment.text
    assert "Status: vtc" not in q["B11"].comment.text
    assert (
        "differs" not in bad.issues[0].message and "VTA marker preserved" in bad.issues[0].message
    )

    ok = write_xlsx(template, parsed, [vta])
    assert ok.issues == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12.5", 12.5),
        ("15", 15),
        ("-3", -3),
        ("123456789012345", 123456789012345),
        ("1234567890123456", "1234567890123456"),
        ("12345678901234567890", "12345678901234567890"),
        ("0.123456789012345", 0.123456789012345),
        ("0.1234567890123456", "0.1234567890123456"),
        ("1234567.123456789", "1234567.123456789"),
        ("0.30000000000000004", "0.30000000000000004"),
        ("0.1234567890123456789", "0.1234567890123456789"),
        ("007", "007"),
        ("1,5", "1,5"),
    ],
)
def test_numbers_are_converted_only_when_exact(text: str, expected: object) -> None:
    template, parsed = _template()
    v = FieldValue(field_id=_fid(parsed, "Set pressure (barg)"), line_item_key="PSV-1",
                   value=text, status=Status.PROFILE, profile_reference="p")  # fmt: skip
    q = load_workbook(io.BytesIO(write_xlsx(template, parsed, [v]).content))["Quote"]
    assert q["B9"].value == expected and type(q["B9"].value) is type(expected)


def test_fixture_package_round_trip_opens_with_two_readers() -> None:
    path = PACKAGE_A / "template" / "quote_template.xlsx"
    template = path.read_bytes()
    parsed = parse_xlsx_template(template, "tpl-a")
    keys = [i.key for i in parsed.schema.line_items]
    values = [
        FieldValue(
            field_id=f.field_id, line_item_key=keys[0] if f.per_line_item else None,
            status=Status.NOT_SPECIFIED,
        )
        for f in parsed.schema.fields
    ]  # fmt: skip
    # one value per field/slot, all not_specified: nothing may change except fill and comments
    result = write_xlsx(template, parsed, values)

    before, after = load_workbook(io.BytesIO(template)), load_workbook(io.BytesIO(result.content))
    assert before["Quote"]["D16"].value == after["Quote"]["D16"].value == "VTA"
    assert before["Quote"]["D17"].value == after["Quote"]["D17"].value == "VTC"
    cells = {f"{c.coordinate}": c.value for row in before["Quote"].iter_rows() for c in row}
    assert cells == {c.coordinate: c.value for row in after["Quote"].iter_rows() for c in row}

    # second reader: the package is well-formed OPC/XML and reads in read-only streaming mode
    with zipfile.ZipFile(io.BytesIO(result.content)) as z:
        assert z.testzip() is None
        for name in z.namelist():
            if name.endswith((".xml", ".rels", ".vml")):
                ElementTree.fromstring(z.read(name))
    ro = load_workbook(io.BytesIO(result.content), read_only=True)
    assert ro.sheetnames == [*before.sheetnames, SOURCES_SHEET]
