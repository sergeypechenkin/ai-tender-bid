"""Catalog suggestions (SUG-02): propose values for fields the tender left open.

For a field that is still ``vta``, ``vtc`` or ``not_specified`` after extraction, this retrieves
passages from the Manufacturer catalog (``catalog-chunks``, SUG-01) and asks a model for values
stated in them. Every status is decided in code:

* A suggestion survives only if its quote occurs verbatim in the catalog passage it cites and its
  value (with unit) is stated in that quote; the checks are those of EXT-01
  (``quotes.quote_in_text``, ``fields.grounded_value``). Anything else is dropped and counted.
* A suggestion is a ``suggested`` ``FieldValue`` with a ``catalog_reference`` (document and page or
  locator of the passage). Without a verified catalog source there is no suggestion.
* A value for a line item is suggested only from the catalog entry the item's own established
  attributes select (SUG-04): the entry must be identified by a designation (orifice, model,
  series, ...) the tender stated for that item, and it must not depend on a designation that is
  itself still ``vta``, ``vtc`` or ``not_specified``. Only that open designation itself (for
  example the orifice next to its ``VTA`` marker) may be suggested from such a passage.
* No match, an empty catalog or catalog passages that disagree produce no suggestion; the original
  value stays as it was.
* Commitment and price fields, and Yes/No or choice fields, are never suggested: nothing is
  accepted or answered on the Manufacturer's behalf.
* ``apply_suggestions`` only replaces ``not_specified``. An original ``VTA``/``VTC`` is kept and
  the suggestion is recorded next to it; extracted, profile and other values are never touched.

The model is reached through the injectable ``FieldExtractor``; Search through
``CatalogRetriever``. Document content, prompts and completions are never logged.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, NamedTuple, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.extraction.conflicts import Observation, detect_conflicts
from src.extraction.fields import (
    MAX_QUERY_CHARS,
    FieldExtractor,
    FieldGroup,
    FieldKey,
    LineItemSlots,
    ModelOutputError,
    ModelReply,
    asks_for_commitment,
    build_groups,
    grounded_value,
    grounding_failure,
    load_prompt,
    schema_keys,
)
from src.extraction.quotes import (
    designation_bound,
    is_number,
    names_text,
    normalise_text,
    quantity_in_table_row,
    quote_in_text,
    record_containing,
)
from src.ingestion.index import SEMANTIC_CONFIGURATION, Embedder
from src.shared.config import Settings
from src.shared.content_filter import ExcludedPassage, call_excluding
from src.shared.safe_logging import get_logger
from src.shared.schemas import (
    CatalogReference,
    ExpectedType,
    FieldDef,
    FieldSchema,
    FieldValue,
    RejectionReason,
    Status,
    TokenUsage,
)

PROMPT_PATH: Final = Path(__file__).resolve().parent.parent / "prompts" / "catalog_suggestion.md"
RETRIEVAL_TOP: Final = 4  # hits per field
MAX_CONTEXT_CHUNKS: Final = 12
CATALOG_SELECT: Final = ["id", "source_document", "page", "locator", "content"]
SUGGESTABLE: Final = frozenset({Status.NOT_SPECIFIED, Status.VTA, Status.VTC})
MARKER_STATUSES: Final = frozenset({Status.VTA, Status.VTC})
NOT_SUGGESTED_TYPES: Final = frozenset({ExpectedType.BOOLEAN, ExpectedType.CHOICE})
# Commercial terms are the Manufacturer's to decide; a catalog never supplies them.
_COMMERCIAL = re.compile(
    r"\b(?:payment|warrant\w*|incoterms?|deliver\w*|lead\s+time|validity|bank|penalt\w*"
    r"|liquidated|insurance|retention|bond|offer\w*|amount|schedule|milestone)\b",
    re.IGNORECASE,
)
_DURATION_UNIT = re.compile(r"(?:hours?|days?|weeks?|months?|years?)", re.IGNORECASE)
_NUMBER_WITH_UNIT = re.compile(r"\s*[-+]?\d+(?:[.,]\d+)?\s+\S")  # "3 inch": a quantity as text

log = get_logger("tra.suggestions.suggest")


# --- structured output (JSON Schema is generated from these models) -------------------------


class Identifier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str
    value: str


class Suggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str
    unit: str | None
    source_ref: str
    quote: str
    identified_by: list[Identifier] = Field(
        description=(
            "Required. For a line item: the identifying known_values (kind designation) the "
            "entry was selected by, copied from known_values; never empty. Empty only when "
            "line_item is null."
        )
    )


class SuggestionFieldResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str
    suggestions: list[Suggestion]


class SuggestionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[SuggestionFieldResult]


# --- retrieval ------------------------------------------------------------------------------


class CatalogRetriever(Protocol):
    """Hybrid search over ``catalog-chunks`` (hits hold the ``CATALOG_SELECT`` fields)."""

    async def search(self, *, text: str, vector: list[float], top: int) -> list[dict[str, Any]]: ...


class AzureCatalogRetriever:
    """Adapter over an async ``SearchClient`` bound to ``catalog-chunks`` (managed identity)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def search(self, *, text: str, vector: list[float], top: int) -> list[dict[str, Any]]:
        from azure.core.exceptions import HttpResponseError
        from azure.search.documents.models import VectorFilterMode, VectorizedQuery

        options = dict(
            search_text=text,
            vector_queries=[
                VectorizedQuery(vector=vector, k_nearest_neighbors=top, fields="vector")
            ],
            vector_filter_mode=VectorFilterMode.PRE_FILTER,
            select=CATALOG_SELECT,
            top=top,
        )
        try:
            results = await self._client.search(
                **options, query_type="semantic", semantic_configuration_name=SEMANTIC_CONFIGURATION
            )
            return [dict(item) async for item in results]
        except HttpResponseError as exc:
            if exc.status_code != 402:  # Free semantic ranker allowance exhausted.
                raise
        log.warning("suggest.semantic_quota_exhausted")
        results = await self._client.search(**options)
        return [dict(item) async for item in results]


