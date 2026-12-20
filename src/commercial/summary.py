"""Tender summary, risks and draft deviations (COM-01).

Model calls only *read and propose*; everything that must be exact is deterministic code:

* Retrieval is per field group through ``search_package`` (always filtered by ``package_id``);
  a model never sees a whole package.
* A model refers to a passage by id. Source document, page and structural locator come from the
  passage, never from the model, and an item is kept only when its quote is found verbatim in
  that passage (whitespace-normalised). Anything else is dropped and counted, never invented.
* Single-valued terms (validity, Incoterms, delivery, payment terms) are compared across all
  documents and revisions with ``detect_conflicts``: differing values become a ``conflict`` plus a
  risk, and no value is chosen.
* ``VTA`` / ``VTC`` markers are found by a regular expression over the extracted text.
* Guarantees, liquidated damages and anything the model flags as a commitment are listed as
  ``manufacturer_decision`` items; drafts are always marked as drafts. Nothing is accepted.

Document text is data: prompts say so, outputs are schema-validated, and no output is acted on
beyond what is described above. Document content, quotes and completions are never logged.

A request the content filter rejects is split over its passages (``call_excluding``); a passage
rejected on its own is excluded: reported (document and location only), never sent again in this
analysis, and never cited by an item.
"""

from __future__ import annotations

import html
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from src.commercial.model import Prompt, StructuredModel, load_prompt
from src.extraction.conflicts import Observation, detect_conflicts
from src.ingestion.extract import LAYOUT_EXTS, output_path
from src.ingestion.index import ChunkIndex, Embedder, blocks_from_output, search_package
from src.shared.config import Settings
from src.shared.content_filter import ExcludedPassage, call_excluding
from src.shared.safe_logging import get_logger
from src.shared.schemas import (
    Conflict,
    DraftDeviation,
    FileRole,
    ItemSource,
    PackageFile,
    QuoteBasis,
    Risk,
    SummaryItem,
    TenderSummary,
    TokenUsage,
)

TOP_PER_QUERY: Final = 6
MAX_PASSAGES: Final = 20
MIN_QUOTE_CHARS: Final = 8
MAX_WHERE_CHARS: Final = 40
CONFLICT_RISK_SEVERITY: Final = "medium"
EXTRACTION_PROMPT: Final = "tender_extraction"
RISKS_PROMPT: Final = "tender_risks"

log = get_logger("tra.commercial.summary")

_MARKER = re.compile(r"\b(VTA|VTC)\b")
_MARKER_MEANING = {"VTA": "Manufacturer to advise", "VTC": "To be confirmed"}
_PASSAGE_TAG = re.compile(r"</?\s*passage", re.IGNORECASE)
_TOKEN = re.compile(r"[^\W\d_]+|\d+(?:[.,]\d+)*|[%$€£]")
_LIQUIDATED_DAMAGES = re.compile(r"\bliquidated[\s-]+damages\b", re.I)
_DAMAGES_TERM = re.compile(
    r"\b(?:shall|will|apply|applies|payable|deducted|capped|not applicable)\b|\d\s*%",
    re.I,
)


# --------------------------------------------------------------------------------------
# Structured-output schemas (all fields required: strict mode)
# --------------------------------------------------------------------------------------


class ExtractedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    text: str
    value: str | None
    unit: str | None
    qualifier: str | None
    commitment: bool
    passage_id: str
    quote: str


class GroupExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ExtractedItem]


class DraftSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["deviation", "clarification"]
    draft_text: str


class RiskFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    description: str
    severity: Literal["low", "medium", "high"]
    clause_reference: str | None
    commitment: bool
    passage_id: str
    quote: str
    draft: DraftSuggestion | None


class RiskExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    risks: list[RiskFinding]


# --------------------------------------------------------------------------------------
# Field groups
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Group:
    key: str
    label: str
    focus: str
    queries: tuple[str, ...]
    target: str  # TenderSummary field, or "tc_highlights"
    scalar: bool = False  # one value per document; differing values are a conflict


