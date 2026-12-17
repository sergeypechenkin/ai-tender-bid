"""Contractor form answering (RSP-01): one sourced answer for every form slot.

Inputs are the EXT-01 values for a parsed template, optional catalog suggestions (plain
``FieldValue`` of status ``suggested``, so this works with or without them), the COM-01 tender
summary and drafts, and the Manufacturer profile. Every slot of the schema ends up with exactly
one ``FieldValue`` whose status is decided here, in code:

* A slot that already has a determined status (``extracted``, ``vta``, ``vtc``, ``conflict``,
  ``profile``, ``suggested``) is kept unchanged; an original template marker is never replaced.
* Yes/No questions asking the Manufacturer to accept or commit, and offered prices, are never
  answered: they become ``manufacturer_decision`` with a labelled draft that shows the tender
  term and the Manufacturer's standard position. Nothing is accepted on its behalf.
* Deviation and alternative rows come only from COM-01 drafts (``deviations.py``).
* Other open slots may be resolved from the tender summary or the profile. The model only
  *points* to a summary item or a profile attribute; the value, its source and its status are
  decided in code. A summary value is used only if it occurs in that item's quote (verified by
  COM-01 against the document), otherwise the slot stays ``not_specified``. Profile data never
  overrides package data; an unknown profile value stays ``[TBD]`` as ``manufacturer_decision``.
* Everything else is ``not_specified``. Missing information is a valid result.

Document content, quotes and completions are never logged.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic import BaseModel, ConfigDict, ValidationError

from src.commercial.model import StructuredModel, load_prompt
from src.extraction.fields import (
    FieldKey,
    Finding,
    ModelOutputError,
    grounded_value,
    is_commitment,
    schema_keys,
)
from src.response.deviations import is_deviation_field, place_drafts
from src.shared.config import Settings
from src.shared.profile import PROFILE_ATTRIBUTES, profile_field_value
from src.shared.safe_logging import get_logger
from src.shared.schemas import (
    TBD,
    Conflict,
    DraftDeviation,
    ExpectedType,
    FieldDef,
    FieldSchema,
    FieldValue,
    ManufacturerProfile,
    Status,
    SummaryItem,
    TenderSummary,
    TokenUsage,
)

PROMPT_NAME: Final = "form_answering"
BATCH_SIZE: Final = 25
DRAFT_HEADING: Final = (
    "DRAFT - Manufacturer decision required; nothing is accepted or declined on its behalf."
)
_CERT_TOKEN = re.compile(r"\b[A-Z]{2,}[ -]?\d{2,}(?:[.:/-]\d+)*")

log = get_logger("tra.response.answers")


# --- structured output (JSON Schema is generated from these models) --------------------------


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str
    line_item_key: str | None
    summary_id: str | None
    value: str | None
    unit: str | None
    profile_attribute: str | None


class Proposals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposals: list[Proposal]


# --- result types ----------------------------------------------------------------------------


@dataclass(frozen=True)
class AnswerIssue:
    code: str  # "proposal_rejected" | "drafts_not_placed"
    message: str


@dataclass
class FormAnswers:
    values: list[FieldValue]  # one per schema slot, in schema order
    token_usage: list[TokenUsage] = field(default_factory=list)
    issues: list[AnswerIssue] = field(default_factory=list)


@dataclass(frozen=True)
class _Source:
    item: SummaryItem
    usable_as_value: bool  # guarantees and liquidated damages are only ever context


def _sources(summary: TenderSummary) -> dict[str, _Source]:
    entries: list[tuple[SummaryItem, bool]] = [(i, True) for i in summary.key_dates]
    for single in (summary.validity, summary.incoterms, summary.delivery):
        if single is not None:
            entries.append((single, True))
    entries += [(i, True) for i in (*summary.tc_highlights, *summary.sdrl_items)]
    entries += [(i, False) for i in (*summary.guarantees, *summary.liquidated_damages)]
    return {f"S{n}": _Source(item, ok) for n, (item, ok) in enumerate(entries, 1)}


def _is_choice(field_def: FieldDef) -> bool:
    return field_def.expected_type in (ExpectedType.CHOICE, ExpectedType.BOOLEAN)


def _where(page: int | None, locator: str | None) -> str:
    bits = ([f"page {page}"] if page is not None else []) + ([locator] if locator else [])
    return ", ".join(bits)


def _not_specified(key: FieldKey, notes: str | None = None) -> FieldValue:
    return FieldValue(
        field_id=key[0], line_item_key=key[1], status=Status.NOT_SPECIFIED, notes=notes
    )


# --- model pointing step ---------------------------------------------------------------------


async def _propose(
    model: StructuredModel,
    settings: Settings,
    open_fields: Sequence[tuple[FieldDef, bool]],
    sources: Mapping[str, _Source],
    conflicts: Mapping[str, Conflict],
) -> tuple[dict[FieldKey, Proposal], list[TokenUsage]]:
    prompt = load_prompt(PROMPT_NAME)
    items = [
        {"id": sid, "label": s.item.label, "text": s.item.text, "quote": s.item.quote}
        for sid, s in sources.items()
    ]
    conflict_list = [{"id": cid, "label": c.label} for cid, c in conflicts.items()]
    proposals: dict[FieldKey, Proposal] = {}
    input_tokens = output_tokens = 0
    for start in range(0, len(open_fields), BATCH_SIZE):
        batch = open_fields[start : start + BATCH_SIZE]
        payload = json.dumps(
            {
                "fields": [
                    {
                        "field_id": f.field_id,
                        "line_item_key": None,
                        "label": f.label,
                        "expected_type": f.expected_type.value,
                        "unit_hint": f.unit_hint,
                        "commitment": commitment,
                    }
                    for f, commitment in batch
                ],
                "summary_items": items,
                "summary_conflicts": conflict_list,
                "profile_attributes": sorted(PROFILE_ATTRIBUTES),
            },
            ensure_ascii=False,
        )
        response = await model.generate(
            system=prompt.text,
            user=payload,
            schema_name="Proposals",
            schema=Proposals.model_json_schema(),
        )
        input_tokens += response.input_tokens
        output_tokens += response.output_tokens
        try:
            parsed = Proposals.model_validate_json(response.content)
        except ValidationError:
            raise ModelOutputError("Model output did not match the schema") from None
        wanted = {f.field_id for f, _ in batch}
        for proposal in parsed.proposals:
            key = (proposal.field_id, None)
            if proposal.field_id in wanted and proposal.line_item_key is None:
                proposals.setdefault(key, proposal)
    usage = []
    if open_fields:
        usage.append(
            TokenUsage(
                deployment=settings.reasoning_deployment,
                prompt_version=prompt.version,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        )
    return proposals, usage


# --- code-decided answers ----------------------------------------------------------------------


def _from_conflict(key: FieldKey, conflict: Conflict) -> FieldValue:
    note = "Tender documents disagree; reported, not resolved."
    if conflict.recommendation:
        note += f" {conflict.recommendation}"
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        status=Status.CONFLICT,
        candidates=list(conflict.candidates),
        notes=note,
    )


def _from_summary(
    fd: FieldDef, key: FieldKey, proposal: Proposal, source: _Source
) -> FieldValue | None:
    item = source.item
    if not source.usable_as_value or not item.quote:
        return None
    finding = Finding(
        outcome="extracted",
        value=proposal.value,
        unit=proposal.unit,
        source_ref=proposal.summary_id or "",
        quote=item.quote,
    )
    grounded = grounded_value(fd, finding, item.quote)
    if grounded is None:
        return None
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        value=grounded[0],
        unit=grounded[1],
        status=Status.EXTRACTED,
        source_document=item.source_document,
        page=item.page,
        locator=item.locator,
        quote=item.quote,
        quote_verified=True,  # verified against the document by the tender summary (COM-01)
        notes="Taken from the tender summary item.",
    )


def _squash(text: str) -> str:
    return re.sub(r"[\s-]+", "", text).casefold()


def _certification(profile: ManufacturerProfile, fd: FieldDef, key: FieldKey) -> FieldValue | None:
    """Yes only when every standard named in the question is listed in the profile."""
    certs = profile.quality_certifications
    if any(c == TBD for c in certs):
        return profile_field_value(profile, "quality_certifications", fd.field_id, key[1])
    wanted = [_squash(t) for t in _CERT_TOKEN.findall(fd.label)]
    listed = [_squash(c) for c in certs]
    if not wanted or not all(any(w in c for c in listed) for w in wanted):
        return None
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        value="Yes",
        status=Status.PROFILE,
        profile_reference="manufacturer_profile.quality_certifications",
        notes="Listed in the Manufacturer profile.",
    )


def _from_profile(
    profile: ManufacturerProfile, fd: FieldDef, key: FieldKey, attribute: str | None
) -> FieldValue | None:
    if attribute not in PROFILE_ATTRIBUTES:
        return None
    if _is_choice(fd):
        return _certification(profile, fd, key) if attribute == "quality_certifications" else None
    return profile_field_value(profile, attribute, fd.field_id, key[1])


def _standard_position(profile: ManufacturerProfile, attribute: str | None) -> str | None:
    if attribute not in PROFILE_ATTRIBUTES:
        return None
    raw = getattr(profile, str(attribute))
    items = raw if isinstance(raw, list) else [raw]
    if any(i == TBD for i in items):
        return None
    return f"{attribute} = {'; '.join(str(i) for i in items)}"


def _commitment_draft(
    fd: FieldDef,
    key: FieldKey,
    existing: FieldValue | None,
    context: SummaryItem | None,
    standard: str | None,
) -> FieldValue:
    parts = [DRAFT_HEADING]
    if context is not None:
        parts.append(
            f"Tender: {context.text} ({context.source_document}, "
            f"{_where(context.page, context.locator)})."
        )
    if standard:
        parts.append(f"Manufacturer standard position: {standard}.")
    draft = " ".join(parts)
    origin = context or existing
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        # A choice cell never gets a Yes/No; the draft goes where the writer puts comments.
        value=draft if _is_choice(fd) else None,
        status=Status.MANUFACTURER_DECISION,
        source_document=origin.source_document if origin else None,
        page=origin.page if origin else None,
        locator=origin.locator if origin else None,
        quote=origin.quote if origin else None,
        quote_verified=bool(origin and origin.quote),
        notes=draft,
    )


# --- entry point -------------------------------------------------------------------------------


def _index(
    values: Sequence[FieldValue], keys: set[FieldKey], what: str
) -> dict[FieldKey, FieldValue]:
    indexed: dict[FieldKey, FieldValue] = {}
    for v in values:
        key = (v.field_id, v.line_item_key)
        if key not in keys:
            raise ValueError(f"{what} value for unknown slot: {key}")
        if key in indexed:
            raise ValueError(f"duplicate {what} value for slot: {key}")
        indexed[key] = v
    return indexed


def _open(existing: FieldValue | None) -> bool:
    """A slot still to answer: nothing determined yet, or a decision without any answer."""
    return (
        existing is None
        or existing.status is Status.NOT_SPECIFIED
        or (existing.status is Status.MANUFACTURER_DECISION and existing.value is None)
    )


async def answer_form(
    *,
    schema: FieldSchema,
    values: Sequence[FieldValue],
    summary: TenderSummary,
    drafts: Sequence[DraftDeviation],
    profile: ManufacturerProfile | None,
    model: StructuredModel,
    settings: Settings,
    suggestions: Sequence[FieldValue] = (),
    row_headers: Mapping[str, Sequence[str]] | None = None,
) -> FormAnswers:
    """One ``FieldValue`` per slot of ``schema``, in schema order (activity body)."""
    started = time.monotonic()
    profile = profile or ManufacturerProfile.tbd()
    slots = schema_keys(schema)
    keys = set(slots)
    defs = {f.field_id: f for f in schema.fields}
    existing = _index(values, keys, "extracted")
    suggested = {
        k: v
        for k, v in _index(suggestions, keys, "suggestion").items()
        if v.status is Status.SUGGESTED
    }
    sources = _sources(summary)
    conflicts = {f"C{n}": c for n, c in enumerate(summary.conflicts, 1)}
    result = FormAnswers(values=[])
    resolved: dict[FieldKey, FieldValue] = {}

    deviation_fields = [
        defs[k[0]]
        for k in slots
        if is_deviation_field(defs[k[0]])
        and not defs[k[0]].per_line_item
        and _open(existing.get(k))
    ]
    if deviation_fields:
        placement = place_drafts(deviation_fields, drafts, row_headers)
        resolved.update({(fid, None): v for fid, v in placement.values.items()})
        unplaced = placement.unplaced
    else:
        unplaced = list(drafts)
    if unplaced:
        result.issues.append(
            AnswerIssue(
                "drafts_not_placed",
                f"{len(unplaced)} draft deviation(s) have no place in this form; "
                "they remain in the tender summary for the Manufacturer.",
            )
        )

    pending: list[FieldKey] = []
    for key in slots:
        if key in resolved:
            continue
        fd = defs[key[0]]
        current = existing.get(key)
        if not _open(current):
            assert current is not None
            resolved[key] = current
        elif (
            current is not None
            and current.status is Status.MANUFACTURER_DECISION
            and not is_commitment(fd)
        ):
            resolved[key] = current
        elif not is_commitment(fd) and key in suggested:
            resolved[key] = suggested[key]
        else:
            pending.append(key)

    to_ask = [(defs[k[0]], is_commitment(defs[k[0]])) for k in pending if k[1] is None]
    proposals, usage = await _propose(model, settings, to_ask, sources, conflicts)
    result.token_usage = usage

    rejected = 0
    for key in pending:
        fd, current, proposal = defs[key[0]], existing.get(key), proposals.get(key)
        if is_commitment(fd):
            source = sources.get(proposal.summary_id or "") if proposal else None
            standard = _standard_position(profile, proposal.profile_attribute) if proposal else None
            resolved[key] = _commitment_draft(
                fd, key, current, source.item if source else None, standard
            )
            continue
        answer: FieldValue | None = None
        if proposal is not None:
            conflict = conflicts.get(proposal.summary_id or "")
            source = sources.get(proposal.summary_id or "")
            if conflict is not None:
                answer = _from_conflict(key, conflict)
            elif source is not None:
                answer = _from_summary(fd, key, proposal, source)
                rejected += answer is None
            if answer is None:
                answer = _from_profile(profile, fd, key, proposal.profile_attribute)
        resolved[key] = answer or _not_specified(key, current.notes if current else None)

    if rejected:
        result.issues.append(
            AnswerIssue(
                "proposal_rejected",
                f"{rejected} model proposal(s) could not be verified against their source "
                "and were not used.",
            )
        )
    result.values = [resolved[key] for key in slots]
    log.info(
        "response.form_answered",
        count=len(slots),
        input_tokens=sum(u.input_tokens for u in usage),
        output_tokens=sum(u.output_tokens for u in usage),
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    return result
