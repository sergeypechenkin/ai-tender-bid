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
  overrides package data and wins over a catalog suggestion (a suggestion is used only when the
  profile has no value for the field); an unknown profile value stays ``[TBD]`` as
  ``manufacturer_decision`` unless a suggestion exists.
* Everything else is ``not_specified``. Missing information is a valid result.

Document content, quotes and completions are never logged.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic import BaseModel, ConfigDict, ValidationError

from src.commercial.model import StructuredModel, load_prompt
from src.extraction.fields import (
    FieldKey,
    LineItemSlots,
    ModelOutputError,
    asks_for_commitment,
    grounded_value,
    schema_keys,
)
from src.extraction.roles import (
    is_contractor_party_field,
    is_manufacturer_signature,
    manufacturer_party_field,
    profile_attributes_for,
    repeats_prompt,
    role_failure,
    signature_decision,
)
from src.response.deviations import is_deviation_field, place_drafts
from src.shared.config import Settings
from src.shared.content_filter import ExcludedPassage, call_excluding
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
    RejectionReason,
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
_CERT_TOKEN = re.compile(r"\b[A-Z]{2,}[ -]?\d+[A-Z]?(?:[ .:/-]\d+[A-Za-z]?)*")
_HOLDS = re.compile(r"\b(?:holds?|possess(?:es)?)\b", re.IGNORECASE)
_NOT_HOLDING = re.compile(
    r"\b(?:not|never|without|suspend\w*|withdraw\w*|revok\w*|expir\w*|laps\w*|fail\w*|lost|been)\b",
    re.IGNORECASE,
)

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
    excluded: list[ExcludedPassage] = field(default_factory=list)  # rejected by the content filter


@dataclass(frozen=True)
class _Source:
    item: SummaryItem
    usable_as_value: bool  # guarantees and liquidated damages are only ever context
    conflict: Conflict | None = None  # the item is one of the candidates of a known conflict


def _norm(text: str | None) -> str:
    return " ".join((text or "").split())


def _sources(summary: TenderSummary) -> dict[str, _Source]:
    entries: list[tuple[SummaryItem, bool]] = [(i, True) for i in summary.key_dates]
    for single in (summary.validity, summary.incoterms, summary.delivery):
        if single is not None:
            entries.append((single, True))
    entries += [(i, True) for i in (*summary.tc_highlights, *summary.sdrl_items)]
    entries += [(i, False) for i in (*summary.guarantees, *summary.liquidated_damages)]
    # COM-01 keeps conflicting list items next to their conflict; such an item is never an answer.
    conflicted = {
        (c.source_document, _norm(c.quote)): conflict
        for conflict in summary.conflicts
        for c in conflict.candidates
        if c.quote
    }
    return {
        f"S{n}": _Source(item, ok, conflicted.get((item.source_document, _norm(item.quote))))
        for n, (item, ok) in enumerate(entries, 1)
    }


def _is_choice(field_def: FieldDef) -> bool:
    return field_def.expected_type in (ExpectedType.CHOICE, ExpectedType.BOOLEAN)


_OFFERED = re.compile(r"\b(?:offered|proposed|quoted|bid)\b", re.IGNORECASE)
_DOCX_LOCATION = re.compile(r"table\d+/row\d+/col")


def needs_decision(field_def: FieldDef) -> bool:
    """A commitment (EXT-01 rule) or a field asking for what the Manufacturer offers."""
    return asks_for_commitment(field_def) or bool(_OFFERED.search(field_def.label))


def _where(page: int | None, locator: str | None) -> str:
    bits = ([f"page {page}"] if page is not None else []) + ([locator] if locator else [])
    return ", ".join(bits)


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


def _with_reasons(answer: FieldValue, current: FieldValue | None) -> FieldValue:
    """``answer`` plus the dropped-finding reason codes of the slot it replaces, so a profile,
    summary or conflict answer still explains a rejected catalog suggestion. A code the answer
    already carries (a catalog suggestion holds its own) is not added twice."""
    if current is None or not current.rejected_reasons:
        return answer
    missing = Counter(current.rejected_reasons) - Counter(answer.rejected_reasons)
    if not missing:
        return answer
    return answer.model_copy(
        update={"rejected_reasons": [*answer.rejected_reasons, *missing.elements()]}
    )


# --- model pointing step ---------------------------------------------------------------------


