from __future__ import annotations

import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from openpyxl import Workbook, load_workbook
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
    ws["B3"].comment = None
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


def test_prefilled_content_is_never_overwritten() -> None:
    template, parsed = _template()
    # B5 (prefilled) is not a parsed field, so force a clash through a stale/foreign schema slot
    parsed.slots[_fid(parsed, "Orifice")]["PSV-1"] = "B10"
    value = FieldValue(
        field_id=_fid(parsed, "Orifice"), line_item_key="PSV-1", value="K", status=Status.PROFILE,
        profile_reference="p",
    )  # fmt: skip
    result = write_xlsx(template, parsed, [value])
    q = load_workbook(io.BytesIO(result.content))["Quote"]
    assert q["B10"].value == "J"
    assert [i.location for i in result.issues] == ["Quote!B10"]
    assert "not overwritten" in result.issues[0].message


def test_existing_comment_is_kept_and_duplicates_or_unknown_slots_fail() -> None:
    template, parsed = _template()
    wb = load_workbook(io.BytesIO(template))
    from openpyxl.comments import Comment

    wb["Quote"]["B3"].comment = Comment("Contractor note", "C")
    template = _bytes(wb)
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