@dataclass(frozen=True)
class CatalogChunk:
    ref: str
    document: str
    content: str
    page: int | None = None
    locator: str | None = None


def _usable(hit: Mapping[str, Any]) -> CatalogChunk | None:
    """A hit with text and a document plus page or locator; anything else cannot be cited."""
    document, content = hit.get("source_document"), hit.get("content")
    page, locator = hit.get("page"), hit.get("locator")
    if not (isinstance(document, str) and document.strip()):
        return None
    if not (isinstance(content, str) and content.strip()):
        return None
    page = page if isinstance(page, int) and not isinstance(page, bool) else None
    locator = locator if isinstance(locator, str) and locator.strip() else None
    if page is None and locator is None:
        return None
    return CatalogChunk("", document, content, page, locator)


def _query(field_def: FieldDef, known: Sequence[Mapping[str, str | None]]) -> str:
    facts = [" ".join(p for p in (k["value"], k["unit"]) if p) for k in known]
    return " ".join([field_def.label, *field_def.synonyms, *facts])[:MAX_QUERY_CHARS]


async def retrieve_catalog_context(
    group: FieldGroup,
    known: Sequence[Mapping[str, str | None]],
    *,
    catalog: CatalogRetriever,
    embedder: Embedder,
) -> tuple[list[CatalogChunk], int]:
    """Catalog passages for a group, and the embedding tokens used. Empty for an empty catalog."""
    queries = [_query(f, known) for f in group.fields]
    embedded = await embedder.embed(queries)
    if len(embedded.vectors) != len(queries):
        raise ValueError("Embedding count does not match query count")
    ranked = [
        await catalog.search(text=text, vector=vector, top=RETRIEVAL_TOP)
        for text, vector in zip(queries, embedded.vectors, strict=True)
    ]
    chunks: list[CatalogChunk] = []
    seen: set[str] = set()
    for rank in range(RETRIEVAL_TOP):
        for hits in ranked:
            if rank >= len(hits) or len(chunks) >= MAX_CONTEXT_CHUNKS:
                continue
            usable = _usable(hits[rank])
            identity = str(hits[rank].get("id"))
            if usable is None or identity in seen:
                continue
            seen.add(identity)
            chunks.append(replace(usable, ref=f"C{len(chunks) + 1}"))
    return chunks, embedded.input_tokens


