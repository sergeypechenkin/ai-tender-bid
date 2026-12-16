"""Deterministic quote and value verification (EXT-01).

A model-proposed quote is only trusted when this code finds it verbatim in the cited source text.
Comparison is exact apart from whitespace, canonical Unicode forms and markdown table pipes (a
quote copied from a table row has no cell separators). Case and wording are never relaxed, and
compatibility characters (superscripts, fullwidth digits) are not folded because that can change
a number. A match must start and end on token boundaries: a quote cannot begin or end inside a
word or a number (``5.0`` is not in ``15.0``; ``1,250`` is not in ``1,250.5``).
"""

from __future__ import annotations

import re
import unicodedata
from fractions import Fraction
from typing import Final

from src.extraction.units import AmbiguousNumberError, UnitError, parse_number, unit_aliases

MIN_QUOTE_CHARS: Final = 3
_SEPARATORS = re.compile(r"[\s|]+")
# A complete numeric token: not part of an identifier (V1, A216) and not cut short.
_NUMBER = re.compile(r"(?<![\w.,])(?:\d+(?:[.,]\d+)*|\.\d+)(?!\d)(?![.,]\d)")
_SIGNS: Final = "-+\u2212"


def normalise_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\\|", " ")
    return _SEPARATORS.sub(" ", text).strip()


def _left_ok(needle: str, hay: str, start: int) -> bool:
    if start == 0:
        return True
    prev, first = hay[start - 1], needle[0]
    if first.isalnum():
        if prev.isalnum():
            return False
        if first.isdigit():
            if prev in ".," and start >= 2 and hay[start - 2].isdigit():
                return False  # starts inside a decimal or grouped number
            if prev in _SIGNS and (start < 2 or not hay[start - 2].isalnum()):
                return False  # would drop the sign of a signed number
        return True
    if first in ".,+-\u2212":
        return not prev.isalnum()
    return True


def _right_ok(needle: str, hay: str, end: int) -> bool:
    if end >= len(hay) or not needle[-1].isalnum():
        return True
    nxt = hay[end]
    if nxt.isalnum():
        return False
    if needle[-1].isdigit() and nxt in ".," and end + 1 < len(hay) and hay[end + 1].isdigit():
        return False  # ends inside a decimal or grouped number
    return True


def _bounded(needle: str, hay: str) -> bool:
    """``needle`` occurs in ``hay`` starting and ending on token boundaries."""
    if not needle:
        return False
    start = hay.find(needle)
    while start != -1:
        if _left_ok(needle, hay, start) and _right_ok(needle, hay, start + len(needle)):
            return True
        start = hay.find(needle, start + 1)
    return False


def quote_in_text(quote: str, text: str) -> bool:
    """True when the quote occurs verbatim (after normalisation) in ``text``."""
    needle = normalise_text(quote)
    if len(needle) < MIN_QUOTE_CHARS or not any(ch.isalnum() for ch in needle):
        return False
    return _bounded(needle, normalise_text(text))


def _sign(text: str, start: int) -> str:
    """``-`` for a unary minus before a number; a range dash (``10-15``) is not a sign."""
    if start == 0 or text[start - 1] not in _SIGNS:
        return ""
    before = text[start - 2] if start >= 2 else ""
    if before and (before.isalnum() or before in ")%"):
        return ""
    return "-" if text[start - 1] in "-\u2212" else ""


def _numbers(text: str) -> list[Fraction | str]:
    """Numbers in ``text``; an ambiguous numeral (``1,250``) is kept as the literal it was."""
    found: list[Fraction | str] = []
    for match in _NUMBER.finditer(text):
        token = _sign(text, match.start()) + match.group()
        try:
            found.append(parse_number(token))
        except AmbiguousNumberError:
            found.append(token)
        except UnitError:
            continue
    return found


def value_in_quote(value: str, quote: str) -> bool:
    """The value is stated in its quote.

    Numbers compare exactly (``15`` equals ``15.0``) and only as complete tokens. An ambiguous
    numeral is never interpreted: it must appear exactly as written. Other values must occur in
    the quote on token boundaries, ignoring case.
    """
    quoted = normalise_text(quote)
    try:
        wanted: Fraction | str = parse_number(value)
    except AmbiguousNumberError:
        wanted = re.sub(r"\s+", "", value)
    except UnitError:
        return _bounded(normalise_text(value).casefold(), quoted.casefold())
    return wanted in _numbers(quoted)


def unit_in_quote(unit: str, quote: str) -> bool:
    """The unit, or a registered spelling of the same unit, is stated in the quote."""
    names = {normalise_text(unit).casefold()}
    try:
        names |= {alias for alias in unit_aliases(unit) if len(alias) > 1}
    except UnitError:
        pass
    quoted = normalise_text(quote).casefold()
    return any(_bounded(name, quoted) for name in names)