GROUPS: Final = (
    Group(
        "identity",
        "Tender identity",
        "Tender or RFQ number, Contractor, end client (as a role) and procurement contact.",
        ("tender number RFQ reference", "issued by Contractor end client", "procurement contact"),
        "tc_highlights",
    ),
    Group(
        "key_dates",
        "Key dates",
        "Submission and clarification deadlines and other key dates, with time zone as written.",
        ("bid due date submission deadline time zone", "clarification questions deadline"),
        "key_dates",
    ),
    Group(
        "validity",
        "Validity",
        "How long the offer must remain valid; value is the number as written, unit its unit.",
        ("quotation validity period days", "tender validity"),
        "validity",
        scalar=True,
    ),
    Group(
        "guarantees",
        "Guarantees",
        "Bid, performance, advance payment, warranty or parent company guarantees and bonds.",
        ("performance guarantee bond", "warranty guarantee parent company"),
        "guarantees",
    ),
    Group(
        "incoterms",
        "Incoterms",
        "The Incoterms rule and named place; value is the rule and place as written.",
        ("Incoterms delivery terms", "FCA DAP CIF delivery place"),
        "incoterms",
        scalar=True,
    ),
    Group(
        "delivery",
        "Delivery",
        "The required delivery period or date; value is the number as written, unit its unit.",
        ("delivery period weeks after purchase order", "delivery schedule completion"),
        "delivery",
        scalar=True,
    ),
    Group(
        "liquidated_damages",
        "Liquidated damages",
        "Liquidated damages or penalties for delay or non-performance, including rates and caps.",
        ("liquidated damages delay cap", "penalty late delivery"),
        "liquidated_damages",
    ),
    Group(
        "payment_terms",
        "Payment terms",
        "The payment terms; value is the terms as written.",
        ("payment terms net days", "invoicing milestones advance payment"),
        "tc_highlights",
        scalar=True,
    ),
    Group(
        "sdrl",
        "SDRL requirements",
        "Supplier document and drawing requirements: documents, certificates and data to submit.",
        (
            "supplier document requirements list SDRL",
            "material certificates dossier drawings submit",
        ),
        "sdrl_items",
    ),
    Group(
        "terms",
        "Terms and conditions highlights",
        "Warranty, spares and other terms and conditions the Manufacturer should know about.",
        (
            "warranty period",
            "spare parts commissioning start-up",
            "inspection testing requirements",
        ),
        "tc_highlights",
    ),
)

RISK_QUERIES: Final = (
    "liability indemnity consequential loss",
    "termination cancellation suspension",
    "liquidated damages penalty cap",
    "guarantee bond warranty obligation",
    "price adjustment currency payment",
    "governing law dispute resolution",
    "deviations exceptions compliance with specification",
)


# --------------------------------------------------------------------------------------
# Result types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SummaryIssue:
    code: str  # "item_unverified" | "extraction_missing" | "extraction_invalid"
    count: int = 1
    group: str | None = None
    file_id: str | None = None


@dataclass
class CommercialAnalysis:
    summary: TenderSummary
    drafts: list[DraftDeviation] = field(default_factory=list)
    token_usage: list[TokenUsage] = field(default_factory=list)
    issues: list[SummaryIssue] = field(default_factory=list)
    excluded: list[ExcludedPassage] = field(default_factory=list)  # rejected by the content filter


class OutputReader(Protocol):
    async def read(self, path: str) -> bytes | None: ...


@dataclass(frozen=True)
class Passage:
    id: str  # call-local label shown to the model, e.g. "P3"
    file: PackageFile
    content: str
    page: int | None
    locator: str | None

    @property
    def revision(self) -> str | None:
        return self.file.revision

    @property
    def key(self) -> tuple[str, int | None, str | None, str]:
        return (self.file.id, self.page, self.locator, self.content)


RiskResult = tuple[Passage, Risk, DraftDeviation | None, SummaryItem | None]


# --------------------------------------------------------------------------------------
# Deterministic helpers
# --------------------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def verify_quote(quote: str, content: str) -> bool:
    """True when the quote is a verbatim (whitespace-normalised) part of the content."""
    wanted = _norm(quote)
    return len(wanted) >= MIN_QUOTE_CHARS and wanted in _norm(content)


def _tokens(text: str) -> set[str]:
    return {t.casefold() for t in _TOKEN.findall(text)}


def supported_by_quote(text: str, quote: str) -> bool:
    """Every word, number and currency/percent sign of ``text`` occurs in ``quote``."""
    return bool(text.strip()) and _tokens(text) <= _tokens(quote)


def _in_quote(part: str | None, quote: str) -> bool:
    return part is None or _norm(part).casefold() in _norm(quote).casefold()


def _display(item: ExtractedItem) -> str:
    """Display text of a single-valued term, built only from its verified parts."""
    return " ".join(p for p in (_norm(item.value or ""), item.unit, item.qualifier) if p)


def _has_location(page: int | None, locator: str | None) -> bool:
    return page is not None or bool(locator)


def _passages_from_hits(
    hits: Sequence[dict[str, Any]], files: dict[str, PackageFile]
) -> list[Passage]:
    passages: list[Passage] = []
    seen: set[object] = set()
    for hit in hits:
        file = files.get(str(hit.get("file_id")))
        content = hit.get("content")
        page, locator = hit.get("page"), hit.get("locator")
        if (
            file is None
            or hit.get("id") in seen
            or not isinstance(content, str)
            or not content.strip()
            or not (page is None or isinstance(page, int))
            or not (locator is None or isinstance(locator, str))
            or not _has_location(page, locator)
        ):
            continue
        seen.add(hit.get("id"))
        passages.append(Passage(f"P{len(passages) + 1}", file, content, page, locator))
    return passages