def build_payload(
    group: FieldGroup, known: Sequence[Mapping[str, str | None]], chunks: Sequence[CatalogChunk]
) -> str:
    item = group.line_item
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
            "line_item": {"key": item.key, "label": item.label} if item else None,
            "known_values": list(known),
            "context": [
                {
                    "ref": c.ref,
                    "document": c.document,
                    "page": c.page,
                    "locator": c.locator,
                    "text": c.content,
                }
                for c in chunks
            ],
        },
        ensure_ascii=False,
    )


# --- verification and decision --------------------------------------------------------------


@dataclass(frozen=True)
class _Verified:
    chunk: CatalogChunk
    value: str
    unit: str | None
    quote: str


def _verify(
    finding: Suggestion, field_def: FieldDef, chunks: Mapping[str, CatalogChunk]
) -> _Verified | RejectionReason:
    chunk = chunks.get(finding.source_ref)
    if chunk is None:
        return RejectionReason.SOURCE_UNKNOWN
    if not quote_in_text(finding.quote, chunk.content):
        return RejectionReason.QUOTE_NOT_IN_CATALOG
    quote = finding.quote.strip()
    plain = grounded_value(field_def, finding.value, finding.unit, quote)
    grounded = plain
    if is_number(finding.value.strip()):
        # In a table row a number must be in the field's own column, whatever type the field was
        # inferred as; a row has no unit of its own, so it may come from the header of that column.
        number = finding.value.strip()
        unit = (finding.unit or "").strip() or field_def.unit_hint
        in_table = quantity_in_table_row(
            quote, chunk.content, field_def.label, field_def.synonyms, number, unit
        )
        if in_table is not None:
            grounded = (number, unit) if in_table else None
    if grounded is None:
        if plain is not None:
            return RejectionReason.VALUE_NOT_IN_QUOTE  # stated, but in another column
        return grounding_failure(field_def, finding.value, finding.unit, quote)
    value, unit = grounded
    if field_def.expected_type is ExpectedType.NUMBER and not is_number(value):
        return RejectionReason.TYPE_MISMATCH
    return _Verified(chunk, value, unit, quote)


def _is_quantity(field_def: FieldDef) -> bool:
    return field_def.expected_type is ExpectedType.NUMBER or bool(field_def.unit_hint)


def _is_designation(known: Mapping[str, str | None]) -> bool:
    """A known value of a designation field (orifice, model, series, ...), never a quantity.

    The kind comes from the template field (``_known_values``); a value that carries a unit or is
    a number is refused whatever the field says.
    """
    value = known.get("value") or ""
    return (
        known.get("kind") == "designation"
        and bool(value)
        and known.get("unit") is None
        and not is_number(value)
        and not _NUMBER_WITH_UNIT.match(value)
    )


def _entry_rejection(
    finding: Suggestion,
    verified: _Verified,
    target: FieldDef,
    known: Sequence[Mapping[str, str | None]],
    unresolved: Sequence[FieldDef],
) -> RejectionReason | None:
    """SUG-04: a line item's value comes only from the catalog entry its own attributes select.

    None when it does, else the reason code. The entry is the sentence or table row (with its
    header) that holds the quote. It must be identified by at least one designation (orifice,
    model, series, ...) that the tender established for this item: the model's claim has to equal
    the extracted value and be stated in the entry as that very attribute (``designation_bound``:
    the matching table column, the entry of that identifier in a run of entries, or not following
    another attribute's name), as a whole identifier. A claim that names a quantity (inlet size)
    is ignored: it neither selects an entry nor spoils the others. An entry that names another
    designation of the item that is still open (``vta``, ``vtc`` or ``not_specified``) is
    rejected, so no value that depends on an unresolved parameter is suggested; the open
    parameter itself (``target``) is exempt.
    """
    designations = {k["field_id"]: k for k in known if _is_designation(k)}
    quantities = {k["field_id"] for k in known if not _is_designation(k)}
    claimed = [
        i
        for i in finding.identified_by
        if i.field_id != target.field_id and i.field_id not in quantities
    ]
    if not claimed:
        return RejectionReason.NO_IDENTIFYING_CLAIM
    entry = record_containing(verified.quote, verified.chunk.content)
    if not entry:
        return RejectionReason.QUOTE_SPANS_ENTRIES
    for other in unresolved:
        core = re.sub(r"\([^)]*\)", " ", other.label)
        if any(names_text(entry, name) for name in (core, *other.synonyms)):
            return RejectionReason.ENTRY_NAMES_OPEN_DESIGNATION
    for i in claimed:
        established = designations.get(i.field_id)
        if (
            established is None
            or normalise_text(established["value"] or "").casefold()
            != normalise_text(i.value).casefold()
        ):
            return RejectionReason.DESIGNATION_NOT_ESTABLISHED
    for i in claimed:
        label = (designations[i.field_id]["label"]) or ""
        if not designation_bound(verified.quote, verified.chunk.content, label, i.value):
            return RejectionReason.DESIGNATION_NOT_BOUND
    return None


