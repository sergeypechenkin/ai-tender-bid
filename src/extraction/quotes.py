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
from collections.abc import Collection, Iterator, Sequence
from fractions import Fraction
from typing import Final

from src.extraction.units import AmbiguousNumberError, UnitError, parse_number, unit_aliases
from src.ingestion.valve_datasheet import numbered_row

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


def _stated_unit(text: str, end: int, unit: str) -> str | None:
    rest = text[end:].lstrip(" ")
    folded = rest.casefold()
    for name in sorted(_unit_names(unit), key=len, reverse=True):
        if folded.startswith(name):
            nxt = folded[len(name) : len(name) + 1]
            # A compound unit (kg/h, mm^2, mm²) is a different unit than its prefix.
            if not nxt.isalnum() and nxt not in ("/", "^", "*", "\u00b7"):
                return rest[: len(name)]
    return None


def _quoted_quantity(
    wanted: Fraction | str, quoted: str, unit: str | None
) -> tuple[str, str | None] | None:
    for start, end, number in _numbers(quoted):
        if number == wanted:
            stated = _stated_unit(quoted, end, unit) if unit else None
            if unit is None or stated is not None:
                return quoted[start:end], stated
    return None


def _numeric_token(value: str) -> Fraction | str:
    try:
        return parse_number(value)
    except AmbiguousNumberError:
        return re.sub(r"\s+", "", value)


def quantity_as_written(value: str, quote: str, unit: str | None) -> tuple[str, str | None] | None:
    """Verify a proposed quantity and return the source spelling rather than the model's."""
    return _quoted_quantity(_numeric_token(value), normalise_text(quote), unit)


def value_in_quote(value: str, quote: str, unit: str | None = None) -> bool:
    """The value (with its unit, when given) is stated in its quote.

    Numbers compare exactly (``15`` equals ``15.0``) and only as complete tokens; the unit must
    directly follow that same number, so ``10 psig`` is not found in ``10 barg and 100 psig``.
    An ambiguous numeral (``1,250``) is never interpreted: it must appear exactly as written.
    Other values must occur in the quote on token boundaries, ignoring case.
    """
    quoted = normalise_text(quote)
    try:
        wanted = _numeric_token(value)
    except UnitError:
        return _bounded(normalise_text(value).casefold(), quoted.casefold())
    return _quoted_quantity(wanted, quoted, unit or None) is not None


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


def _with_table_headers(text: str) -> Iterator[tuple[str, bool, str]]:
    records = _records(text)
    header = ""
    for n, (raw, table) in enumerate(records):
        if not table:
            header = ""
        elif n + 1 < len(records) and records[n + 1][1] and _is_separator(records[n + 1][0]):
            header = raw
        yield raw, table, header if table and header != raw else ""


def _locate(quote: str, text: str) -> tuple[str, bool, str] | None:
    """The first single record holding ``quote``, with its table header if any."""
    needle = normalise_text(quote)
    for raw, table, header in _with_table_headers(text):
        if _bounded(needle, normalise_text(raw)):
            return raw, table, header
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
    """The unit in the trailing parentheses or brackets of a column header, as written."""
    match = _TRAILING_UNIT.search(head)
    return normalise_text(match[1] or match[2] or "") if match else ""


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
            unit is None or _unit_annotation(head).casefold() in _unit_names(unit)
        ):
            return True
    return False


def names_text(text: str, name: str) -> bool:
    """``name`` occurs in ``text`` on token boundaries, ignoring case."""
    needle = normalise_text(name).casefold()
    return bool(needle) and _bounded(needle, normalise_text(text).casefold())


_TABLE_MARKUP = re.compile(r"\||</?(?:table|thead|tbody|tr|td|th)\b", re.IGNORECASE)
_TAG_LABEL = r"(?:(?:equipment|valve)\s+)?tag(?:\s+(?:no\.?|number))?"
_TAG_TOKEN = r"[\w][\w./-]*"
_PAGE_ITEM = re.compile(
    rf"(?:(?:#{{1,6}}\s+)?(?:"
    rf"data\s*sheet(?:\s+addendum)?(?:\s+for)?(?:\s*:\s*|\s+)(?P<title>{_TAG_TOKEN})"
    rf"|{_TAG_LABEL}\s*:\s*(?P<label>{_TAG_TOKEN})"
    rf"|\|\s*{_TAG_LABEL}\s*\|\s*(?P<cell>{_TAG_TOKEN})\s*\|"
    rf")|#{{1,6}}\s+(?P<tag>{_TAG_TOKEN}))",
    re.IGNORECASE,
)
_NOTE_LINE = re.compile(r"#*\s*(?:notes?|general|common|remarks?|comments?)\b", re.IGNORECASE)
_NOTE_SCOPE = re.compile(
    r"(?:note\s+\d+[a-z]?\s*\(\s*applies\s+to\s+(?P<note>[^():]+)\)\s*"
    r"|(?:note\s+\d+[a-z]?\s*:\s*)?applies\s+to\s+(?P<direct>[^():]+)):\s*(?P<body>.+)",
    re.IGNORECASE,
)
_TAG_COLUMN = re.compile(_TAG_LABEL, re.IGNORECASE)
_TAGGED_RECORD = re.compile(rf"(?:{_TAG_LABEL}\s+)?(?P<tag>{_TAG_TOKEN}):\s*(?P<body>.+)", re.I)
_LABEL = r"[A-Za-z][\w /().\[\]%-]*"
_LABELLED = re.compile(rf"(?P<label>{_LABEL}):\s*(?P<value>\S.*)")
_PARAMETER_HEADER = re.compile(
    r"\|\s*(?:(?:parameter|field)\s*\||row\s*\|\s*description\s*\|\s*unit\s*\|)\s*value\s*\|",
    re.I,
)
_TAG_LIKE_LABEL = re.compile(r"\b[A-Za-z]+[-_/]?\d+\b")
_TRAILING_UNIT = re.compile(r"\s*(?:\(((?:[^()]|\([^()]*\))*)\)|\[([^\]]*)\])\s*$")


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
    return bool(_identifier_starts(text.casefold(), ident))


