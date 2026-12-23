"""Field extraction with code-verified quotes (EXT-01).

For each field group (a template section, split per line item for per-line-item fields) this
retrieves package-scoped chunks, asks a model for structured findings and then decides every
status in code:

* ``extracted`` / ``vta`` / ``vtc`` / ``manufacturer_decision`` need a quote that occurs verbatim
  in the chunk the finding cites (``quotes.quote_in_text``); a numeric value must also appear in
  its quote. A finding that fails verification is dropped, never kept as ``extracted``.
* Findings that disagree across documents or revisions become a ``conflict`` through
  ``conflicts.detect_conflicts``; nothing is resolved here.
* Fields without a verified finding are ``not_specified``. Profile and catalog values are filled
  by later steps from those; this module never produces ``profile`` or ``suggested``.
* A ``VTA``/``VTC`` marker already in the Contractor's template is kept as is.

The model is reached through the injectable ``FieldExtractor`` so tests use fakes. Document
content, prompts and completions are never logged.
"""

from __future__ import annotations

import io
import json
import re
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple
from pydantic import BaseModel, ConfigDict, ValidationError

from src.extraction.conflicts import Observation, detect_conflicts, to_field_value
from src.extraction.quotes import (
    has_labelled_field,
    is_number,
    item_records,
    item_table_values,
    labelled_item_values,
    page_item_anchor,
    quantity_as_written,
    quote_in_text,
    record_mentions,
    row_containing,
    tagged_quantity_values,
    value_in_quote,
)
from src.extraction.roles import (
    is_manufacturer_signature,
    marker_failure,
    role_failure,
    signature_decision,
)
from src.ingestion.index import (
    ChunkIndex,
    Embedder,
    PageChunkIndex,
    read_indexed_page,
    search_package,
)
from src.ingestion.valve_datasheet import native_tag
from src.shared.config import Settings
from src.shared.content_filter import ExcludedPassage, call_excluding
from src.shared.safe_logging import get_logger
from src.shared.schemas import (
    ExpectedType,
    FieldDef,
    FieldSchema,
    FieldValue,
    LineItem,
    PackageFile,
    RejectionReason,
    Status,
    TokenUsage,
)
from src.templates.docx_parser import DocxFormParse
from src.templates.xlsx_parser import ItemTag, ParsedXlsxTemplate, is_tag_identifier, parse_location

PROMPT_PATH: Final = Path(__file__).resolve().parent.parent / "prompts" / "field_extraction.md"
MAX_FIELDS_PER_CALL: Final = 12
RETRIEVAL_TOP: Final = 4  # hits per field
MAX_CONTEXT_CHUNKS: Final = 12
MAX_PAGE_SCOPE_CHUNKS: Final = 8
MAX_NOTE_LOOKUPS: Final = 4
NOTE_LOOKUP_TOP: Final = 10
MAX_QUERY_CHARS: Final = 400
MARKERS: Final = frozenset({"VTA", "VTC"})
EXCLUDED_NOTE: Final = (
    "Some source text was excluded after the content filter rejected it; "
    "this value may be missing because of that."
)
_MARKER_WORD = re.compile(r"^(VTA|VTC)\b", re.IGNORECASE)  # same rule as the DOCX parser
# What a quote must say to support a vta/vtc status.
_MARKER_EVIDENCE: Final = {
    "vta": re.compile(r"\bVTA\b|\bto\s+advise\b|\bto\s+be\s+advised\b", re.IGNORECASE),
    "vtc": re.compile(r"\bVTC\b|\bto\s+be\s+confirmed\b|\bTBC\b", re.IGNORECASE),
}
# Yes/No questions that ask the Manufacturer to accept or commit are never answered from text.
_COMMITMENT = re.compile(
    r"\b(?:compl(?:y|ies|ied|iance|iant)|accept\w*|agree\w*|commit\w*|guarantee\w*"
    r"|undertak\w*|willing\w*|deviat\w*)\b"
    r"|\b(?:can|will|would|shall)\s+the\s+manufacturer\b",
    re.IGNORECASE,
)
# Offered prices and charges are the Manufacturer's to decide, whatever the field type.
_OFFER = re.compile(
    r"\b(?:prices?|costs?|discounts?|fees?|charges?|lump\s*sum|eur|usd|gbp|nok|sek"
    r"|(?:unit|day|daily|hourly|labou?r)\s+rates?)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(?:no|not|none|neither|nor|without|excluded|cannot|never)\b", re.I)

_NOTE_REF = re.compile(r"\bnotes?\s+(\d+[A-Za-z]?)\b", re.IGNORECASE)
_NOTE_DEF = re.compile(r"^[\s|*#>-]*notes?\s+(\d+[A-Za-z]?)\s*[:.)|\u2013\u2014-]", re.I | re.M)

