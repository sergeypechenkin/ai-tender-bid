"""Source-preserving conflict detection across documents and revisions (EXT-02).

The same parameter reported with materially different values is a ``conflict``: every
candidate and its source is kept and nothing is resolved. At most a *recommendation* is
attached, labelled as such, naming the latest approved revision when one can be determined.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Final

from src.extraction.units import (
    Quantity,
    UnitError,
    normalise,
    parse_number,
    quantities_equal,
)
from src.shared.schemas import Candidate, Conflict, FieldValue, Status

# Only an explicit "approved" status counts; other schemes (e.g. IFC) need a caller decision.
APPROVED_REVISION_STATUSES: Final = frozenset({"approved"})


@dataclass(frozen=True)
class Observation:
    """One reported value of a parameter, with its source."""

    parameter: str  # stable key, e.g. a field_id
    label: str
    value: str
    source_document: str
    unit: str | None = None
    line_item_key: str | None = None
    page: int | None = None
    locator: str | None = None
    quote: str | None = None
    revision: str | None = None
    revision_status: str | None = None
    document_number: str | None = None

    def to_candidate(self) -> Candidate:
        return Candidate(
            value=self.value,
            unit=self.unit,
            source_document=self.source_document,
            page=self.page,
            locator=self.locator,
            quote=self.quote,
            revision=self.revision,
        )


@dataclass(frozen=True)
class DetectedConflict:
    parameter: str
    line_item_key: str | None
    conflict: Conflict


@dataclass(frozen=True)
class _Unresolved:
    """Value kept as written (with its unit) when it cannot be converted; equal only to itself."""

    value: str
    unit: str


def _text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _comparable(obs: Observation) -> Quantity | _Unresolved:
    try:
        if obs.unit:
            return normalise(obs.value, obs.unit)
        return Quantity(parse_number(obs.value), "", "number")
    except UnitError:
        return _Unresolved(_text(obs.value), _text(obs.unit or ""))


def _same(a: Quantity | _Unresolved, b: Quantity | _Unresolved) -> bool:
    if isinstance(a, Quantity) and isinstance(b, Quantity):
        return quantities_equal(a, b)
    return a == b


def _cluster(observations: list[Observation]) -> list[list[Observation]]:
    clusters: list[tuple[Quantity | _Unresolved, list[Observation]]] = []
    for obs in observations:
        key = _comparable(obs)
        for head, members in clusters:
            if _same(head, key):
                members.append(obs)
                break
        else:
            clusters.append((key, [obs]))
    return [members for _, members in clusters]


def _revision_key(revision: str) -> tuple[int, int, str] | None:
    text = revision.strip()
    if re.fullmatch(r"\d+", text):
        return (0, int(text), "")
    if re.fullmatch(r"[A-Za-z]+", text):
        return (1, len(text), text.upper())
    return None


def _recommendation(observations: list[Observation]) -> str | None:
    """Label the latest (approved) revision; ``None`` whenever that cannot be shown."""
    # Revisions are only comparable within one identified document series.
    numbers = {obs.document_number for obs in observations}
    if len(numbers) != 1 or None in numbers:
        return None
    keyed: list[tuple[tuple[int, int, str], Observation]] = []
    for obs in observations:
        key = _revision_key(obs.revision) if obs.revision is not None else None
        if key is None:
            return None
        keyed.append((key, obs))
    approval_stated = any(obs.revision_status for _, obs in keyed)
    if approval_stated:
        if any(not obs.revision_status for _, obs in keyed):
            return None
        keyed = [
            (key, obs)
            for key, obs in keyed
            if obs.revision_status
            and obs.revision_status.strip().casefold() in APPROVED_REVISION_STATUSES
        ]
    if not keyed or len({key[0] for key, _ in keyed}) != 1:
        return None
    latest_key = max(key for key, _ in keyed)
    at_latest = [obs for key, obs in keyed if key == latest_key]
    if len(_cluster(at_latest)) != 1:
        return None
    kind = "latest approved revision" if approval_stated else "latest revision"
    return (
        f"Recommendation only: revision {at_latest[0].revision} is the {kind}; "
        "confirm with the Contractor."
    )


def detect_conflicts(observations: list[Observation]) -> list[DetectedConflict]:
    """Group by parameter and line item; report each group with materially different values."""
    groups: dict[tuple[str, str | None], list[Observation]] = defaultdict(list)
    for obs in observations:
        groups[(obs.parameter, obs.line_item_key)].append(obs)

    found: list[DetectedConflict] = []
    for (parameter, line_item), members in groups.items():
        if len(_cluster(members)) < 2:
            continue
        label = members[0].label
        if line_item is not None:
            label = f"{label} ({line_item})"
        found.append(
            DetectedConflict(
                parameter=parameter,
                line_item_key=line_item,
                conflict=Conflict(
                    label=label,
                    candidates=[o.to_candidate() for o in members],
                    recommendation=_recommendation(members),
                ),
            )
        )
    return found


def to_field_value(detected: DetectedConflict) -> FieldValue:
    """A ``conflict`` field value: no value chosen, all candidates kept."""
    conflict = detected.conflict
    note = "Documents or revisions disagree; reported, not resolved."
    if conflict.recommendation:
        note = f"{note} {conflict.recommendation}"
    return FieldValue(
        field_id=detected.parameter,
        line_item_key=detected.line_item_key,
        value=None,
        status=Status.CONFLICT,
        candidates=conflict.candidates,
        notes=note,
    )
