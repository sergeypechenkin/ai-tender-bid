"""Deterministic XLSX template parser: marked form -> dynamic ``FieldSchema``.

Nothing about a particular template is hard-coded. The parser reads structure only
(labels, emphasis, merged cells, empty/marker cells, borders, data validations, number formats):

* **Headings** - a lone emphasised (bold/filled/merged) text cell in a row opens a section.
  Headings with no fields below them (sheet titles) produce no section.
* **Header fields** - a text label followed by an empty (or ``VTA``/``VTC`` marker) cell to its
  right is one field; its location is that value cell.
* **Line-item tables** - a header row whose cells sit above fillable cells is a table. The
  orientation is inferred: identifier-like keys (``PSV-101``, ``Item 1``) across the header row
  mean items are columns (labels down the left); identifier-like keys down the left column mean
  items are rows (fields are the header columns). Each such field is ``per_line_item`` and its
  location is the cell range across the items, e.g. ``Quote!B15:D15``.
* **Repeated grids** - a lone text line directly above a header row is that grid's title (bold or
  not) and never gets an input cell beside it. A row that repeats the header row, or a new title,
  closes the grid so each section keeps its own slots; equal item headers in several grids are
  table-qualified. Generic headers such as ``Item 1`` only name a slot inside the template; they
  are not evidence of which source equipment the slot is for.
* **Label and response columns** - the label column is chosen from the columns left of the first
  identifier-like item header (blank header cells included): header words come first (unit,
  section and existing-value columns are context; one column headed "Parameter" or "Field" is the
  label column), then the text-dense column, ignoring ``____`` placeholders. Columns left of it
  (section titles) only start sections; the identifier-headed columns right of it (all headers but
  units when none is identifier-like) are responses. A recognisable grid with blank response
  cells but no distinguishable label column yields a ``GridWarning`` instead of silently
  producing no slots (fully prefilled grids are legitimate and only listed in ``skipped``).

Location convention: ``Sheet!A1`` (single cell, merged cells use their top-left cell) or
``Sheet!A1:D1`` (line-item range). Sheet names with spaces or punctuation are quoted:
``'My Sheet'!A1``. See :func:`parse_location`.

Cells that are already filled by the Contractor, or hold formulas, are never fields.
Missing structure is a valid result: a workbook without detectable fields yields an empty schema.
Semantics beyond structure (synonyms, richer typing) are left to a later LLM pass.
"""

from __future__ import annotations

import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import BinaryIO

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.worksheet import Worksheet

from src.shared.schemas import ExpectedType, FieldDef, FieldSchema, LineItem, Section

MARKERS = frozenset({"VTA", "VTC"})
MAX_ROWS = 2000
MAX_COLS = 100

_NUMBER_UNITS = frozenset(
    {
        "days", "day", "weeks", "week", "months", "month", "years", "year", "hours", "hour",
        "bar", "barg", "bara", "psi", "psig", "psia", "kpa", "mpa", "mm", "cm", "m", "inch",
        "in", "kg", "g", "t", "ton", "tons", "%", "c", "°c", "f", "°f", "eur", "usd", "gbp",
        "nos", "pcs", "qty", "kw", "mw", "l", "m3", "lb", "lbs",
    }
)  # fmt: skip
_NUMBER_WORDS = re.compile(r"\b(qty|quantity|price|cost|amount|weight|total)\b", re.I)
_IGNORED_PAREN = re.compile(r"^(optional|mandatory|required|if applicable|n/a)$", re.I)
_ID_PREFIXED = re.compile(
    r"^(?:(?:item|no|line|pos|position|tag|sl|s/n)[\s.#-]*|valve\s+)\d+[a-z]?$", re.I
)
_ID_TOKEN = re.compile(r"^[\w./-]*\d[\w./-]*$")
_TAG_NOTE = re.compile(r"^equipment tag\s*:", re.I)
_TAG_NOTE_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_NUMBERED_VALVE = re.compile(r"^valve\s+#?([1-9]\d*)(?:\s+\(([^()]+)\))?$", re.I)
_TAG_LABEL = re.compile(r"^(?:(?:equipment|valve)\s+)?tag(?:\s+(?:no\.?|number|id))?$", re.I)
_VALVE_TAG_NOTE = re.compile(r"^(?:(?:(?:equipment|valve)\s+)?tag\s*[:=]\s*)?(\S+)$", re.I)
# Header words that declare a column's role. A unit or section column is context, never a label
# or a response; "existing/current" columns hold the Contractor's own values, never labels.
_UNIT_HEADER = re.compile(r"^(units?|uom|unit of measure(ment)?)$", re.I)
_CONTEXT_HEADER = re.compile(
    r"^((sub[\s-]?)?(section|group|category|area)|(existing|current|present|actual)\b.*)$", re.I
)
_LABEL_HEADER = re.compile(
    r"^(parameter|field|property|characteristic|attribute|description|requirement"
    r"|specification|data)s?\b",
    re.I,
)