log = get_logger("tra.extraction.fields")

FieldKey = tuple[str, str | None]  # (field_id, line_item_key)
LineItemSlots = Mapping[str, Collection[str]]  # (field_id, line_item_key)

# The XLSX parser qualifies an item key shared by several tables as <table range>:<item>,
# for example Quote!A1:D1:X-1; only the item is written in the source documents.
_QUALIFIED_ITEM = re.compile(r"^(?:'[^']+'|[^!]+)![A-Z]+\d+:[A-Z]+\d+:(?P<item>.+)$")


def source_identifier(line_item_key: str) -> str:
    """The item identifier as it appears in source text (the key itself unless table-qualified)."""
    match = _QUALIFIED_ITEM.match(line_item_key)
    return match.group("item") if match else line_item_key


class ModelOutputError(ValueError):
    """The model's structured output did not match the schema; the activity can be retried."""


# --- structured output (JSON Schema is generated from these models) -------------------------


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["extracted", "vta", "vtc", "manufacturer_decision"]
    value: str | None
    unit: str | None
    source_ref: str
    quote: str


class FieldResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str
    findings: list[Finding]


class GroupResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[FieldResult]


# --- model interface ------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelReply:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0


class FieldExtractor(Protocol):
    deployment: str

    async def complete(self, *, instructions: str, payload: str) -> ModelReply: ...


class FoundryFieldExtractor:
    """Structured-output chat call through the Foundry project client (managed identity)."""

    def __init__(
        self, project_client: Any, deployment: str, result_model: type[BaseModel] = GroupResult
    ) -> None:
        self._project = project_client
        self.deployment = deployment
        self._result_model = result_model

    async def complete(self, *, instructions: str, payload: str) -> ModelReply:
        schema = self._result_model.model_json_schema()
        async with self._project.get_openai_client() as openai:
            response = await openai.chat.completions.create(
                model=self.deployment,
                messages=[
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": payload},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": self._result_model.__name__,
                        "schema": schema,
                        "strict": True,
                    },
                },
            )
        usage = response.usage
        return ModelReply(
            response.choices[0].message.content or "",
            int(getattr(usage, "prompt_tokens", 0) or 0),
            int(getattr(usage, "completion_tokens", 0) or 0),
        )


@dataclass(frozen=True)
class Prompt:
    version: int
    text: str


@lru_cache
def load_prompt(path: Path = PROMPT_PATH) -> Prompt:
    first, _, body = path.read_text(encoding="utf-8").partition("\n")
    match = re.fullmatch(r"version:\s*(\d+)", first.strip())
    if match is None:
        raise ValueError("Prompt file has no version header")
    return Prompt(int(match.group(1)), body.strip())


# --- groups and retrieval -------------------------------------------------------------------


@dataclass(frozen=True)
class FieldGroup:
    section_id: str | None
    fields: tuple[FieldDef, ...]
    line_item: LineItem | None = None
    # Source identifiers of every line item of the template: heading-scoped evidence needs to
    # know which other items a page or section must not name.
    peers: tuple[str, ...] = ()
    section_title: str | None = None
    # The section title when no other section of the template has it: the only thing that can tie
    # a template-only item name ("Item 1", "Minimum", reused by several grids) to one grid.
    grid_title: str | None = None
    item_tag: ItemTag | None = None

    def key(self, field_def: FieldDef) -> FieldKey:
        return (field_def.field_id, self.line_item.key if self.line_item else None)


@dataclass(frozen=True)
class ContextChunk:
    ref: str
    file_id: str
    content: str
    page: int | None = None
    locator: str | None = None
    section: str | None = None
    # None without a page read; an empty tuple means the read was inconclusive.
    page_scope_refs: tuple[str, ...] | None = None
    native_datasheet: bool = False


@dataclass
class FieldExtractionOutcome:
    values: list[FieldValue] = field(default_factory=list)
    token_usage: list[TokenUsage] = field(default_factory=list)
    rejected_findings: int = 0  # proposed by the model but not verifiable; dropped
    ignored_results: int = 0  # for fields that were not requested
    excluded: list[ExcludedPassage] = field(default_factory=list)  # rejected by the content filter
    duration_seconds: float = 0.0

    def merge(self, other: FieldExtractionOutcome) -> None:
        self.values.extend(other.values)
        self.token_usage.extend(other.token_usage)
        self.rejected_findings += other.rejected_findings
        self.ignored_results += other.ignored_results
        self.excluded.extend(p for p in other.excluded if p not in self.excluded)
        self.duration_seconds += other.duration_seconds

    def rejection_counts(self) -> dict[str, int]:
        """Dropped findings per reason code."""
        counts = Counter(r.value for v in self.values for r in v.rejected_reasons)
        return dict(sorted(counts.items()))


