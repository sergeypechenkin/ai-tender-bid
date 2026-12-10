"""XLSX writer: fills ``FieldValue``s into the Contractor's workbook in place.

Targets come from the parser (``ParsedXlsxTemplate``): a header field's cell is its schema
location, a per-line-item field's cell is ``slots[field_id][line_item_key]``. Nothing is mapped
by position.

Rules (see ``.github/instructions/forms.instructions.md``):

* Rows, columns, sheets, formulas, merged cells and number formats are never touched. Only the
  target cell's value, fill and comment change; one ``Sources & Issues`` sheet is appended.
* A target that already holds Contractor text or a formula is never overwritten.
* A ``VTA``/``VTC`` marker in a target cell is always kept. Any other value proposed for it
  (for example a catalog suggestion) is recorded in the cell comment and the sources sheet.
* ``conflict`` and ``not_specified`` values leave the cell empty; ``vta``/``vtc`` write the
  marker only into an empty cell.
* Every touched cell gets a fill from ``STATUS_COLOURS`` and a comment with status-appropriate
  provenance; the sources sheet repeats it with a stable ``Sheet!Cell`` location and a legend.

Known limit: openpyxl does not retain every workbook feature (charts, images, VBA and some
extension-based conditional formats may be dropped on save).
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from src.shared.schemas import STATUS_COLOURS, ExpectedType, FieldDef, FieldValue, Status
from src.templates.xlsx_parser import (
    MARKERS,
    ParsedXlsxTemplate,
    TemplateParseError,
    parse_location,
)

SOURCES_SHEET = "Sources & Issues"
_COMMENT_AUTHOR = "Tender Response Assistant"
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_PLACEHOLDER = re.compile(r"[\s_.\-]+")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_COLUMNS = (
    "Location", "Field", "Line item", "Status", "Value", "Unit", "Written to cell",
    "Source document", "Page", "Locator", "Quote", "Quote verified", "Catalog reference",
    "Profile reference", "Candidates", "Notes", "Issue",
)  # fmt: skip


class XlsxWriteError(ValueError):
    """The values cannot be mapped onto the parsed template."""


@dataclass(frozen=True)
class WriteIssue:
    location: str
    field_id: str
    line_item_key: str | None
    message: str


@dataclass
class XlsxWriteResult:
    content: bytes
    issues: list[WriteIssue] = field(default_factory=list)


def write_xlsx(
    template: bytes, parsed: ParsedXlsxTemplate, values: list[FieldValue]
) -> XlsxWriteResult:
    """Return the filled workbook. Raises ``XlsxWriteError`` for unknown fields or slots."""
    try:
        wb = load_workbook(io.BytesIO(template))
    except Exception as exc:
        raise TemplateParseError("not a readable XLSX workbook") from exc

    defs = {f.field_id: f for f in parsed.schema.fields}
    targets = [(v, *_resolve(v, defs, parsed)) for v in values]
    seen: set[tuple[str, str]] = set()
    for value, _, ref in targets:
        if ref in seen:
            raise XlsxWriteError(f"duplicate value for {value.field_id} at {ref[0]}!{ref[1]}")
        seen.add(ref)

    rows: list[list[Any]] = []
    issues: list[WriteIssue] = []
    for value, fdef, (sheet, cell_ref) in targets:
        if sheet not in wb.sheetnames:
            raise XlsxWriteError(f"sheet {sheet!r} not found in workbook")
        cell = wb[sheet][cell_ref]
        written, issue = _fill_cell(cell, fdef, value)
        location = f"{sheet}!{cell_ref}"
        if issue:
            issues.append(WriteIssue(location, value.field_id, value.line_item_key, issue))
        rows.append(_source_row(location, fdef, value, written, issue))

    _add_sources_sheet(wb, rows)
    out = io.BytesIO()
    wb.save(out)
    return XlsxWriteResult(content=out.getvalue(), issues=issues)


def _resolve(
    value: FieldValue, defs: dict[str, FieldDef], parsed: ParsedXlsxTemplate
) -> tuple[FieldDef, tuple[str, str]]:
    fdef = defs.get(value.field_id)
    if fdef is None:
        raise XlsxWriteError(f"unknown field_id {value.field_id!r}")
    if fdef.per_line_item:
        key = value.line_item_key
        cell = parsed.slots.get(fdef.field_id, {}).get(key or "")
        if cell is None:
            raise XlsxWriteError(f"no slot for {fdef.field_id!r} and line item {key!r}")
        sheet = parse_location(fdef.location)[0]
        return fdef, (sheet, cell)
    if value.line_item_key is not None:
        raise XlsxWriteError(f"{fdef.field_id!r} is not a per-line-item field")
    sheet, col, row, col2, row2 = parse_location(fdef.location)
    if (col, row) != (col2, row2):
        raise XlsxWriteError(f"{fdef.field_id!r} location is a range but has no line item")
    return fdef, (sheet, f"{get_column_letter(col)}{row}")


# --- cell filling -------------------------------------------------------------------------------


def _clean(text: str) -> str:
    return _CONTROL_CHARS.sub("", text)


def _set_text(cell: Cell, text: str) -> None:
    # data_type "s" keeps document text starting with "=" from becoming a formula
    cell.value = _clean(text)
    cell.data_type = "s"


def _is_empty(cell: Cell) -> bool:
    v = cell.value
    return v is None or (isinstance(v, str) and (not v.strip() or bool(_PLACEHOLDER.fullmatch(v))))


def _marker(cell: Cell) -> str | None:
    v = cell.value
    if isinstance(v, str) and v.strip().upper() in MARKERS:
        return v.strip().upper()
    return None


def _display_value(fdef: FieldDef, value: FieldValue) -> str | int | float | None:
    if value.value is None:
        return None
    text = value.value
    if value.unit and not fdef.unit_hint:
        return f"{text} {value.unit}"
    if fdef.expected_type is ExpectedType.NUMBER and _NUMBER.fullmatch(text.strip()):
        number = float(text)
        return int(number) if number.is_integer() and "." not in text else number
    return text


def _fill_cell(cell: Cell, fdef: FieldDef, value: FieldValue) -> tuple[bool, str | None]:
    """Write one value. Returns (value written to the cell, issue message)."""
    marker = _marker(cell)
    status = value.status
    proposed = _display_value(fdef, value)
    written = False
    issue: str | None = None

    if status in (Status.VTA, Status.VTC):
        if marker:
            issue = None
        elif _is_empty(cell):
            _set_text(cell, (value.value or status.value).strip().upper())
            written = True
        else:
            issue = "cell already holds Contractor content; not overwritten"
    elif status in (Status.CONFLICT, Status.NOT_SPECIFIED) or proposed is None:
        if not _is_empty(cell) and not marker:
            issue = "cell already holds Contractor content; not overwritten"
    elif marker:
        issue = f"{marker} marker preserved; proposed value recorded in comment only"
    elif not _is_empty(cell):
        issue = "cell already holds Contractor content; not overwritten"
    elif isinstance(proposed, str):
        _set_text(cell, proposed)
        written = True
    else:
        cell.value = proposed
        written = True

    cell.fill = PatternFill(
        "solid", start_color=STATUS_COLOURS[status], end_color=STATUS_COLOURS[status]
    )
    _set_comment(cell, _provenance_lines(fdef, value, issue))
    return written, issue


def _provenance_lines(fdef: FieldDef, v: FieldValue, issue: str | None) -> list[str]:
    lines = [f"Status: {v.status.value}", f"Field: {fdef.label}"]
    if v.line_item_key:
        lines.append(f"Line item: {v.line_item_key}")
    if v.value is not None:
        lines.append(f"Value: {v.value}" + (f" {v.unit}" if v.unit else ""))
    if v.status is Status.EXTRACTED:
        lines.append(f"Source: {v.source_document}")
        lines.append(f"Location: {_where(v.page, v.locator)}")
        lines.append(f'Quote: "{v.quote}"')
    elif v.status is Status.SUGGESTED and v.catalog_reference:
        ref = v.catalog_reference
        lines.append(f"Catalog reference: {ref.document}, {_where(ref.page, ref.locator)}")
    elif v.status is Status.PROFILE:
        lines.append(f"Profile reference: {v.profile_reference}")
    elif v.status is Status.CONFLICT:
        for i, c in enumerate(v.candidates, 1):
            where = _where(c.page, c.locator)
            unit = f" {c.unit}" if c.unit else ""
            rev = f", revision {c.revision}" if c.revision else ""
            lines.append(f"Candidate {i}: {c.value}{unit} ({c.source_document}, {where}{rev})")
    if v.notes:
        lines.append(f"Notes: {v.notes}")
    if issue:
        lines.append(f"Issue: {issue}")
    return lines


def _where(page: int | None, locator: str | None) -> str:
    return ", ".join(p for p in (f"page {page}" if page is not None else "", locator or "") if p)


def _set_comment(cell: Cell, lines: list[str]) -> None:
    text = _clean("\n".join(lines))
    if cell.comment is not None:
        text = f"{cell.comment.text}\n---\n{text}"
    comment = Comment(text, _COMMENT_AUTHOR)
    comment.width = 360
    comment.height = max(120, 18 * (len(text.splitlines()) + 2))
    cell.comment = comment


# --- sources sheet ------------------------------------------------------------------------------


def _source_row(
    location: str, fdef: FieldDef, v: FieldValue, written: bool, issue: str | None
) -> list[Any]:
    ref = v.catalog_reference
    candidates = "; ".join(
        f"{c.value}{' ' + c.unit if c.unit else ''} [{c.source_document}, "
        f"{_where(c.page, c.locator)}{', rev ' + c.revision if c.revision else ''}]"
        for c in v.candidates
    )
    return [
        location, fdef.label, v.line_item_key, v.status.value, v.value, v.unit,
        "yes" if written else "no", v.source_document, v.page, v.locator, v.quote,
        v.quote_verified if v.status is Status.EXTRACTED else None,
        f"{ref.document}, {_where(ref.page, ref.locator)}" if ref else None,
        v.profile_reference, candidates or None, v.notes, issue,
    ]  # fmt: skip


def _cell(ws: Worksheet, row: int, col: int) -> Cell:
    cell = ws.cell(row, col)
    assert isinstance(cell, Cell)
    return cell


def _add_sources_sheet(wb: Workbook, rows: list[list[Any]]) -> None:
    names = wb.sheetnames
    title, n = SOURCES_SHEET, 2
    while title in names:
        title, n = f"{SOURCES_SHEET} {n}", n + 1
    ws: Worksheet = wb.create_sheet(title)
    bold = Font(bold=True)

    legend = _cell(ws, 1, 1)
    _set_text(legend, "Legend")
    legend.font = bold
    for i, status in enumerate(Status, start=2):
        entry = _cell(ws, i, 1)
        _set_text(entry, status.value)
        colour = STATUS_COLOURS[status]
        entry.fill = PatternFill("solid", start_color=colour, end_color=colour)
    header_row = len(Status) + 3
    for c, name in enumerate(_COLUMNS, start=1):
        cell = _cell(ws, header_row, c)
        _set_text(cell, name)
        cell.font = bold
    for r, row in enumerate(rows, start=header_row + 1):
        for c, item in enumerate(row, start=1):
            if item is None:
                continue
            cell = _cell(ws, r, c)
            if isinstance(item, str):
                _set_text(cell, item)
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            else:
                cell.value = item
    for c, name in enumerate(_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(c)].width = 40 if name in _WIDE else 16
    ws.freeze_panes = _cell(ws, header_row + 1, 1)


_WIDE = {"Quote", "Candidates", "Notes", "Issue", "Source document", "Catalog reference"}
