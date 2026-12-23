"""Answer coverage: how many detected response slots of a template received an answer.

A completion metric, not a correctness claim and not a count of every question in the document:
the denominator is the set of slots the template parser detected as needing a response.

* **Required** slot: one per detected response position of the schema. A per-line-item field
  counts once per line item that has a writable cell; a multi-cell choice or row is one field and
  counts once. Prefilled cells never become slots (the parser lists them as skipped), and a
  line-item slot without a writable cell is not counted either: it already holds an answer.
* **Answered** slot: the writer actually wrote a substantive value for it, and its status is
  ``extracted``, ``suggested`` or ``profile``. Placeholders (``VTA``/``VTC``, ``[Not specified]``,
  ``[Manufacturer decision]``, conflicts), retained markers and values the writer refused or
  could not place are not answered. Model proposals do not count; only writer outcomes do.

Pure counting: nothing here reads or logs document content.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from docx import Document
from docx.table import _Cell

from src.shared.schemas import ExpectedType, FieldSchema, FieldValue, Status
from src.templates.docx_parser import DocxFormParse, resolve_location
from src.templates.xlsx_parser import ParsedXlsxTemplate
from src.writers.docx_writer import ROW_SEPARATOR, is_writable_cell
from src.writers.xlsx_writer import clean_cell_text

SlotKey = tuple[str, str | None]

# Statuses whose written value is an answer. ``suggested`` and ``profile`` are counted separately
# because they come from the Manufacturer's catalog or profile, not from the Contractor's documents.
ANSWER_STATUSES = (Status.EXTRACTED, Status.SUGGESTED, Status.PROFILE)

_BLANK = re.compile(r"[\s_.\-]*")
_PLACEHOLDER_TEXT = {"tbd", "[tbd]", "vta", "vtc", "[not specified]", "[manufacturer decision]"}


def _segment_is_substantive(text: str) -> bool:
    return not _BLANK.fullmatch(text) and text.strip().lower() not in _PLACEHOLDER_TEXT


def is_substantive(value: str | None) -> bool:
    """True when some segment is real text. Segments are the tab-separated cells of a DOCX row,
    so a row made only of blanks and placeholders (``[TBD]<TAB>____``) is not an answer."""
    return value is not None and any(
        _segment_is_substantive(part) for part in value.split(ROW_SEPARATOR)
    )


@dataclass(frozen=True)
class TemplateCoverage:
    required: int = 0
    extracted: int = 0
    suggested: int = 0
    profile: int = 0
    skipped: int = 0  # prefilled or ambiguous locations the parser left out; never counted

    @property
    def answered(self) -> int:
        return self.extracted + self.suggested + self.profile

    @property
    def percent(self) -> float | None:
        """Answered share of the detected required slots, rounded down; None without slots."""
        if self.required == 0:
            return None
        return self.answered * 1000 // self.required / 10


def combine(items: Iterable[TemplateCoverage]) -> TemplateCoverage:
    """Package total: slot counts are summed, so the rate is never an average of rates."""
    items = list(items)
    return TemplateCoverage(
        required=sum(c.required for c in items),
        extracted=sum(c.extracted for c in items),
        suggested=sum(c.suggested for c in items),
        profile=sum(c.profile for c in items),
        skipped=sum(c.skipped for c in items),
    )


def format_percent(coverage: TemplateCoverage) -> str:
    percent = coverage.percent
    return "N/A" if percent is None else f"{percent:.1f}%"


def _count(
    required: Sequence[SlotKey],
    values: Sequence[FieldValue],
    written: Collection[SlotKey],
    skipped: int,
    emitted: Callable[[str], str] = str,
) -> TemplateCoverage:
    """``emitted`` maps a value to the text the writer actually stores in the form."""
    by_key: Mapping[SlotKey, FieldValue] = {(v.field_id, v.line_item_key): v for v in values}
    written_keys = frozenset(written)
    counts = {status: 0 for status in ANSWER_STATUSES}
    for key in dict.fromkeys(required):
        value = by_key.get(key)
        if (
            value is not None
            and key in written_keys
            and value.status in counts
            and value.value is not None
            and is_substantive(emitted(value.value))
        ):
            counts[value.status] += 1
    return TemplateCoverage(
        required=len(set(required)),
        extracted=counts[Status.EXTRACTED],
        suggested=counts[Status.SUGGESTED],
        profile=counts[Status.PROFILE],
        skipped=skipped,
    )


def _schema_slots(schema: FieldSchema, line_slots: Mapping[str, Collection[str]]) -> list[SlotKey]:
    slots: list[SlotKey] = []
    for fdef in schema.fields:
        if fdef.per_line_item:
            slots.extend((fdef.field_id, key) for key in line_slots.get(fdef.field_id, ()))
        else:
            slots.append((fdef.field_id, None))
    return slots


def xlsx_coverage(
    parsed: ParsedXlsxTemplate,
    values: Sequence[FieldValue],
    written: Collection[SlotKey],
    *,
    applicable: Collection[SlotKey] | None = None,
) -> TemplateCoverage:
    """``written`` is ``XlsxWriteResult.written``."""
    slots = _schema_slots(parsed.schema, parsed.slots)
    if applicable is not None:
        slots = [key for key in slots if key in applicable]
    # The writer strips invalid control characters, so judge the text that is stored in the cell.
    return _count(slots, values, written, len(parsed.skipped), emitted=clean_cell_text)


def docx_coverage(
    template: bytes,
    parse: DocxFormParse,
    values: Sequence[FieldValue],
    written: Collection[str],
) -> TemplateCoverage:
    """``template`` is the original DOCX and ``written`` is ``DocxWriteResult.written``.

    A choice field whose cells already hold substantive Contractor text (for example a Yes/No
    row with an ``X``) needs no new answer: it leaves the denominator and is counted as a
    skipped location. Choices with only a VTA/VTC marker or a placeholder (``____``, ``[TBD]``)
    are open and stay in, as do rows the writer refused.
    """
    prefilled = _prefilled_fields(template, parse)
    keys = {(field_id, None) for field_id in written}
    required = [(f.field_id, None) for f in parse.schema.fields if f.field_id not in prefilled]
    return _count(required, values, keys, len(parse.skipped) + len(prefilled))


def _prefilled_fields(template: bytes, parse: DocxFormParse) -> set[str]:
    doc = Document(io.BytesIO(template))
    prefilled: set[str] = set()
    for fdef in parse.schema.fields:
        if fdef.expected_type is not ExpectedType.CHOICE:
            continue
        target = resolve_location(doc, fdef.location)
        if isinstance(target, list) and any(_holds_answer(cell) for cell in target):
            prefilled.add(fdef.field_id)
    return prefilled


def _holds_answer(cell: _Cell) -> bool:
    """Real Contractor text; blanks, ``____``, ``[TBD]`` and VTA/VTC markers are still open."""
    return not is_writable_cell(cell) and is_substantive(" ".join(cell.text.split()))
