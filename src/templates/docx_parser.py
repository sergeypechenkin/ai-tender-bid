"""Deterministic DOCX form parser: marked Contractor form -> dynamic `FieldSchema`.

Location convention (all indices 1-based, stable for a given file, never hard-coded per form):
- ``tableN/rowR/colC``        one table cell
- ``tableN/rowR/colA:B``      a column range in one row (e.g. Yes/No choice cells)
- ``tableN/rowR/colA:B``      also one field per blank row of free-form tables
- ``paragraphN``              the Nth body-level paragraph (free-text answer block)
A blank-row block of free-form entries (deviations, exceptions, alternatives, clarifications) is
represented as one field per row, never as a single row-range field: an expected range
`tableN/rowA:B/colC:D` corresponds to the fields at `tableN/rowR/colC:D` for R in A..B.
`resolve_location` still accepts range locations. A table is a free-form entry list when its
heading names deviations/exceptions/alternatives/clarifications, or a column does and a clause or
justification column accompanies it.
Any other row whose columns carry distinct labels (a header cell above each) gets one field per
writable cell (`tableN/rowR/colC`), because separate column labels are separate responses; cells
merged across columns stay one field (`colA:B`), and prefilled cells are never targets.
A row that cannot be mapped without guessing (several empty cells, no distinct column labels) or
has no writable cell is listed in `DocxFormParse.skipped` with the reason. Each row of a table is
mapped on its own, so one unusual row never hides its neighbours. A cell merged across several
rows is shared by all of them, so it is skipped and reported, never written for one row. A row
whose first cell is empty or only a VTA/VTC marker is a blank row under its column labels; a
blank row with no column labels at all is reported as skipped. In an entry list a prefilled
identifier (item number) is kept: the entry is the run of writable cells after it. Fields of
a single table column carry the ``cell_`` id prefix, so a price column titled "Alternative" is
never taken for a deviation entry. A table whose rows omit grid cells (Word ``gridBefore`` /
``gridAfter``) cannot be aligned with its labels and is skipped as a whole and reported. When
every response cell of a row is skipped, its comment cell is never promoted to the answer. A
first row is a heading only when it is followed by an open row, or by an unlabelled open row
past prefilled rows; otherwise the table stays unmapped and its rows are reported.
Tables and paragraphs are counted in document order among body-level elements only.

A readable form with no fillable position (static text only, or every row ambiguous) is a valid
result: an empty schema, with any skipped rows reported. Only an unreadable file raises.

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
# Tables listing free-form entries: each blank row is one record filled as a unit.
FREE_FORM_ENTRY_LABEL = re.compile(
    r"\b(?:deviations?|exceptions?|alternatives?|clarifications?)\b", re.IGNORECASE
)
# A free-form entry table also names a clause or justification column.
_ENTRY_SUPPORT = re.compile(
    r"\b(?:clause|section|article|paragraph|justification|reason|explanation|basis)\b",
    re.IGNORECASE,
)
_ENTRY_TEXT_HEADER = re.compile(r"(?:description|entry|proposed text|details|text)", re.I)
_ENTRY_ID_HEADER = re.compile(r"(?:item(?:\s+(?:no\.?|number|#))?|no\.?|number|#)", re.I)
_ENTRY_ID = re.compile(r"(?:item\s+)?(?:\d+[a-z]?|[a-z]+[-/]\d+)", re.I)
_OPTION_HEADER = re.compile(r"\b(?:alternative|option)s?\b", re.I)
_IMPACT_HEADER = re.compile(
    r"\b(?:(?:price|cost|delivery|schedule)\s+impact|impact\s+on\s+(?:price|cost|delivery|schedule))\b",
    re.I,
)
_OPTION_IMPACT_REASON = (
    "alternative and its commercial impact require a Manufacturer decision; not filled"
)
_PREFILLED_REASON = "no unambiguous writable cell; row has prefilled content"
_AMBIGUOUS_REASON = (
    "several empty cells and no distinct column labels to tell them apart; no target guessed"
)
_UNLABELLED_REASON = (
    "column labels are not distinct, so no value can be mapped to a single cell; no target guessed"
)
_MERGED_REASON = (
    "merged cell spans columns with different labels, so it cannot be mapped to one response; "
    "no target guessed"
)
_VMERGED_REASON = "cell is merged across several rows, so no single row owns it; no target guessed"
_NO_LABEL_REASON = "row has no label and no column header saying what to enter; no target guessed"
_COMMENT_ONLY_REASON = (
    "comment cell is not used as the answer while the response cell of its row was skipped"
)
_GRID_REASON = (
    "table rows omit grid cells, so cells cannot be aligned with their column labels; "
    "table not mapped"
)
# Field ids of cells named by a column header; these are ordinary answers, never entry rows.
CELL_FIELD_PREFIX = "cell_"


def _is_marker(text: str) -> bool:
    return bool(_MARKER_RE.match(text.strip()))


class DocxFormError(ValueError):
    """The file is not a readable DOCX."""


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


Span = tuple[int, int]  # inclusive 0-based column range; merged cells form one span


def _spans(cells: list[_Cell], start: int) -> list[Span]:
    """Group consecutive columns that are one underlying (merged) cell."""
    spans: list[Span] = []
    for i in range(start, len(cells)):
        if spans and cells[i]._tc is cells[spans[-1][1]]._tc:
            spans[-1] = (spans[-1][0], i)
        else:
            spans.append((i, i))
    return spans


def _conflicting(header: list[str] | None, span: Span) -> bool:
    """A merged span under several different column labels has no single effective label."""
    if not header:
        return False
    return len({h.casefold() for h in header[span[0] : span[1] + 1]}) > 1


def _span_location(t_no: int, row: int, span: Span) -> str:
    c1, c2 = span[0] + 1, span[1] + 1
    return f"table{t_no}/row{row}/col{c1}" + (f":{c2}" if c2 != c1 else "")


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
        self._shared: set[object] = set()  # cells merged across several rows of the table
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
        if self._irregular(table):
            n = max(len(_row_cells(table, r)) for r in range(n_rows))
            self.skipped.append(
                SkippedRow(
                    f"table{t_no}/row1/col1:{n}", self._table_label(t_no, section_id), _GRID_REASON
                )
            )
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
        self._rows(t_no, table, first if has_header else None, body_rows, section_id)

    @staticmethod
    def _irregular(table: Table) -> bool:
        """Rows that omit grid cells cannot be aligned with the header by column position."""
        width = len(table.columns)
        return any(
            row.grid_cols_before or row.grid_cols_after or len(row.cells) != width
            for row in table.rows
        )

    @staticmethod
    def _contiguous(cols: list[int]) -> bool:
        return cols == list(range(cols[0], cols[-1] + 1))

    @staticmethod
    def _looks_like_header(table: Table, first: list[str]) -> bool:
        """Header = filled first row followed by a row whose value cells are not all filled.

        A header directly above that row is accepted as before. Past fully prefilled rows the
        open row must itself carry no label (nothing but empty cells or VTA/VTC markers) and the
        labels must be distinct: a labelled open row could just as well be one more data row of
        a headerless table, so the table is then left unmapped and reported.
        """
        for r in range(1, len(table.rows)):
            nxt = [_text(c) for c in _row_cells(table, r)]
            if not all(nxt[1:]) or not any(nxt):
                if r == 1:
                    return True
                unlabelled = all(not t or _is_marker(t) for t in nxt)
                return unlabelled and len({h.casefold() for h in first}) == len(first)
        return False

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
        shared = self._vertically_shared(table)
        response_cols = choice_cols if comment_col is None else [*choice_cols, comment_col]
        for r in rows:
            cells = _row_cells(table, r)
            label = _text(cells[0])
            if not label:
                continue
            loc = f"table{t_no}/row{r + 1}/col{c1}:{c2}"
            if any(cells[i]._tc in shared for i in response_cols):
                self.skipped.append(SkippedRow(loc, label, _VMERGED_REASON))
                continue
            fd = self._add_field(
                "q_", label, location=loc, expected_type=ExpectedType.CHOICE, section_id=section_id
            )
            self._marker(fd.field_id, loc, [cells[i] for i in choice_cols])
            if comment_col is not None:
                cloc = f"table{t_no}/row{r + 1}/col{comment_col + 1}"
                self._marker(fd.field_id, cloc, [cells[comment_col]])

    def _rows(
        self,
        t_no: int,
        table: Table,
        header: list[str] | None,
        rows: list[int],
        section_id: str | None,
    ) -> None:
        """Choose the mapping per row, so one odd row never hides its neighbours.

        A row with a filled, non-marker first cell is a label row; a row without one is a blank
        row under its column labels. In a free-form entry list every row is one entry, so a
        prefilled item number is kept and the entry is the writable cells after it. Rows are
        never added or removed.
        """
        title = self._table_label(t_no, section_id)
        if header and any(
            i != j and _OPTION_HEADER.search(option) and _IMPACT_HEADER.search(impact)
            for i, option in enumerate(header)
            for j, impact in enumerate(header)
        ):
            for r in rows:
                cells = _row_cells(table, r)
                if any(self._writable(c) for c in cells):
                    self.skipped.append(
                        SkippedRow(
                            f"table{t_no}/row{r + 1}/col1:{len(cells)}",
                            title,
                            _OPTION_IMPACT_REASON,
                        )
                    )
            return
        entry = self._entry_kind(title, header)
        self._shared = self._vertically_shared(table)
        for n, r in enumerate(rows, start=1):
            cells = _row_cells(table, r)
            label = _text(cells[0])
            if header is None or (label and not _is_marker(label) and not entry):
                self._label_row(t_no, r, cells, header, section_id)
            else:
                self._blank_row(t_no, r, n, len(rows), cells, header, title, entry, section_id)

    @staticmethod
    def _vertically_shared(table: Table) -> set[object]:
        """Cells that appear in more than one row (vertical merges)."""
        first_row: dict[object, int] = {}
        shared: set[object] = set()
        for r in range(len(table.rows)):
            for cell in _row_cells(table, r):
                if first_row.setdefault(cell._tc, r) != r:
                    shared.add(cell._tc)
        return shared

    @staticmethod
    def _entry_kind(title: str, header: list[str] | None) -> str | None:
        """A draft needs an entry column and a distinct clause or justification column.

        A heading can clarify a generic text column but cannot turn a pricing table into a
        draft target.
        """
        named = FREE_FORM_ENTRY_LABEL.search(title)
        for i, h in enumerate(header or []):
            kind = FREE_FORM_ENTRY_LABEL.search(h) or (
                named if _ENTRY_TEXT_HEADER.fullmatch(h) else None
            )
            if kind and any(
                j != i and _ENTRY_SUPPORT.search(g) for j, g in enumerate(header or [])
            ):
                return kind[0].lower()
        return None

    def _drop_unmappable(
        self,
        t_no: int,
        r: int,
        label: str,
        cells: list[_Cell],
        header: list[str] | None,
        spans: list[Span],
    ) -> tuple[list[Span], bool]:
        """Report writable spans that cannot be owned by one response; keep the others."""
        kept: list[Span] = []
        dropped = False
        for span in spans:
            reason = None
            if self._writable(cells[span[0]]):
                if _conflicting(header, span):
                    reason = _MERGED_REASON
                elif cells[span[0]]._tc in self._shared:
                    reason = _VMERGED_REASON
            if reason:
                loc = _span_location(t_no, r + 1, span)
                self.skipped.append(SkippedRow(loc, label, reason))
                dropped = True
            else:
                kept.append(span)
        return kept, dropped

    def _blank_row(
        self,
        t_no: int,
        r: int,
        n: int,
        total: int,
        cells: list[_Cell],
        header: list[str],
        title: str,
        entry: str | None,
        section_id: str | None,
    ) -> None:
        """A row without a label: grouped when it is a free-form entry, else one field per cell.

        Separate distinct column labels are separate responses; without distinct labels no
        target is guessed. Prefilled cells are never targets.
        """
        row_label = f"{title} row {n}"
        if entry:
            if not FREE_FORM_ENTRY_LABEL.search(title):
                row_label = f"{title} - {entry} row {n}"
            start = int(
                bool(_ENTRY_ID_HEADER.fullmatch(header[0]) and _ENTRY_ID.fullmatch(_text(cells[0])))
            )
            response = cells[start:]
            reason = _PREFILLED_REASON
            if response and all(self._writable(c) for c in response):
                if any(c._tc in self._shared for c in response):
                    reason = _VMERGED_REASON
                else:
                    loc = f"table{t_no}/row{r + 1}/col{start + 1}:{len(cells)}"
                    fd = self._add_field("rows_", row_label, location=loc, section_id=section_id)
                    self._marker(fd.field_id, loc, response)
                    return
            loc = f"table{t_no}/row{r + 1}/col1:{len(cells)}"
            self.skipped.append(SkippedRow(loc, row_label, reason))
            return
        spans, dropped = self._drop_unmappable(t_no, r, row_label, cells, header, _spans(cells, 0))
        if dropped:
            # a comment cell is not a substitute answer once a response cell was rejected
            for s in spans:
                if _is_comment(header[s[0]]) and self._writable(cells[s[0]]):
                    loc = _span_location(t_no, r + 1, s)
                    self.skipped.append(SkippedRow(loc, row_label, _COMMENT_ONLY_REASON))
            spans = [s for s in spans if not _is_comment(header[s[0]])]
        labels = [header[s[0]].casefold() for s in spans]
        if len(set(labels)) != len(labels):
            loc = f"table{t_no}/row{r + 1}/col1:{len(cells)}"
            self.skipped.append(SkippedRow(loc, row_label, _UNLABELLED_REASON))
            return
        prefix = title if total == 1 else row_label
        for span in spans:
            if self._writable(cells[span[0]]):
                label = f"{prefix}: {header[span[0]]}"
                self._cell_field(t_no, r, span, label, header, cells, section_id, qualified=True)

    @staticmethod
    def _writable(cell: _Cell) -> bool:
        return not (t := _text(cell)) or _is_marker(t)

    def _cell_field(
        self,
        t_no: int,
        r: int,
        span: Span,
        label: str,
        header: list[str] | None,
        cells: list[_Cell],
        section_id: str | None,
        qualified: bool = False,
    ) -> FieldDef:
        etype, unit = ExpectedType.TEXT, None
        if header and header[span[0]]:
            etype, unit = _expected_type(header[span[0]])
        loc = _span_location(t_no, r + 1, span)
        fd = self._add_field(
            CELL_FIELD_PREFIX if qualified else "",
            label,
            location=loc,
            expected_type=etype,
            unit_hint=unit,
            section_id=section_id,
        )
        self._marker(fd.field_id, loc, [cells[span[0]]])
        return fd

    def _table_label(self, t_no: int, section_id: str | None) -> str:
        for s in self.sections:
            if s.section_id == section_id:
                return s.title
        return f"Table {t_no}"

    def _label_row(
        self,
        t_no: int,
        r: int,
        cells: list[_Cell],
        header: list[str] | None,
        section_id: str | None,
    ) -> None:
        """A row with a filled label cell: one field per writable response cell."""
        texts = [_text(c) for c in cells]
        label = texts[0]
        if not label:
            if any(self._writable(c) for c in cells):
                loc = f"table{t_no}/row{r + 1}/col1:{len(cells)}"
                self.skipped.append(SkippedRow(loc, f"Table {t_no}", _NO_LABEL_REASON))
            return
        spans = _spans(cells, 1)
        # the column label names the response whenever the row has several answer columns
        named = header is not None and sum(not _is_comment(header[s[0]]) for s in spans) > 1
        spans, dropped = self._drop_unmappable(t_no, r, label, cells, header, spans)
        if dropped and not any(not (header and _is_comment(header[s[0]])) for s in spans):
            # every response position was rejected: a comment cell is not a substitute answer
            return
        targets = self._value_targets(texts, header, spans)
        if isinstance(targets, str):
            loc = f"table{t_no}/row{r + 1}/col1:{len(texts)}"
            self.skipped.append(SkippedRow(loc, label, targets))
            return
        for span in targets:
            name = f"{label} - {header[span[0]]}" if header and named else label
            fd = self._cell_field(
                t_no, r, span, name, header, cells, section_id, qualified=bool(header and named)
            )
            # a row-level advice marker in a comment column belongs to every response in the row
            for i, h in enumerate(header or []):
                in_target = any(s[0] <= i <= s[1] for s in targets)
                if not in_target and i > 0 and texts[i] and _is_comment(h):
                    self._marker(fd.field_id, f"table{t_no}/row{r + 1}/col{i + 1}", [cells[i]])

    @staticmethod
    def _value_targets(
        texts: list[str], header: list[str] | None, spans: list[Span]
    ) -> list[Span] | str:
        """Writable response cells of a labelled row, or the reason none can be chosen safely.

        Prefilled text is never a write target. With a distinct label above every response
        column each empty one is a separate response. Without them, one empty cell is used only
        when the row has no prefilled content; several empty cells are never chosen between.
        """

        def free(s: Span) -> bool:
            return not texts[s[0]] or _is_marker(texts[s[0]])

        def comment(s: Span) -> bool:
            return header is not None and _is_comment(header[s[0]])

        answers = [s for s in spans if not comment(s)]
        open_ = [s for s in answers if free(s)]
        if header:
            labels = [header[s[0]].casefold() for s in answers]
            if open_ and all(labels) and len(set(labels)) == len(labels):
                return open_
        if any(not free(s) for s in answers):
            return _PREFILLED_REASON
        if len(open_) > 1:
            return _AMBIGUOUS_REASON
        if open_:
            return open_
        comments = [s for s in spans if comment(s) and free(s)]
        return comments[:1] or _PREFILLED_REASON
