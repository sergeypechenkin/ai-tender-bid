"""Discover grounded requested-valve identities from prepared RFQ source blocks."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from src.ingestion.extract import Block
from src.ingestion.valve_datasheet import VALVE_DATASHEET, native_tag
from src.shared.schemas import FileRole, PackageFile

_Scope = Literal["requested", "excluded", "reference", "ambiguous", "unconfirmed"]
_IssueCode = Literal[
    "source_unavailable", "unresolved_identity", "ambiguous_inclusion", "conflicting_inclusion"
]

_TAG = re.compile(r"(?i)(?=[a-z0-9._-]*\d)[a-z0-9]+(?:[._-][a-z0-9]+)*")
_VALVE_TAG = re.compile(
    r"(?i)(?<![\w./-])(?:\d+[._-])?(?:psv|prv|srv|rv|sv)[._-]?"
    r"\d+[a-z0-9]*(?:[._-][a-z0-9]+)*(?![\w/-]|\.[a-z0-9])"
)
_COMPACT_RANGE = re.compile(r"\b(?:psv|prv|srv|rv|sv)[._-]?\d+\s*/\s*\d", re.I)
_VALVE = re.compile(r"\bvalves?\b", re.I)
_TAG_LABEL = re.compile(
    r"(?i)^(?:please\s+quote\s+)?((?:(?:valve|equipment)\s+)?"
    r"tag(?:\s+(?:no\.?|number|id))?)\s*[:=]\s*(.*)"
)
_TAG_HEADER = re.compile(r"(?i)(?:(?:equipment|valve)\s+)?tag(?:\s+(?:no\.?|number|id))?")
_MISSING_TAG = re.compile(r"(?i)(?:\[?(?:tbd|vtc|unknown)\]?|[-–—])?")
_SCOPE_HEADER = re.compile(r"(?i)(?:rfq scope|scope|in scope|quote|include)\??")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_NON_REQUEST_DATASHEET_STATUS = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:(?:(?:document|data\s*sheet|revision)[ \t]+)?status[ \t]*:"
    r"|(?:this[ \t]+)?(?:document|data\s*sheet)[ \t]+is)\s*"
    r"(?:for[ \t]+(?:information|reference)(?:[ \t]+only)?|reference[ \t-]+only"
    r"|out[ \t]+of[ \t]+scope|excluded)\.?[ \t]*$",
    re.I | re.M,
)
_PARAMETER_HEADERS = ["row", "description", "unit", "value"]
_REFERENCE_REVISION_STATUSES = frozenset({"for_information", "for_reference", "reference_only"})
_SECTION_SCOPE = re.compile(
    r"(?i)(?:requested (?:valves|items|equipment)|(?:valves|items|equipment) "
    r"to (?:quote|be quoted)|scope of (?:supply|quotation)|quotation scope|"
    r"out of scope|excluded (?:valves|items|equipment)|exclusions|"
    r"(?:for )?reference only|reference (?:valves|items|equipment))"
)
_REQUEST = re.compile(
    r"(?:^quote(?=\s|:)|^(?:required|requested)\s+valves?\s*:|"
    r"\b(?:please\s+(?:quote|(?:provide|submit)\s+a\s+(?:quotation|quote)\s+for)|"
    r"include\s+in\s+(?:the\s+)?(?:scope|quote)|"
    r"(?:is|are)\s+(?:requested|required)\s+for\s+(?:quotation|supply)|"
    r"(?:is|are)\s+in\s+scope|(?:to|shall|must)\s+be\s+quoted)\b)",
    re.I,
)
_EXCLUDE = re.compile(
    r"\b(?:out[\s-]+of[\s-]+scope|exclud(?:e|ed|es|ing)|do\s+not\s+(?:quote|include)|"
    r"no\s+valves?\s+(?:are\s+)?(?:requested|required|to\s+be\s+quoted)|"
    r"not\s+(?:in\s+(?:the\s+)?scope|to\s+be\s+quoted|for\s+quotation|requested|included))\b",
    re.I,
)
_REFERENCE = re.compile(
    r"\b(?:reference[\s-]+only|for\s+reference|reference\s+(?:valves?|items?|equipment|tags?)|"
    r"(?:existing|installed)\s+(?:valves?\s+)?(?:psv|prv|srv|rv|sv)[._-]?\d|"
    r"(?:is|are|was|were)\s+(?:already\s+)?installed|"
    r"(?:compar(?:e|ed)\s+(?:to|with)|connected\s+to|associated\s+with)|"
    r"(?:see|refer\s+to)\s+(?:drawing|datasheet|data\s+sheet))\b",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:optional|alternatives?|if\s+(?:required|needed|applicable)|"
    r"(?:scope|inclusion)\s*(?:is|:)?\s*(?:tbd|vtc)|"
    r"(?:may|might)\s+(?:be\s+)?(?:required|included|quoted))\b",
    re.I,
)
_LIST_PREFIX = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)?")
_HTML_TABLE = re.compile(r"<table\b[^>]*>.*?</table>", re.I | re.S)
_HTML_ROW = re.compile(r"<tr\b[^>]*>.*?</tr>", re.I | re.S)
_HTML_CELL = re.compile(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", re.I | re.S)
_HTML_SPAN = re.compile(r"\b(?:rowspan|colspan)\s*=", re.I)
_HTML_MARKUP = re.compile(r"<[^>]+>")
_PIPE = re.compile(r"(?<!\\)\|")
_TABLE_RULE = re.compile(r":?-{3,}:?")
_LIST_JOIN = re.compile(r"(?:[\s,;&*`]|\band\b)*", re.I)


@dataclass(frozen=True)
class ScopeEvidence:
    quote: str
    page: int | None
    locator: str | None


@dataclass(frozen=True)
class ValveEvidence:
    file_id: str
    source_document: str
    page: int | None
    locator: str | None
    quote: str
    revision: str | None = None
    scope: ScopeEvidence | None = None
    table_header: ScopeEvidence | None = None


@dataclass(frozen=True)
class RequestedValve:
    item_id: str
    equipment_tag: str
    evidence: tuple[ValveEvidence, ...]


@dataclass(frozen=True)
class ValveIssue:
    code: _IssueCode
    evidence: tuple[ValveEvidence, ...] = ()
    equipment_tag: str | None = None
    file_id: str | None = None


@dataclass(frozen=True)
class ValveInventory:
    items: tuple[RequestedValve, ...]
    issues: tuple[ValveIssue, ...]


@dataclass(frozen=True)
class _Mention:
    scope: _Scope
    evidence: ValveEvidence
    tag: str | None = None


def _scope(text: str) -> _Scope | None:
    if _EXCLUDE.search(text) or text.casefold() == "exclusions":
        return "ambiguous" if _REQUEST.match(text) else "excluded"
    if _REFERENCE.search(text):
        # A record that asks to quote and also names reference equipment is not safely separable.
        return "ambiguous" if _REQUEST.search(text) else "reference"
    if _UNCERTAIN.search(text):
        return "ambiguous"
    return "requested" if _REQUEST.search(text) else None


def _row_scope(text: str) -> _Scope:
    normalized = text.casefold()
    if normalized in {"yes", "in", "include", "included", "required", "requested", "quote"}:
        return "requested"
    if normalized in {"no", "out", "not included", "not required"}:
        return "excluded"
    if normalized == "reference":
        return "reference"
    return _scope(text) or "ambiguous"


def _records(text: str, is_csv: bool) -> Iterator[tuple[str, list[str] | None]]:
    if is_csv:
        lines = text.splitlines(keepends=True)
        reader = csv.reader(lines)
        start = 0
        for cells in reader:
            yield "".join(lines[start : reader.line_num]).strip(), [c.strip() for c in cells]
            start = reader.line_num
        return
    end = 0
    for table in _HTML_TABLE.finditer(text):
        yield from _markdown_records(text[end : table.start()])
        yield "", None
        markup = table.group()
        aligned = not _HTML_SPAN.search(markup)
        for row in _HTML_ROW.finditer(markup):
            quote = row.group()
            cells = (
                [_HTML_MARKUP.sub(" ", c).strip() for c in _HTML_CELL.findall(quote)]
                if aligned
                else []
            )
            yield quote, cells
        yield "", None
        end = table.end()
    yield from _markdown_records(text[end:])


def _markdown_records(text: str) -> Iterator[tuple[str, list[str] | None]]:
    for line in text.splitlines():
        quote = line.strip()
        cells = (
            [c.strip() for c in _PIPE.split(quote[1:-1])]
            if quote.startswith("|") and quote.endswith("|")
            else None
        )
        yield quote, cells


def _tag_values(value: str) -> tuple[str, ...]:
    value = value.strip(" *`")
    if _TAG.fullmatch(value):
        return (value,)
    return tuple(dict.fromkeys(match.group() for match in _VALVE_TAG.finditer(value)))


def _competing_primary_rows(records: Sequence[tuple[str, list[str] | None]], start: int) -> bool:
    tags: set[str] = set()
    for index in range(start, len(records)):
        _, cells = records[index]
        if not cells or [c.casefold() for c in cells] == _PARAMETER_HEADERS:
            break
        if len(cells) == 4 and _TAG_HEADER.fullmatch(cells[1]):
            tags.add(cells[3].strip(" *`").casefold())
            if len(tags) > 1:
                return True
    return False


def _mentions(file: PackageFile, blocks: Sequence[Block]) -> Iterator[_Mention]:
    headings: dict[int, tuple[_Scope | None, ScopeEvidence]] = {}
    section = None
    headers: list[str] = []
    header_evidence = None
    competing_primary_rows = False
    is_csv = file.mime_type == "text/csv"
    is_datasheet = file.doc_type == "datasheet"
    is_pdf_datasheet = is_datasheet and file.mime_type == "application/pdf"
    blocked_pages: set[int | None] = set()
    primary_tags: dict[int | None, set[str]] = defaultdict(set)
    non_request_datasheet = is_datasheet and (
        (file.revision_status or "").casefold() in _REFERENCE_REVISION_STATUSES
        or any(_NON_REQUEST_DATASHEET_STATUS.search(block.text) for block in blocks)
    )
    for block in blocks:
        if block.page is None and not block.locator:
            continue
        if is_pdf_datasheet and block.method == "native":
            title, _, quote = block.text.partition("\n")
            tag = native_tag(quote)
            if (
                tag
                and VALVE_DATASHEET.fullmatch(title)
                and _scope(title) not in {"excluded", "reference", "ambiguous"}
                and not non_request_datasheet
                and block.page not in blocked_pages
                and not any(scope in {"excluded", "reference"} for scope, _ in headings.values())
                and not (primary_tags[block.page] - {tag.casefold()})
            ):
                yield _Mention(
                    "requested",
                    ValveEvidence(
                        file.id,
                        file.name,
                        block.page,
                        block.locator,
                        quote,
                        file.revision,
                        ScopeEvidence(title, block.page, block.locator),
                    ),
                    tag,
                )
            continue
        if block.section != section:
            headings.clear()
            section = block.section
        if not is_csv:
            headers = []
            header_evidence = None
        records = list(_records(block.text, is_csv))
        for record_index, (quote, cells) in enumerate(records):
            if not quote:
                if not is_csv:
                    headers = []
                    header_evidence = None
                continue
            heading = _HEADING.fullmatch(quote)
            title = (heading[2] if heading else quote).rstrip(":").strip()
            scope_title = bool(_SECTION_SCOPE.fullmatch(title))
            datasheet_title = is_datasheet and bool(VALVE_DATASHEET.fullmatch(title))
            if heading or scope_title or datasheet_title:
                level = len(heading[1]) if heading else 1
                headings = {depth: value for depth, value in headings.items() if depth < level}
                heading_scope = (_scope(title) or "requested") if scope_title else None
                if heading_scope in {"excluded", "reference"}:
                    blocked_pages.add(block.page)
                headings[level] = (
                    heading_scope,
                    ScopeEvidence(quote, block.page, block.locator),
                )
                if scope_title:
                    continue

            scope = None
            tag_label = None
            tags: tuple[str, ...] = ()
            uncertain = False
            table_header = None
            datasheet_primary = False
            text = title
            if cells is None:
                headers = []
                header_evidence = None
                text = _LIST_PREFIX.sub("", text, count=1)
                scope = _scope(text)
                label = _TAG_LABEL.match(text)
                if label:
                    tag_label = label[1]
                    tags = _tag_values(label[2])
                    uncertain = not _TAG.fullmatch(label[2].strip(" *`"))
            elif not cells and quote.lower().startswith("<tr"):
                text = _HTML_MARKUP.sub(" ", quote)
                scope = "ambiguous"
            elif not cells or all(_TABLE_RULE.fullmatch(c) for c in cells):
                continue
            elif is_datasheet and [c.casefold() for c in cells] == _PARAMETER_HEADERS:
                headers = _PARAMETER_HEADERS
                header_evidence = ScopeEvidence(quote, block.page, block.locator)
                competing_primary_rows = _competing_primary_rows(records, record_index + 1)
                if competing_primary_rows:
                    blocked_pages.add(block.page)
                continue
            elif headers == _PARAMETER_HEADERS:
                if len(cells) != 4 or not _TAG_HEADER.fullmatch(cells[1]):
                    continue
                if non_request_datasheet:
                    continue
                datasheet_primary = True
                tag_label = cells[1]
                table_header = header_evidence
                tags = _tag_values(cells[3])
                scope = _scope(" ".join(cells[2:]))
                uncertain = (
                    competing_primary_rows
                    or not cells[0].isdecimal()
                    or cells[2].casefold() not in {"", "-", "–", "—", "n/a"}
                    or not _TAG.fullmatch(cells[3].strip(" *`"))
                )
            elif (
                len(cells) == 2
                and _TAG_HEADER.fullmatch(cells[0])
                and (
                    _VALVE_TAG.search(cells[1])
                    or _TAG.fullmatch(cells[1].strip(" *`"))
                    or (file.doc_type == "datasheet" and _MISSING_TAG.fullmatch(cells[1]))
                )
            ):
                tag_label = cells[0]
                text = " ".join(cells)
                tags = _tag_values(cells[1])
                uncertain = not _TAG.fullmatch(cells[1].strip(" *`"))
            elif any(_TAG_HEADER.fullmatch(c) for c in cells):
                headers = cells
                header_evidence = ScopeEvidence(quote, block.page, block.locator)
                continue
            else:
                text = " ".join(cells)
                if len(headers) == len(cells):
                    for col, header in enumerate(headers):
                        if _TAG_HEADER.fullmatch(header):
                            uncertain = tag_label is not None or not _TAG.fullmatch(
                                cells[col].strip(" *`")
                            )
                            tag_label = header
                            tags = _tag_values(cells[col])
                            table_header = header_evidence
                        elif _SCOPE_HEADER.fullmatch(header) and cells[col]:
                            declared = _row_scope(cells[col])
                            scope = declared if scope is None or scope == declared else "ambiguous"
                if scope is None:
                    scope = _scope(text)
                    peers = {m.group().casefold() for m in _VALVE_TAG.finditer(text)}
                    if tag_label and scope and peers.difference(tag.casefold() for tag in tags):
                        scope = "ambiguous"

            if tag_label is None:
                tags = tuple(match.group() for match in _VALVE_TAG.finditer(text))
                compact_range = bool(_COMPACT_RANGE.search(text))
                uncertain = compact_range or bool(tags and re.search(r"\bthrough\b", text, re.I))
                if compact_range and scope is None:
                    scope = "ambiguous"
                if len(tags) > 1 and re.search(r"\bor\b", text, re.I):
                    scope = "ambiguous"
            else:
                compact_range = False

            inherited, context = next(reversed(headings.values())) if headings else (None, None)
            for ancestor, origin in reversed(headings.values()):
                if ancestor in {"excluded", "reference"}:
                    inherited, context = ancestor, origin
                    break
            starts_with_tag = bool(_VALVE_TAG.match(_LIST_PREFIX.sub("", text, count=1)))
            valve = bool(
                _VALVE.search(text)
                or any(_VALVE_TAG.fullmatch(tag) for tag in tags)
                or (tag_label and _VALVE.search(tag_label))
                or (tag_label and context and _VALVE.search(context.quote))
                or compact_range
            )
            if not valve:
                continue
            if inherited in {"excluded", "reference"} or (
                scope is None and inherited and (tag_label or starts_with_tag or not tags)
            ):
                scope = inherited
                if (
                    scope == "requested"
                    and tag_label is None
                    and len(tags) > 1
                    and not _LIST_JOIN.fullmatch(_VALVE_TAG.sub("", text))
                ):
                    scope = "ambiguous"
            elif (
                datasheet_primary
                and scope is None
                and context is not None
                and VALVE_DATASHEET.fullmatch(
                    _HEADING.sub(r"\2", context.quote).rstrip(":").strip()
                )
            ):
                # A primary parameter row can establish an item only in a titled valve datasheet.
                scope = "requested"
            else:
                context = None
            if scope == "reference":
                continue
            if scope is None and file.doc_type in {"drawing", "standard"}:
                continue
            if not tags and scope not in {"requested", "ambiguous"} and not tag_label:
                continue
            if uncertain:
                tags = ()
            if datasheet_primary and scope == "requested":
                primary_tags[block.page].update(tag.casefold() for tag in tags)
            evidence = ValveEvidence(
                file.id,
                file.name,
                block.page,
                block.locator,
                quote,
                file.revision,
                context,
                table_header,
            )
            for tag in tags or (None,):
                yield _Mention(scope or "unconfirmed", evidence, tag)


def discover_requested_valves(
    files: Sequence[PackageFile],
    blocks_by_file: Mapping[str, Sequence[Block]],
    *,
    source_order: Sequence[str] = (),
) -> ValveInventory:
    """Discover confirmed tags and separately report unresolved identities or inclusion.

    ``source_order`` is a preserved RFQ order of prepared file IDs, not a completion order.
    Unlisted files use (case-folded path, exact path, file ID) after listed files. Blocks use
    numerical page order (stable within a page), then native parser order for sections/rows.
    """
    order = {file_id: index for index, file_id in reversed(list(enumerate(source_order)))}
    templates = [file for file in files if file.role is FileRole.TEMPLATE_TO_FILL]
    template_ids = {file.duplicate_of or file.id for file in templates}
    template_hashes = {file.sha256 for file in templates}
    by_id = {file.id: file for file in files}
    seen: set[str] = set()
    active: dict[str, list[_Mention]] = defaultdict(list)
    historical: dict[str, list[_Mention]] = defaultdict(list)
    confirmed_order: dict[str, None] = {}
    issues: list[ValveIssue] = []

    for file in sorted(
        files, key=lambda f: (order.get(f.id, len(source_order)), f.name.casefold(), f.name, f.id)
    ):
        canonical = file.duplicate_of or file.id
        original = by_id.get(canonical, file)
        if (
            file.role is not FileRole.SOURCE
            or canonical in template_ids
            or {file.sha256, original.sha256} & template_hashes
            or canonical in seen
        ):
            continue
        seen.add(canonical)
        blocks = blocks_by_file.get(canonical, blocks_by_file.get(file.id, ()))
        if not blocks or any((block.page is None and not block.locator) for block in blocks):
            issues.append(ValveIssue("source_unavailable", file_id=file.id))
        superseded = (
            "superseded" in file.revision_flags
            or (file.revision_status or "").casefold() == "superseded"
        )
        for mention in _mentions(file, sorted(blocks, key=lambda b: (b.page is None, b.page or 0))):
            if mention.tag is None:
                if not superseded and mention.scope != "excluded":
                    issues.append(ValveIssue("unresolved_identity", (mention.evidence,)))
                continue
            key = mention.tag.casefold()
            if superseded:
                if mention.scope == "requested":
                    historical[key].append(mention)
                continue
            active[key].append(mention)
            if mention.scope == "requested":
                confirmed_order.setdefault(key, None)

    items: list[RequestedValve] = []
    for key in confirmed_order:
        mentions = active[key]
        inclusions = tuple(m.evidence for m in mentions if m.scope == "requested")
        tag = next(m.tag for m in mentions if m.scope == "requested")
        if any(m.scope == "excluded" for m in mentions):
            evidence = tuple(m.evidence for m in mentions)
            issues.append(ValveIssue("conflicting_inclusion", evidence, tag))
        elif tag is not None:
            earlier = tuple(m.evidence for m in historical.get(key, ()))
            items.append(RequestedValve(key, tag, inclusions + earlier))
    for key, mentions in active.items():
        if any(m.scope == "excluded" for m in mentions):
            continue
        uncertain = [m for m in mentions if m.scope == "ambiguous"]
        if key not in confirmed_order:
            uncertain = [*mentions, *historical.get(key, ())]
        if uncertain:
            evidence = tuple(m.evidence for m in uncertain)
            issues.append(ValveIssue("ambiguous_inclusion", evidence, mentions[0].tag))
    for key, mentions in historical.items():
        if key not in active:
            evidence = tuple(m.evidence for m in mentions)
            issues.append(ValveIssue("ambiguous_inclusion", evidence, mentions[0].tag))
    return ValveInventory(tuple(items), tuple(issues))