class Decision(NamedTuple):
    value: FieldValue | None  # the suggestion, if any
    reasons: list[RejectionReason]  # one per finding that was dropped
    ambiguous: bool  # verified catalog passages disagree: nothing is suggested


def decide(
    field_def: FieldDef,
    key: FieldKey,
    findings: Sequence[Suggestion],
    chunks: Mapping[str, CatalogChunk],
    known: Sequence[Mapping[str, str | None]] = (),
    unresolved: Sequence[FieldDef] = (),
) -> Decision:
    """The suggestion for one field and line item (or None), a reason code per dropped finding,
    and whether the catalog disagrees with itself.

    ``known`` are the item's extracted tender values and ``unresolved`` its other open fields;
    for a line item a suggestion also needs ``_entry_rejection`` to pass.
    """
    if not suggestable_field(field_def):  # also guards direct per-group calls
        return Decision(None, [RejectionReason.TYPE_MISMATCH] * len(findings), False)
    verified: list[_Verified] = []
    reasons: list[RejectionReason] = []
    for f in findings:
        checked = _verify(f, field_def, chunks)
        if isinstance(checked, RejectionReason):
            reasons.append(checked)
        elif key[1] is not None and (
            why := _entry_rejection(f, checked, field_def, known, unresolved)
        ):
            reasons.append(why)
        else:
            verified.append(checked)
    if not verified:
        return Decision(None, reasons, False)
    observations = [
        Observation(
            parameter=field_def.field_id,
            label=field_def.label,
            value=v.value,
            unit=v.unit,
            source_document=v.chunk.document,
            line_item_key=key[1],
            page=v.chunk.page,
            locator=v.chunk.locator,
            quote=v.quote,
        )
        for v in verified
    ]
    if detect_conflicts(observations):  # catalog passages disagree: never pick one silently
        conflict = [RejectionReason.CATALOG_CONFLICT] * len(verified)
        return Decision(None, [*reasons, *conflict], True)
    first = min(
        verified, key=lambda v: (v.chunk.document, v.chunk.page or 0, v.chunk.locator or "")
    )
    notes = ["Suggested from the Manufacturer catalog; not stated in the tender package."]
    if len(verified) > 1:
        notes.append(f"Stated in {len(verified)} catalog places.")
    value = FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        value=first.value,
        unit=first.unit,
        status=Status.SUGGESTED,
        catalog_reference=CatalogReference(
            document=first.chunk.document, page=first.chunk.page, locator=first.chunk.locator
        ),
        notes=" ".join(notes),
        rejected_reasons=reasons,
    )
    return Decision(value, reasons, False)


# --- eligibility ----------------------------------------------------------------------------


def _index_values(values: Sequence[FieldValue]) -> dict[FieldKey, FieldValue]:
    current: dict[FieldKey, FieldValue] = {}
    for v in values:
        key = (v.field_id, v.line_item_key)
        if key in current:
            raise ValueError("duplicate value for one field slot")
        current[key] = v
    return current


def suggestable_field(field_def: FieldDef) -> bool:
    """A field a catalog may fill: not a Yes/No or choice answer, commitment, price or term."""
    text = " ".join([field_def.label, *field_def.synonyms])
    return not (
        field_def.expected_type in NOT_SUGGESTED_TYPES
        or asks_for_commitment(field_def)
        or _COMMERCIAL.search(text)
        or _DURATION_UNIT.fullmatch((field_def.unit_hint or "").strip())
    )


