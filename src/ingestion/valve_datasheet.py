"""Read primary valve tags and numbered technical rows from text-layer PDF datasheets."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass

import pymupdf

_VALVE = r"(?:(?:pressure\s+)?(?:relief|safety)(?:\s+relief)?\s+)?valve"
VALVE_DATASHEET = re.compile(
    rf"(?:{_VALVE}\s+data\s*sheet|data\s*sheet\s+for(?:\s+[\w-]+){{0,4}}\s+{_VALVE})",
    re.IGNORECASE,
)
_ROW = re.compile(r"([0-9]{1,4})[ \t]+([a-z][^\t]*?)[ \t]{2,}(\S.*)", re.IGNORECASE)
_COLUMNS = re.compile(r"[ \t]{2,}")
_TAG_LABEL = re.compile(r"(?:(?:valve|equipment)\s+)?tag(?:\s+(?:no\.?|number|id))?", re.I)
_TAG = re.compile(r"(?=[\w.-]*\d)[a-z0-9]+(?:[._-][a-z0-9]+)*", re.I)
_NOTE = re.compile(r"(?:general\s+)?(?:notes?|remarks?|comments?|references?)\b", re.I)
_TAG_ROW = re.compile(rf"\d+\s+{_TAG_LABEL.pattern}(?=\s|:|$)", re.I)


@dataclass(frozen=True)
class NumberedRow:
    number: int
    label: str
    value: str
    unit: str = ""


def numbered_row(line: str) -> NumberedRow | None:
    match = _ROW.fullmatch(line.strip())
    if match is None:
        return None
    number, label, tail = match.groups()
    if _COLUMNS.search(label):
        return None
    columns = _COLUMNS.split(tail)
    if len(columns) == 1:
        return NumberedRow(int(number), label, columns[0])
    if len(columns) == 2 and not _TAG_LABEL.fullmatch(label):
        return NumberedRow(int(number), label, columns[1], columns[0])
    return None


def native_tag(line: str) -> str | None:
    row = numbered_row(line)
    if (
        row
        and row.number == 1
        and _TAG_LABEL.fullmatch(row.label)
        and not row.unit
        and _TAG.fullmatch(row.value)
    ):
        return row.value
    return None


@dataclass(frozen=True)
class NativeValvePage:
    page: int
    title: str
    tag: str
    tag_quote: str
    rows: tuple[str, ...]


def _valve_page(text: str, page: int) -> NativeValvePage | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    titles = [i for i, line in enumerate(lines) if VALVE_DATASHEET.fullmatch(line)]
    if len(titles) != 1:
        return None
    start = titles[0]
    tags = [i for i in range(start + 1, len(lines)) if _TAG_ROW.match(lines[i])]
    if len(tags) != 1:
        return None
    index = tags[0]
    tag = native_tag(lines[index])
    if not tag or any(_NOTE.match(line) for line in lines[start + 1 : index]):
        return None
    rows: list[str] = []
    previous = 1
    for line in lines[index + 1 :]:
        if _NOTE.match(line):
            break
        row = numbered_row(line)
        if row is None:
            continue
        if row.number <= previous or _NOTE.match(row.label):
            break
        previous = row.number
        rows.append(line)
    return NativeValvePage(page, lines[start], tag, lines[index], tuple(rows))


def read_native_valve_pages(data: bytes, allowed_pages: Collection[int]) -> list[NativeValvePage]:
    """Only use pages already accepted by preparation, retaining their exact native row text."""
    with pymupdf.open(stream=data, filetype="pdf") as document:  # type: ignore[no-untyped-call]
        return [
            record
            for number in sorted(allowed_pages)
            if 1 <= number <= document.page_count
            if (record := _valve_page(document.load_page(number - 1).get_text(sort=True), number))
            is not None
        ]