class TemplateParseError(ValueError):
    """The file is not a readable XLSX workbook."""


@dataclass(frozen=True)
class SkippedField:
    label: str
    location: str  # the prefilled value cell, or the range of a fully prefilled row/column
    reason: str


@dataclass(frozen=True)
class GridWarning:
    """A response-grid issue (never tender content)."""

    location: str
    message: str
    code: str = "template_grid_without_slots"


@dataclass(frozen=True)
class ItemTag:
    identifier: str
    location: str


@dataclass(frozen=True)
class NumberedValveSlot:
    key: str
    label: str
    number: int
    grid: str
    location: str
    explicit_tags: tuple[str, ...]
    usable: bool


@dataclass
class ParsedXlsxTemplate:
    schema: FieldSchema
    # field_id -> {line_item_key: cell} for per-line-item fields (exact slot per item).
    slots: dict[str, dict[str, str]] = field(default_factory=dict)
    # Labelled cells that were deliberately not made fields (already filled by the Contractor).
    skipped: list[SkippedField] = field(default_factory=list)
    # Template-level findings: ambiguous grids or unusable equipment tag notes.
    warnings: list[GridWarning] = field(default_factory=list)
    # A confirmed equipment tag on a positional item's header note, not a different slot key.
    item_tags: dict[str, ItemTag] = field(default_factory=dict)
    valve_slots: list[NumberedValveSlot] = field(default_factory=list)


def parse_xlsx_template(
    source: bytes | str | Path | BinaryIO, template_file_id: str
) -> ParsedXlsxTemplate:
    data = _read_bytes(source)
    try:
        wb = load_workbook(io.BytesIO(data))
    except Exception as exc:  # openpyxl raises many types for bad input
        raise TemplateParseError("not a readable XLSX workbook") from exc

    sheets = [ws for ws in wb.worksheets if ws.sheet_state == "visible"]
    builder = _Builder()
    for ws in sheets:
        _SheetParser(ws, builder).run()
    return builder.finish(template_file_id, hashlib.sha256(data).hexdigest(), len(sheets) > 1)


def parse_location(location: str) -> tuple[str, int, int, int, int]:
    """Return ``(sheet, min_col, min_row, max_col, max_row)`` (1-based) for a location."""
    sheet, _, cells = location.rpartition("!")
    if not sheet or not cells:
        raise ValueError(f"invalid location: {location!r}")
    if sheet.startswith("'") and sheet.endswith("'"):
        sheet = sheet[1:-1].replace("''", "'")
    c1, r1, c2, r2 = (v or 1 for v in range_boundaries(cells))
    return sheet, c1, r1, c2, r2


def _read_bytes(source: bytes | str | Path | BinaryIO) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, str | Path):
        return Path(source).read_bytes()
    return source.read()


# --- text helpers ---------------------------------------------------------------------------


def _norm(value: object) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def _label_text(value: object) -> str:
    return _norm(value).rstrip(":").strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _paren(label: str) -> str | None:
    match = re.search(r"\(([^()]*)\)\s*$", label)
    return match.group(1).strip() if match else None


def _strip_paren(label: str) -> str:
    return re.sub(r"\s*\([^()]*\)\s*$", "", label).strip()


def _is_identifier(text: str) -> bool:
    text = _norm(text)
    return bool(text) and (
        bool(_ID_PREFIXED.match(text) or _NUMBERED_VALVE.fullmatch(text))
        or (" " not in text and bool(_ID_TOKEN.match(text)))
    )


def is_generic_item(text: str) -> bool:
    """A positional name ("Item 1", "Valve 2") that only names a slot inside its own grid."""
    text = _norm(text)
    return bool(_ID_PREFIXED.match(text) or _NUMBERED_VALVE.fullmatch(text))


def is_tag_identifier(text: str) -> bool:
    """An identifier the source documents can use for the item itself (``V-101``, ``PSV-301``).

    Positional names ("Item 1", "2") and template-only headers ("Minimum", "Unit A") are not: they
    only name a slot of the grid that holds them.
    """
    text = _norm(text)
    return _is_identifier(text) and not is_generic_item(text) and not text.isdigit()


def _is_placeholder(value: object) -> bool:
    # blank-looking input boxes such as "____" or "..."; real text (even "TBD") is prefilled
    return isinstance(value, str) and bool(re.fullmatch(r"[\s_.\-]+", value))


def _is_note(text: str) -> bool:
    return len(text.split()) >= 8 or text.endswith(".")


def _infer_type(label: str) -> tuple[ExpectedType, str | None]:
    hint = _paren(label)
    unit: str | None = None
    if hint and not _IGNORED_PAREN.match(hint):
        lowered = hint.lower().replace(" ", "")
        if lowered in {"yes/no", "y/n"}:
            return ExpectedType.BOOLEAN, None
        if "date" in lowered:
            return ExpectedType.DATE, None
        unit = hint.split()[0]
        if unit.lower() in _NUMBER_UNITS:
            return ExpectedType.NUMBER, unit
        unit = None
    base = _strip_paren(label)
    if re.search(r"\bdate\b", base, re.I):
        return ExpectedType.DATE, None
    if _NUMBER_WORDS.search(base):
        return ExpectedType.NUMBER, None
    return ExpectedType.TEXT, None