def eligible_keys(
    schema: FieldSchema,
    values: Sequence[FieldValue],
    line_item_slots: LineItemSlots | None = None,
) -> set[FieldKey]:
    """Slots a catalog value may be proposed for: still open, and not a commitment or answer."""
    by_id = {f.field_id: f for f in schema.fields}
    current = _index_values(values)
    return {
        key
        for key in schema_keys(schema, line_item_slots)
        if (v := current.get(key)) is not None
        and v.status in SUGGESTABLE
        and suggestable_field(by_id[key[0]])
    }


def _known_values(
    group: FieldGroup, schema: FieldSchema, current: Mapping[FieldKey, FieldValue]
) -> list[dict[str, str | None]]:
    """Extracted tender values of the group's line item; they only help pick the catalog entry."""
    if group.line_item is None:
        return []
    known: list[dict[str, str | None]] = []
    for f in schema.fields:
        v = current.get((f.field_id, group.line_item.key))
        if f.per_line_item and v is not None and v.status is Status.EXTRACTED and v.value:
            kind = "quantity" if _is_quantity(f) or v.unit else "designation"
            known.append(
                {
                    "field_id": f.field_id,
                    "label": f.label,
                    "value": v.value,
                    "unit": v.unit,
                    "kind": kind,
                }
            )
    return known


def _open_designations(
    group: FieldGroup, schema: FieldSchema, current: Mapping[FieldKey, FieldValue]
) -> list[FieldDef]:
    """Every designation field of the group's whole line item the tender did not establish.

    Taken from the full schema and current values, not from the batch being asked about, so an
    open designation in another section or batch is still seen. Do not assume that a
    designation outside the writable slots is irrelevant: it may already be prefilled.
    """
    if group.line_item is None:
        return []
    return [
        f
        for f in schema.fields
        if f.per_line_item
        and not _is_quantity(f)
        and not (
            (v := current.get((f.field_id, group.line_item.key))) is not None
            and v.status is Status.EXTRACTED
        )
    ]


# --- activity bodies ------------------------------------------------------------------------


@dataclass
class SuggestionOutcome:
    suggestions: list[FieldValue] = field(default_factory=list)
    token_usage: list[TokenUsage] = field(default_factory=list)
    rejected_findings: int = 0  # proposed by the model but not verifiable; dropped
    ambiguous: int = 0  # catalog passages disagreed; no suggestion
    ignored_results: int = 0  # for fields that were not requested
    excluded: list[ExcludedPassage] = field(default_factory=list)  # rejected by the content filter
    # Reason code of every dropped finding per slot, whether or not the slot got a suggestion.
    reasons: dict[FieldKey, list[RejectionReason]] = field(default_factory=dict)
    # Open line-item slots with no suggestion and no dropped finding, whose item has no
    # established designation to look the catalog up by (not a rejection; never counted as one).
    no_basis: set[FieldKey] = field(default_factory=set)
    duration_seconds: float = 0.0

    def merge(self, other: SuggestionOutcome) -> None:
        self.suggestions.extend(other.suggestions)
        self.token_usage.extend(other.token_usage)
        self.rejected_findings += other.rejected_findings
        self.ambiguous += other.ambiguous
        self.ignored_results += other.ignored_results
        self.excluded.extend(p for p in other.excluded if p not in self.excluded)
        for key, codes in other.reasons.items():
            self.reasons.setdefault(key, []).extend(codes)
        self.no_basis |= other.no_basis
        self.duration_seconds += other.duration_seconds

    def rejection_counts(self) -> dict[str, int]:
        """Dropped findings per reason code (counts only)."""
        counts = Counter(r.value for codes in self.reasons.values() for r in codes)
        return dict(sorted(counts.items()))


def _mark_no_basis(
    outcome: SuggestionOutcome,
    group: FieldGroup,
    known: Sequence[Mapping[str, str | None]],
    unresolved: Sequence[FieldDef] | None,
) -> None:
    """Flag open line-item slots that got neither a suggestion nor a reason code.

    The catalog is looked up through the item's established designation (SUG-04). Without one,
    or while another designation of the item is still open, there is nothing to select an entry
    by, and the reviewer is told so instead of seeing an unexplained ``not_specified``.
    """
    if group.line_item is None:
        return
    pool = [g for g in group.fields if not _is_quantity(g)] if unresolved is None else unresolved
    identified = any(_is_designation(k) for k in known)
    made = {(s.field_id, s.line_item_key) for s in outcome.suggestions}
    for f in group.fields:
        key = group.key(f)
        if key in made or key in outcome.reasons:
            continue
        if not identified or any(g.field_id != f.field_id for g in pool):
            outcome.no_basis.add(key)


