"""DOCX writer: fills a parsed Contractor form in place with status-coded, traceable values.

Inputs are the original bytes, the `DocxFormParse` of those bytes and `FieldValue` records keyed
by ``field_id``. Rules:
- Only empty fill positions (or ones holding an original VTA/VTC marker) are written. Existing
  text is never replaced. An original marker stays the operative status: nothing is appended to
  it, and incoming values for that position are reported as proposals (open issues).
- Tables, rows, columns and styles are never added, removed or reordered. Status colour is cell
  (or paragraph) shading from ``STATUS_COLOURS``; provenance is a Word comment per written
  position plus a ``Sources & Issues`` appendix appended after the last original element.
- Choice rows (Yes/No columns) get an ``X`` in the matching column for a yes/no value, unless any
  choice cell already holds an answer (refused) or an original VTA/VTC marker is present (marker
  kept, proposed value reported as an open issue). Other statuses write their text into the
  row's comment column only when one exists and is empty.
- A value whose unit differs from the field's unit hint is not written or converted; it is
  reported as an issue.
- Each field is planned and validated first, so it is written completely or not at all. A
  refused field is not shaded or commented.
- Blank multi-column rows of grouped fields (free-form entries such as deviations) take one value
  split on tab characters, one segment per column. Fields mapped to a single cell by the parser
  (separate column labels) are never split.
- Fields without a value are left untouched and listed in the appendix issues.
- Every supplied value ends up in ``DocxWriteResult.written`` (text or a mark is in the form) or
  ``DocxWriteResult.withheld`` (field_id -> reason, nothing written). The appendix ``Sources``
  table shows the same outcome per field, and a withheld value is labelled as a proposal.

Nothing here logs content.
"""

from __future__ import annotations

import hashlib
import io
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from src.shared.schemas import STATUS_COLOURS, ExpectedType, FieldDef, FieldValue, Status
from src.templates.docx_parser import DocxFormError, DocxFormParse, resolve_location

APPENDIX_TITLE = "Sources & Issues"
COMMENT_AUTHOR = "Tender Response Assistant"
COMMENT_INITIALS = "TRA"
ROW_SEPARATOR = "\t"
_NOTHING_TO_WRITE = "nothing was written: no text to put in this location"

_MARKER_RE = re.compile(r"(VTA|VTC)", re.IGNORECASE)
_COMMENT_WORDS = ("comment", "remark", "note", "justification", "explanation")
_LOC_RE = re.compile(r"table(\d+)/row(\d+)(?::\d+)?/col(\d+)(?::(\d+))?")
_PLACEHOLDERS = {
    Status.VTA: "VTA",
    Status.VTC: "VTC",
    Status.NOT_SPECIFIED: "[Not specified]",
    Status.CONFLICT: "[Conflict - see Sources & Issues]",
    Status.MANUFACTURER_DECISION: "[Manufacturer decision]",
}
_TCPR_AFTER_SHD = (
    "w:noWrap",
    "w:tcMar",
    "w:textDirection",
    "w:tcFitText",
    "w:vAlign",
    "w:hideMark",
    "w:headers",
    "w:cellIns",
    "w:cellDel",
    "w:cellMerge",
    "w:tcPrChange",
)
_PPR_AFTER_SHD = (
    "w:tabs",
    "w:suppressAutoHyphens",
    "w:kinsoku",
    "w:wordWrap",
    "w:overflowPunct",
    "w:topLinePunct",
    "w:autoSpaceDE",
    "w:autoSpaceDN",
    "w:bidi",
    "w:adjustRightInd",
    "w:snapToGrid",
    "w:spacing",
    "w:ind",
    "w:contextualSpacing",
    "w:mirrorIndents",
    "w:suppressOverlap",
    "w:jc",
    "w:textDirection",
    "w:textAlignment",
    "w:textboxTightWrap",
    "w:outlineLvl",
    "w:divId",
    "w:cnfStyle",
    "w:rPr",
    "w:sectPr",
    "w:pPrChange",
)


class DocxWriteError(ValueError):
    """The values cannot be applied to this template (wrong file, duplicate or unknown input)."""


@dataclass(frozen=True)
class WriteIssue:
    field_id: str | None
    location: str | None
    message: str


