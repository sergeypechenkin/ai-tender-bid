"""Plausibility range checks (EXT-02).

Bounds are per dimension, in canonical units, so no template or field is hard-coded. A failed
check only flags a value for review; it never changes or drops it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from typing import Final

from src.extraction.units import Quantity, UnitError, normalise


class RangeOutcome(StrEnum):
    OK = "ok"
    OUT_OF_RANGE = "out_of_range"
    UNCHECKED = "unchecked"  # unit or number could not be interpreted; needs human review


@dataclass(frozen=True)
class Bounds:
    minimum: Fraction
    maximum: Fraction


@dataclass(frozen=True)
class RangeResult:
    outcome: RangeOutcome
    quantity: Quantity | None
    message: str  # never contains document content beyond the unit symbol


# Deliberately wide: the aim is to catch unit slips and typos, not to second-guess engineering.
DEFAULT_BOUNDS: Final[dict[str, Bounds]] = {
    "pressure_gauge": Bounds(Fraction(-1), Fraction(1500)),
    "pressure_absolute": Bounds(Fraction(0), Fraction(1500)),
    "length": Bounds(Fraction(0), Fraction(100_000)),
    "duration": Bounds(Fraction(0), Fraction(3650)),
    "temperature": Bounds(Fraction(-273), Fraction(1500)),
    "mass": Bounds(Fraction(0), Fraction(1_000_000)),
}


def check_range(
    value: str,
    unit: str,
    bounds: dict[str, Bounds] | None = None,
) -> RangeResult:
    table = DEFAULT_BOUNDS if bounds is None else bounds
    try:
        quantity = normalise(value, unit)
    except UnitError as exc:
        return RangeResult(RangeOutcome.UNCHECKED, None, str(exc))
    limit = table.get(quantity.dimension)
    if limit is None:
        return RangeResult(RangeOutcome.UNCHECKED, quantity, "no bounds for this dimension")
    if quantity.value < limit.minimum or quantity.value > limit.maximum:
        return RangeResult(
            RangeOutcome.OUT_OF_RANGE,
            quantity,
            f"outside plausible {quantity.dimension} range "
            f"[{float(limit.minimum):g}, {float(limit.maximum):g}] {quantity.unit}",
        )
    return RangeResult(RangeOutcome.OK, quantity, "within plausible range")
