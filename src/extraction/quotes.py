"""Deterministic quote and value verification (EXT-01).

A model-proposed quote is only trusted when this code finds it verbatim in the cited source text.
Comparison is exact apart from whitespace, canonical Unicode forms and markdown table pipes (a
quote copied from a table row has no cell separators). Case and wording are never relaxed, and
compatibility characters (superscripts, fullwidth digits) are not folded because that can change
a number.

A match must start and end on token boundaries (``_edges_ok``): it cannot begin or end inside a
word, an identifier (``PSV-101``), a decimal or grouped number (``15.5``, ``1,250.5``,
``1 250``), a fraction (``1/2``) or a superscript (``10³``), and it cannot drop a sign. A range
dash between digits (``10-15``) separates two numbers. A number is only verified together with
the unit that directly follows it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from fractions import Fraction
from typing import Final

from src.extraction.units import AmbiguousNumberError, UnitError, parse_number, unit_aliases

MIN_QUOTE_CHARS: Final = 3
_SEPARATORS = re.compile(r"[\s|]+")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*|\.\d+")
_GROUP_LEFT = re.compile(r"(?<![\w.,/\-\u2212])\d{1,3} $")  # a standalone digit run, not a tag tail
_GROUP_HEAD = re.compile(r"\d{3}(?!\d)")
_GROUP_RIGHT = re.compile(r" \d{3}(?!\d)")
_SIGNS: Final = "-+\u2212"
_RECORD_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def normalise_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\\|", " ")
    return _SEPARATORS.sub(" ", text).strip()


def _is_unary(before: str) -> bool:
    """A sign after this character is a unary sign, not a range dash or subtraction."""
    return not (before and (before.isalnum() or before in ")%]}"))


def _edges_ok(hay: str, start: int, end: int) -> bool:
    """The span ``hay[start:end]`` begins and ends on token boundaries."""
    first, last = hay[start], hay[end - 1]
    if start > 0 and (first.isalnum() or first in ".+-\u2212"):
        prev = hay[start - 1]
        if prev.isalnum():
            return False
        if first.isdigit() or first == "." or first in _SIGNS:
            if prev in "./,_":
                return False
            if prev in _SIGNS and first not in _SIGNS:
                before = hay[start - 2] if start >= 2 else ""
                if before.isalpha():
                    return False  # identifier such as PSV-101
                if _is_unary(before) and (first.isdigit() or first == "."):
                    return False  # would drop a unary sign
            if first.isdigit() and prev == " " and _GROUP_LEFT.search(hay[:start]):
                if _GROUP_HEAD.match(hay, start):
                    return False  # tail of a space-grouped number (1 250)
    if end < len(hay) and last.isalnum():
        nxt = hay[end]
        if nxt.isalnum():
            return False
        if last.isdigit():
            after = hay[end + 1] if end + 1 < len(hay) else ""
            if (nxt in "./," and after.isalnum()) or nxt == "/":
                return False  # inside a decimal, grouped number or fraction
            if nxt in "-\u2212" and after.isalpha():
                return False
            if nxt == " " and _GROUP_RIGHT.match(hay, end):
                return False  # head of a space-grouped number (1 250)
    return True


def _strip_counts(needle: str) -> tuple[int, int]:
    lead = 0
    while lead < len(needle) and (
        needle[lead] in ";:," or (needle[lead] == "." and not needle[lead + 1 : lead + 2].isdigit())
    ):
        lead += 1
    trail = len(needle) - len(needle.rstrip(".,;:"))
    return lead, trail


def _bounded(needle: str, hay: str) -> bool:
    """``needle`` occurs in ``hay`` with token boundaries; edge punctuation is not a boundary."""
    lead, trail = _strip_counts(needle)
    if lead + trail >= len(needle):
        return False
    start = hay.find(needle)
    while start != -1:
        if _edges_ok(hay, start + lead, start + len(needle) - trail):
            return True
        start = hay.find(needle, start + 1)
    return False


def quote_in_text(quote: str, text: str) -> bool:
    """True when the quote occurs verbatim (after normalisation) in ``text``."""
    needle = normalise_text(quote)
    if len(needle) < MIN_QUOTE_CHARS or not any(ch.isalnum() for ch in needle):
        return False
    return _bounded(needle, normalise_text(text))


def _numbers(text: str) -> list[tuple[int, int, Fraction | str]]:
    """Complete numbers with their span; an ambiguous numeral (``1,250``) is kept as written."""
    found: list[tuple[int, int, Fraction | str]] = []
    for match in _NUMBER.finditer(text):
        start, end = match.span()
        sign = ""
        if start > 0 and text[start - 1] in _SIGNS:
            before = text[start - 2] if start >= 2 else ""
            if _is_unary(before):  # a dash after a digit is a range separator
                sign, start = ("-" if text[start - 1] in "-\u2212" else ""), start - 1
        if not _edges_ok(text, start, end):
            continue
        token = sign + match.group()
        try:
            found.append((start, end, parse_number(token)))
        except AmbiguousNumberError:
            found.append((start, end, token))
        except UnitError:
            continue
    return found


def _unit_names(unit: str) -> set[str]:
    names = {normalise_text(unit).casefold()}
    try:
        names |= {alias for alias in unit_aliases(unit) if len(alias) > 1}
    except UnitError:
        pass
    return names


def _unit_follows(text: str, end: int, unit: str) -> bool:
    rest = text[end:].lstrip(" ").casefold()
    for name in _unit_names(unit):
        if rest.startswith(name):
            nxt = rest[len(name) : len(name) + 1]
            # A compound unit (kg/h, mm^2, mm²) is a different unit than its prefix.
            if not nxt.isalnum() and nxt not in ("/", "^", "*", "\u00b7"):
                return True
    return False


def value_in_quote(value: str, quote: str, unit: str | None = None) -> bool:
    """The value (with its unit, when given) is stated in its quote.

    Numbers compare exactly (``15`` equals ``15.0``) and only as complete tokens; the unit must
    directly follow that same number, so ``10 psig`` is not found in ``10 barg and 100 psig``.
    An ambiguous numeral (``1,250``) is never interpreted: it must appear exactly as written.
    Other values must occur in the quote on token boundaries, ignoring case.
    """
    quoted = normalise_text(quote)
    try:
        wanted: Fraction | str = parse_number(value)
    except AmbiguousNumberError:
        wanted = re.sub(r"\s+", "", value)
    except UnitError:
        return _bounded(normalise_text(value).casefold(), quoted.casefold())
    return any(
        number == wanted and (not unit or _unit_follows(quoted, end, unit))
        for _, end, number in _numbers(quoted)
    )


def is_number(value: str) -> bool:
    try:
        parse_number(value)
    except AmbiguousNumberError:
        return True
    except UnitError:
        return False
    return True


def _records(text: str) -> list[tuple[str, bool]]:
    """Sentences and table rows of ``text``; the flag marks a table row."""
    paragraph: list[str] = []
    records: list[tuple[str, bool]] = []

    def flush() -> None:
        if paragraph:
            records.extend((r, False) for r in _RECORD_SPLIT.split(" ".join(paragraph)))
            paragraph.clear()

    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("|") or not stripped:
            flush()
            if stripped:
                records.append((stripped, True))
        else:
            paragraph.append(stripped)
    flush()
    return records


def record_mentions(quote: str, text: str, name: str) -> bool:
    """The sentence or table row that holds the quote names ``name`` (a line item)."""
    needle = normalise_text(quote)
    wanted = normalise_text(name).casefold()
    return any(
        _bounded(needle, normalise_text(r)) and _bounded(wanted, normalise_text(r).casefold())
        for r, _ in _records(text)
    )


def record_containing(quote: str, text: str) -> str:
    """The sentence or table row of ``text`` that holds ``quote``, with the header row of its own
    table (the row before a ``---`` separator row) for a table row.

    Empty when no single record holds the quote (it spans records or is not found), so a check
    on the entry fails closed instead of mixing separate catalog entries.
    """
    needle = normalise_text(quote)
    records = _records(text)
    header = ""
    for n, (raw, table) in enumerate(records):
        record = normalise_text(raw)
        if not table:
            header = ""
        elif n + 1 < len(records) and records[n + 1][1] and _is_separator(records[n + 1][0]):
            header = record
        if _bounded(needle, record):
            return f"{header} {record}" if table and header and header != record else record
    return ""


def _is_separator(row: str) -> bool:
    return bool(row.strip()) and set(row) <= set("|-: ")


def names_text(text: str, name: str) -> bool:
    """``name`` occurs in ``text`` on token boundaries, ignoring case."""
    needle = normalise_text(name).casefold()
    return bool(needle) and _bounded(needle, normalise_text(text).casefold())


_TABLE_MARKUP = re.compile(r"\||</?(?:table|thead|tbody|tr|td|th)\b", re.IGNORECASE)


def _names_identifier(text: str, ident: str) -> bool:
    """``ident`` occurs in ``text`` as a whole tag: not inside a longer tag (``X-PSV-101``)."""
    wanted = ident.casefold()
    if not wanted:
        return False
    start = text.find(wanted)
    while start != -1:
        end = start + len(wanted)
        before = text[start - 1] if start else " "
        before2 = text[start - 2] if start > 1 else " "
        after = text[end] if end < len(text) else " "
        after2 = text[end + 1] if end + 1 < len(text) else " "
        glued_before = before.isalnum() or before == "_" or (before in "-./" and before2.isalnum())
        glued_after = after.isalnum() or after == "_" or (after in "-./" and after2.isalnum())
        if not glued_before and not glued_after:
            return True
        start = text.find(wanted, start + 1)
    return False


def scope_mentions_only(
    quote: str, text: str, name: str, others: Collection[str], heading: str | None = None
) -> bool:
    """Heading-scoped evidence: the quote is plain text in a scope, the chunk plus its section
    heading, that names ``name`` as a whole tag and none of ``others``.

    A scope that names any other line item, or that contains table markup of any kind (a row
    split across chunks loses its tag and pipes), never attributes its text to ``name``.
    """
    if _TABLE_MARKUP.search(text):
        return False
    scope = normalise_text(f"{heading or ''}\n{text}").casefold()
    if not _names_identifier(scope, normalise_text(name)):
        return False
    if any(_names_identifier(scope, normalise_text(o)) for o in others):
        return False
    needle = normalise_text(quote)
    return any(_bounded(needle, normalise_text(r)) for r, _ in _records(text))