# --- result assembly ----------------------------------------------------------------------------


@dataclass
class _RawField:
    sheet: str
    label: str
    location: str
    section: tuple[str, str] | None  # (sheet, section key)
    per_item: bool
    expected_type: ExpectedType
    unit_hint: str | None
    table: str | None = None
    items: dict[str, str] = field(default_factory=dict)  # display key -> cell


class _Builder:
    def __init__(self) -> None:
        self.sections: list[tuple[str, str, str]] = []  # (key, sheet, title)
        self.tables: dict[str, list[tuple[str, str]]] = {}  # table id -> (display key, label)
        self.item_tags: dict[tuple[str, str], ItemTag] = {}
        self.fields: list[_RawField] = []
        self.skipped: list[SkippedField] = []
        self.warnings: list[GridWarning] = []
        self.valve_slots: list[NumberedValveSlot] = []

    def add_table(self, table_id: str, items: list[tuple[str, str]]) -> None:
        self.tables[table_id] = items

    def add_section(self, sheet: str, title: str) -> tuple[str, str]:
        key = f"{len(self.sections)}"
        self.sections.append((key, sheet, title))
        return (sheet, key)

    def finish(self, file_id: str, digest: str, multi_sheet: bool) -> ParsedXlsxTemplate:
        used_sections = {f.section for f in self.fields if f.section}
        section_ids: dict[tuple[str, str], str] = {}
        sections: list[Section] = []
        taken: set[str] = set()
        for key, sheet, title in self.sections:
            if (sheet, key) not in used_sections:
                continue
            base = _slug(title) or "section"
            sid = _unique(base, [_slug(sheet) + "_" + base], taken)
            section_ids[(sheet, key)] = sid
            sections.append(Section(section_id=sid, title=title))

        field_ids: set[str] = set()
        defs: list[FieldDef] = []
        slots: dict[str, dict[str, str]] = {}
        # Display keys shared by several tables become table-qualified so identities stay distinct.
        counts: dict[str, int] = {}
        for items in self.tables.values():
            for display, _ in items:
                counts[display] = counts.get(display, 0) + 1

        def item_key(table_id: str, display: str) -> str:
            return display if counts[display] == 1 else f"{table_id}:{display}"

        line_items: list[LineItem] = []
        for table_id, items in self.tables.items():
            for display, label in items:
                shared = counts[display] > 1
                line_items.append(
                    LineItem(
                        key=item_key(table_id, display),
                        label=f"{label} [{table_id}]" if shared else label,
                    )
                )
        for raw in self.fields:
            base = _slug(_strip_paren(raw.label)) or _slug(raw.label) or "field"
            section_id = section_ids.get(raw.section) if raw.section else None
            preferred = [_slug(raw.sheet) + "_" + base] if multi_sheet else []
            if section_id:  # equal labels in repeated grids stay distinct by their section
                preferred.append(f"{section_id}_{base}")
            fid = _unique(base, preferred, field_ids)
            synonyms = [
                s
                for s in dict.fromkeys([_strip_paren(raw.label), raw.label.lower()])
                if s and s != raw.label
            ]
            defs.append(
                FieldDef(
                    field_id=fid,
                    label=raw.label,
                    location=raw.location,
                    expected_type=raw.expected_type,
                    unit_hint=raw.unit_hint,
                    synonyms=synonyms,
                    per_line_item=raw.per_item,
                    section_id=section_id,
                )
            )
            if raw.per_item:
                slots[fid] = {
                    item_key(raw.table or "", display): cell for display, cell in raw.items.items()
                }
        schema = FieldSchema(
            template_file_id=file_id,
            template_hash=digest,
            sections=sections,
            line_items=line_items,
            fields=defs,
        )
        return ParsedXlsxTemplate(
            schema=schema,
            slots=slots,
            skipped=self.skipped,
            warnings=self.warnings,
            item_tags={
                item_key(table, display): tag for (table, display), tag in self.item_tags.items()
            },
            valve_slots=[
                replace(slot, key=item_key(slot.grid, slot.key)) if slot.usable else slot
                for slot in self.valve_slots
            ],
        )


def _unique(base: str, preferred: list[str], taken: set[str]) -> str:
    for candidate in [base, *preferred]:
        if candidate not in taken:
            taken.add(candidate)
            return candidate
    n = 2
    while f"{base}_{n}" in taken:
        n += 1
    taken.add(f"{base}_{n}")
    return f"{base}_{n}"