def _rank(proposal: Proposal) -> int:
    if proposal.summary_id:
        return 2
    return int(bool(proposal.profile_attribute or proposal.value))


async def _propose(
    model: StructuredModel,
    settings: Settings,
    open_fields: Sequence[tuple[FieldDef, bool]],
    sources: Mapping[str, _Source],
    conflicts: Mapping[str, Conflict],
) -> tuple[dict[FieldKey, Proposal], list[TokenUsage], dict[str, ExcludedPassage]]:
    """Proposals per field, token usage, and the summary items the content filter rejected."""
    prompt = load_prompt(PROMPT_NAME)
    conflict_list = [{"id": cid, "label": c.label} for cid, c in conflicts.items()]
    proposals: dict[FieldKey, Proposal] = {}
    excluded: dict[str, ExcludedPassage] = {}
    input_tokens = output_tokens = 0
    for start in range(0, len(open_fields), BATCH_SIZE):
        batch = open_fields[start : start + BATCH_SIZE]

        async def call(ids: Sequence[str], batch: Sequence[tuple[FieldDef, bool]] = batch) -> str:
            nonlocal input_tokens, output_tokens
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
                    "summary_items": [
                        {
                            "id": sid,
                            "label": sources[sid].item.label,
                            "text": sources[sid].item.text,
                            "quote": sources[sid].item.quote,
                        }
                        for sid in ids
                    ],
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
            return response.content

        run = await call_excluding(
            [sid for sid in sources if sid not in excluded],
            call,
            max_calls=settings.content_filter_max_calls,
        )
        for sid in run.excluded:
            item = sources[sid].item
            excluded[sid] = ExcludedPassage(item.source_document, item.page, item.locator)
        wanted = {f.field_id for f, _ in batch}
        for content in run.results:
            try:
                parsed = Proposals.model_validate_json(content)
            except ValidationError:
                raise ModelOutputError("Model output did not match the schema") from None
            for proposal in parsed.proposals:
                key = (proposal.field_id, None)
                if proposal.field_id in wanted and proposal.line_item_key is None:
                    kept = proposals.get(key)
                    # Replies of separate requests: a tender pointer beats a profile or value
                    # one, which beats an empty proposal; otherwise the first stays.
                    if kept is None or _rank(proposal) > _rank(kept):
                        proposals[key] = proposal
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
    return proposals, usage, excluded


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
    # Yes/No answers are EXT-01's: polarity and subject cannot be verified from a summary item.
    if _is_choice(fd) or not source.usable_as_value or not item.quote:
        return None
    grounded = grounded_value(fd, proposal.value, proposal.unit, item.quote)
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


def _covers(listed: str, wanted: str) -> bool:
    """The listed designation is the wanted one, optionally followed by a year (ISO 9001:2015)."""
    if not listed.startswith(wanted):
        return False
    rest = listed[len(wanted) :]
    return not rest or rest[0] == ":"


def _certification(profile: ManufacturerProfile, fd: FieldDef, key: FieldKey) -> FieldValue | None:
    """Yes only for a question that asks whether the Manufacturer holds every named standard."""
    certs = profile.quality_certifications
    if any(c == TBD for c in certs):
        return profile_field_value(profile, "quality_certifications", fd.field_id, key[1])
    if not _HOLDS.search(fd.label) or _NOT_HOLDING.search(fd.label):
        return None
    wanted = [_squash(t) for t in _CERT_TOKEN.findall(fd.label)]
    listed = [_squash(c) for c in certs]
    if not wanted or not all(any(_covers(c, w) for c in listed) for w in wanted):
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
    conflict: Conflict | None,
    standard: str | None,
) -> FieldValue:
    parts = [DRAFT_HEADING]
    if context is not None:
        parts.append(
            f"Tender: {context.text} ({context.source_document}, "
            f"{_where(context.page, context.locator)})."
        )
    elif conflict is not None:
        found = "; ".join(
            f"{c.value}{f' {c.unit}' if c.unit else ''} ({c.source_document}, "
            f"{_where(c.page, c.locator)})"
            for c in conflict.candidates
        )
        parts.append(f"Tender documents disagree: {found}.")
        if conflict.recommendation:
            parts.append(conflict.recommendation)
    elif existing is not None and existing.quote and existing.source_document:
        parts.append(
            f'Tender requirement: "{existing.quote}" ({existing.source_document}, '
            f"{_where(existing.page, existing.locator)})."
        )
    if standard:
        parts.append(f"Manufacturer standard position: {standard}.")
    draft = " ".join(parts)
    origin = context or (existing if conflict is None else None)
    # A choice cell never gets a Yes/No. Only DOCX routes the value to a comments column; an
    # XLSX writer would put it in the answer cell, so there the draft stays in the notes.
    in_comments = _is_choice(fd) and bool(_DOCX_LOCATION.match(fd.location))
    return FieldValue(
        field_id=key[0],
        line_item_key=key[1],
        value=draft if in_comments else None,
        status=Status.MANUFACTURER_DECISION,
        source_document=origin.source_document if origin else None,
        page=origin.page if origin else None,
        locator=origin.locator if origin else None,
        quote=origin.quote if origin else None,
        quote_verified=bool(origin and origin.quote),
        notes=draft,
    )