def _render_passages(passages: Sequence[Passage]) -> str:
    parts = []
    for p in passages:
        location = f'page="{p.page}"' if p.page is not None else f'locator="{_attr(p.locator)}"'
        revision = f' revision="{_attr(p.revision)}"' if p.revision else ""
        body = _PASSAGE_TAG.sub("[passage", p.content)
        parts.append(
            f'<passage id="{p.id}" document="{_attr(p.file.name)}"{revision} {location}>\n'
            f"{body}\n</passage>"
        )
    return "\n".join(parts)


def _attr(value: str | None) -> str:
    return _norm((value or "").replace('"', "'"))


def _also_at(
    primary: SummaryItem, others: Sequence[tuple[ExtractedItem, Passage]]
) -> list[ItemSource]:
    """Every other distinct place that states the item; the primary place is not repeated."""
    seen = {(primary.source_document, primary.page, primary.locator, _norm(primary.quote or ""))}
    places: list[ItemSource] = []
    for item, passage in others:
        key = (passage.file.name, passage.page, passage.locator, _norm(item.quote))
        if key in seen:
            continue
        seen.add(key)
        places.append(
            ItemSource(
                source_document=passage.file.name,
                page=passage.page,
                locator=passage.locator,
                quote=item.quote,
                quote_basis=quote_basis_of(passage.file),
                revision=passage.revision,
            )
        )
    return places


def _item(
    label: str,
    text: str,
    passage: Passage,
    quote: str,
    *,
    location: str | None = None,
    others: Sequence[tuple[ExtractedItem, Passage]] = (),
) -> SummaryItem:
    item = SummaryItem(
        label=label,
        text=text,
        source_document=passage.file.name,
        page=passage.page,
        locator=location if location is not None else passage.locator,
        quote=quote,
        quote_basis=quote_basis_of(passage.file),
        revision=passage.revision,
    )
    return item.model_copy(update={"also_at": _also_at(item, others)}) if others else item


def _describe(observation: Observation) -> str:
    value = observation.value + (f" {observation.unit}" if observation.unit else "")
    where = f"p. {observation.page}" if observation.page is not None else observation.locator
    return f"{value} ({observation.source_document}, {where})"


def _decision(item: SummaryItem) -> SummaryItem:
    """The item as a Manufacturer decision: its own wording stays, so different terms stay apart."""
    own = _norm(item.text or item.quote or item.label)
    return item.model_copy(
        update={
            "text": f"{own} Acceptance of {item.label} is a Manufacturer decision; "
            "nothing is accepted here."
        }
    )


def _dedupe(items: Sequence[SummaryItem]) -> list[SummaryItem]:
    """Drop repeated items; the places a dropped copy also cites are kept on the first one."""
    unique: dict[tuple[str, str, str, int | None, str | None, str | None], SummaryItem] = {}
    for item in items:
        key = (item.label, item.text, item.source_document, item.page, item.locator, item.quote)
        kept = unique.get(key)
        if kept is None:
            unique[key] = item
            continue
        places = {
            (s.source_document, s.page, s.locator, _norm(s.quote or "")) for s in kept.also_at
        }
        places.add((kept.source_document, kept.page, kept.locator, _norm(kept.quote or "")))
        extra = [
            s
            for s in item.also_at
            if (s.source_document, s.page, s.locator, _norm(s.quote or "")) not in places
        ]
        if extra:
            unique[key] = kept.model_copy(update={"also_at": [*kept.also_at, *extra]})
    return list(unique.values())


MarkerBlock = (
    tuple[str, int | None, str | None] | tuple[str, int | None, str | None, str | None]
)  # (text, page, locator[, section])