@dataclass
class DocxWriteResult:
    content: bytes
    written: list[str] = field(default_factory=list)  # field_ids with text or a mark in the form
    issues: list[WriteIssue] = field(default_factory=list)
    # field_ids that were supplied a value but nothing was written, with the reason. A field is
    # in exactly one of ``written``, ``withheld`` or (no value supplied) neither.
    withheld: dict[str, str] = field(default_factory=dict)


def write_docx_form(
    source: bytes | str | Path,
    parse: DocxFormParse,
    values: Sequence[FieldValue],
) -> DocxWriteResult:
    """Return the filled DOCX. ``parse`` must come from the same bytes as ``source``."""
    data = source if isinstance(source, bytes) else Path(source).read_bytes()
    if hashlib.sha256(data).hexdigest() != parse.schema.template_hash:
        raise DocxWriteError("template bytes do not match the parsed schema")
    try:
        doc = Document(io.BytesIO(data))
    except Exception as exc:
        raise DocxFormError("file is not a valid DOCX document") from exc

    fields = {f.field_id: f for f in parse.schema.fields}
    by_id: dict[str, FieldValue] = {}
    for v in values:
        if v.field_id not in fields:
            raise DocxWriteError(f"value for unknown field: {v.field_id}")
        if v.field_id in by_id:
            raise DocxWriteError(f"duplicate value for field: {v.field_id}")
        by_id[v.field_id] = v

    result = DocxWriteResult(content=b"")
    marker_locs: dict[str, list[str]] = {}
    for m in parse.markers:
        marker_locs.setdefault(m.field_id, []).append(m.location)

    for fd in parse.schema.fields:
        value = by_id.get(fd.field_id)
        if value is None:
            result.issues.append(WriteIssue(fd.field_id, fd.location, "no value supplied"))
            continue
        issues_before = len(result.issues)
        _fill(doc, fd, value, marker_locs.get(fd.field_id, []), result)
        if fd.field_id not in result.written:
            reasons = [i.message for i in result.issues[issues_before:]]
            result.withheld[fd.field_id] = "; ".join(reasons) or _NOTHING_TO_WRITE

    _append_appendix(doc, parse, fields, by_id, result)
    out = io.BytesIO()
    doc.save(out)
    result.content = out.getvalue()
    return result


# --- value text ---------------------------------------------------------------------------


def _display(fd: FieldDef, v: FieldValue) -> str:
    if v.value is not None and v.value != "":
        text = v.value
        if v.unit and not fd.unit_hint:
            text = f"{text} {v.unit}"
        return text
    return _PLACEHOLDERS.get(v.status, "")


def provenance(v: FieldValue) -> str:
    """Status-appropriate provenance text (comments and appendix)."""
    parts = [f"Status: {v.status.value}"]
    if v.status is Status.EXTRACTED:
        parts.append(f"Source: {v.source_document}, {_where(v.page, v.locator)}")
        parts.append(f'Quote: "{v.quote}"')
    elif v.status is Status.SUGGESTED and v.catalog_reference:
        ref = v.catalog_reference
        parts.append(f"Catalog: {ref.display()}")
    elif v.status is Status.PROFILE:
        parts.append(f"Manufacturer profile: {v.profile_reference}")
    elif v.status is Status.CONFLICT:
        for i, c in enumerate(v.candidates, start=1):
            unit = f" {c.unit}" if c.unit else ""
            rev = f", rev {c.revision}" if c.revision else ""
            quote = f' "{c.quote}"' if c.quote else ""
            parts.append(
                f"Candidate {i}: {c.value}{unit} ({c.source_document}{rev}, "
                f"{_where(c.page, c.locator)}){quote}"
            )
    if notes := v.display_notes():
        parts.append(f"Notes: {notes}")
    return "; ".join(parts) if v.status is not Status.CONFLICT else "\n".join(parts)


def _where(page: int | None, locator: str | None) -> str:
    bits = ([f"page {page}"] if page is not None else []) + ([locator] if locator else [])
    return ", ".join(bits)


# --- shading ------------------------------------------------------------------------------