def _marker_with_suggestion(marker: FieldValue, suggestion: FieldValue) -> FieldValue:
    """Keep the VTA/VTC status; show the catalog suggestion and its reference beside it."""
    ref = suggestion.catalog_reference
    assert ref is not None
    note = (
        f"Catalog suggestion, not applied because the marker stands: {suggestion.value} "
        f"({ref.display()})."
    )
    return marker.model_copy(
        update={
            "catalog_reference": ref,
            "notes": f"{marker.notes} {note}" if marker.notes else note,
        }
    )


# --- entry point -------------------------------------------------------------------------------


def _index(
    values: Sequence[FieldValue], defs: Mapping[str, FieldDef], keys: set[FieldKey], what: str
) -> dict[FieldKey, FieldValue]:
    indexed: dict[FieldKey, FieldValue] = {}
    for v in values:
        key = (v.field_id, v.line_item_key)
        if v.field_id not in defs:
            raise ValueError(f"{what} value for unknown field: {v.field_id}")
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
    line_item_slots: LineItemSlots | None = None,
) -> FormAnswers:
    """One ``FieldValue`` per slot of ``schema``, in schema order (activity body)."""
    started = time.monotonic()
    profile = profile or ManufacturerProfile.tbd()
    slots = schema_keys(schema, line_item_slots)
    keys = set(slots)
    defs = {f.field_id: f for f in schema.fields}
    titles = {s.section_id: s.title for s in schema.sections}

    def section(fd: FieldDef) -> str | None:
        return titles.get(fd.section_id or "")

    existing = _index(values, defs, keys, "extracted")
    suggested = {
        k: v
        for k, v in _index(suggestions, defs, keys, "suggestion").items()
        if v.status is Status.SUGGESTED and v.catalog_reference is not None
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
        and not is_manufacturer_signature(defs[k[0]], section(defs[k[0]]))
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
                f"{len(unplaced)} draft deviation(s) have no suitable place in this form "
                "(no matching table or field, or unidentified table columns); "
                "they remain in the tender summary for the Manufacturer.",
            )
        )

    pending: list[FieldKey] = []
    for key in slots:
        if key in resolved:
            continue
        fd = defs[key[0]]
        current = existing.get(key)
        if is_manufacturer_signature(fd, section(fd)):
            # Decided before drafts, summaries, the profile or suggestions can touch it: only an
            # explicit VTA/VTC marker stands, anything else is an open Manufacturer decision.
            if current is not None and current.status in (
                Status.VTA,
                Status.VTC,
                Status.CONFLICT,
            ):
                resolved[key] = current
            else:
                resolved[key] = _with_reasons(signature_decision(key), current)
            continue
        if not _open(current):
            assert current is not None
            marker_kept = current.status in (Status.VTA, Status.VTC)
            if (
                marker_kept
                and key in suggested
                and not needs_decision(fd)
                and manufacturer_party_field(fd, section(fd)) is None
                and not is_contractor_party_field(fd, section(fd))
            ):
                current = _marker_with_suggestion(current, suggested[key])
            resolved[key] = current
        elif (
            current is not None
            and current.status is Status.MANUFACTURER_DECISION
            and not needs_decision(fd)
        ):
            resolved[key] = current
        else:
            pending.append(key)

    to_ask = [(defs[k[0]], needs_decision(defs[k[0]])) for k in pending if k[1] is None]
    proposals, usage, excluded = await _propose(model, settings, to_ask, sources, conflicts)
    result.token_usage = usage
    result.excluded = list(excluded.values())
    # An excluded summary item was never shown to the model; no answer may come from it. A
    # conflict that lists it as a candidate would still copy its value and quote, so it and the
    # items linked to it are set aside too (their slots stay unresolved).
    touched = {id(s.conflict) for sid, s in sources.items() if sid in excluded and s.conflict}
    conflicts = {cid: c for cid, c in conflicts.items() if id(c) not in touched}
    sources = {
        sid: s
        for sid, s in sources.items()
        if sid not in excluded and not (s.conflict and id(s.conflict) in touched)
    }

    rejected = 0
    for key in pending:
        fd, current, proposal = defs[key[0]], existing.get(key), proposals.get(key)
        selected = proposal.summary_id if proposal and proposal.summary_id else None
        source = sources.get(selected or "")
        conflict = conflicts.get(selected or "") or (source.conflict if source else None)
        if needs_decision(fd):
            standard = _standard_position(profile, proposal.profile_attribute) if proposal else None
            context = source.item if source and source.conflict is None else None
            resolved[key] = _commitment_draft(fd, key, current, context, conflict, standard)
            continue
        answer: FieldValue | None = None
        reasons: list[RejectionReason] = []
        party = profile_attributes_for(fd, section(fd))
        if conflict is not None and party is not None:
            # A known conflict about the Manufacturer's own details stays reported: a profile
            # value never replaces it, and nothing is accepted on either side's behalf.
            answer = _from_conflict(key, conflict)
        elif party is not None:
            # A field about the Manufacturer itself: the tender summary describes the
            # Contractor's package, and a catalog suggestion is no statement of the
            # Manufacturer's own details, so only the profile can answer it, and only with a
            # matching attribute. A signature is only ever the Manufacturer's to give.
            attribute = proposal.profile_attribute if proposal else None
            if selected is not None or (attribute in PROFILE_ATTRIBUTES and attribute not in party):
                reasons.append(RejectionReason.WRONG_PARTY)
                rejected += 1
            answer = (
                _from_profile(profile, fd, key, attribute)
                if attribute in party and proposal
                else None
            )
            if answer is None and is_manufacturer_signature(fd, section(fd)):
                answer = signature_decision(key)
        elif conflict is not None:
            answer = _from_conflict(key, conflict)  # a reported conflict is never hidden
        elif selected is not None:
            # A rejected package value is never replaced by a suggestion or profile value.
            answer = _from_summary(fd, key, proposal, source) if proposal and source else None
            if answer is not None and answer.quote and is_contractor_party_field(fd, section(fd)):
                reason = role_failure(fd, answer.value, answer.quote, section_title=section(fd))
                if reason:
                    reasons.append(reason)
                    answer = None
            rejected += answer is None
        else:
            # Static Manufacturer profile data beats a catalog suggestion; a [TBD] profile value
            # is no value, so the suggestion (or else the [TBD] decision) stands. A field about
            # the Contractor's own details gets neither: profile and catalog describe the
            # Manufacturer, so a proposal pointing at them is the wrong party.
            contractor = is_contractor_party_field(fd, section(fd))
            if contractor and proposal and proposal.profile_attribute in PROFILE_ATTRIBUTES:
                reasons.append(RejectionReason.WRONG_PARTY)
                rejected += 1
            from_profile = (
                _from_profile(profile, fd, key, proposal.profile_attribute)
                if proposal and not contractor
                else None
            )
            if from_profile is not None and from_profile.status is Status.PROFILE:
                answer = from_profile
            else:
                answer = (None if contractor else suggested.get(key)) or from_profile
        if (
            answer is not None
            and answer.status in (Status.EXTRACTED, Status.PROFILE)
            and repeats_prompt(fd, answer.value)
        ):
            answer = None  # the field's own prompt is not an answer
            reasons.append(RejectionReason.PROMPT_AS_ANSWER)
            rejected += 1
        answer = answer or _not_specified(key, current.notes if current else None)
        if reasons:
            answer = answer.model_copy(
                update={"rejected_reasons": [*answer.rejected_reasons, *reasons]}
            )
        resolved[key] = _with_reasons(answer, current)

    if rejected:
        result.issues.append(
            AnswerIssue(
                "proposal_rejected",
                f"{rejected} model proposal(s) were not used: they could not be verified against "
                "their source, repeated the form's own prompt, or were not about the party the "
                "field asks for.",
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