def schema_keys(
    schema: FieldSchema, line_item_slots: LineItemSlots | None = None
) -> list[FieldKey]:
    """Every (field, line item) slot in schema order, restricted to the parser's slots if given."""
    keys: list[FieldKey] = []
    for f in schema.fields:
        if f.per_line_item:
            keys.extend(
                (f.field_id, item.key)
                for item in schema.line_items
                if line_item_slots is None or item.key in line_item_slots.get(f.field_id, ())
            )
        else:
            keys.append((f.field_id, None))
    return keys


def build_groups(
    schema: FieldSchema,
    skip: Collection[FieldKey] = (),
    *,
    line_item_slots: LineItemSlots | None = None,
    item_tags: Mapping[str, ItemTag] | None = None,
) -> list[FieldGroup]:
    """Section groups, split per line item for per-line-item fields and into model-sized batches."""
    section_order: list[str | None] = [s.section_id for s in schema.sections]
    by_section: dict[str | None, list[FieldDef]] = {}
    for f in schema.fields:
        by_section.setdefault(f.section_id, []).append(f)
    ordered = [s for s in section_order if s in by_section]
    ordered += [s for s in by_section if s not in section_order]

    groups: list[FieldGroup] = []
    tags = item_tags or {}
    item_names = [(i.key, source_identifier(i.key)) for i in schema.line_items]
    peers = tuple(name for _, name in item_names)
    tag_peers = tuple(
        tags[key].identifier if key in tags else name
        for key, name in item_names
        if key in tags or is_tag_identifier(name)
    )
    titles = {s.section_id: s.title for s in schema.sections}
    title_counts = Counter(t.casefold() for t in titles.values())
    unique_titles = {k: t for k, t in titles.items() if title_counts[t.casefold()] == 1}

    def add(section: str | None, fields: list[FieldDef], item: LineItem | None) -> None:
        key = item.key if item else None
        tag = tags.get(key) if key is not None else None
        wanted = [
            f
            for f in fields
            if (f.field_id, key) not in skip
            and (
                key is None or line_item_slots is None or key in line_item_slots.get(f.field_id, ())
            )
        ]
        for start in range(0, len(wanted), MAX_FIELDS_PER_CALL):
            batch = tuple(wanted[start : start + MAX_FIELDS_PER_CALL])
            groups.append(
                FieldGroup(
                    section,
                    batch,
                    item,
                    tag_peers if tag is not None else peers,
                    titles.get(section or ""),
                    unique_titles.get(section or ""),
                    tag,
                )
            )

    for section in ordered:
        fields = by_section[section]
        add(section, [f for f in fields if not f.per_line_item], None)
        for item in schema.line_items:
            add(section, [f for f in fields if f.per_line_item], item)
    return groups


def _query(group: FieldGroup, field_def: FieldDef) -> str:
    parts = [field_def.label, *field_def.synonyms]
    if group.item_tag is not None:
        parts.insert(0, group.item_tag.identifier)
    elif group.line_item is not None:
        tag = source_identifier(group.line_item.key)
        parts.insert(0, tag if is_tag_identifier(tag) else group.line_item.label)
    return " ".join(parts)[:MAX_QUERY_CHARS]


def _refs(text: str) -> set[str]:
    return {m.upper() for m in _NOTE_REF.findall(text)}


def _defs(text: str) -> set[str]:
    return {m.upper() for m in _NOTE_DEF.findall(text)}


