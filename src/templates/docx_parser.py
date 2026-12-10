"""Deterministic DOCX form parser: marked Contractor form -> dynamic `FieldSchema`.

Location convention (all indices 1-based, stable for a given file, never hard-coded per form):
- ``tableN/rowR/colC``        one table cell
- ``tableN/rowR/colA:B``      a column range in one row (e.g. Yes/No choice cells)
- ``tableN/rowR/colA:B``      also one field per blank row of free-form tables
- ``paragraphN``              the Nth body-level paragraph (free-text answer block)
A blank-row block (e.g. deviations) is represented as one field per row, never as a single
row-range field: an expected range `tableN/rowA:B/colC:D` corresponds to the fields at
`tableN/rowR/colC:D` for R in A..B. `resolve_location` still accepts range locations.
Rows with prefilled non-marker content and no writable cell are listed in `DocxFormParse.skipped`.
Tables and paragraphs are counted in document order among body-level elements only.

The parser never modifies the document. Pre-filled marker text inside a fill position
(e.g. an original VTA) is reported in ``DocxFormParse.markers`` so writers can preserve it.
"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.document import Document as DocxDocument
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from src.shared.schemas import ExpectedType, FieldDef, FieldSchema, LineItem, Section

_CHOICE_WORDS = {"yes", "no", "n/a", "na", "compliant", "non-compliant", "comply", "not comply"}
_COMMENT_WORDS = ("comment", "remark", "note", "justification", "explanation")
_NUMBER_HINTS = (
    "weeks",
    "week",
    "days",
    "day",
    "months",
    "month",
    "qty",
    "quantity",
    "no. of",
    "number of",
)
_UNIT_RE = re.compile(r"\b(weeks?|days?|months?|years?|mm|kg|bar|barg|psig?|%)\b", re.IGNORECASE)
_QUESTION_END = (":", "?")
_MARKER_RE = re.compile(r"^(VTA|VTC)\b", re.IGNORECASE)


def _is_marker(text: str) -> bool:
    return bool(_MARKER_RE.match(text.strip()))


class DocxFormError(ValueError):
    """The file is not a readable DOCX or contains no fillable positions."""


@dataclass(frozen=True)
class Marker:
    """Original text found inside a fill position (e.g. VTA/VTC) that writers must preserve."""

    field_id: str
    location: str
    text: str


@dataclass(frozen=True)
class SkippedRow:
    """A labelled row with no writable cell; its content is preserved, never overwritten."""

    location: str
    label: str
    reason: str


@dataclass
class DocxFormParse:
    schema: FieldSchema
    markers: list[Marker] = field(default_factory=list)
    skipped: list[SkippedRow] = field(default_factory=list)


def parse_docx_form(source: bytes | str | Path, template_file_id: str) -> DocxFormParse:
    """Parse a DOCX form from bytes or a path. Raises DocxFormError on unreadable input."""
    data = source if isinstance(source, bytes) else Path(source).read_bytes()
    try:
        doc = Document(io.BytesIO(data))
    except Exception as exc:  # python-docx raises several unrelated types for bad packages
        raise DocxFormError("file is not a valid DOCX document") from exc
    parser = _Parser(doc, template_file_id, hashlib.sha256(data).hexdigest())
    return parser.run()


def resolve_location(doc: DocxDocument, location: str) -> list[_Cell] | Paragraph:
    """Return the cells (row-major) or paragraph a location points at. Used by writers/tests."""
    body = _body_items(doc)
    if m := re.fullmatch(r"paragraph(\d+)", location):
        return body.paragraphs[int(m[1])]
    m = re.fullmatch(r"table(\d+)/row(\d+)(?::(\d+))?/col(\d+)(?::(\d+))?", location)
    if not m:
        raise DocxFormError(f"unsupported location: {location}")
    table = body.tables[int(m[1])]
    r1, r2 = int(m[2]), int(m[3] or m[2])
    c1, c2 = int(m[4]), int(m[5] or m[4])
    try:
        return [table.cell(r - 1, c - 1) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
    except IndexError as exc:
        raise DocxFormError(f"location out of range: {location}") from exc


@dataclass
class _Body:
    items: list[tuple[str, int]]  # ("p"|"t", 1-based number) in document order
    paragraphs: dict[int, Paragraph]
    tables: dict[int, Table]


def _body_items(doc: DocxDocument) -> _Body:
    body = _Body([], {}, {})
    p_no = t_no = 0
    for el in doc.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p_no += 1
            body.paragraphs[p_no] = Paragraph(el, doc)
            body.items.append(("p", p_no))
        elif tag == "tbl":
            t_no += 1
            body.tables[t_no] = Table(el, doc)
            body.items.append(("t", t_no))
    return body


def _text(cell: _Cell) -> str:
    return " ".join(cell.text.split())


def _row_cells(table: Table, row_idx: int) -> list[_Cell]:
    return list(table.rows[row_idx].cells)


def _slug(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    if len(slug) > limit:
        slug = slug[:limit].rsplit("_", 1)[0] or slug[:limit]
    return slug or "field"


def _is_comment(header: str) -> bool:
    return any(w in header.lower() for w in _COMMENT_WORDS)


def _expected_type(header: str) -> tuple[ExpectedType, str | None]:
    low = header.lower()
    unit = _UNIT_RE.search(header)
    if unit or any(h in low for h in _NUMBER_HINTS):
        return ExpectedType.NUMBER, unit.group(1).lower() if unit else None
    if "date" in low:
        return ExpectedType.DATE, None
    return ExpectedType.TEXT, None


class _Parser:
    def __init__(self, doc: DocxDocument, template_file_id: str, template_hash: str) -> None:
        self.doc = doc
        self.body = _body_items(doc)
        self.sections: list[Section] = []
        self.fields: list[FieldDef] = []
        self.markers: list[Marker] = []
        self.skipped: list[SkippedRow] = []
        self._ids: set[str] = set()
        self._section_ids: set[str] = set()
        self.template_file_id = template_file_id
        self.template_hash = template_hash

    def run(self) -> DocxFormParse:
        heading: str | None = None
        section_id: str | None = None
        items = self.body.items
        for pos, (kind, no) in enumerate(items):
            if kind == "p":
                para = self.body.paragraphs[no]
                text = para.text.strip()
                if text:
                    heading = text
                    section_id = None
                    if not text.endswith(_QUESTION_END):
                        continue
                self._maybe_free_text(pos, no, text)
            else:
                if heading and section_id is None:
                    section_id = self._add_section(heading)
                self._parse_table(no, section_id)
        if not self.fields:
            raise DocxFormError("no fillable positions found in the DOCX form")
        line_items = [
            LineItem(key=f.field_id, label=f.label) for f in self.fields if f.per_line_item
        ]
        schema = FieldSchema(
            template_file_id=self.template_file_id,
            template_hash=self.template_hash,
            sections=self.sections,
            line_items=line_items,
            fields=self.fields,
        )
        return DocxFormParse(schema=schema, markers=self.markers, skipped=self.skipped)

    # --- helpers -----------------------------------------------------------------

    def _unique(self, base: str, used: set[str]) -> str:
        candidate, n = base, 2
        while candidate in used:
            candidate = f"{base}_{n}"
            n += 1
        used.add(candidate)
        return candidate

    def _add_section(self, title: str) -> str:
        sid = self._unique(_slug(title), self._section_ids)
        self.sections.append(Section(section_id=sid, title=title))
        return sid

    def _add_field(self, prefix: str, label: str, **kwargs: object) -> FieldDef:
        fid = self._unique(prefix + _slug(label), self._ids)
        fd = FieldDef(field_id=fid, label=label, **kwargs)  # type: ignore[arg-type]
        self.fields.append(fd)
        return fd

    def _maybe_free_text(self, pos: int, no: int, text: str) -> None:
        """A prompt ending in ':' or '?' followed by an empty paragraph is a text block."""
        if not text.endswith(_QUESTION_END):
            return
        items = self.body.items
        if pos + 1 >= len(items) or items[pos + 1][0] != "p":
            return
        nxt = items[pos + 1][1]
        if self.body.paragraphs[nxt].text.strip():
            return
        self._add_field("text_", text.rstrip(":?").strip() or text, location=f"paragraph{nxt}")

    def _marker(self, field_id: str, location: str, cells: list[_Cell]) -> None:
        for cell in cells:
            if (t := _text(cell)) and _is_marker(t):
                self.markers.append(Marker(field_id, location, t))

    # --- tables ------------------------------------------------------------------

    def _parse_table(self, t_no: int, section_id: str | None) -> None:
        table = self.body.tables[t_no]
        n_rows = len(table.rows)
        if n_rows == 0 or len(table.columns) == 0:
            return
        first = [_text(c) for c in _row_cells(table, 0)]
        n_cols = len(first)
        has_header = (
            n_cols >= 3  # two-column tables are key/value; a prefilled row is reported as skipped
            and all(first)
            and not any(_is_marker(h) for h in first)
            and self._looks_like_header(table, first)
        )
        body_rows = list(range(1 if has_header else 0, n_rows))
        if not body_rows:
            return

        if has_header:
            choice_cols = [i for i, h in enumerate(first) if h.lower() in _CHOICE_WORDS]
            if len(choice_cols) >= 2 and self._contiguous(choice_cols):
                self._questionnaire(t_no, table, first, choice_cols, body_rows, section_id)
                return
            if all(self._row_is_blank(table, r) for r in body_rows):
                self._free_rows(t_no, table, first, body_rows, section_id)
                return
        self._label_value(t_no, table, first if has_header else None, body_rows, section_id)

    @staticmethod
    def _row_is_blank(table: Table, r: int) -> bool:
        """Blank = every cell empty or only an original VTA/VTC marker."""
        return all(not (t := _text(c)) or _is_marker(t) for c in _row_cells(table, r))

    @staticmethod
    def _contiguous(cols: list[int]) -> bool:
        return cols == list(range(cols[0], cols[-1] + 1))

    @staticmethod
    def _looks_like_header(table: Table, first: list[str]) -> bool:
        """Header = filled first row followed by a row whose value cells are not all filled."""
        if len(table.rows) < 2:
            return False
        nxt = [_text(c) for c in _row_cells(table, 1)]
        return not all(nxt[1:]) or not any(nxt)

    def _questionnaire(
        self,
        t_no: int,
        table: Table,
        header: list[str],
        choice_cols: list[int],
        rows: list[int],
        section_id: str | None,
    ) -> None:
        c1, c2 = choice_cols[0] + 1, choice_cols[-1] + 1
        comment_col = next((i for i, h in enumerate(header) if _is_comment(h)), None)
        for r in rows:
            cells = _row_cells(table, r)
            label = _text(cells[0])
            if not label:
                continue
            loc = f"table{t_no}/row{r + 1}/col{c1}:{c2}"
            fd = self._add_field(
                "q_", label, location=loc, expected_type=ExpectedType.CHOICE, section_id=section_id
            )
            self._marker(fd.field_id, loc, [cells[i] for i in choice_cols])
            if comment_col is not None:
                cloc = f"table{t_no}/row{r + 1}/col{comment_col + 1}"
                self._marker(fd.field_id, cloc, [cells[comment_col]])

    def _free_rows(
        self, t_no: int, table: Table, header: list[str], rows: list[int], section_id: str | None
    ) -> None:
        """One field per blank row so every row is addressable; rows are never added or removed."""
        title = self._table_label(t_no, section_id)
        for n, r in enumerate(rows, start=1):
            loc = f"table{t_no}/row{r + 1}/col1:{len(header)}"
            fd = self._add_field("rows_", f"{title} row {n}", location=loc, section_id=section_id)
            self._marker(fd.field_id, loc, _row_cells(table, r))

    def _table_label(self, t_no: int, section_id: str | None) -> str:
        for s in self.sections:
            if s.section_id == section_id:
                return s.title
        return f"Table {t_no}"

    def _label_value(
        self,
        t_no: int,
        table: Table,
        header: list[str] | None,
        rows: list[int],
        section_id: str | None,
    ) -> None:
        """Rows with a filled label cell followed by empty cells: one field per row."""
        for r in rows:
            cells = _row_cells(table, r)
            texts = [_text(c) for c in cells]
            label = texts[0]
            if not label:
                continue
            target = self._value_col(texts, header)
            if target is None:
                self.skipped.append(
                    SkippedRow(
                        f"table{t_no}/row{r + 1}/col1:{len(texts)}",
                        label,
                        "no unambiguous writable cell; row has prefilled content",
                    )
                )
                continue
            etype, unit = ExpectedType.TEXT, None
            if header and header[target]:
                etype, unit = _expected_type(header[target])
            loc = f"table{t_no}/row{r + 1}/col{target + 1}"
            fd = self._add_field(
                "", label, location=loc, expected_type=etype, unit_hint=unit, section_id=section_id
            )
            self._marker(fd.field_id, loc, [cells[target]])
            for i, h in enumerate(header or []):
                if i != target and i > 0 and texts[i] and _is_comment(h):
                    self._marker(fd.field_id, f"table{t_no}/row{r + 1}/col{i + 1}", [cells[i]])

    @staticmethod
    def _value_col(texts: list[str], header: list[str] | None) -> int | None:
        """First non-label column that is empty or holds only a VTA/VTC marker.

        Other prefilled text is never a write target. Comment columns are used last.
        """
        candidates = [i for i in range(1, len(texts)) if not texts[i] or _is_marker(texts[i])]
        prefilled = [
            i
            for i in range(1, len(texts))
            if texts[i] and not _is_marker(texts[i]) and not (header and _is_comment(header[i]))
        ]
        if prefilled:
            # Structure cannot say whether the prefilled cell or an empty one is the answer.
            return None
        if not candidates:
            return None
        if header:
            for i in candidates:
                if not _is_comment(header[i]):
                    return i
        return candidates[0]