def _shd(colour: str) -> object:
    el = OxmlElement("w:shd")
    el.set(qn("w:val"), "clear")
    el.set(qn("w:color"), "auto")
    el.set(qn("w:fill"), colour)
    return el


def _shade_cell(cell: _Cell, status: Status) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    for old in tc_pr.findall(qn("w:shd")):
        tc_pr.remove(old)
    tc_pr.insert_element_before(_shd(STATUS_COLOURS[status]), *_TCPR_AFTER_SHD)


def _shade_paragraph(par: Paragraph, status: Status) -> None:
    p_pr = par._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:shd")):
        p_pr.remove(old)
    p_pr.insert_element_before(_shd(STATUS_COLOURS[status]), *_PPR_AFTER_SHD)


# --- filling ------------------------------------------------------------------------------


def _cell_text(cell: _Cell) -> str:
    return " ".join(cell.text.split())


def _is_marker(text: str) -> bool:
    return bool(_MARKER_RE.fullmatch(text.strip()))


def _marker_status(cell: _Cell) -> Status:
    return Status.VTC if _cell_text(cell).upper() == "VTC" else Status.VTA


def _writable(cell: _Cell) -> bool:
    """A position the writer may use: empty, or holding only an original VTA/VTC marker."""
    text = _cell_text(cell)
    return not text or _is_marker(text)


is_writable_cell = _writable


def _put(cell: _Cell, text: str) -> Run:
    """Append text to a writable cell; an original marker is kept and the text follows it."""
    existing = _cell_text(cell)
    run: Run = cell.paragraphs[0].add_run(f" | {text}" if existing else text)
    return run


def _anchor_run(cell: _Cell) -> Run | None:
    for par in cell.paragraphs:
        if par.runs:
            first: Run = par.runs[0]
            return first
    return None


# Explicit aliases only; any other difference (e.g. ms vs m) is a mismatch.
_UNIT_ALIASES = {"week": "weeks", "day": "days", "month": "months", "year": "years"}


def _norm_unit(unit: str) -> str:
    u = unit.strip().lower()
    return _UNIT_ALIASES.get(u, u)


@dataclass
class _Plan:
    """Fully validated work for one field; nothing is touched until the plan is committed."""

    writes: list[tuple[_Cell, str]] = field(default_factory=list)
    shade: list[_Cell] = field(default_factory=list)
    note: str | None = None  # extra comment text, e.g. a proposed value that was not written
    withheld: bool = False  # an original marker stands; shade it with its own VTA/VTC status


def _fill(
    doc: DocxDocument,
    fd: FieldDef,
    v: FieldValue,
    marker_locs: list[str],
    result: DocxWriteResult,
) -> None:
    def issue(msg: str) -> None:
        result.issues.append(WriteIssue(fd.field_id, fd.location, msg))

    if v.unit and fd.unit_hint and _norm_unit(v.unit) != _norm_unit(fd.unit_hint):
        issue(
            f"unit mismatch: field expects '{fd.unit_hint}' but value is "
            f"'{v.value} {v.unit}'; not written and not converted"
        )
        return

    target = resolve_location(doc, fd.location)
    if isinstance(target, list) and fd.expected_type is not ExpectedType.CHOICE:
        # cells merged across columns are one response position
        target = list({id(c._tc): c for c in target}.values())
    text = _display(fd, v)
    marker_cells: list[_Cell] = []
    for loc in marker_locs:
        found = resolve_location(doc, loc)
        if isinstance(found, list):
            marker_cells.extend(c for c in found if _is_marker(_cell_text(c)))

    if isinstance(target, Paragraph):
        if text and target.text.strip():
            issue("target paragraph is not empty; not written")
            return
        comment_on: Run | None = target.add_run(text) if text else None
        _shade_paragraph(target, v.status)
        _comment(doc, comment_on, v, None)
        if comment_on is not None:
            result.written.append(fd.field_id)
        return

    if fd.expected_type is ExpectedType.CHOICE:
        plan = _plan_choice(fd, v, text, target, marker_cells, issue)
    elif text and marker_cells:
        plan = _withhold(v, text.replace(ROW_SEPARATOR, " / "), marker_cells, issue)
    elif len(target) > 1:
        plan = _plan_row(v, text, target, issue)
    else:
        plan = _plan_cell(v, text, target[0], issue)
    if plan is None:
        return

    runs = [_put(cell, t) for cell, t in plan.writes]
    comment_on = runs[0] if runs else None
    marker_ids = {id(c._tc) for c in marker_cells}
    for cell in {id(c._tc): c for c in [*plan.shade, *marker_cells]}.values():
        keeps_marker = plan.withheld and _is_marker(_cell_text(cell))
        _shade_cell(cell, _marker_status(cell) if keeps_marker else v.status)
        if comment_on is None and (keeps_marker or id(cell._tc) in marker_ids):
            comment_on = _anchor_run(cell)
    _comment(doc, comment_on, v, plan.note)
    if runs:
        result.written.append(fd.field_id)


