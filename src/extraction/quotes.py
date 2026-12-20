"""Deterministic quote and value verification (EXT-01).

A model-proposed quote is only trusted when this code finds it verbatim in the cited source text.
Comparison is exact apart from whitespace, canonical Unicode forms and markdown table pipes (a
quote copied from a table row has no cell separators). Case and wording are never relaxed, and
compatibility characters (superscripts, fullwidth digits) are not folded because that can change
a number.

A match must start and end on token boundaries (``token_edges``): it cannot begin or end inside a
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


def token_edges(hay: str, start: int, end: int) -> bool:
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


def _bounded_spans(needle: str, hay: str) -> list[tuple[int, int]]:
    """Spans of ``needle`` in ``hay`` that begin and end on token boundaries (edge punctuation is
    not part of the span)."""
    lead, trail = _strip_counts(needle)
    if lead + trail >= len(needle):
        return []
    spans: list[tuple[int, int]] = []
    start = hay.find(needle)
    while start != -1:
        if token_edges(hay, start + lead, start + len(needle) - trail):
            spans.append((start + lead, start + len(needle) - trail))
        start = hay.find(needle, start + 1)
    return spans


def _bounded(needle: str, hay: str) -> bool:
    """``needle`` occurs in ``hay`` with token boundaries; edge punctuation is not a boundary."""
    return bool(_bounded_spans(needle, hay))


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
        if not token_edges(text, start, end):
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


def record_mentions(quote: str, text: str, *names: str) -> bool:
    """One sentence or table row holds the quote and names every one of ``names``."""
    needle = normalise_text(quote)
    wanted = [normalise_text(n).casefold() for n in names]
    return any(
        _bounded(needle, normalise_text(r))
        and all(_bounded(w, normalise_text(r).casefold()) for w in wanted)
        for r, _ in _records(text)
    )


def _locate(quote: str, text: str) -> tuple[str, bool, str] | None:
    """The single record of ``text`` holding ``quote`` as (record, is a table row, header row of
    its own table or ""); None when no single record holds it (spans records or not found)."""
    needle = normalise_text(quote)
    records = _records(text)
    header = ""
    for n, (raw, table) in enumerate(records):
        if not table:
            header = ""
        elif n + 1 < len(records) and records[n + 1][1] and _is_separator(records[n + 1][0]):
            header = raw
        if _bounded(needle, normalise_text(raw)):
            return raw, table, header if table and header != raw else ""
    return None


def record_containing(quote: str, text: str) -> str:
    """The sentence or table row of ``text`` that holds ``quote``, with the header row of its own
    table (the row before a ``---`` separator row) for a table row.

    Empty when no single record holds the quote (it spans records or is not found), so a check
    on the entry fails closed instead of mixing separate catalog entries.
    """
    located = _locate(quote, text)
    if located is None:
        return ""
    raw, _, header = located
    return normalise_text(f"{header} {raw}" if header else raw)


def row_containing(quote: str, text: str) -> str:
    """The sentence or table row of ``text`` that holds ``quote``, without its table header and
    with its table pipes (so cells stay distinguishable).

    Empty when no single record holds the quote.
    """
    located = _locate(quote, text)
    return located[0] if located else ""


_FILLER = frozenset("for of in with and the a an to by on at up or is are".split())


def designation_bound(quote: str, text: str, label: str, value: str) -> bool:
    """``value`` is stated, as a whole identifier, as the ``label`` attribute of the entry.

    In a table row the value must sit in the column whose header names ``label``. In a sentence
    it must not follow another attribute's name (``Model L, Orifice J``: ``L`` is the model, not
    the orifice); a value that follows no name at all (``for saturated steam``) is accepted.
    """
    located = _locate(quote, text)
    wanted = normalise_text(value).casefold()
    if located is None or not wanted:
        return False
    raw, table, header = located
    core = re.sub(r"\([^)]*\)", " ", label)
    if table:
        heads = [normalise_text(c) for c in _row_cells(header)]
        cells = [normalise_text(c).casefold() for c in _row_cells(raw)]
        return any(
            names_text(h, core) and _names_identifier(c, wanted)
            for h, c in zip(heads, cells, strict=False)
        )
    entry = normalise_text(raw).casefold()
    names = set(re.findall(r"\w+", core.casefold()))
    claimed = _claimed_in_segment(entry, normalise_text(quote).casefold(), core, wanted)
    if claimed is not None:
        return claimed
    for start in _identifier_starts(entry, wanted):
        previous = re.search(r"([\w-]+)[\s:=]*$", entry[:start])
        if previous is None or previous.group(1) in names | _FILLER:
            return True
    return False


def _claimed_in_segment(entry: str, quote: str, core: str, wanted: str) -> bool | None:
    """Several entries run together without sentence breaks (``Orifice J: ... Orifice L: ...``).

    When the attribute is named with two or more different identifiers, each entry runs from
    ``<attribute> <identifier>:`` to the next such name, and the quote must lie inside the entry
    of the claimed identifier; an identifier that is not introduced that way (``for orifice J``)
    and a quote before the first name belong to no entry. None when there is nothing to
    separate: the attribute is named with at most one identifier.
    """
    phrase = normalise_text(core).casefold()
    if not phrase:
        return None
    intros = [
        m
        for m in re.finditer(rf"(?<!\w){re.escape(phrase)}[\s:=]+([\w][\w./-]*)", entry)
        if m.group(1).strip(".,;:") not in _FILLER or entry[m.end(1) :].startswith(":")
    ]
    if len({m.group(1).rstrip(".,;:") for m in intros}) < 2:
        return None
    ends = [m.start() for m in intros[1:]] + [len(entry)]
    for start, stop in _bounded_spans(quote, entry):
        for intro, end in zip(intros, ends, strict=True):
            if intro.start() <= start and stop <= end:
                ident = intro.group(1).rstrip(".,;:")
                if ident == wanted and entry[intro.end(1) :].lstrip().startswith(":"):
                    return True
    return False


def _is_separator(row: str) -> bool:
    return bool(row.strip()) and set(row) <= set("|-: ")


def _row_cells(row: str) -> list[str]:
    """The cells of a markdown table row; an escaped pipe (``\\|``) is text, not a separator."""
    return re.split(r"(?<!\\)\|", row.strip().removeprefix("|").removesuffix("|"))


def _unit_annotation(head: str) -> str:
    """The unit in the trailing parentheses or brackets of a column header, casefolded."""
    match = re.search(r"[(\[]([^)\]]*)[)\]]\s*$", head)
    return normalise_text(match.group(1)).casefold() if match else ""


def _names_field(head: str, label: str, synonyms: Collection[str]) -> bool:
    """The header, without its unit annotation, is made only of words of the field's label or
    one of its synonyms and includes that name's first word."""
    words = set(re.findall(r"\w+", re.sub(r"[(\[][^)\]]*[)\]]", " ", head).casefold()))
    for name in (label, *synonyms):
        wanted = re.findall(r"\w+", re.sub(r"[(\[][^)\]]*[)\]]", " ", name).casefold())
        if words and words <= set(wanted) and wanted[0] in words:
            return True
    return False


