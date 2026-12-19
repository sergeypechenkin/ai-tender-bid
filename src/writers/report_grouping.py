"""Deterministic grouping of repeated report findings; every citation is kept.

Pure functions over the summary contracts. Occurrences of the same statement are listed once
with all their places; nothing is merged across differing values (conflicts are never grouped)
and no source, location or quote is dropped or invented.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from src.shared.schemas import QuoteBasis, Risk, SummaryItem

_REPEAT_MARK = "\u00d7"


@dataclass(frozen=True)
class Evidence:
    """One cited place for a finding."""

    document: str | None
    page: int | None
    locator: str | None
    quote: str | None
    quote_basis: QuoteBasis | None
    revision: str | None

    def key(self) -> tuple[str | None, int | None, str | None, str, str | None, str | None]:
        return (
            self.document,
            self.page,
            self.locator,
            _squash(self.quote),
            self.quote_basis,
            self.revision,
        )


@dataclass(frozen=True)
class ItemGroup:
    label: str
    text: str
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class RiskGroup:
    severity: str
    title: str
    description: str
    evidence: tuple[Evidence, ...]


_CELL_LOCATOR = re.compile(r'\brow \d+(?: \("[^"]*"\))?, cell \d+')


def _squash(text: str | None) -> str:
    """Whitespace-only normalisation: case is kept because engineering values are case-sensitive."""
    return " ".join((text or "").split())


def _is_context_free(item: SummaryItem) -> bool:
    """A marker whose quote cannot tell it apart: a lone ``VTA`` or the text of a table cell."""
    rest = _squash(item.quote).replace("VTA", " ").replace("VTC", " ")
    in_cell = bool(_CELL_LOCATOR.search(item.locator or ""))
    return in_cell or not any(ch.isalnum() for ch in rest)


def _statement_key(item: SummaryItem, by_quote: bool) -> tuple[str, str, str, str]:
    """Items share a statement when label, text and (with ``by_quote``) the quote agree.

    A bare marker or table-cell quote carries no row or field context of its own, so
    equivalence cannot be established from the quote: it is only grouped with the same place.
    """
    quote = _squash(item.quote) if by_quote else ""
    place = ""
    if by_quote and _is_context_free(item):
        place = f"{item.source_document}|{item.page}|{item.locator}|{item.revision}"
    return (_squash(item.label), _squash(item.text), quote, place)


def item_evidence(item: SummaryItem) -> list[Evidence]:
    """The item's own place followed by every further place it carries (``also_at``)."""
    places = [
        Evidence(
            item.source_document,
            item.page,
            item.locator,
            item.quote,
            item.quote_basis,
            item.revision,
        )
    ]
    places.extend(
        Evidence(s.source_document, s.page, s.locator, s.quote, s.quote_basis, s.revision)
        for s in item.also_at
    )
    return places


def _distinct(places: Iterable[Evidence]) -> tuple[Evidence, ...]:
    seen: set[tuple[str | None, int | None, str | None, str, str | None, str | None]] = set()
    kept: list[Evidence] = []
    for place in places:
        if place.key() not in seen:
            seen.add(place.key())
            kept.append(place)
    return tuple(kept)


def group_items(items: Sequence[SummaryItem], *, by_quote: bool = False) -> list[ItemGroup]:
    """One group per label and text, in first-seen order.

    With ``by_quote`` the statement itself is part of the key, so separate lines of the same
    marker stay separate while the same line cited in several places is shown once. Bare markers
    with no text of their own are only grouped within one place.
    """
    order: list[tuple[str, str, str, str]] = []
    labels: dict[tuple[str, str, str, str], tuple[str, str]] = {}
    places: dict[tuple[str, str, str, str], list[Evidence]] = {}
    for item in items:
        key = _statement_key(item, by_quote)
        if key not in places:
            order.append(key)
            labels[key] = (item.label, item.text)
            places[key] = []
        places[key].extend(item_evidence(item))
    return [ItemGroup(*labels[k], _distinct(places[k])) for k in order]


def group_risks(risks: Sequence[Risk]) -> list[RiskGroup]:
    """Risks with the same severity, title and description share one row.

    A conflict risk spells out every candidate in its description, so two risks about
    different values never merge.
    """
    order: list[tuple[str, str, str]] = []
    first: dict[tuple[str, str, str], Risk] = {}
    places: dict[tuple[str, str, str], list[Evidence]] = {}
    for risk in risks:
        key = (risk.severity, _squash(risk.title), _squash(risk.description))
        if key not in places:
            order.append(key)
            first[key] = risk
            places[key] = []
        places[key].append(
            Evidence(
                risk.source_document,
                risk.page,
                risk.locator,
                risk.quote,
                risk.quote_basis,
                risk.revision,
            )
        )
    return [
        RiskGroup(first[k].severity, first[k].title, first[k].description, _distinct(places[k]))
        for k in order
    ]


def consolidate_notes(notes: Sequence[str]) -> list[str]:
    """Identical notes are shown once with their count; first-seen order is kept."""
    counts = Counter(notes)
    return [
        note if counts[note] == 1 else f"{note} ({_REPEAT_MARK}{counts[note]})"
        for note in dict.fromkeys(notes)
    ]