def _round_robin(ranked: Sequence[Sequence[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rank in range(max((len(r) for r in ranked), default=0)):
        for hits in ranked:
            if rank < len(hits) and hits[rank]["id"] not in seen and len(chosen) < limit:
                seen.add(hits[rank]["id"])
                chosen.append(hits[rank])
    return chosen


def _unique_item(item: str, peers: Collection[str]) -> bool:
    return (
        is_tag_identifier(item)
        and any(c.isalpha() for c in item)
        and sum(p.casefold() == item.casefold() for p in peers) == 1
    )


async def _page_scopes(
    group: FieldGroup,
    package_id: str,
    index: PageChunkIndex,
    hits: list[dict[str, Any]],
) -> dict[str, str]:
    if group.line_item is None:
        return {}
    item = source_identifier(group.line_item.key)
    if not _unique_item(item, group.peers):
        return {}
    peers = [p for p in group.peers if p.casefold() != item.casefold()]
    field_names = {name for f in group.fields for name in (f.label, *f.synonyms)}
    pages: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for hit in hits:
        if (page := hit.get("page")) is not None:
            pages.setdefault((hit["file_id"], page), []).append(hit)

    scopes: dict[str, str] = {}
    present = {h["id"] for h in hits}
    context_limit = len(hits) + MAX_CONTEXT_CHUNKS
    for (file_id, page), candidates in pages.items():
        full = await read_indexed_page(
            index, package_id=package_id, file_id=file_id, page=page, limit=MAX_PAGE_SCOPE_CHUNKS
        )
        contents = {h["id"]: h["content"] for h in full}
        anchor = page_item_anchor(list(contents.values()), item, peers)
        support = full[anchor] if anchor is not None else None
        if not support or not all(contents.get(h["id"]) == h["content"] for h in candidates):
            continue
        if support["id"] not in present:
            if len(hits) == context_limit:
                continue
            hits.append(support)
            present.add(support["id"])
        for hit in full:
            if hit["id"] not in present:
                if len(hits) == context_limit or not has_labelled_field(
                    hit["content"], field_names
                ):
                    continue
                hits.append(hit)
                present.add(hit["id"])
            scopes[hit["id"]] = support["id"]
    return scopes


async def retrieve_context(
    group: FieldGroup,
    *,
    package_id: str,
    files: Mapping[str, PackageFile],
    index: ChunkIndex,
    embedder: Embedder,
    settings: Settings,
) -> tuple[list[ContextChunk], int]:
    """Relevant chunks for a group plus the notes they refer to; also the embedding tokens used."""
    tokens = 0

    async def search(query: str, top: int) -> list[dict[str, Any]]:
        nonlocal tokens
        result = await search_package(
            index=index,
            embedder=embedder,
            settings=settings,
            package_id=package_id,
            query=query,
            top=top,
        )
        tokens += result.input_tokens
        return [h for h in result.hits if h.get("file_id") in files and h.get("content")]

    ranked = [await search(_query(group, f), RETRIEVAL_TOP) for f in group.fields]
    if isinstance(index, PageChunkIndex) and group.line_item is not None:
        item = source_identifier(group.line_item.key)
        if _unique_item(item, group.peers):
            peers = [p for p in group.peers if p.casefold() != item.casefold()]
            anchors = await search(
                f"{item} equipment tag valve datasheet data sheet", RETRIEVAL_TOP
            )
            ranked.insert(
                0,
                [
                    h
                    for h in anchors
                    if h.get("page") is not None
                    and page_item_anchor([h["content"]], item, peers) is not None
                ],
            )
    hits = _round_robin(ranked, MAX_CONTEXT_CHUNKS)

    # One hop: notes referenced from the retrieved text, defined in the same document.
    defined = {(h["file_id"], ref) for h in hits for ref in _defs(h["content"])}
    wanted = sorted(
        {(h["file_id"], ref) for h in hits for ref in _refs(h["content"])} - defined,
        key=lambda pair: (str(pair[0]), pair[1]),
    )
    present = {h["id"] for h in hits}
    for file_id, ref in wanted[:MAX_NOTE_LOOKUPS]:
        for hit in await search(f"Note {ref}", NOTE_LOOKUP_TOP):
            if (
                hit["file_id"] == file_id
                and hit["id"] not in present
                and ref in _defs(hit["content"])
            ):
                present.add(hit["id"])
                hits.append(hit)

    anchor_ids = (
        await _page_scopes(group, package_id, index, hits)
        if isinstance(index, PageChunkIndex)
        else {}
    )
    refs = {h["id"]: f"C{i}" for i, h in enumerate(hits, 1)}
    chunks = [
        ContextChunk(
            refs[h["id"]],
            h["file_id"],
            h["content"],
            h.get("page"),
            h.get("locator"),
            h.get("section"),
            (refs[support_id],) if (support_id := anchor_ids.get(h["id"])) else (),
        )
        for h in hits
    ]
    return chunks, tokens


def build_payload(
    group: FieldGroup, chunks: Sequence[ContextChunk], files: Mapping[str, PackageFile]
) -> str:
    item = group.line_item
    item_payload = {"key": item.key, "label": item.label} if item else None
    if item_payload is not None and group.item_tag is not None:
        item_payload["evidence_tag"] = group.item_tag.identifier
    visible = {c.ref for c in chunks}
    return json.dumps(
        {
            "fields": [
                {
                    "field_id": f.field_id,
                    "label": f.label,
                    "expected_type": f.expected_type.value,
                    "unit_hint": f.unit_hint,
                    "synonyms": f.synonyms,
                }
                for f in group.fields
            ],
            "line_item": item_payload,
            "context": [
                {
                    "ref": c.ref,
                    "document": files[c.file_id].name,
                    "revision": files[c.file_id].revision,
                    "page": c.page,
                    "locator": c.locator,
                    "text": c.content,
                    "scope_ref": next((r for r in c.page_scope_refs or () if r in visible), None),
                }
                for c in chunks
            ],
        },
        ensure_ascii=False,
    )


# --- verification and status decisions ------------------------------------------------------


@dataclass(frozen=True)
class _Verified:
    finding: Finding
    chunk: ContextChunk
    file: PackageFile
    outcome: str  # may differ from the model's: a commitment is never `extracted`
    value: str | None  # the field value; None for markers and decisions
    unit: str | None
    compare: str  # what disagreement between sources is judged on


def _field_text(field_def: FieldDef) -> str:
    return " ".join([field_def.label, *field_def.synonyms, field_def.unit_hint or ""])


def _is_choice(field_def: FieldDef) -> bool:
    return field_def.expected_type in (ExpectedType.CHOICE, ExpectedType.BOOLEAN)


def is_commitment(field_def: FieldDef) -> bool:
    """An offer price, or a Yes/No question asking the Manufacturer to accept or commit."""
    if _OFFER.search(_field_text(field_def)):
        return True
    return _is_choice(field_def) and bool(_COMMITMENT.search(_field_text(field_def)))


def asks_for_commitment(field_def: FieldDef) -> bool:
    """Like ``is_commitment`` for any field type: compliance, acceptance, deviations or prices."""
    text = _field_text(field_def)
    return bool(_OFFER.search(text) or _COMMITMENT.search(text))


def grounded_value(
    field_def: FieldDef,
    raw_value: str | None,
    raw_unit: str | None,
    quote: str,
    *,
    as_written: bool = False,
) -> tuple[str, str | None] | None:
    """The value and unit as the quote supports them, or None when it does not."""
    value = (raw_value or "").strip()
    given = (raw_unit or "").strip() or None
    if not value:
        return None
    if _is_choice(field_def):
        if re.search(r"\bthe\s+manufacturer\b", field_def.label, re.IGNORECASE):
            return None  # about the Manufacturer itself: tender text cannot answer it
        if value.casefold() in ("yes", "no"):
            # Polarity must agree with the quote; the answer is otherwise semantic.
            negated = bool(_NEGATION.search(quote))
            return (value, None) if (value.casefold() == "no") == negated else None
        return (value, None) if value_in_quote(value, quote) else None
    if is_number(value):
        unit = given or field_def.unit_hint
        quantity = quantity_as_written(value, quote, unit)
        return (quantity if as_written else (value, unit)) if quantity is not None else None
    return (value, None) if value_in_quote(value, quote) else None


def grounding_failure(
    field_def: FieldDef, raw_value: str | None, raw_unit: str | None, quote: str
) -> RejectionReason:
    """Why ``grounded_value`` found no value in the quote (a reason code, never text)."""
    value = (raw_value or "").strip()
    if value and _is_choice(field_def):
        if re.search(r"\bthe\s+manufacturer\b", field_def.label, re.IGNORECASE) or (
            value.casefold() in ("yes", "no")
        ):
            return RejectionReason.TYPE_MISMATCH
    elif value and is_number(value):
        unit = (raw_unit or "").strip() or field_def.unit_hint
        if unit and value_in_quote(value, quote):
            return RejectionReason.UNIT_MISMATCH
    return RejectionReason.VALUE_NOT_IN_QUOTE


def _item_evidence(
    chunk: ContextChunk,
    quote: str,
    key: FieldKey,
    field_def: FieldDef,
    chunks: Mapping[str, ContextChunk],
    peers: Collection[str],
    numeric: bool,
    grid_title: str | None = None,
    item_tag: ItemTag | None = None,
) -> list[str]:
    """Quoted text bound to the requested item and, where structured, to its field."""
    assert key[1] is not None
    if item_tag is not None:
        name = item_tag.identifier
        matches = record_mentions(quote, chunk.content, name) and not any(
            record_mentions(quote, chunk.content, name, peer)
            for peer in set(peers)
            if peer.casefold() != name.casefold()
        )
        return [quote] if matches else []
    name = source_identifier(key[1])
    if chunk.native_datasheet:
        if (
            chunk.page is not None
            and _unique_item(name, peers)
            and any(
                (anchor := chunks.get(ref)) is not None
                and anchor.file_id == chunk.file_id
                and anchor.page == chunk.page
                and (tag := native_tag(anchor.content)) is not None
                and tag.casefold() == name.casefold()
                for ref in chunk.page_scope_refs or ()
            )
        ):
            return labelled_item_values(
                quote, chunk.content, field_def.label, field_def.synonyms, native=True
            )
        return []
    if not is_tag_identifier(name):
        # Positional labels cannot distinguish two grids unless the quote's record names a grid.
        names = (name,) if name == key[1] else (name, grid_title or "")
        return [quote] if all(names) and record_mentions(quote, chunk.content, *names) else []

    others = [p for p in peers if p.casefold() != name.casefold()]
    label, synonyms = field_def.label, field_def.synonyms
    direct = []
    for record, header in item_records(quote, chunk.content, name, others):
        if header is None:
            shown = quote if quote_in_text(quote, record) else record
            direct.extend(labelled_item_values(shown, record, label, synonyms))
        elif header:
            for cell, unit in item_table_values(quote, record, header, label, synonyms):
                direct.append(f"{cell} {unit}" if unit and is_number(cell) else cell)
        else:
            quantities = tagged_quantity_values(quote, record, label, synonyms) if numeric else None
            direct.extend([quote] if quantities is None else quantities)
    if direct or not _unique_item(name, peers):
        return direct

    if chunk.page is not None:
        scope = chunk.page_scope_refs
        scoped = (
            page_item_anchor([chunk.content], name, others) is not None
            if scope is None
            else any(
                (anchor := chunks.get(ref)) is not None
                and anchor.file_id == chunk.file_id
                and anchor.page == chunk.page
                for ref in scope
            )
        )
        return labelled_item_values(quote, chunk.content, label, synonyms) if scoped else []
    if (
        (chunk.locator or "").startswith("paragraph")
        and chunk.section
        and page_item_anchor([chunk.section, chunk.content], name, others) is not None
    ):
        return labelled_item_values(quote, chunk.content, label, synonyms)
    return []


def _verify(
    finding: Finding,
    field_def: FieldDef,
    key: FieldKey,
    chunks: Mapping[str, ContextChunk],
    files: Mapping[str, PackageFile],
    peers: Collection[str] = (),
    section_title: str | None = None,
    grid_title: str | None = None,
    item_tag: ItemTag | None = None,
) -> _Verified | RejectionReason:
    chunk = chunks.get(finding.source_ref)
    if chunk is None or (chunk.page is None and not chunk.locator):
        return RejectionReason.SOURCE_UNKNOWN
    if not quote_in_text(finding.quote, chunk.content):
        return RejectionReason.QUOTE_NOT_IN_SOURCE
    quote = finding.quote.strip()
    evidence = (
        _item_evidence(
            chunk,
            quote,
            key,
            field_def,
            chunks,
            peers,
            is_number(finding.value or "") and finding.outcome == "extracted",
            grid_title,
            item_tag,
        )
        if key[1] is not None
        else [quote]
    )
    if not evidence:
        return RejectionReason.ITEM_NOT_NAMED
    file = files[chunk.file_id]
    outcome = finding.outcome
    if outcome == "extracted" and (
        is_commitment(field_def) or is_manufacturer_signature(field_def, section_title)
    ):
        outcome = "manufacturer_decision"
    if outcome == "extracted":
        grounded = next(
            (
                g
                for text in evidence
                if (
                    g := grounded_value(
                        field_def, finding.value, finding.unit, text, as_written=key[1] is not None
                    )
                )
                is not None
            ),
            None,
        )
        if grounded is None:
            return grounding_failure(field_def, finding.value, finding.unit, evidence[0])
        wrong_role = role_failure(
            field_def, grounded[0], quote, row_containing(quote, chunk.content), section_title
        )
        if wrong_role is not None:
            return wrong_role
        return _Verified(finding, chunk, file, outcome, grounded[0], grounded[1], grounded[0])
    if outcome in ("vta", "vtc"):
        if not any(_MARKER_EVIDENCE[outcome].search(text) for text in evidence):
            return RejectionReason.MARKER_NOT_IN_QUOTE
        wrong_party = marker_failure(
            field_def, quote, row_containing(quote, chunk.content), section_title
        )
        if wrong_party is not None:
            return wrong_party
        return _Verified(finding, chunk, file, outcome, None, None, outcome.upper())
    # The requirement itself is what sources are compared on; the Manufacturer's answer is unset.
    return _Verified(finding, chunk, file, outcome, None, None, quote)


def _not_specified(
    key: FieldKey, notes: str | None = None, reasons: Sequence[RejectionReason] = ()
) -> FieldValue:
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        status=Status.NOT_SPECIFIED,
        notes=notes,
        rejected_reasons=list(reasons),
    )


def _observation(field_def: FieldDef, key: FieldKey, v: _Verified) -> Observation:
    return Observation(
        parameter=field_def.field_id,
        label=field_def.label,
        value=v.compare,
        unit=v.unit,
        source_document=v.file.name,
        line_item_key=key[1],
        page=v.chunk.page,
        locator=v.chunk.locator,
        quote=v.finding.quote.strip(),
        revision=v.file.revision,
        revision_status=v.file.revision_status,
        document_number=v.file.document_number,
    )


def decide(
    field_def: FieldDef,
    key: FieldKey,
    findings: Sequence[Finding],
    chunks: Mapping[str, ContextChunk],
    files: Mapping[str, PackageFile],
    peers: Collection[str] = (),
    section_title: str | None = None,
    grid_title: str | None = None,
    item_tag: ItemTag | None = None,
) -> tuple[FieldValue, int]:
    """The final value for one field and line item, and how many findings were rejected.

    ``peers`` are the source identifiers of all the template's line items (``FieldGroup.peers``);
    without them only a record that names the item itself can be attributed to it.
    ``section_title`` is the template section holding the field; it says whose field it is when
    the label does not. ``grid_title`` is that title when it is unique in the template
    (``FieldGroup.grid_title``); it attributes generic item names shared by several grids.
    For a confirmed ``item_tag``, the record must name that tag and no other known tag.
    """
    checked = [
        _verify(f, field_def, key, chunks, files, peers, section_title, grid_title, item_tag)
        for f in findings
    ]
    verified = [c for c in checked if isinstance(c, _Verified)]
    reasons = [c for c in checked if isinstance(c, RejectionReason)]
    rejected = len(reasons)
    note = (
        f"{rejected} proposed finding(s) dropped: not verified ({', '.join(reasons)})."
        if rejected
        else None
    )
    if is_manufacturer_signature(field_def, section_title):
        # A signature is never written from a document: only a stated VTA/VTC survives.
        verified = [v for v in verified if v.outcome in ("vta", "vtc")]
        if not verified:
            decision = signature_decision(key)
            return decision.model_copy(update={"rejected_reasons": reasons}), rejected
    if not verified:
        return _not_specified(key, note, reasons), rejected

    conflicts = detect_conflicts([_observation(field_def, key, v) for v in verified])
    if conflicts:
        conflict = to_field_value(conflicts[0])
        return conflict.model_copy(update={"rejected_reasons": reasons}), rejected

    # Same value everywhere: cite the latest revision (by label); no value is being chosen.
    first = max(verified, key=lambda v: (len(v.file.revision or ""), v.file.revision or ""))
    outcome = first.outcome
    notes = [
        n for n in (note, f"Stated in {len(verified)} places." if len(verified) > 1 else None) if n
    ]
    if outcome == "manufacturer_decision":
        notes.insert(0, "Requires a Manufacturer decision; nothing is accepted on its behalf.")
    status = Status(outcome)
    return (
        FieldValue(
            field_id=key[0],
            line_item_key=key[1],
            value=first.value,
            unit=first.unit,
            status=status,
            source_document=first.file.name,
            page=first.chunk.page,
            locator=first.chunk.locator,
            quote=first.finding.quote.strip(),
            quote_verified=True,
            notes=" ".join(notes) or None,
            rejected_reasons=reasons,
        ),
        rejected,
    )


def docx_markers(parse: DocxFormParse) -> dict[FieldKey, str]:
    """``VTA``/``VTC`` texts found in a DOCX form's fill positions."""
    found: dict[FieldKey, str] = {}
    for marker in parse.markers:
        match = _MARKER_WORD.match(marker.text.strip())
        if match:
            found[(marker.field_id, None)] = match.group(1).upper()
    return found


def xlsx_markers(parsed: ParsedXlsxTemplate, template: bytes) -> dict[FieldKey, str]:
    """``VTA``/``VTC`` texts found in an XLSX template's fill cells."""
    workbook = load_workbook(io.BytesIO(template), read_only=False)
    found: dict[FieldKey, str] = {}
    for f in parsed.schema.fields:
        sheet, c1, r1, c2, r2 = parse_location(f.location)
        cells: dict[str | None, tuple[int, int]] = {}
        if f.per_line_item:
            for slot_key, ref in parsed.slots.get(f.field_id, {}).items():
                cells[slot_key] = coordinate_to_tuple(ref)
        elif (c1, r1) == (c2, r2):
            cells[None] = (r1, c1)
        for item_key, (row, col) in cells.items():
            text = workbook[sheet].cell(row, col).value
            if isinstance(text, str) and text.strip().upper() in MARKERS:
                found[(f.field_id, item_key)] = text.strip().upper()
    return found


def marker_value(key: FieldKey, marker: str) -> FieldValue:
    text = marker.strip().upper()
    if text not in MARKERS:
        raise ValueError("Unsupported template marker")
    # No value: writers treat a marker whose status matches and whose value is empty as a no-op.
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        status=Status(text.lower()),
        notes=f"Original template marker {text} preserved.",
    )


# --- activity bodies ------------------------------------------------------------------------


async def extract_group(
    group: FieldGroup,
    *,
    package_id: str,
    files: Mapping[str, PackageFile],
    index: ChunkIndex,
    embedder: Embedder,
    model: FieldExtractor,
    settings: Settings,
    datasheet_chunks: Sequence[ContextChunk] = (),
) -> FieldExtractionOutcome:
    """Extract one group; safe to re-run (activity body). ``ModelOutputError`` on bad output."""
    started = time.monotonic()
    outcome = FieldExtractionOutcome()
    chunks, embedding_tokens = await retrieve_context(
        group, package_id=package_id, files=files, index=index, embedder=embedder, settings=settings
    )
    chunks = [*datasheet_chunks, *chunks]
    if embedding_tokens:
        outcome.token_usage.append(
            TokenUsage(
                deployment=settings.embeddings_deployment,
                input_tokens=embedding_tokens,
                output_tokens=0,
            )
        )

    findings: dict[str, list[Finding]] = {f.field_id: [] for f in group.fields}
    excluded: set[str] = set()  # refs of chunks the content filter rejected
    if chunks:
        prompt = load_prompt()

        async def call(batch: Sequence[ContextChunk]) -> ModelReply:
            reply = await model.complete(
                instructions=prompt.text, payload=build_payload(group, batch, files)
            )
            outcome.token_usage.append(
                TokenUsage(
                    deployment=model.deployment,
                    prompt_version=str(prompt.version),
                    input_tokens=reply.input_tokens,
                    output_tokens=reply.output_tokens,
                )
            )
            return reply

        run = await call_excluding(chunks, call, max_calls=settings.content_filter_max_calls)
        excluded = {c.ref for c in run.excluded}
        outcome.excluded = [
            ExcludedPassage(files[c.file_id].name, c.page, c.locator, c.file_id)
            for c in run.excluded
        ]
        for reply in run.results:
            try:
                parsed = GroupResult.model_validate_json(reply.text)
            except ValidationError:
                raise ModelOutputError("Model output did not match the schema") from None
            returned = {r.field_id for r in parsed.results}
            if not set(findings) <= returned:
                raise ModelOutputError("Model output omitted requested fields")
            for result in parsed.results:
                if result.field_id in findings:
                    findings[result.field_id].extend(result.findings)
                else:
                    outcome.ignored_results += 1

    by_ref = {c.ref: c for c in chunks if c.ref not in excluded}
    for f in group.fields:
        value, rejected = decide(
            f,
            group.key(f),
            findings[f.field_id],
            by_ref,
            files,
            group.peers,
            group.section_title,
            group.grid_title,
            group.item_tag,
        )
        if group.item_tag is not None:
            note = f"Equipment tag supplied in the template note at {group.item_tag.location}."
            value = value.model_copy(
                update={"notes": " ".join(n for n in (value.notes, note) if n)}
            )
        if excluded and value.status is Status.NOT_SPECIFIED:
            value = value.model_copy(
                update={"notes": " ".join(n for n in (value.notes, EXCLUDED_NOTE) if n)}
            )
        outcome.values.append(value)
        outcome.rejected_findings += rejected
    outcome.duration_seconds = time.monotonic() - started
    log.info(
        "extraction.group_done",
        package_id=package_id,
        count=len(group.fields),
        input_tokens=sum(u.input_tokens for u in outcome.token_usage),
        duration_ms=int(outcome.duration_seconds * 1000),
    )
    return outcome


async def extract_fields(
    schema: FieldSchema,
    *,
    package_id: str,
    files: Sequence[PackageFile],
    index: ChunkIndex,
    embedder: Embedder,
    model: FieldExtractor,
    settings: Settings,
    markers: Mapping[FieldKey, str] | None = None,
) -> FieldExtractionOutcome:
    """Values for every field and line item of one template, in schema order.

    ``markers`` are the ``VTA``/``VTC`` texts already present in the template; those slots are
    kept as written and are not sent to the model.
    """
    wanted = schema_keys(schema)
    kept = {key: marker_value(key, text) for key, text in (markers or {}).items() if key in wanted}
    by_id = {f.id: f for f in files}
    outcome = FieldExtractionOutcome()
    for group in build_groups(schema, kept):
        outcome.merge(
            await extract_group(
                group,
                package_id=package_id,
                files=by_id,
                index=index,
                embedder=embedder,
                model=model,
                settings=settings,
            )
        )
    produced = {(v.field_id, v.line_item_key): v for v in [*outcome.values, *kept.values()]}
    outcome.values = [produced[key] for key in wanted if key in produced]
    return outcome
