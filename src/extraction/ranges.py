"""Range checks (EXT-02).

Only caller-supplied bounds can mark a value acceptable. Without them the value is
``unverified``; the sole built-in limits are physical impossibilities (e.g. below absolute
zero), which can fail a value but never approve it. A check never changes or drops a value.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from typing import Final

from src.extraction.units import Quantity, UnitError, normalise


class RangeOutcome(StrEnum):
    WITHIN_BOUNDS = "within_bounds"  # only against explicitly supplied bounds
    OUT_OF_RANGE = "out_of_range"
    UNVERIFIED = "unverified"  # no defensible bounds, or unit/number not interpretable


@dataclass(frozen=True)
class Bounds:
    minimum: Fraction | None = None
    maximum: Fraction | None = None


@dataclass(frozen=True)
class RangeResult:
    outcome: RangeOutcome
    quantity: Quantity | None
    message: str  # never contains document content beyond the unit symbol


# Physical limits in canonical units; they are not engineering acceptability limits.
PHYSICAL_BOUNDS: Final[dict[str, Bounds]] = {
    "pressure_gauge": Bounds(minimum=Fraction("-1.01325")),  # vacuum, 1 atm below gauge zero
    "pressure_absolute": Bounds(minimum=Fraction(0)),
    "temperature": Bounds(minimum=Fraction("-273.15")),
    "length": Bounds(minimum=Fraction(0)),
    "duration": Bounds(minimum=Fraction(0)),
    "mass": Bounds(minimum=Fraction(0)),
}


def _outside(value: Fraction, bounds: Bounds) -> bool:
    return (bounds.minimum is not None and value < bounds.minimum) or (
        bounds.maximum is not None and value > bounds.maximum
    )


def check_range(
    value: str,
    unit: str,
    bounds: Mapping[str, Bounds] | None = None,
) -> RangeResult:
    """``bounds`` maps a dimension to limits in that dimension's canonical unit."""
    try:
        quantity = normalise(value, unit)
    except UnitError as exc:
        return RangeResult(RangeOutcome.UNVERIFIED, None, str(exc))
    physical = PHYSICAL_BOUNDS.get(quantity.dimension)
    if physical is not None and _outside(quantity.value, physical):
        return RangeResult(RangeOutcome.OUT_OF_RANGE, quantity, "physically impossible value")
    supplied = None if bounds is None else bounds.get(quantity.dimension)
    if supplied is None:
        return RangeResult(RangeOutcome.UNVERIFIED, quantity, "no bounds supplied")
    if _outside(quantity.value, supplied):
        return RangeResult(RangeOutcome.OUT_OF_RANGE, quantity, "outside supplied bounds")
    return RangeResult(RangeOutcome.WITHIN_BOUNDS, quantity, "within supplied bounds")