def quantity_in_table_row(
    quote: str, text: str, label: str, synonyms: Collection[str], value: str, unit: str | None
) -> bool | None:
    """Whether a table row states ``value`` for the field in the column that is the field's own.

    None when the quote is not in a table row that has a header (nothing to check). Otherwise
    the quote must be the whole row or the field's own cell, and the field's column
    (``_names_field``) must hold the number: with the unit as the complete annotation of its
    header (``Outlet (inch)`` over ``6``; ``mm^2`` or ``mm/s`` is not ``mm``), or with the unit
    written in the cell (``6 inch``). An ``Inlet`` column is never read as an outlet size.
    """
    located = _locate(quote, text)
    if located is None or not located[1] or not located[2]:
        return None
    raw, _, header = located
    heads = [normalise_text(c) for c in _row_cells(header)]
    cells = [normalise_text(c) for c in _row_cells(raw)]
    whole = normalise_text(quote) == normalise_text(raw)
    for head, cell in zip(heads, cells, strict=False):
        if not _names_field(head, label, synonyms):
            continue
        if not whole and normalise_text(quote) != cell:
            continue  # the quoted cell must be the field's own
        if not is_number(cell):
            if value_in_quote(value, cell, unit):
                return True
        elif value_in_quote(value, cell) and (
            unit is None or _unit_annotation(head) in _unit_names(unit)
        ):
            return True
    return False


def names_text(text: str, name: str) -> bool:
    """``name`` occurs in ``text`` on token boundaries, ignoring case."""
    needle = normalise_text(name).casefold()
    return bool(needle) and _bounded(needle, normalise_text(text).casefold())


_TABLE_MARKUP = re.compile(r"\||</?(?:table|thead|tbody|tr|td|th)\b", re.IGNORECASE)


def _identifier_starts(text: str, ident: str) -> list[int]:
    """Offsets where ``ident`` occurs in the (casefolded) ``text`` as a whole tag."""
    wanted = ident.casefold()
    found: list[int] = []
    start = text.find(wanted) if wanted else -1
    while start != -1:
        end = start + len(wanted)
        before = text[start - 1] if start else " "
        before2 = text[start - 2] if start > 1 else " "
        after = text[end] if end < len(text) else " "
        after2 = text[end + 1] if end + 1 < len(text) else " "
        glued_before = before.isalnum() or before == "_" or (before in "-./" and before2.isalnum())
        glued_after = after.isalnum() or after == "_" or (after in "-./" and after2.isalnum())
        if not glued_before and not glued_after:
            found.append(start)
        start = text.find(wanted, start + 1)
    return found


def _names_identifier(text: str, ident: str) -> bool:
    """``ident`` occurs in ``text`` as a whole tag: not inside a longer tag (``X-PSV-101``)."""
    return bool(_identifier_starts(text, ident))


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