def page_item_anchor(texts: Sequence[str], item: str, peers: Collection[str]) -> int | None:
    """Locate a tag heading/row on a complete, single-item datasheet page.

    With no source order across search chunks, a second heading, grid or note section makes
    scope ambiguous. Tolerate only flat label/value rows, never a grid of tagged items.
    """
    anchor = None
    for index, text in enumerate(texts):
        if any(_names_identifier(normalise_text(text), peer) for peer in peers):
            return None
        for line in filter(None, map(str.strip, text.splitlines())):
            pair = _labelled_pair(line)
            matched = _PAGE_ITEM.fullmatch(line)
            if matched or (pair and _TAG_COLUMN.fullmatch(pair[0])):
                if matched:
                    tag = next(tag for tag in matched.groups() if tag is not None)
                elif pair is not None and not pair[2] and re.fullmatch(_TAG_TOKEN, pair[1]):
                    tag = pair[1]
                else:
                    return None
                if tag.casefold() != item.casefold():
                    return None
                if anchor is None:
                    anchor = index
                continue
            if _PARAMETER_HEADER.fullmatch(line) or (
                line.startswith("|") and _is_separator(line) and len(_row_cells(line)) in (2, 4)
            ):
                continue
            if pair is None or _NOTE_LINE.match(pair[0]) or _TAG_LIKE_LABEL.search(pair[0]):
                return None
    return anchor


def _field_label(text: str) -> str:
    label = _TRAILING_UNIT.sub("", text) if _field_unit(text) else text
    return normalise_text(label).casefold()


def _field_unit(text: str) -> str:
    unit = _unit_annotation(text)
    if unit:
        try:
            unit_aliases(unit)
        except UnitError:
            return ""
    return unit


def _labelled_pair(line: str) -> tuple[str, str, str] | None:
    """Label, value and explicit unit cell from a flat datasheet record."""
    if line.startswith("|") and line.endswith("|"):
        cells = [c.strip() for c in _row_cells(line)]
        if len(cells) == 2 and re.fullmatch(_LABEL, cells[0]):
            return cells[0], cells[1], ""
        if len(cells) == 4 and cells[0].isdigit() and re.fullmatch(_LABEL, cells[1]):
            return cells[1], cells[3], cells[2]
    elif not _TABLE_MARKUP.search(line) and (pair := _LABELLED.fullmatch(line)):
        return pair["label"], pair["value"], ""
    return None


def _field_pair(line: str, *, native: bool) -> tuple[str, str, str] | None:
    if not native:
        return _labelled_pair(line)
    row = numbered_row(line)
    return (row.label, row.value, row.unit) if row else None


def has_labelled_field(text: str, names: Collection[str], *, native: bool = False) -> bool:
    wanted = {_field_label(name) for name in names}
    return any(
        pair[1] and _field_label(pair[0]) in wanted
        for line in text.splitlines()
        if (pair := _field_pair(line.strip(), native=native)) is not None
    )


def labelled_item_values(
    quote: str, text: str, label: str, synonyms: Collection[str], *, native: bool = False
) -> list[str]:
    """Value portions of labelled lines that contain this quote and name the requested field."""
    names = {_field_label(name) for name in (label, *synonyms)}
    values = []
    for line in text.splitlines():
        line = line.strip()
        pair = _field_pair(line, native=native)
        if pair and _field_label(pair[0]) in names and quote_in_text(quote, line):
            shown = normalise_text(quote)
            if quote_in_text(shown, pair[1]):
                value = shown
            elif shown == normalise_text(line) or (
                (native or line.startswith("|"))
                and shown
                in (
                    normalise_text(f"{pair[0]} {pair[2]} {pair[1]}"),
                    normalise_text(f"{pair[2]} {pair[1]}"),
                )
            ):
                value = pair[1]
            elif normalise_text(shown.partition(":")[0]) == normalise_text(pair[0]):
                value = shown.partition(":")[2].strip()
            else:
                continue
            if not value:
                continue
            unit = pair[2] or _field_unit(pair[0])
            values.append(f"{value} {unit}" if unit and is_number(value) else value)
    return values


