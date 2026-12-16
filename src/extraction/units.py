"""Deterministic unit parsing and normalisation (EXT-02).

Values are exact ``Fraction`` instances, so conversions never accumulate float error.
Each dimension has one canonical unit. Gauge and absolute pressure are separate dimensions:
converting between them needs an atmospheric reference that a tender does not state, so it is
refused instead of guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Final


class UnitError(ValueError):
    """Unknown unit, unparsable number, or conversion between incompatible dimensions."""


class AmbiguousNumberError(UnitError):
    """A numeral that could be read two ways (``1,234``); never guessed."""


@dataclass(frozen=True)
class _Unit:
    dimension: str
    factor: Fraction  # canonical = value * factor + offset
    offset: Fraction = Fraction(0)


@dataclass(frozen=True)
class Quantity:
    value: Fraction
    unit: str  # canonical unit symbol
    dimension: str

    def __float__(self) -> float:
        return float(self.value)


def _f(text: str) -> Fraction:
    return Fraction(Decimal(text))


CANONICAL_UNITS: Final[dict[str, str]] = {
    "pressure_gauge": "barg",
    "pressure_absolute": "bara",
    "length": "mm",
    "duration": "days",
    "temperature": "degC",
    "mass": "kg",
}

_ONE = Fraction(1)
_UNITS: Final[dict[str, _Unit]] = {}


def _register(
    dimension: str, factor: Fraction, *names: str, offset: Fraction = Fraction(0)
) -> None:
    for name in names:
        _UNITS[name] = _Unit(dimension, factor, offset)


_BAR = _f("1")
_KPA = _f("0.01")
_MPA = _f("10")
_PSI = _f("0.06894757293168")  # exact: 1 psi = 6894.757293168 Pa
_register("pressure_gauge", _BAR, "barg", "bar(g)", "bar g")
_register("pressure_gauge", _KPA, "kpag", "kpa(g)")
_register("pressure_gauge", _MPA, "mpag", "mpa(g)")
_register("pressure_gauge", _PSI, "psig", "psi(g)")
_register("pressure_absolute", _BAR, "bara", "bar(a)", "bar a")
_register("pressure_absolute", _KPA, "kpaa", "kpa(a)")
_register("pressure_absolute", _MPA, "mpaa", "mpa(a)")
_register("pressure_absolute", _PSI, "psia", "psi(a)")

_register("length", _ONE, "mm", "millimetre", "millimetres", "millimeter", "millimeters")
_register("length", _f("10"), "cm", "centimetre", "centimetres")
_register("length", _f("1000"), "m", "metre", "metres", "meter", "meters")
_register("length", _f("25.4"), "in", "inch", "inches", '"')

_register("duration", _ONE, "day", "days", "d", "calendar days")
_register("duration", _f("7"), "week", "weeks", "wk", "wks", "w")
_register("duration", Fraction(1, 24), "hour", "hours", "h", "hr", "hrs")

_register("temperature", _ONE, "degc", "°c")
_register("temperature", Fraction(5, 9), "degf", "°f", offset=Fraction(-160, 9))
_register("temperature", _ONE, "kelvin", offset=_f("-273.15"))

_register("mass", _ONE, "kg", "kilogram", "kilograms")
_register("mass", _f("0.001"), "g", "gram", "grams")
_register("mass", _f("1000"), "t", "tonne", "tonnes")
_register("mass", _f("0.45359237"), "lb", "lbs", "pound", "pounds")

_AMBIGUOUS = re.compile(r"^[+-]?\d{1,3},\d{3}$")
_THOUSANDS = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
_DECIMAL_COMMA = re.compile(r"^[+-]?\d+,\d+$")
_PLAIN = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)$")


def _lookup(unit: str) -> _Unit:
    key = re.sub(r"\s+", " ", unit.strip()).lower()
    found = _UNITS.get(key)
    if found is None:
        raise UnitError(f"unknown unit: {unit!r}")
    return found


def parse_number(text: str) -> Fraction:
    """Parse ``12.5``, ``12,5`` or ``1,250.5``; ambiguous ``1,234`` is rejected."""
    cleaned = text.strip().replace("\u00a0", "").replace(" ", "")
    if _AMBIGUOUS.match(cleaned):
        raise AmbiguousNumberError("ambiguous decimal comma or thousands separator")
    if _THOUSANDS.match(cleaned):
        cleaned = cleaned.replace(",", "")
    elif _DECIMAL_COMMA.match(cleaned):
        cleaned = cleaned.replace(",", ".")
    if not _PLAIN.match(cleaned):
        raise UnitError("value is not a plain number")
    try:
        return Fraction(Decimal(cleaned))
    except InvalidOperation as exc:  # pragma: no cover - guarded by the regex
        raise UnitError("value is not a plain number") from exc


def dimension_of(unit: str) -> str:
    return _lookup(unit).dimension


def unit_aliases(unit: str) -> frozenset[str]:
    """Every registered spelling of the same unit (``barg``, ``bar(g)``, ``bar g``)."""
    spec = _lookup(unit)
    return frozenset(name for name, other in _UNITS.items() if other == spec)


def normalise(value: str | Fraction | int, unit: str) -> Quantity:
    """Convert ``value`` in ``unit`` to the canonical unit of its dimension."""
    spec = _lookup(unit)
    number = parse_number(value) if isinstance(value, str) else Fraction(value)
    return Quantity(
        value=number * spec.factor + spec.offset,
        unit=CANONICAL_UNITS[spec.dimension],
        dimension=spec.dimension,
    )


def convert(value: str | Fraction | int, from_unit: str, to_unit: str) -> Fraction:
    """Convert between two units of the same dimension."""
    source = _lookup(from_unit)
    target = _lookup(to_unit)
    if source.dimension != target.dimension:
        raise UnitError(f"cannot convert {source.dimension} to {target.dimension}")
    canonical = normalise(value, from_unit).value
    return (canonical - target.offset) / target.factor


def quantities_equal(a: Quantity, b: Quantity, relative_tolerance: Fraction = Fraction(0)) -> bool:
    """Exact by default; a tolerance is only for a caller with a documented requirement."""
    if a.dimension != b.dimension:
        return False
    if a.value == b.value:
        return True
    scale = max(abs(a.value), abs(b.value))
    return abs(a.value - b.value) <= scale * relative_tolerance