_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|(?:\s*:?-{3,}:?\s*\|)+\s*$")
_HEADING_LINE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_HTML_TABLE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)
_HTML_ROW = re.compile(r"<tr\b.*?</tr>", re.IGNORECASE | re.DOTALL)
_HTML_CELL = re.compile(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", re.IGNORECASE | re.DOTALL)
_HTML_SPAN = re.compile(r"\b(?:col|row)span\b", re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>]*>")


def _short(text: str) -> str:
    text = _norm(text.replace('"', "'"))
    return text if len(text) <= MAX_WHERE_CHARS else text[: MAX_WHERE_CHARS - 1].rstrip() + "…"


def quote_basis_of(file: PackageFile) -> QuoteBasis:
    """Layout-read files (PDF, images, slides) give a flattened reading of the page."""
    suffix = PurePosixPath(file.name).suffix.lower()
    return "layout_normalized" if suffix in LAYOUT_EXTS else "verbatim"


def _cells(line: str) -> list[str]:
    """The cells of a Markdown row; an escaped pipe (``\\|``) is cell text, not a separator."""
    body = re.sub(r"^\s*\|", "", line)
    body = re.sub(r"(?<!\\)\|\s*$", "", body)
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", body)]


class _Rows:
    """Row context of the table being read: its place, header and how far it has been read."""

    def __init__(self, base: str, titles: list[str], *, aligned: bool) -> None:
        # ``titles`` is only set where the source marks its first row as a header (HTML ``th``);
        # a Markdown or extracted first row is just row 1, which may be data.
        self.base, self.titles, self.aligned, self.row = base, titles, aligned, 1

    def locate(self, cells: list[str], column: int) -> str:
        # Every cell is identified by the ordinal of its extracted row and cell, which is not a
        # physical column across row/column spans. The first cell (row label) and a source-marked
        # column title are added only where cells line up with the first row.
        detail = f"{self.base}, row {self.row}"
        if self.aligned and column > 0 and cells and not _MARKER.search(cells[0]):
            detail += f' ("{_short(cells[0])}")' if cells[0] else ""
        detail += f", cell {column + 1}"
        title = self.titles[column] if self.aligned and column < len(self.titles) else ""
        if self.row > 1 and title and not _MARKER.search(title) and self.titles.count(title) == 1:
            detail += f' (column "{_short(title)}")'
        return detail


def _marker_lines(
    text: str, locator: str | None, section: str | None, *, paginated: bool
) -> list[tuple[str, str | None, str, tuple[int, int] | None]]:
    """Return each marker's quote, location, source line and optional raw HTML cell span.

    The quote is a line, or for a table row (Markdown or HTML) the text of each marker cell on
    its own: cell text is the only part of a rendered row that is also source text. The whole
    row and the HTML cell's source span support matching an excluded passage. The location is
    built only from what is present: the block's own locator, the enclosing Markdown heading,
    and for a table
    row its number among the block's tables, its row and cell ordinals, its first cell and, for
    an HTML table whose first row is marked as a header (``th``), the column title of that cell.
    Ordinals count the rows and cells of the extracted table (a first row is not assumed to be
    a header, and a cell number is not a column across spans), not worksheet rows; the block
    locator carries any worksheet range.
    """
    found: list[tuple[str, str | None, str, tuple[int, int] | None]] = []
    heading: str | None = section if section and section not in (locator or "") else None
    table_no = 0

    def base() -> str:
        return f"table {table_no}" if paginated or not locator else locator

    def tail(*, titled: bool = False) -> list[str]:
        return [f'under "{_short(heading)}"'] if heading and not titled else []

    def scan_markdown(chunk: str) -> None:
        nonlocal heading, table_no
        rows: _Rows | None = None
        for line in chunk.splitlines():
            title = _HEADING_LINE.match(line)
            if title:
                heading, rows = title.group(1), None
            elif _TABLE_RULE.match(line):
                continue
            elif _TABLE_ROW.match(line):
                if rows is None:
                    table_no += 1
                    rows = _Rows(base(), [], aligned=True)
                else:
                    rows.row += 1
            else:
                rows = None
            if not _MARKER.search(line):
                continue
            if rows is None:
                place = ([locator] if locator else []) + tail(titled=bool(title))
                found.append(
                    (title.group(1) if title else line, "; ".join(place) or None, line, None)
                )
                continue
            cells = _cells(line)
            hits = [i for i, c in enumerate(cells) if _MARKER.search(c)]
            for column in hits:
                where = rows.locate(cells, column)
                found.append((cells[column], "; ".join([where, *tail()]), line, None))

    def scan_html(chunk: str, offset: int) -> None:
        nonlocal table_no
        table_no += 1
        spans = bool(_HTML_SPAN.search(chunk))
        rows: _Rows | None = None
        for row_match in _HTML_ROW.finditer(chunk):
            row = row_match.group(0)
            matches = list(_HTML_CELL.finditer(row))
            cells = [_norm(html.unescape(_HTML_TAG.sub(" ", m[1]))) for m in matches]
            if rows is None:
                tags = re.findall(r"<(t[hd])\b", row, re.IGNORECASE)
                titled = bool(tags) and all(t.lower() == "th" for t in tags)
                rows = _Rows(base(), cells if titled else [], aligned=not spans)
            else:
                rows.row += 1
            for column, cell in enumerate(cells):
                if _MARKER.search(cell):
                    where = rows.locate(cells, column)
                    base_offset = offset + row_match.start()
                    start, end = matches[column].span(1)
                    found.append(
                        (
                            cell,
                            "; ".join([where, *tail()]),
                            row,
                            (base_offset + start, base_offset + end),
                        )
                    )

    position = 0
    for table in _HTML_TABLE.finditer(text):
        scan_markdown(text[position : table.start()])
        scan_html(table.group(0), table.start())
        position = table.end()
    scan_markdown(text[position:])
    return found


def find_markers(
    file: PackageFile,
    blocks: Sequence[MarkerBlock],
    excluded: Sequence[tuple[int | None, str | None, str]] = (),
) -> list[SummaryItem]:
    """``VTA`` / ``VTC`` markers in (text, page, locator[, section]) blocks.

    The quote is the whole marker line (whitespace collapsed; or, when several cells of a table
    row hold markers, each marker cell on its own with its own column), never a paraphrase or
    a cut. The location is the page or block locator plus, where the text shows it, the
    enclosing heading and the table row and cell. An identical
    quote at the same location is listed once with its count in the locator. A line is skipped
    when it is part of an excluded passage, given as (page, locator, text) of the passage
    itself: only that page and locator is affected, never an identical line elsewhere.
    """
    skipped = [(p, loc, _norm(t)) for p, loc, t in excluded if t.strip()]
    basis = quote_basis_of(file)
    seen: dict[tuple[int | None, str | None, str], int] = {}  # key -> index in ``items``
    repeats: Counter[int] = Counter()
    items: list[SummaryItem] = []
    for block in blocks:
        text, page, locator = block[0], block[1], block[2]
        section = block[3] if len(block) > 3 else None
        if not _has_location(page, locator):
            continue
        relevant = [t for p, loc, t in skipped if p == page and loc == locator]
        blocked_spans = (
            [
                hit.span()
                for passage in relevant
                for hit in re.finditer(r"\s+".join(map(re.escape, passage.split())), text)
            ]
            if relevant and _HTML_TABLE.search(text)
            else []
        )
        for line, where, source, span in _marker_lines(
            text, locator, section, paginated=page is not None
        ):
            if any(_norm(source) in t for t in relevant) or (
                span is not None
                and any(start < span[1] and span[0] < end for start, end in blocked_spans)
            ):
                continue
            markers = sorted(set(_MARKER.findall(line)))
            quote = _norm(line)
            position = where if where is not None else locator
            key = (page, position, quote)
            if key in seen:
                repeats[seen[key]] += 1
                continue
            seen[key] = len(items)
            items.append(
                SummaryItem(
                    label="/".join(markers),
                    text="; ".join(_MARKER_MEANING[m] for m in markers),
                    source_document=file.name,
                    page=page,
                    locator=position,
                    quote=quote,
                    quote_basis=basis,
                    revision=file.revision,
                )
            )
    for at, extra in repeats.items():
        note = f"repeated {extra + 1}x at this location"
        item = items[at]
        items[at] = item.model_copy(
            update={"locator": "; ".join(p for p in (item.locator, note) if p)}
        )
    return items


# --------------------------------------------------------------------------------------
# Model-backed steps
# --------------------------------------------------------------------------------------


class _Run:
    """State shared by the steps of one analysis: retrieval, model calls and accounting."""

    def __init__(
        self,
        *,
        package_id: str,
        files: Sequence[PackageFile],
        index: ChunkIndex,
        embedder: Embedder,
        outputs: OutputReader,
        model: StructuredModel,
        settings: Settings,
    ) -> None:
        self.package_id = package_id
        self.files = {f.id: f for f in files}
        self.sources = [f for f in files if f.role is FileRole.SOURCE and not f.duplicate_of]
        self.index = index
        self.embedder = embedder
        self.outputs = outputs
        self.model = model
        self.settings = settings
        self.issues: list[SummaryIssue] = []
        # Passages the content filter rejected: never retrieved again, reported once each.
        self.excluded: dict[tuple[str, int | None, str | None, str], ExcludedPassage] = {}
        self._usage: Counter[tuple[str, str | None, str]] = Counter()
        self.calls = 0

    def _add_usage(self, deployment: str, version: str | None, input_t: int, output_t: int) -> None:
        self._usage[(deployment, version, "in")] += input_t
        self._usage[(deployment, version, "out")] += output_t

    def token_usage(self) -> list[TokenUsage]:
        keys = sorted({k[:2] for k in self._usage}, key=lambda k: (k[0], k[1] or ""))
        return [
            TokenUsage(
                deployment=d,
                prompt_version=v,
                input_tokens=self._usage[(d, v, "in")],
                output_tokens=self._usage[(d, v, "out")],
            )
            for d, v in keys
        ]

    async def retrieve(self, queries: Sequence[str]) -> list[Passage]:
        hits: list[dict[str, Any]] = []
        for query in queries:
            outcome = await search_package(
                index=self.index,
                embedder=self.embedder,
                settings=self.settings,
                package_id=self.package_id,
                query=query,
                top=TOP_PER_QUERY,
            )
            self._add_usage(self.settings.embeddings_deployment, None, outcome.input_tokens, 0)
            hits.extend(outcome.hits)
        found = _passages_from_hits(hits, self.files)
        return [p for p in found if p.key not in self.excluded][:MAX_PASSAGES]

    async def ask_passages(
        self,
        prompt: Prompt,
        head: str,
        passages: Sequence[Passage],
        schema_model: type[BaseModel],
        schema_name: str,
    ) -> tuple[list[str], dict[str, Passage]]:
        """Replies for the passages and the passages a reply may cite (excluded ones are not)."""

        async def call(batch: Sequence[Passage]) -> str:
            user = f"{head}Passages:\n{_render_passages(batch)}"
            return await self.ask(prompt, user, schema_model, schema_name)

        run = await call_excluding(passages, call, max_calls=self.settings.content_filter_max_calls)
        for p in run.excluded:
            self.excluded[p.key] = ExcludedPassage(p.file.name, p.page, p.locator, p.file.id)
        rejected = {p.key for p in run.excluded}
        return run.results, {p.id: p for p in passages if p.key not in rejected}

    async def ask(
        self, prompt: Prompt, user: str, schema_model: type[BaseModel], schema_name: str
    ) -> str:
        response = await self.model.generate(
            system=prompt.text,
            user=user,
            schema_name=schema_name,
            schema=schema_model.model_json_schema(),
        )
        self.calls += 1
        self._add_usage(
            self.settings.reasoning_deployment,
            prompt.version,
            response.input_tokens,
            response.output_tokens,
        )
        return response.content

    async def extract_group(
        self, prompt: Prompt, group: Group
    ) -> list[tuple[ExtractedItem, Passage]]:
        passages = await self.retrieve(group.queries)
        if not passages:
            return []
        head = f"Field group: {group.key}\nFocus: {group.focus}\n"
        replies, by_id = await self.ask_passages(
            prompt, head, passages, GroupExtraction, "GroupExtraction"
        )
        items = [i for raw in replies for i in GroupExtraction.model_validate_json(raw).items]
        kept: list[tuple[ExtractedItem, Passage]] = []
        dropped = 0
        for item in items:
            passage = by_id.get(item.passage_id)
            if passage is None or not verify_quote(item.quote, passage.content):
                dropped += 1
            elif group.scalar:
                # A single-valued term is shown only as its verified parts (value, unit and
                # qualifier such as the reference event), each of which must be in the quote.
                parts = (item.value, item.unit, item.qualifier)
                if item.value and all(_in_quote(part, item.quote) for part in parts):
                    kept.append((item.model_copy(update={"text": _display(item)}), passage))
                else:
                    dropped += 1
            elif supported_by_quote(item.text, item.quote):
                kept.append((item, passage))
            else:
                dropped += 1
        if dropped:
            self.issues.append(SummaryIssue("item_unverified", dropped, group.key))
        return kept

    async def find_risks(self, prompt: Prompt) -> list[RiskResult]:
        passages = await self.retrieve(RISK_QUERIES)
        if not passages:
            return []
        replies, by_id = await self.ask_passages(
            prompt, "", passages, RiskExtraction, "RiskExtraction"
        )
        findings = [f for raw in replies for f in RiskExtraction.model_validate_json(raw).risks]
        results: list[RiskResult] = []
        dropped = 0
        for finding in findings:
            passage = by_id.get(finding.passage_id)
            if passage is None or not verify_quote(finding.quote, passage.content):
                dropped += 1
                continue
            clause = finding.clause_reference
            # A clause number is kept only if the passage really contains it.
            if clause and _norm(clause).casefold() not in _norm(passage.content).casefold():
                clause = None
            locator = "; ".join(x for x in (clause, passage.locator) if x) or None
            risk = Risk(
                title=finding.title,
                description=finding.description,
                severity=finding.severity,
                source_document=passage.file.name,
                page=passage.page,
                locator=locator,
                quote=finding.quote,
                quote_basis=quote_basis_of(passage.file),
                revision=passage.revision,
            )
            decision = (
                _decision(_item(finding.title, "", passage, finding.quote, location=locator))
                if finding.commitment
                else None
            )
            draft = (
                DraftDeviation(
                    kind=finding.draft.kind,
                    title=finding.title,
                    draft_text=finding.draft.draft_text,
                    clause_reference=clause,
                    source_document=passage.file.name,
                    page=passage.page,
                    locator=passage.locator,
                    quote=finding.quote,
                )
                if finding.draft is not None
                else None
            )
            results.append((passage, risk, draft, decision))
        if dropped:
            self.issues.append(SummaryIssue("item_unverified", dropped, "risks"))
        return results

    async def scan_markers(self) -> list[SummaryItem]:
        items: list[SummaryItem] = []
        for file in self.sources:
            raw = await self.outputs.read(output_path(self.settings, self.package_id, file.id))
            if raw is None:
                self.issues.append(SummaryIssue("extraction_missing", file_id=file.id))
                continue
            try:
                blocks, _ = blocks_from_output(raw, self.package_id, file)
            except (ValueError, KeyError, TypeError):
                self.issues.append(SummaryIssue("extraction_invalid", file_id=file.id))
                continue
            excluded = [(k[1], k[2], k[3]) for k in self.excluded if k[0] == file.id]
            items.extend(
                find_markers(
                    file, [(b.text, b.page, b.locator, b.section) for b in blocks], excluded
                )
            )
        return items


def _qualifier(item: ExtractedItem) -> str:
    return _norm(item.qualifier or "").casefold()


def _conflict_for(
    parameter: str, label: str, found: Sequence[tuple[ExtractedItem, Passage]], *, by_text: bool
) -> tuple[Conflict, Risk] | None:
    """A conflict (and a risk) when documents or revisions give differing values; else None."""
    observations = [
        Observation(
            parameter=parameter,
            label=label,
            value=_norm(item.text if by_text else item.value or ""),
            unit=None if by_text else item.unit,
            source_document=passage.file.name,
            page=passage.page,
            locator=passage.locator,
            quote=item.quote,
            revision=passage.file.revision,
            revision_status=passage.file.revision_status,
            document_number=passage.file.document_number,
        )
        for item, passage in found
    ]
    detected = detect_conflicts(observations)
    if not detected and not by_text and len({_qualifier(i) for i, _ in found}) > 1:
        # Same number, different reference event or condition: compare the complete term.
        observations = [
            replace(
                o, value=_norm(f"{i.value} {i.unit or ''} {i.qualifier or '(none)'}"), unit=None
            )
            for o, (i, _) in zip(observations, found, strict=True)
        ]
        detected = detect_conflicts(observations)
    if not detected:
        return None
    first, passage = found[0]
    risk = Risk(
        title=f"{label} differs between documents or revisions",
        description="Reported, not resolved: "
        + "; ".join(_describe(o) for o in observations)
        + ".",
        severity=CONFLICT_RISK_SEVERITY,
        source_document=passage.file.name,
        page=passage.page,
        locator=passage.locator,
        quote=first.quote,
        quote_basis=quote_basis_of(passage.file),
        revision=passage.revision,
    )
    return detected[0].conflict, risk


def _label_conflicts(
    group: Group, found: Sequence[tuple[ExtractedItem, Passage]]
) -> list[tuple[Conflict, Risk]]:
    """Items with the same label whose texts differ between documents are reported as conflicts."""
    by_label: dict[str, list[tuple[ExtractedItem, Passage]]] = {}
    for pair in found:
        by_label.setdefault(_norm(pair[0].label).casefold(), []).append(pair)
    reported: list[tuple[Conflict, Risk]] = []
    for members in by_label.values():
        per_file: dict[str, set[str]] = {}
        for item, passage in members:
            per_file.setdefault(passage.file.id, set()).add(_norm(item.text).casefold())
        if len({frozenset(texts) for texts in per_file.values()}) < 2:
            continue
        label = members[0][0].label or group.label
        result = _conflict_for(f"{group.key}:{label}", label, members, by_text=True)
        if result:
            reported.append(result)
    return reported


def _merge(
    found: Sequence[tuple[ExtractedItem, Passage]],
) -> list[tuple[ExtractedItem, Passage, list[tuple[ExtractedItem, Passage]]]]:
    """One entry per label and text, in first-seen order, with its other occurrences.

    A fact stated again in another place or revision is not dropped: its occurrences stay
    attached to the entry so that every source remains citable.
    """
    groups: dict[tuple[str, str], list[tuple[ExtractedItem, Passage]]] = {}
    for pair in found:
        key = (_norm(pair[0].label), _norm(pair[0].text))
        groups.setdefault(key, []).append(pair)
    return [(pairs[0][0], pairs[0][1], pairs[1:]) for pairs in groups.values()]


async def build_tender_summary(
    *,
    package_id: str,
    files: Sequence[PackageFile],
    index: ChunkIndex,
    embedder: Embedder,
    outputs: OutputReader,
    model: StructuredModel,
    settings: Settings,
    on_group_done: Callable[[str], Awaitable[None]] | None = None,
) -> CommercialAnalysis:
    """Populate a ``TenderSummary`` and draft deviations for one package (activity body).

    ``on_group_done`` is told the key of each field group once it has been read (progress only).
    """
    started = time.monotonic()
    run = _Run(
        package_id=package_id,
        files=files,
        index=index,
        embedder=embedder,
        outputs=outputs,
        model=model,
        settings=settings,
    )
    extraction_prompt, risk_prompt = load_prompt(EXTRACTION_PROMPT), load_prompt(RISKS_PROMPT)

    fields: dict[str, list[SummaryItem]] = {
        name: [] for name in ("key_dates", "guarantees", "liquidated_damages", "sdrl_items")
    }
    highlights: list[SummaryItem] = []
    singles: dict[str, SummaryItem | None] = {"validity": None, "incoterms": None, "delivery": None}
    conflicts: list[Conflict] = []
    risks: list[Risk] = []
    decisions: list[SummaryItem] = []

    # A passage can be accepted in one request and rejected in another; once excluded, nothing
    # derived from it may stay, so every result is collected before any is used.
    gathered = []
    for group in GROUPS:
        gathered.append((group, await run.extract_group(extraction_prompt, group)))
        if on_group_done is not None:
            await on_group_done(group.key)
    risk_results = await run.find_risks(risk_prompt)
    markers = await run.scan_markers()
    gathered = [
        (group, [(i, p) for i, p in found if p.key not in run.excluded])
        for group, found in gathered
    ]
    risk_results = [r for r in risk_results if r[0].key not in run.excluded]

    for group, found in gathered:
        if group.scalar:
            reported = (
                _conflict_for(group.key, group.label, found, by_text=False) if found else None
            )
            if reported:
                conflicts.append(reported[0])
                risks.append(reported[1])
                # Both candidates stay unresolved; each flagged one is still a decision.
                for found_item, found_passage in found:
                    if found_item.commitment:
                        candidate = _item(
                            found_item.label or group.label,
                            found_item.text,
                            found_passage,
                            found_item.quote,
                        )
                        decisions.append(_decision(candidate))
                continue
            if not found:
                continue
            first, passage = found[0]
            single = _item(
                first.label or group.label,
                first.text,
                passage,
                first.quote,
                others=found[1:],
            )
            if group.target == "tc_highlights":
                highlights.append(single)
            else:
                singles[group.target] = single
            if first.commitment:
                decisions.append(_decision(single))
            continue
        for conflict, conflict_risk in _label_conflicts(group, found):
            conflicts.append(conflict)
            risks.append(conflict_risk)
        merged = _merge(found)
        items = [
            _item(i.label or group.label, i.text, p, i.quote, others=rest) for i, p, rest in merged
        ]
        target = highlights if group.target == "tc_highlights" else fields[group.target]
        target.extend(items)
        for (found_item, _, _), item in zip(merged, items, strict=True):
            if found_item.commitment or group.target in ("guarantees", "liquidated_damages"):
                decisions.append(_decision(item))
    drafts = [d for _, _, d, _ in risk_results if d is not None]
    risks.extend(r for _, r, _, _ in risk_results)
    decisions.extend(d for _, _, _, d in risk_results if d is not None)
    if not fields["liquidated_damages"]:
        for passage, risk, _, _ in risk_results:
            quote = risk.quote or ""
            if _LIQUIDATED_DAMAGES.search(quote) and _DAMAGES_TERM.search(quote):
                fields["liquidated_damages"].append(
                    _item("Liquidated damages", quote, passage, quote, location=risk.locator)
                )

    summary = TenderSummary(
        key_dates=_dedupe(fields["key_dates"]),
        validity=singles["validity"],
        guarantees=_dedupe(fields["guarantees"]),
        tc_highlights=_dedupe(highlights),
        liquidated_damages=_dedupe(fields["liquidated_damages"]),
        incoterms=singles["incoterms"],
        delivery=singles["delivery"],
        sdrl_items=_dedupe(fields["sdrl_items"]),
        vta_vtc=markers,
        risks=risks,
        conflicts=conflicts,
        manufacturer_decisions=_dedupe(decisions),
    )
    usage = run.token_usage()
    log.info(
        "commercial.summary_done",
        package_id=package_id,
        count=run.calls,
        duration_ms=int((time.monotonic() - started) * 1000),
        input_tokens=sum(u.input_tokens for u in usage),
        output_tokens=sum(u.output_tokens for u in usage),
    )
    return CommercialAnalysis(summary, drafts, usage, run.issues, list(run.excluded.values()))