def item_records(
    quote: str, text: str, item: str, peers: Collection[str]
) -> Iterator[tuple[str, str | None]]:
    """Scoped records with their table header, or None for an explicitly scoped note."""
    # A heading or note on its own line is never part of an adjacent prose record.
    lines = []
    for line in text.splitlines():
        clean = line.strip()
        standalone = bool(_PAGE_ITEM.fullmatch(clean) or _NOTE_LINE.match(clean))
        standalone = standalone or clean.casefold().startswith("applies to ")
        tagged = _TAGGED_RECORD.fullmatch(clean)
        if standalone and not clean.startswith("|"):
            lines.append(f"\n{line}\n")
        elif tagged and any(c.isdigit() for c in tagged["tag"]):
            lines.append(f"\n{line}")
        else:
            lines.append(line)
    for raw, table, header in _with_table_headers("\n".join(lines)):
        explicit = _NOTE_SCOPE.fullmatch(raw)
        if explicit:
            tags = re.split(
                r"\s*(?:,\s*(?:and\b)?|\band\b)\s*",
                explicit["note"] or explicit["direct"],
                flags=re.I,
            )
            if (
                all(re.fullmatch(_TAG_TOKEN, tag) for tag in tags)
                and item.casefold() in {tag.casefold() for tag in tags}
                and (quote_in_text(quote, explicit["body"]) or normalise_text(quote) == raw)
            ):
                yield explicit["body"], None
            continue
        if _PAGE_ITEM.fullmatch(raw) or _NOTE_LINE.match(raw) or not quote_in_text(quote, raw):
            continue
        # A tag elsewhere in a row (e.g. a note) does not identify that row's owner.
        if table:
            heads = _row_cells(header) if header else []
            columns = [i for i, head in enumerate(heads) if _TAG_COLUMN.fullmatch(head.strip())]
            cells = _row_cells(raw)
            if len(columns) == 1 and columns[0] < len(cells):
                if cells[columns[0]].strip().casefold() != item.casefold():
                    continue
                yield raw, header
            elif not columns and cells[0].strip().casefold() == item.casefold():
                yield raw, ""
        elif (
            not _TABLE_MARKUP.search(raw)
            and _names_identifier(normalise_text(raw), item)
            and not any(_names_identifier(normalise_text(raw), peer) for peer in peers)
        ):
            tagged = _TAGGED_RECORD.fullmatch(raw)
            if (
                tagged
                and tagged["tag"].casefold() == item.casefold()
                and _labelled_pair(tagged["body"])
            ):
                yield tagged["body"], None
            else:
                yield raw, ""


def item_table_values(
    quote: str, row: str, header: str, label: str, synonyms: Collection[str]
) -> Iterator[tuple[str, str]]:
    """Quoted cells for the requested field and their unit annotation, if present."""
    names = {_field_label(name) for name in (label, *synonyms)}
    whole = normalise_text(quote) == normalise_text(row)
    for head, cell in zip(_row_cells(header), _row_cells(row), strict=False):
        cell = cell.strip()
        if _field_label(head) in names and (whole or quote_in_text(quote, cell)):
            yield (cell if whole else quote), _field_unit(head.strip())


def tagged_quantity_values(
    quote: str, record: str, label: str, synonyms: Collection[str]
) -> list[str] | None:
    """Bind quantities in a tagged property list to their own labels, not neighboring ones."""
    tagged = _TAGGED_RECORD.fullmatch(record)
    if tagged is None:
        return None
    names = [_field_label(n) for n in (label, *synonyms)]
    values = []
    labelled = False
    for clause in re.split(r";|,(?=\s+[A-Za-z])", tagged["body"]):
        clause = normalise_text(clause).rstrip(".")
        numbers = _numbers(clause)
        if not numbers:
            continue
        head = clause[: numbers[0][0]].strip().rstrip(" =:")
        head = re.sub(r"\s+(?:shall be|is|of)$", "", head, flags=re.I)
        if not re.fullmatch(_LABEL, head):
            continue
        labelled = True
        actual = _field_label(head)
        if actual in names or (
            not _unit_annotation(actual)
            and any(not _unit_annotation(n) and _names_field(actual, n, ()) for n in names)
        ):
            if quote_in_text(quote, clause):
                values.append(quote)
            elif quote_in_text(clause, quote):
                values.append(clause)
    return values if labelled else None
