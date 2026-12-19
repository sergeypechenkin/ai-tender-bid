"""Deviation and alternative rows of a Contractor form, filled from COM-01 drafts.

Only drafts produced by COM-01 are used: each cites its clause (when the tender gives one), its
document and its location, is marked as a draft and is a ``manufacturer_decision``. Nothing is
declared on the Manufacturer's behalf and rows are never added: drafts that do not fit the
template's blank rows (or its single free-text field) are reported, not dropped silently.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from docx import Document

from src.shared.schemas import (
    DraftDeviation,
    ExpectedType,
    FieldDef,
    FieldSchema,
    FieldValue,
    Status,
)
from src.templates.docx_parser import (
    CELL_FIELD_PREFIX,
    FREE_FORM_ENTRY_LABEL,
    DocxFormError,
    resolve_location,
)
from src.writers.docx_writer import ROW_SEPARATOR

DEVIATION_LABEL: Final = FREE_FORM_ENTRY_LABEL
MERGED_HEADER_SEP: Final = "\x1f"
_NOT_A_DRAFT_FIELD: Final = re.compile(
    r"\b(?:contacts?|persons?|names?|e-?mails?|phones?|dates?|due|deadlines?)\b", re.IGNORECASE
)
_KIND_LABEL: Final = {
    "deviation": re.compile(r"\b(?:deviations?|exceptions?)\b", re.IGNORECASE),
    "clarification": re.compile(r"\b(?:clarifications?|alternatives?)\b", re.IGNORECASE),
}
_ROW_LOCATION = re.compile(r"table(\d+)/row(\d+)/col(\d+):(\d+)")
_ROLES: Final = (  # first match wins: "Clause No." is a clause, "Deviation No." a number
    ("clause", re.compile(r"clause|section|article|paragraph|reference", re.IGNORECASE)),
    ("justification", re.compile(r"justif|reason|remark|explanation|basis|comment", re.I)),
    ("item", re.compile(r"(?<!\w)(?:item|no|nr|number|title|subject)(?!\w)|#", re.IGNORECASE)),
    (
        "text",
        re.compile(
            r"deviation|alternative|proposal|proposed|exception|clarif|descr|text|detail", re.I
        ),
    ),
)


@dataclass
class DeviationPlacement:
    values: dict[str, FieldValue] = field(default_factory=dict)
    unplaced: list[DraftDeviation] = field(default_factory=list)


def is_deviation_field(field_def: FieldDef) -> bool:
    """A free-text field that explicitly asks for deviations, exceptions or alternatives.

    A field of one column of a table (``cell_`` ids) is a response to that column, not a draft
    target, even when the column is titled "Alternative".
    """
    return (
        field_def.expected_type is ExpectedType.TEXT
        and not field_def.field_id.startswith(CELL_FIELD_PREFIX)
        and bool(DEVIATION_LABEL.search(field_def.label))
        and not _NOT_A_DRAFT_FIELD.search(field_def.label)
    )


def _row_width(field_def: FieldDef) -> int:
    match = _ROW_LOCATION.fullmatch(field_def.location)
    return int(match[4]) - int(match[3]) + 1 if match else 1


def _where(page: int | None, locator: str | None) -> str:
    bits = ([f"page {page}"] if page is not None else []) + ([locator] if locator else [])
    return ", ".join(bits)


def citation(draft: DraftDeviation) -> str:
    return f"{draft.source_document}, {_where(draft.page, draft.locator)}"


def _clean(text: str) -> str:
    return " ".join(text.replace(ROW_SEPARATOR, " ").split())


def _draft_text(draft: DraftDeviation) -> str:
    return f"[DRAFT - {draft.kind}] {_clean(draft.draft_text)}"


def _basis(draft: DraftDeviation) -> str:
    clause = f"Clause {_clean(draft.clause_reference)}; " if draft.clause_reference else ""
    return (
        f"Draft for Manufacturer decision, not submitted. {clause}Source: {citation(draft)}. "
        f'Quote: "{_clean(draft.quote)}"'
    )


def single_text(draft: DraftDeviation) -> str:
    return f"{_draft_text(draft)} ({_clean(draft.title)}. {_basis(draft)})"


def _roles(headers: Sequence[str]) -> list[list[str]]:
    """Roles of each column; a cell merged over several columns carries every covered role."""
    return [
        [
            role
            for part in header.split(MERGED_HEADER_SEP)
            if (role := next((name for name, rx in _ROLES if rx.search(part)), None))
        ]
        for header in headers
    ]


def _text_column(roles: Sequence[Sequence[str]]) -> int | None:
    """Where the draft text goes: the deviation/alternative column, else a justification one."""
    for wanted in ("text", "justification"):
        found = next((i for i, r in enumerate(roles) if wanted in r), None)
        if found is not None:
            return found
    return None


def row_segments(
    draft: DraftDeviation, width: int, headers: Sequence[str] | None
) -> list[str] | None:
    """One text per column, chosen by the template's column headers.

    ``None`` when the column roles cannot be identified: the draft is then not placed in that
    row rather than put in a column by guesswork. The basis (clause, document, quote) is never
    overwritten by the draft text: with a single suitable column both share that cell. A cell
    merged over several columns gets the parts of every role it covers.
    """
    if width == 1:
        return [single_text(draft)]
    if not headers or len(headers) != width:
        return None
    roles = _roles(headers)
    text_col = _text_column(roles)
    if text_col is None:
        return None
    parts = {
        "item": _clean(draft.title),
        "clause": _clean(draft.clause_reference) if draft.clause_reference else "[not stated]",
        "justification": _basis(draft),
    }
    text = _draft_text(draft)
    other_basis = any("justification" in r for i, r in enumerate(roles) if i != text_col)
    segments: list[str] = []
    for i, cell_roles in enumerate(roles):
        pieces = [parts[r] for r in dict.fromkeys(cell_roles) if r in ("item", "clause")]
        if i == text_col:
            pieces.append(text if other_basis else f"{text} ({parts['justification']})")
        elif "justification" in cell_roles:
            pieces.append(parts["justification"])
        segments.append("; ".join(pieces))
    return segments


def _decision(
    field_def: FieldDef, value: str | None, notes: str, draft: DraftDeviation | None
) -> FieldValue:
    return FieldValue(
        field_id=field_def.field_id,
        value=value,
        status=Status.MANUFACTURER_DECISION,
        source_document=draft.source_document if draft else None,
        page=draft.page if draft else None,
        locator=draft.locator if draft else None,
        quote=draft.quote if draft else None,
        quote_verified=draft is not None,
        notes=notes,
    )


def place_drafts(
    fields: Sequence[FieldDef],
    drafts: Sequence[DraftDeviation],
    row_headers: Mapping[str, Sequence[str]] | None = None,
) -> DeviationPlacement:
    """Assign drafts to blank rows, then to a single free-text field, by draft kind.

    A deviation only goes to a field labelled for deviations/exceptions and a clarification only
    to one labelled for clarifications/alternatives; a draft that has no such place (or whose
    table columns cannot be identified) is returned in ``unplaced``, never put somewhere else.
    Every field in ``fields`` gets a ``manufacturer_decision``: a draft row, or an explicit
    "no deviation is declared" when no draft is left for it.
    """
    headers = row_headers or {}
    rows = [f for f in fields if _ROW_LOCATION.fullmatch(f.location)]
    singles = [f for f in fields if f not in rows]
    used: set[str] = set()
    placement = DeviationPlacement()
    collected: dict[str, list[DraftDeviation]] = {}

    def pool(candidates: Sequence[FieldDef], kind: str) -> list[FieldDef]:
        return [c for c in candidates if _KIND_LABEL[kind].search(c.label)]

    for draft in drafts:
        placed = False
        for target in pool(rows, draft.kind):
            if target.field_id in used:
                continue
            row_headers_ = headers.get(target.field_id)
            width = len(row_headers_) if row_headers_ else _row_width(target)
            segments = row_segments(draft, width, row_headers_)
            if segments is None:
                continue
            used.add(target.field_id)
            note = f"Draft {draft.kind} from the tender analysis; cites {citation(draft)}."
            value = ROW_SEPARATOR.join(segments)
            placement.values[target.field_id] = _decision(target, value, note, draft)
            placed = True
            break
        if placed:
            continue
        single = next(iter(pool(singles, draft.kind)), None)
        if single is None:
            placement.unplaced.append(draft)
        else:
            collected.setdefault(single.field_id, []).append(draft)

    for target in singles:
        mine = collected.get(target.field_id)
        if mine:
            value = "\n".join(single_text(d) for d in mine)
            note = f"{len(mine)} draft(s) from the tender analysis; each cites its document."
            placement.values[target.field_id] = _decision(target, value, note, mine[0])

    none_left = "No deviation is declared on the Manufacturer's behalf; Manufacturer decision."
    for f in fields:
        if f.field_id not in placement.values:
            placement.values[f.field_id] = _decision(f, None, none_left, None)
    if placement.unplaced and fields:
        last = placement.values[fields[-1].field_id]
        titles = "; ".join(_clean(d.title) for d in placement.unplaced)
        extra = f"{len(placement.unplaced)} more draft(s) did not fit the form: {titles}."
        placement.values[fields[-1].field_id] = last.model_copy(
            update={"notes": f"{last.notes} {extra}"}
        )
    return placement


def docx_row_headers(source: bytes, schema: FieldSchema) -> dict[str, list[str]]:
    """Header text above each distinct cell of a blank-row field's row, from the template.

    Cells merged across columns are one position (as in the writer), so a row with a merged
    pair has one header fewer than it has columns and takes one segment fewer.
    """
    doc = Document(io.BytesIO(source))
    found: dict[str, list[str]] = {}
    for f in schema.fields:
        match = _ROW_LOCATION.fullmatch(f.location)
        if match and is_deviation_field(f):
            try:
                row = resolve_location(doc, f.location)
                first = int(match[3])
                heads: list[str] = []
                positions: dict[int, int] = {}
                for offset, cell in enumerate(row if isinstance(row, list) else []):
                    head = resolve_location(doc, f"table{match[1]}/row1/col{first + offset}")
                    text = " ".join(head[0].text.split()) if isinstance(head, list) else ""
                    if id(cell._tc) in positions:
                        # a merged cell carries the header of every column it covers
                        at = positions[id(cell._tc)]
                        if text and text not in heads[at].split(MERGED_HEADER_SEP):
                            heads[at] += MERGED_HEADER_SEP + text
                        continue
                    positions[id(cell._tc)] = len(heads)
                    heads.append(text)
            except DocxFormError:
                continue
            found[f.field_id] = heads
    return found