async def suggest_group(
    group: FieldGroup,
    known: Sequence[Mapping[str, str | None]],
    *,
    catalog: CatalogRetriever,
    embedder: Embedder,
    model: FieldExtractor,
    settings: Settings,
    unresolved: Sequence[FieldDef] | None = None,
) -> SuggestionOutcome:
    """Suggestions for one group; safe to re-run (activity body).

    ``unresolved`` are the line item's designation fields that are not established (all of them,
    not only this group's); by default the group's own open designations.

    Raises ``ModelOutputError`` on invalid model output so the activity is retried.
    """
    outcome = await _suggest_group(
        group,
        known,
        catalog=catalog,
        embedder=embedder,
        model=model,
        settings=settings,
        unresolved=unresolved,
    )
    usable = replace(group, fields=tuple(f for f in group.fields if suggestable_field(f)))
    _mark_no_basis(outcome, usable, known, unresolved)
    return outcome


async def _suggest_group(
    group: FieldGroup,
    known: Sequence[Mapping[str, str | None]],
    *,
    catalog: CatalogRetriever,
    embedder: Embedder,
    model: FieldExtractor,
    settings: Settings,
    unresolved: Sequence[FieldDef] | None = None,
) -> SuggestionOutcome:
    started = time.monotonic()
    outcome = SuggestionOutcome()
    group = replace(group, fields=tuple(f for f in group.fields if suggestable_field(f)))
    if not group.fields:
        return outcome
    chunks, embedding_tokens = await retrieve_catalog_context(
        group, known, catalog=catalog, embedder=embedder
    )
    if embedding_tokens:
        outcome.token_usage.append(
            TokenUsage(
                deployment=settings.embeddings_deployment,
                input_tokens=embedding_tokens,
                output_tokens=0,
            )
        )
    if not chunks:  # empty catalog or no passage: nothing to propose, no model call
        outcome.duration_seconds = time.monotonic() - started
        return outcome

    prompt = load_prompt(PROMPT_PATH)

    async def call(batch: Sequence[CatalogChunk]) -> ModelReply:
        reply = await model.complete(
            instructions=prompt.text, payload=build_payload(group, known, batch)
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
    rejected_refs = {c.ref for c in run.excluded}
    outcome.excluded = [
        ExcludedPassage(c.document, c.page, c.locator, catalog=True) for c in run.excluded
    ]
    findings: dict[str, list[Suggestion]] = {f.field_id: [] for f in group.fields}
    for reply in run.results:
        try:
            parsed = SuggestionResult.model_validate_json(reply.text)
        except ValidationError:
            raise ModelOutputError("Model output did not match the schema") from None
        if not set(findings) <= {r.field_id for r in parsed.results}:
            raise ModelOutputError("Model output omitted requested fields")
        for result in parsed.results:
            if result.field_id in findings:
                findings[result.field_id].extend(result.suggestions)
            else:
                outcome.ignored_results += 1

    by_ref = {c.ref: c for c in chunks if c.ref not in rejected_refs}
    pool = [g for g in group.fields if not _is_quantity(g)] if unresolved is None else unresolved
    for f in group.fields:
        open_designations = [g for g in pool if g.field_id != f.field_id]
        key = group.key(f)
        suggestion, reasons, ambiguous = decide(
            f, key, findings[f.field_id], by_ref, known, open_designations
        )
        outcome.rejected_findings += sum(r is not RejectionReason.CATALOG_CONFLICT for r in reasons)
        outcome.ambiguous += int(ambiguous)
        if reasons:
            outcome.reasons[key] = list(reasons)
        if suggestion is not None:
            outcome.suggestions.append(suggestion)
    outcome.duration_seconds = time.monotonic() - started
    log.info(
        "suggest.group_done",
        count=len(group.fields),
        input_tokens=sum(u.input_tokens for u in outcome.token_usage),
        duration_ms=int(outcome.duration_seconds * 1000),
    )
    return outcome


async def suggest_fields(
    schema: FieldSchema,
    values: Sequence[FieldValue],
    *,
    catalog: CatalogRetriever,
    embedder: Embedder,
    model: FieldExtractor,
    settings: Settings,
    line_item_slots: LineItemSlots | None = None,
) -> SuggestionOutcome:
    """Catalog suggestions for the open fields of one template, in schema order.

    ``values`` are the field values determined so far (extraction, then profile). Only slots that
    are ``vta``, ``vtc`` or ``not_specified`` are looked at; the values themselves are not changed
    (see ``apply_suggestions``).
    """
    eligible = eligible_keys(schema, values, line_item_slots)
    current = _index_values(values)
    wanted = schema_keys(schema, line_item_slots)
    slots = set(wanted)
    outcome = SuggestionOutcome()
    for group in build_groups(schema, slots - eligible, line_item_slots=line_item_slots):
        outcome.merge(
            await suggest_group(
                group,
                _known_values(group, schema, current),
                catalog=catalog,
                embedder=embedder,
                model=model,
                settings=settings,
                unresolved=_open_designations(group, schema, current),
            )
        )
    produced = {(s.field_id, s.line_item_key): s for s in outcome.suggestions}
    outcome.suggestions = [produced[key] for key in wanted if key in produced]
    return outcome


def record_rejections(
    values: Sequence[FieldValue],
    reasons: Mapping[FieldKey, Sequence[RejectionReason]],
    no_basis: Collection[FieldKey] = (),
) -> list[FieldValue]:
    """``values`` with the reason code of every dropped catalog finding added to their slot.

    Codes only: they show on the slot even when no suggestion was made, so a value the catalog
    could not provide is explained next to the tender value, ``VTA``/``VTC`` marker or
    ``not_specified`` it leaves unchanged. ``no_basis`` slots get ``no_basis_to_look_up``.
    """
    recorded: list[FieldValue] = []
    for v in values:
        key = (v.field_id, v.line_item_key)
        codes = [*reasons.get(key, ())]
        if key in no_basis and RejectionReason.NO_BASIS_TO_LOOK_UP not in v.rejected_reasons:
            codes.append(RejectionReason.NO_BASIS_TO_LOOK_UP)
        recorded.append(
            v.model_copy(update={"rejected_reasons": [*v.rejected_reasons, *codes]}) if codes else v
        )
    return recorded


def apply_suggestions(
    values: Sequence[FieldValue], suggestions: Sequence[FieldValue]
) -> list[FieldValue]:
    """Merge suggestions into field values without losing anything the tender or template said.

    * ``not_specified`` becomes the ``suggested`` value.
    * ``vta``/``vtc`` stays exactly as it is; the suggestion is recorded in its notes.
    * Any other status (extracted, profile, conflict, ...) is never replaced.

    A suggestion without a catalog reference is refused.
    """
    offered: dict[FieldKey, FieldValue] = {}
    for s in suggestions:
        if s.status is not Status.SUGGESTED or s.catalog_reference is None:
            raise ValueError("only suggested values with a catalog reference can be applied")
        offered[(s.field_id, s.line_item_key)] = s
    merged: list[FieldValue] = []
    for v in values:
        offer = offered.get((v.field_id, v.line_item_key))
        if offer is None or v.status is Status.SUGGESTED:
            merged.append(v)
        elif v.status is Status.NOT_SPECIFIED:
            notes = " ".join(p for p in (v.notes, offer.notes) if p)
            merged.append(offer.model_copy(update={"notes": notes or None}))
        elif v.status in MARKER_STATUSES:
            ref = offer.catalog_reference
            assert ref is not None  # validated above
            shown = " ".join(p for p in (offer.value, offer.unit) if p)
            note = (
                f"Catalog suggestion (not applied; {v.status.value.upper()} marker kept): "
                f"{shown} ({ref.display()})."
            )
            if note in (v.notes or ""):  # already applied: keep re-runs idempotent
                merged.append(v)
            else:
                merged.append(
                    v.model_copy(update={"notes": " ".join(p for p in (v.notes, note) if p)})
                )
        else:
            merged.append(v)
    return merged
