"""Deterministic quote and value verification (EXT-01).

A model-proposed quote is only trusted when this code finds it verbatim in the cited source text.
Comparison is exact apart from whitespace, Unicode compatibility forms and markdown table pipes
(a quote copied from a table row has no cell separators); case and wording are never relaxed.
"""

from __future__ import annotations

import re
import unicodedata
from fractions import Fraction
from typing import Final

from src.extraction.units import UnitError, parse_number

MIN_QUOTE_CHARS: Final = 3
_SEPARATORS = re.compile(r"[\s|]+")
_NUMBER = re.compile(r"[+-]?(?:\d[\d,]*(?:\.\d+)?|\.\d+)")


def normalise_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("\\|", " ")
    return _SEPARATORS.sub(" ", text).strip()


def quote_in_text(quote: str, text: str) -> bool:
    """True when the quote occurs verbatim (after normalisation) in ``text``."""
    needle = normalise_text(quote)
    if len(needle) < MIN_QUOTE_CHARS or not any(ch.isalnum() for ch in needle):
        return False
    return needle in normalise_text(text)


def _numbers(text: str) -> list[Fraction]:
    found: list[Fraction] = []
    for token in _NUMBER.findall(text):
        try:
            found.append(parse_number(token.rstrip(",")))
        except UnitError:
            continue
    return found


def value_in_quote(value: str, quote: str) -> bool:
    """A numeric value must be one of the numbers in its quote; other values are not checked here.

    Numbers compare exactly (``15`` equals ``15.0``). A value that is not a plain number falls
    back to a normalised, case-insensitive containment check.
    """
    try:
        wanted = parse_number(value)
    except UnitError:
        return normalise_text(value).casefold() in normalise_text(quote).casefold()
    return wanted in _numbers(quote)