def _comment(doc: DocxDocument, run: Run | None, v: FieldValue, note: str | None) -> None:
    if run is None:
        return
    body = provenance(v) + (f"; {note}" if note else "")
    doc.add_comment(run, text=body, author=COMMENT_AUTHOR, initials=COMMENT_INITIALS)


def _withhold(v: FieldValue, text: str, cells: list[_Cell], issue: Callable[[str], None]) -> _Plan:
    """An original VTA/VTC marker stays the operative status; incoming values are proposals."""
    kinds = {_marker_status(c) for c in cells}
    if v.status in kinds and not v.value:
        return _Plan(shade=cells, withheld=True)
    label = "/".join(sorted(k.value.upper() for k in kinds))
    issue(
        f"original {label} marker stands; proposed {v.status.value} value '{text}' "
        "not written, left as an open issue"
    )
    return _Plan(
        shade=cells, withheld=True, note=f"proposed {v.status.value} value not written: {text}"
    )


def _plan_cell(v: FieldValue, text: str, cell: _Cell, issue: Callable[[str], None]) -> _Plan | None:
    if not _writable(cell):
        if text:
            issue("target cell has prefilled content; not written")
        return None
    if text and _is_marker(_cell_text(cell)):
        return _withhold(v, text, [cell], issue)
    return _Plan(writes=[(cell, text)] if text else [], shade=[cell])


def _plan_choice(
    fd: FieldDef,
    v: FieldValue,
    text: str,
    cells: list[_Cell],
    marker_cells: list[_Cell],
    issue: Callable[[str], None],
) -> _Plan | None:
    m = _LOC_RE.fullmatch(fd.location)
    if not m:
        issue("unsupported choice location")
        return None
    table = cast(Table, cells[0]._parent)
    c1 = int(m[3]) - 1
    header = [_cell_text(c) for c in table.rows[0].cells]
    choice = (v.value or "").strip().lower()
    if v.status in (Status.EXTRACTED, Status.SUGGESTED, Status.PROFILE) and choice:
        if any(not _writable(c) for c in cells):
            issue("choice cells already contain an answer; not written")
            return None
        if marker_cells or any(_cell_text(c) for c in cells):
            kinds = "/".join(sorted({_marker_status(c).value.upper() for c in marker_cells}))
            issue(
                f"original {kinds} marker requests advice or confirmation; proposed choice "
                f"'{v.value}' ({v.status.value}) left as an open issue, marker preserved"
            )
            return _Plan(note=f"proposed choice not written: {v.value}", withheld=True)
        for offset, cell in enumerate(cells):
            if header[c1 + offset].lower() == choice:
                return _Plan(writes=[(cell, "X")], shade=[cell])
        issue("value matches no choice column; not written")
        return None
    row_cells = list(table.rows[int(m[2]) - 1].cells)
    comment_idx = next(
        (i for i, h in enumerate(header) if any(w in h.lower() for w in _COMMENT_WORDS)), None
    )
    if comment_idx is None or not text:
        return _Plan()
    target = row_cells[comment_idx]
    if _cell_text(target):
        if _is_marker(_cell_text(target)):
            return _withhold(v, text, [target], issue)
        issue("comment cell has prefilled content; not written")
        return None
    return _Plan(writes=[(target, text)], shade=[target])


