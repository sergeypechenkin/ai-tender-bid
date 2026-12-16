"""Field accuracy against the hand-labelled ``expected.json`` fixtures (EXT-01 evaluation).

Only what the extraction step decides is scored. A label whose status comes from a later step
(``profile``, ``suggested``) or needs a Manufacturer decision is correct when extraction left it
``not_specified`` or ``manufacturer_decision`` for that step. Locators are not compared: the
labels use paragraph/cell locators and extraction reports the chunk's own structural location.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from src.extraction.units import UnitError, parse_number, unit_aliases
from src.shared.schemas import FieldValue, Status

DEFERRED = frozenset({"profile", "suggested", "manufacturer_decision"})


@dataclass
class Accuracy:
    correct: int = 0
    total: int = 0
    misses: list[str] = field(default_factory=list)

    @property
    def ratio(self) -> float:
        return self.correct / self.total if self.total else 0.0


def _text(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def same_value(a: str | None, b: str | None) -> bool:
    try:
        return parse_number(a or "") == parse_number(b or "")
    except UnitError:
        return _text(a) == _text(b)


def same_unit(a: str | None, b: str | None) -> bool:
    """Equal spellings of one unit; different units (barg vs psig vs bara) never match."""
    if _text(a) == _text(b):
        return True
    try:
        return unit_aliases(a or "") == unit_aliases(b or "")
    except UnitError:
        return False


def _correct(label: dict[str, Any], got: FieldValue | None) -> bool:
    if got is None:
        return False
    status = label["status"]
    if status in DEFERRED:
        return got.status in (Status.NOT_SPECIFIED, Status.MANUFACTURER_DECISION)
    if got.status.value != status:
        return False
    if status == "extracted":
        return (
            same_value(label["value"], got.value)
            and same_unit(label.get("unit"), got.unit)
            and got.quote_verified
        )
    if status == "conflict":
        wanted = sorted((_text(c["value"]), _text(c.get("unit"))) for c in label["candidates"])
        return wanted == sorted((_text(c.value), _text(c.unit)) for c in got.candidates)
    return True


def score(
    labels: list[dict[str, Any]],
    produced: list[FieldValue],
    field_ids: dict[str, list[str]],
) -> Accuracy:
    """``field_ids`` maps a label's ``field_id`` to the produced ids of the template parse (a
    label that covers a range of rows maps to one id per row). Every label must be mapped."""
    by_key = {(v.field_id, v.line_item_key): v for v in produced}
    result = Accuracy()
    for label in labels:
        ids = field_ids[label["field_id"]]  # an unmapped label is an error, never skipped
        result.total += 1
        gots = [by_key.get((i, label.get("line_item_key"))) for i in ids]
        if all(_correct(label, got) for got in gots):
            result.correct += 1
        else:
            statuses = [g.status.value if g else "nothing" for g in gots]
            result.misses.append(
                f"{label['field_id']}/{label.get('line_item_key')}: "
                f"expected {label['status']}, got {statuses}"
            )
    return result