def _unique_keys(keys: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for key in keys:
        seen[key] = seen.get(key, 0) + 1
        out.append(key if seen[key] == 1 else f"{key} #{seen[key]}")
    return out


def _ref(sheet: str, cells: str) -> str:
    quoted = sheet if re.fullmatch(r"\w+", sheet) else "'" + sheet.replace("'", "''") + "'"
    return f"{quoted}!{cells}"


# --- sheet parsing --------------------------------------------------------------------------------


_Signature = tuple[tuple[int, str], ...]


@dataclass
class _Table:
    header_row: int
    cols: list[int]  # header cell columns (sorted)
    rows: list[int]  # data rows


class _SheetParser:
    def __init__(self, ws: Worksheet, builder: _Builder) -> None:
        self.ws = ws
        self.b = builder
        self.max_row = ws.max_row or 0
        self.max_col = ws.max_column or 0
        if self.max_row > MAX_ROWS or self.max_col > MAX_COLS:
            raise TemplateParseError(
                f"sheet {ws.title!r} spans {self.max_row} rows x {self.max_col} columns, "
                f"beyond the supported {MAX_ROWS} rows x {MAX_COLS} columns"
            )
        self.merge_top: dict[
            tuple[int, int], tuple[int, int]
        ] = {}  # top-left -> (max_col, max_row)
        self.merge_inner: set[tuple[int, int]] = set()
        for rng in ws.merged_cells.ranges:
            if rng.max_row > MAX_ROWS or rng.max_col > MAX_COLS:
                raise TemplateParseError(
                    f"sheet {ws.title!r} has merged range {rng.coord} beyond the supported "
                    f"{MAX_ROWS} rows x {MAX_COLS} columns"
                )
            self.merge_top[(rng.min_row, rng.min_col)] = (rng.max_col, rng.max_row)
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    if (r, c) != (rng.min_row, rng.min_col):
                        self.merge_inner.add((r, c))
        self.validations = self._validations()
        self.section: tuple[str, str] | None = None
        self.implicit_count = 0
        self.last_header: _Signature | None = None  # header of the grid emitted last

    # cell access
    def val(self, r: int, c: int) -> object | None:
        v = self.ws.cell(row=r, column=c).value
        if isinstance(v, str) and not v.strip():
            return None
        return v

    def text(self, r: int, c: int) -> str | None:
        v = self.val(r, c)
        return _norm(v) if isinstance(v, str) and not v.startswith("=") else None

    def is_marker(self, r: int, c: int) -> bool:
        v = self.val(r, c)
        return isinstance(v, str) and _norm(v).upper() in MARKERS

    def fillable(self, r: int, c: int) -> bool:
        if (r, c) in self.merge_inner:
            return False
        v = self.val(r, c)
        return v is None or self.is_marker(r, c) or _is_placeholder(v)

    def bold(self, r: int, c: int) -> bool:
        cell = self.ws.cell(row=r, column=c)
        return bool(cell.font and cell.font.b)

    def emphasised(self, r: int, c: int) -> bool:
        cell = self.ws.cell(row=r, column=c)
        span = self.merge_top.get((r, c))
        # a wide merge counts only when nothing else in the row is merged (e.g. a value box)
        merged_wide = (
            span is not None
            and span[0] - c >= 2
            and not any(k[0] == r and k[1] != c for k in self.merge_top)
        )
        return self.bold(r, c) or cell.fill.fill_type == "solid" or merged_wide

    def bordered(self, r: int, c: int) -> bool:
        b = self.ws.cell(row=r, column=c).border
        return any(
            getattr(b, s) is not None and getattr(b, s).style
            for s in ("left", "right", "top", "bottom")
        )

    def labels(self, r: int, c_from: int = 1, c_to: int | None = None) -> list[int]:
        """Columns of non-marker text cells in a row."""
        cols = range(c_from, (c_to or self.max_col) + 1)
        return [
            c
            for c in cols
            if (r, c) not in self.merge_inner
            and self.text(r, c)
            and not self.is_marker(r, c)
            and not _is_placeholder(self.val(r, c))
        ]

    def row_has_content(self, r: int, c_from: int, c_to: int) -> bool:
        return any(
            self.val(r, c) is not None or self.bordered(r, c) for c in range(c_from, c_to + 1)
        )

    def _validations(self) -> dict[tuple[int, int], str]:
        found: dict[tuple[int, int], str] = {}
        for dv in self.ws.data_validations.dataValidation:
            kind = {"list": "list", "date": "date", "decimal": "number", "whole": "number"}.get(
                dv.type or ""
            )
            if not kind:
                continue
            label = kind
            if kind == "list" and dv.formula1:
                items = [i.strip().lower() for i in dv.formula1.strip('"').split(",")]
                if sorted(items) == ["no", "yes"]:
                    label = "boolean"
            for rng in str(dv.sqref).split():
                c1, r1, c2, r2 = (v or 1 for v in range_boundaries(rng))
                for r in range(r1, min(r2, self.max_row) + 1):
                    for c in range(c1, min(c2, self.max_col) + 1):
                        found[(r, c)] = label
        return found

    # --- main scan -----------------------------------------------------------------------------

    def run(self) -> None:
        r = 1
        while r <= self.max_row:
            cols = self.labels(r)
            heading = self._heading(r, cols)
            if heading:
                self.section = self.b.add_section(self.ws.title, heading)
                r += 1
                continue
            table = self._table(r, cols)
            if table:
                self.last_header = self._signature(table.header_row)
                self._emit_table(table)
                r = table.rows[-1] + 1
                continue
            self._header_fields(r, cols)
            r += 1

    def _heading(self, r: int, cols: list[int], active: _Signature | None = None) -> str | None:
        if len(cols) != 1:
            return None
        c = cols[0]
        if any(self.val(r, x) is not None for x in range(1, self.max_col + 1) if x != c):
            return None
        if not (self.emphasised(r, c) or self._display_title(r, c) or self._is_title(r, c, active)):
            return None
        return _label_text(self.text(r, c))

    def _display_title(self, r: int, c: int) -> bool:
        """Lone large text with no marked input beside it is presentation, not a form label."""
        next_col = self.merge_top.get((r, c), (c, r))[0] + 1
        label = self.ws.cell(r, c)
        neighbour = self.ws.cell(r, next_col)
        return (
            not (self.text(r, c) or "").endswith((":", "?"))
            and not neighbour.has_style
            and (r, next_col) not in self.validations
            and (label.font.sz or 0) >= (neighbour.font.sz or 0) + 3
        )

    def _is_title(self, r: int, c: int, active: _Signature | None = None) -> bool:
        """A lone, unboxed text line directly above a grid header: a title, not a label."""
        label = self.text(r, c)
        if not label or _is_note(label) or self.bordered(r, c):
            return False
        if any(self.bordered(r, x) for x in range(1, self.max_col + 1) if x != c):
            return False
        return self._grid_header(r + 1, self.labels(r + 1), active)

    def _body_rows(self, r: int, cols: list[int]) -> int:
        """Rows directly below header ``r`` that have a label and a fillable cell for it."""
        n = 0
        while r + n + 1 <= self.max_row and self.text(r + n + 1, cols[0]):
            if not self.fillable(r + n + 1, cols[1]):
                break
            n += 1
        return n

    def _grid_header(self, r: int, cols: list[int], active: _Signature | None = None) -> bool:
        if len(cols) < 2 or r >= self.max_row:
            return False
        if not self.row_has_content(r + 1, cols[0], cols[-1]):
            return False  # a header with no body below it is not a grid
        if self._numbered_cols(r, cols):
            return True
        signature = self._signature(r)
        for known in (active, self.last_header):
            if known is not None and self._same_header(signature, known):
                # a recognised repeat of a grid's header stays a header even when its first data
                # rows are prefilled; later rows may still need answers
                return True
        if len(cols) == 2 and not all(self.bold(r, c) for c in cols):
            # a plain two-cell row is a grid only as "<label> | Item N" over several label rows
            return is_generic_item(self.text(r, cols[1]) or "") and self._body_rows(r, cols) >= 2
        # prefilled label/value rows are not headers: the row below must offer fillable cells
        beneath = sum(1 for c in cols[1:] if self.fillable(r + 1, c))
        return beneath != 0 and beneath * 2 >= len(cols) - 1

    def _signature(self, r: int) -> _Signature:
        return tuple(
            (c, re.sub(r"\d+", "#", (self.text(r, c) or "").lower())) for c in self.labels(r)
        )

    def _numbered_cols(self, r: int, cols: list[int]) -> list[int]:
        return [c for c in cols[1:] if _NUMBERED_VALVE.fullmatch(self.text(r, c) or "")]

    def _table(self, r: int, cols: list[int]) -> _Table | None:
        if not self._grid_header(r, cols):
            return None
        c_from, c_to = cols[0], cols[-1]
        header = self._signature(r)
        table = _Table(r, cols, [])
        rr = r + 1
        while rr <= self.max_row and self.row_has_content(rr, c_from, c_to):
            if self._closes_grid(rr, table, header):
                break
            table.rows.append(rr)
            rr += 1
        return table if table.rows else None

    @staticmethod
    def _same_header(a: _Signature, b: _Signature) -> bool:
        """Headers that differ only in how many item columns repeat after the shared ones."""
        n = min(len(a), len(b))
        if n < 2 or a[:n] != b[:n]:
            return False
        longer = a if len(a) > len(b) else b
        return all(text == longer[n - 1][1] for _, text in longer[n:])

    def _closes_grid(self, r: int, t: _Table, header: _Signature) -> bool:
        """Whether row ``r`` ends the grid being collected."""
        cols = self.labels(r)
        if (
            self._numbered_cols(r, cols)
            or self._is_header_like(r)
            or self._same_header(self._signature(r), header)
        ):
            return True  # the next grid's header
        if not self._heading(r, cols, header):
            return False
        c = cols[0]
        if any(self.bordered(r, col) for col in self._numbered_cols(t.header_row, t.cols)):
            return False  # a boxed response row stays in the grid even with an emphasized label
        if self.emphasised(r, c):
            return True
        if not t.rows:
            return False  # the grid's first row: a title cannot sit between a header and its body
        # An unboxed lone line glued to the end of a grid and followed by a header is a title
        # only when it sits left of the grid's field-label column (a section column). Under the
        # label column itself it could equally be the last field, so say so instead of guessing.
        label_col, _ = self._label_col(t)
        if label_col is None or c >= label_col:
            self.b.warnings.append(
                GridWarning(
                    _ref(self.ws.title, f"{get_column_letter(c)}{r}"),
                    "A line directly above a repeated header sits in or right of the field-label "
                    "column, so it could be a field row or a grid title and the layout cannot "
                    "say which; it was not filled.",
                )
            )
        return True

    def _is_header_like(self, r: int) -> bool:
        cols = self.labels(r)
        return len(cols) >= 3 and all(self.bold(r, c) for c in cols)

    def _implicit_section(self) -> None:
        # a table not directly under a heading gets its own section
        self.implicit_count += 1
        title = "Line items" if self.implicit_count == 1 else f"Line items {self.implicit_count}"
        self.section = self.b.add_section(self.ws.title, title)

    def _first_item_col(self, t: _Table) -> int | None:
        """The first column (after the first) whose header is an identifier such as ``Item 1``."""
        return next(
            (
                c
                for i, c in enumerate(t.cols)
                if i > 0 and _is_identifier(self.text(t.header_row, c) or "")
            ),
            None,
        )

    def _response_cols(self, t: _Table, label_col: int | None = None) -> list[int]:
        """Header columns that hold responses: identifier-headed ones when there are any, else
        every header column but unit columns; only those right of the label column."""
        cols = t.cols[1:]
        ids = [c for c in cols if _is_identifier(self.text(t.header_row, c) or "")]
        if ids:
            cols = ids
        else:
            cols = [c for c in cols if not _UNIT_HEADER.match(self.text(t.header_row, c) or "")]
        return [c for c in cols if label_col is None or c > label_col]

    def _label_col(self, t: _Table) -> tuple[int | None, str]:
        """The field-label column of a grid whose items are columns, and why none was found.

        Candidates are every column left of the first identifier-like item header (all but the
        last column otherwise), including columns whose header cell is blank. Header words come
        first: unit, section and existing-value columns are context and never labels, and a
        single column headed "Parameter"/"Field"/... is the label column. Otherwise the column
        most filled with text wins (at least half the rows, placeholders such as "____" do not
        count). Equally filled columns cannot be told apart by structure, so they are reported
        as ambiguous instead of picking one by content.
        """
        first_item = self._first_item_col(t)
        candidates = range(t.cols[0], first_item if first_item else t.cols[-1])
        ranked: list[tuple[Fraction, int]] = []
        declared: list[int] = []
        any_text = False
        for c in candidates:
            texts = [x for rr in t.rows if (x := self._label_cell(rr, c))]
            if not texts:
                continue
            any_text = True
            header = self.text(t.header_row, c) or ""
            if _UNIT_HEADER.match(header) or _CONTEXT_HEADER.match(header):
                continue
            density = Fraction(len(texts), len(t.rows))
            if _LABEL_HEADER.match(header):
                declared.append(c)
            if density >= Fraction(1, 2):  # eligibility: mostly filled with text
                ranked.append((density, c))
        if len(declared) == 1:
            return declared[0], ""
        if declared:
            ranked = [(d, c) for d, c in ranked if c in declared]
        if ranked:
            top = max(density for density, _ in ranked)
            best = [c for density, c in ranked if density == top]
            if len(best) > 1:
                return None, "several equally likely field-label columns"
            return best[0], ""
        # blank rows under a header are numbered slots, labelled by the first column
        return (None, "no usable field-label column") if any_text else (t.cols[0], "")

    def _label_cell(self, r: int, c: int) -> str | None:
        text = self.text(r, c)
        if not text or self.is_marker(r, c) or _is_placeholder(self.val(r, c)):
            return None
        return text

    def _emit_table(self, t: _Table) -> None:
        prev_is_heading = t.header_row > 1 and self._heading(
            t.header_row - 1, self.labels(t.header_row - 1)
        )
        if not prev_is_heading:
            self._implicit_section()
        first_col = [self.text(rr, t.cols[0]) for rr in t.rows]
        header_ids = sum(_is_identifier(self.text(t.header_row, c) or "") for c in t.cols[1:])
        left_ids = sum(_is_identifier(x or "") for x in first_col)
        top_score = header_ids / max(len(t.cols) - 1, 1)
        left_score = left_ids / max(len(t.rows), 1)
        if self._numbered_cols(t.header_row, t.cols):
            items_are_columns = True
        elif top_score != left_score:
            items_are_columns = top_score > left_score
        else:
            items_are_columns = any(first_col)
        before = len(self.b.fields)
        if items_are_columns:
            lc, why = self._label_col(t)
            if lc is None:
                responses = self._response_cols(t)
                self._record_valve_slots(t, {c: "" for c in responses}, None)
                self._warn_without_slots(t, why, responses)
                return
            self._columns_as_items(t, lc, self._response_cols(t, lc))
            responses = self._response_cols(t, lc)
        else:
            self._rows_as_items(t, t.cols[0], t.cols[1:])
            responses = t.cols[1:]
        if len(self.b.fields) == before:
            self._warn_without_slots(t, "no usable field-label column", responses)

    def _warn_without_slots(self, t: _Table, why: str, response_cols: list[int]) -> None:
        """Blank response cells but no slot: report it. A fully prefilled grid is legitimate."""
        blanks = sum(self.fillable(rr, c) for rr in t.rows for c in response_cols)
        if blanks:
            self.b.warnings.append(
                GridWarning(
                    self._table_id(t),
                    f"Response grid has {blanks} blank cell(s) but no fillable slot was "
                    f"detected ({why}); it was not filled.",
                )
            )

    def _register_items(self, table_id: str, items: list[tuple[str, str, int, int]]) -> None:
        self.b.add_table(table_id, [(key, label) for key, label, _, _ in items])
        tags: dict[str, ItemTag] = {}
        known: Counter[str] = Counter()

        def warn(location: str, message: str) -> None:
            self.b.warnings.append(GridWarning(location, message, "template_item_tag_note"))

        for key, _, r, c in items:
            header = self.text(r, c) or ""
            if is_tag_identifier(header):
                known[header.casefold()] += 1
            cell = self.ws.cell(r, c)
            if cell.comment is None:
                continue
            text = cell.comment.text.strip()
            prefix = _TAG_NOTE.match(text)
            if prefix is None:
                continue
            location = _ref(self.ws.title, cell.coordinate)
            if (not is_generic_item(header) and not header.isdigit()) or (
                (r, c) in self.merge_top or (r, c) in self.merge_inner
            ):
                warn(location, "Equipment tag note ignored: use an unmerged numbered item header.")
                continue
            identifier = text[prefix.end() :].strip()
            if not (
                _TAG_NOTE_VALUE.fullmatch(identifier)
                and any(ch.isalpha() for ch in identifier)
                and any(ch.isdigit() for ch in identifier)
            ):
                warn(location, "Equipment tag note ignored: specify one equipment tag only.")
                continue
            tags[key] = ItemTag(identifier, location)
            known[identifier.casefold()] += 1
        for key, tag in tags.items():
            if known[tag.identifier.casefold()] > 1:
                warn(tag.location, "Equipment tag note ignored: the tag is repeated in this grid.")
            else:
                self.b.item_tags[table_id, key] = tag

    def _columns_as_items(self, t: _Table, lc: int, item_cols: list[int]) -> None:
        if not item_cols:
            return
        context = list(range(t.cols[0], lc))  # section titles beside the labels
        keys = dict(
            zip(
                item_cols,
                _unique_keys([self.text(t.header_row, c) or "" for c in item_cols]),
                strict=True,
            )
        )
        table_id = self._table_id(t)
        self._register_items(table_id, [(keys[c], keys[c], t.header_row, c) for c in item_cols])
        self._record_valve_slots(t, keys, lc)
        unit_cols = (
            [c for c in t.cols if _UNIT_HEADER.fullmatch(self.text(t.header_row, c) or "")]
            if self._numbered_cols(t.header_row, t.cols)
            else []
        )
        sections: dict[str, tuple[str, str]] = {}  # a title repeated in this grid is one section
        for rr in t.rows:
            title = next((x for c in context if (x := self.text(rr, c))), None)
            if title and not self.is_marker(rr, lc):
                text = _label_text(title)
                if text.casefold() not in sections:
                    sections[text.casefold()] = self.b.add_section(self.ws.title, text)
                self.section = sections[text.casefold()]
            label = self.text(rr, lc)
            if not label or self.is_marker(rr, lc):
                continue
            cells = [c for c in item_cols if self.fillable(rr, c)]
            if not cells:
                self._skip(label, rr, item_cols[0], rr, item_cols[-1], "row already filled")
                continue
            self._add_range_field(
                label,
                table_id,
                [(keys[c], rr, c) for c in item_cols],
                [(rr, c) for c in cells],
                context_unit=self._label_cell(rr, unit_cols[0]) if len(unit_cols) == 1 else None,
            )

    def _record_valve_slots(self, t: _Table, keys: dict[int, str], lc: int | None) -> None:
        tag_rows = [
            r
            for r in t.rows
            if lc is not None and _TAG_LABEL.fullmatch(_label_text(self.text(r, lc) or ""))
        ]
        grid = self._table_id(t)
        for col, key in keys.items():
            label = self.text(t.header_row, col) or ""
            match = _NUMBERED_VALVE.fullmatch(label)
            if match is None:
                continue
            cell = self.ws.cell(t.header_row, col)
            tags = [match[2], *(self.text(r, col) for r in tag_rows)]
            if cell.comment is not None:
                tags.extend(
                    note[1]
                    for line in cell.comment.text.splitlines()
                    if (note := _VALVE_TAG_NOTE.fullmatch(line.strip())) is not None
                )
            explicit = tuple(tag for tag in tags if tag is not None and is_tag_identifier(tag))
            self.b.valve_slots.append(
                NumberedValveSlot(
                    key,
                    label,
                    int(match[1]),
                    grid,
                    _ref(self.ws.title, cell.coordinate),
                    explicit,
                    usable=lc is not None,
                )
            )

    def _rows_as_items(self, t: _Table, lc: int, field_cols: list[int]) -> None:
        keys: dict[int, str] = {}
        raw_keys = _unique_keys(
            [self.text(rr, lc) or str(i) for i, rr in enumerate(t.rows, start=1)]
        )
        table_id = self._table_id(t)
        items: list[tuple[str, str, int, int]] = []
        for index, (rr, key) in enumerate(zip(t.rows, raw_keys, strict=True), start=1):
            keys[rr] = key
            items.append((key, key if self.text(rr, lc) else f"Item {index}", rr, lc))
        self._register_items(table_id, items)
        for c in field_cols:
            label = self.text(t.header_row, c)
            if not label:
                continue
            cells = [rr for rr in t.rows if self.fillable(rr, c)]
            if not cells:
                self._skip(label, t.rows[0], c, t.rows[-1], c, "column already filled")
                continue
            self._add_range_field(
                label, table_id, [(keys[rr], rr, c) for rr in t.rows], [(rr, c) for rr in cells]
            )

    def _table_id(self, t: _Table) -> str:
        first, last = get_column_letter(t.cols[0]), get_column_letter(t.cols[-1])
        span = f"{first}{t.header_row}:{last}{t.header_row}"
        return _ref(self.ws.title, span)

    def _skip(self, label: str, r1: int, c1: int, r2: int, c2: int, reason: str) -> None:
        a, b = f"{get_column_letter(c1)}{r1}", f"{get_column_letter(c2)}{r2}"
        loc = _ref(self.ws.title, a if a == b else f"{a}:{b}")
        self.b.skipped.append(SkippedField(_label_text(label), loc, reason))

    def _add_range_field(
        self,
        label: str,
        table_id: str,
        slots: list[tuple[str, int, int]],
        fillable: list[tuple[int, int]],
        *,
        context_unit: str | None = None,
    ) -> None:
        label = _label_text(label)
        rows = [r for _, r, _ in slots]
        cols = [c for _, _, c in slots]
        rng = f"{get_column_letter(min(cols))}{min(rows)}:{get_column_letter(max(cols))}{max(rows)}"
        etype, unit = _infer_type(label)
        if unit is None and context_unit is not None:
            unit = context_unit
            if etype is ExpectedType.TEXT and unit.casefold() in _NUMBER_UNITS:
                etype = ExpectedType.NUMBER
        etype = self._type_from_cells(etype, fillable)
        raw = _RawField(
            self.ws.title, label, _ref(self.ws.title, rng), self.section, True, etype, unit
        )
        raw.table = table_id
        usable = set(fillable)
        raw.items = {k: f"{get_column_letter(c)}{r}" for k, r, c in slots if (r, c) in usable}
        self.b.fields.append(raw)

    def _header_fields(self, r: int, cols: list[int]) -> None:
        consumed: set[int] = set()
        for c in cols:
            if c in consumed:
                continue
            label = self.text(r, c)
            if not label or _is_note(label):
                continue
            vc = self.merge_top.get((r, c), (c, r))[0] + 1
            if vc > self.max_col + 1 or (r, vc) in self.merge_inner:
                continue
            if not self.fillable(r, vc):
                consumed.add(vc)  # prefilled value of this label, not a label itself
                self._skip(label, r, vc, r, vc, "value cell already filled")
                continue
            label = _label_text(label)
            etype, unit = _infer_type(label)
            etype = self._type_from_cells(etype, [(r, vc)])
            self.b.fields.append(
                _RawField(
                    self.ws.title,
                    label,
                    _ref(self.ws.title, f"{get_column_letter(vc)}{r}"),
                    self.section,
                    False,
                    etype,
                    unit,
                )
            )

    def _type_from_cells(self, etype: ExpectedType, cells: list[tuple[int, int]]) -> ExpectedType:
        if etype is not ExpectedType.TEXT:
            return etype
        kinds = {self.validations.get(rc) for rc in cells}
        if len(kinds) == 1:
            kind = kinds.pop()
            if kind == "list":
                return ExpectedType.CHOICE
            if kind == "boolean":
                return ExpectedType.BOOLEAN
            if kind == "date":
                return ExpectedType.DATE
            if kind == "number":
                return ExpectedType.NUMBER
        if all(getattr(self.ws.cell(row=r, column=c), "is_date", False) for r, c in cells):
            return ExpectedType.DATE
        return etype