def _plan_row(
    v: FieldValue, text: str, cells: list[_Cell], issue: Callable[[str], None]
) -> _Plan | None:
    free = [c for c in cells if _writable(c)]
    if not text or (v.status in _PLACEHOLDERS and not v.value):
        return _Plan(shade=free)
    parts = text.split(ROW_SEPARATOR)
    if len(parts) != len(cells):
        issue(
            f"row has {len(cells)} columns but value has {len(parts)} tab-separated segments; "
            "no column is guessed, nothing written"
        )
        return None
    if any(p and not _writable(c) for c, p in zip(cells, parts, strict=True)):
        issue("row cell has prefilled content; whole row not written")
        return None
    marked = [c for c, p in zip(cells, parts, strict=True) if p and _is_marker(_cell_text(c))]
    if marked:
        return _withhold(v, text.replace(ROW_SEPARATOR, " / "), marked, issue)
    writes = [(c, p) for c, p in zip(cells, parts, strict=True) if p]
    return _Plan(writes=writes, shade=free)


# --- appendix -----------------------------------------------------------------------------


def _borders(table_el: object) -> None:
    tbl_pr = table_el._tbl.tblPr  # type: ignore[attr-defined]
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        b = OxmlElement(f"w:{edge}")
        b.set(qn("w:val"), "single")
        b.set(qn("w:sz"), "4")
        b.set(qn("w:color"), "808080")
        borders.append(b)
    tbl_pr.append(borders)


def _heading(doc: DocxDocument, text: str) -> None:
    doc.add_paragraph().add_run(text).bold = True


def _table(doc: DocxDocument, header: list[str], rows: list[list[str]]) -> list[_Cell]:
    table = doc.add_table(rows=1, cols=len(header))
    _borders(table)
    for cell, title in zip(table.rows[0].cells, header, strict=True):
        cell.paragraphs[0].add_run(title).bold = True
    first_col: list[_Cell] = []
    for row in rows:
        cells = table.add_row().cells
        for cell, text in zip(cells, row, strict=True):
            cell.paragraphs[0].add_run(text)
        first_col.append(cells[0])
    return first_col


def _proposal(fd: FieldDef, v: FieldValue) -> str:
    """A value the writer did not put in the form, worded so it cannot pass as an answer.

    Only a real value is a proposal; a bare marker or placeholder is not.
    """
    if v.value is None or v.value == "":
        return ""
    shown = _display(fd, v).replace(ROW_SEPARATOR, " / ")
    return f"Proposal only: {shown}" if shown else ""


def _append_appendix(
    doc: DocxDocument,
    parse: DocxFormParse,
    fields: dict[str, FieldDef],
    values: dict[str, FieldValue],
    result: DocxWriteResult,
) -> None:
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    _heading(doc, APPENDIX_TITLE)

    _heading(doc, "Legend")
    legend = [[s.value, STATUS_COLOURS[s]] for s in Status]
    cells = _table(doc, ["Status", "Colour (RRGGBB)"], legend)
    for cell, s in zip(cells, Status, strict=True):
        _shade_cell(cell, s)

    _heading(doc, "Sources")
    rows = [
        [
            fd.label,
            fd.location,
            v.status.value,
            _proposal(fd, v) if fid in result.withheld else _display(fd, v),
            f"Not written: {result.withheld[fid]}" if fid in result.withheld else "Written to form",
            provenance(v),
        ]
        for fid, fd in fields.items()
        if (v := values.get(fid)) is not None
    ]
    cells = _table(doc, ["Field", "Location", "Status", "Value", "Outcome", "Provenance"], rows)
    statuses = [values[fid].status for fid in fields if fid in values]
    for cell, status in zip(cells, statuses, strict=True):
        _shade_cell(cell, status)

    _heading(doc, "Issues")
    issues = [
        [i.location or "", fields[i.field_id].label if i.field_id else "", i.message]
        for i in result.issues
    ]
    issues += [[s.location, s.label, f"row skipped by parser: {s.reason}"] for s in parse.skipped]
    issues += [
        [fd.location, fd.label, dropped]
        for fid, fd in fields.items()
        if (v := values.get(fid)) is not None and (dropped := v.rejection_issue())
    ]
    if issues:
        _table(doc, ["Location", "Field", "Issue"], issues)
    else:
        doc.add_paragraph("No issues.")
