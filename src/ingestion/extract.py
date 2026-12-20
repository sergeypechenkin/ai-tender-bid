"""Content extraction (ING-02): package files -> ordered, location-tagged markdown blocks.

* PDF, images and PPTX go through Document Intelligence layout (markdown with tables). A page that
  OCR cannot read falls back to a vision model. Blocks carry the 1-based ``page`` number.
* DOCX, XLSX, TXT and CSV are parsed locally so locations stay stable and structural
  (``paragraph 12``, ``table 2``, ``'Sheet'!A1:F20``, ``lines 1-100``): ``page`` is ``None``.

Output is one JSON document per file at ``<prefix>/<package_id>/<file_id>.json``.
Re-running is idempotent: a stored output for the same SHA-256 and extractor version is kept, and
a rewrite replaces (never appends to) the same blob. External services are injected so tests
use fakes. Document content is never logged; messages carry no file content.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from math import isfinite
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import pymupdf
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, ConfigDict

from src.shared.config import Settings
from src.shared.content_filter import error_code, http_status, is_content_filter_error
from src.shared.safe_logging import get_logger
from src.shared.schemas import PackageFile

EXTRACTOR_VERSION = 4
# Issues that may disappear on a re-run (vision/parser unavailable, limits); never cached.
RETRYABLE_CODES = frozenset(
    {"page_unreadable", "vision_page_limit", "page_render_failed", "file_unreadable", "no_content"}
)
SCHEMA_VERSION = 1
LAYOUT_EXTS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".pptx"})
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".tif", ".tiff"})
TEXT_EXTS = frozenset({".txt", ".csv"})
XLSX_ROWS_PER_BLOCK = 50
TEXT_LINES_PER_BLOCK = 100
VISION_DPI = 150
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "page_transcription.md"
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

log = get_logger("tra.ingestion.extract")


@dataclass(frozen=True)
class Block:
    """One extracted unit. ``page`` is set for paginated sources, else ``locator`` is."""

    text: str
    method: str  # "layout" | "vision" | "native"
    page: int | None = None
    locator: str | None = None
    section: str | None = None


@dataclass(frozen=True)
class ExtractionIssue:
    code: str
    message: str
    page: int | None = None
    locator: str | None = None


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    vision_pages: int = 0


@dataclass(frozen=True)
class LayoutPage:
    number: int
    markdown: str
    mean_confidence: float | None = None


@dataclass(frozen=True)
class Transcription:
    markdown: str
    legible: bool
    input_tokens: int = 0
    output_tokens: int = 0


class LayoutAnalyzer(Protocol):
    async def analyze(self, data: bytes) -> list[LayoutPage]: ...


class PageTranscriber(Protocol):
    async def transcribe(self, png: bytes) -> Transcription: ...


class ExtractionStore(Protocol):
    async def read(self, path: str) -> bytes | None: ...

    async def write(self, path: str, data: bytes) -> None: ...


@dataclass
class ExtractionOutcome:
    file_id: str
    status: str  # "extracted" | "unchanged" | "skipped_duplicate"
    output_path: str | None = None
    block_count: int = 0
    issue_count: int = 0
    usage: Usage = field(default_factory=Usage)
    # False = output holds retryable gaps; it is rewritten on the next run, never cached.
    complete: bool = True
    duration_seconds: float = 0.0


class PageTranscription(BaseModel):
    """Structured-output schema for the vision fallback."""

    model_config = ConfigDict(extra="forbid")
    markdown: str
    legible: bool


# --------------------------------------------------------------------------------------
# Azure adapters (managed identity clients are created by src.shared.clients)
# --------------------------------------------------------------------------------------


class DocumentIntelligenceLayout:
    """Adapter over the async Document Intelligence client (prebuilt-layout, markdown)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def analyze(self, data: bytes) -> list[LayoutPage]:
        poller = await self._client.begin_analyze_document(
            "prebuilt-layout",
            body=io.BytesIO(data),
            output_content_format="markdown",
            string_index_type="unicodeCodePoint",
        )
        result = await poller.result()
        content: str = result.content or ""
        pages: list[LayoutPage] = []
        for page in result.pages or []:
            text = "".join(content[s.offset : s.offset + s.length] for s in page.spans or [])
            confidences = [w.confidence for w in page.words or [] if w.confidence is not None]
            mean = sum(confidences) / len(confidences) if confidences else None
            pages.append(LayoutPage(int(page.page_number), text.strip(), mean))
        return sorted(pages, key=lambda p: p.number)


def load_transcription_prompt() -> str:
    """Prompt body without the ``version`` header line."""
    lines = PROMPT_PATH.read_text(encoding="utf-8").splitlines()
    return "\n".join(lines[1:]).strip()


class FoundryPageTranscriber:
    """Vision fallback through the Foundry project client (structured output)."""

    def __init__(self, project_client: Any, deployment: str) -> None:
        self._project = project_client
        self._deployment = deployment

    async def transcribe(self, png: bytes) -> Transcription:
        image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        schema = PageTranscription.model_json_schema()
        async with self._project.get_openai_client() as openai:
            response = await openai.chat.completions.create(
                model=self._deployment,
                messages=[
                    {"role": "system", "content": load_transcription_prompt()},
                    {
                        "role": "user",
                        "content": [{"type": "image_url", "image_url": {"url": image}}],
                    },
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "PageTranscription", "schema": schema, "strict": True},
                },
            )
        parsed = PageTranscription.model_validate_json(response.choices[0].message.content or "")
        usage = response.usage
        return Transcription(
            parsed.markdown,
            parsed.legible,
            int(getattr(usage, "prompt_tokens", 0) or 0),
            int(getattr(usage, "completion_tokens", 0) or 0),
        )


class BlobExtractionStore:
    """Adapter over an async ``ContainerClient`` for the outputs container."""

    def __init__(self, container: Any) -> None:
        self._container = container

    async def read(self, path: str) -> bytes | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            downloader = await self._container.download_blob(path)
        except ResourceNotFoundError:
            return None
        data: bytes = await downloader.readall()
        return data

    async def write(self, path: str, data: bytes) -> None:
        await self._container.upload_blob(path, data, overwrite=True)


# --------------------------------------------------------------------------------------
# Deterministic helpers
# --------------------------------------------------------------------------------------


def output_path(settings: Settings, package_id: str, file_id: str) -> str:
    for value in (package_id, file_id):
        if not _SAFE_ID.match(value):
            raise ValueError("Unsafe identifier")
    return f"{settings.extract_output_prefix}/{package_id}/{file_id}.json"


def _cell(value: object) -> str:
    return "" if value is None else str(value).replace("|", "\\|").replace("\n", " ").strip()


def markdown_table(rows: Sequence[Sequence[object]], header: Sequence[object] | None = None) -> str:
    """Render rows as a markdown table; the first row is the header unless one is given."""
    body = [list(r) for r in rows]
    head = list(header) if header is not None else (body.pop(0) if body else [])
    width = max([len(head), *(len(r) for r in body)] or [0])
    if width == 0:
        return ""

    def line(cells: Sequence[object]) -> str:
        padded = [_cell(c) for c in cells] + [""] * (width - len(cells))
        return "| " + " | ".join(padded) + " |"

    out = [line(head), "| " + " | ".join(["---"] * width) + " |"]
    out.extend(line(r) for r in body)
    return "\n".join(out)


def is_unreadable(page: LayoutPage, settings: Settings) -> bool:
    if len(page.markdown.strip()) < settings.extract_min_page_chars:
        return True
    return (
        page.mean_confidence is not None and page.mean_confidence < settings.extract_min_confidence
    )


def render_page_png(data: bytes, ext: str, page_number: int) -> bytes:
    """Render one page (1-based) of a PDF or image to PNG. Raises ValueError on failure."""
    try:
        with pymupdf.open(stream=data, filetype=ext.lstrip(".")) as doc:
            if doc.needs_pass or not 1 <= page_number <= doc.page_count:
                raise ValueError("Page not renderable")
            return bytes(doc[page_number - 1].get_pixmap(dpi=VISION_DPI).tobytes("png"))
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 - pymupdf raises various types
        raise ValueError("Page could not be rendered") from None


def _docx_paragraph_text(para: Paragraph) -> str:
    """Keep legacy Word form checkbox states in the same position as their labels."""
    if not para._p.xpath(".//w:fldChar/w:ffData/w:checkBox"):
        return para.text

    parts: list[str] = []
    for inline in para.iter_inner_content():
        if not isinstance(inline, Run):
            parts.append(inline.text)
            continue
        for element in inline._r.xpath(
            "w:br | w:cr | w:noBreakHyphen | w:ptab | w:t | w:tab | w:fldChar"
        ):
            if element.tag != qn("w:fldChar"):
                parts.append(str(element))
                continue
            if element.get(qn("w:fldCharType")) != "begin":
                continue
            checkbox = element.find(qn("w:ffData") + "/" + qn("w:checkBox"))
            if checkbox is None:
                continue
            # A saved current state overrides the form's default, including an explicit false.
            setting = checkbox.find(qn("w:checked"))
            if setting is None:
                setting = checkbox.find(qn("w:default"))
            state = setting.get(qn("w:val"), "1") if setting is not None else None
            if state in {"1", "true", "on"}:
                parts.append(" [checked] ")
            elif state in {"0", "false", "off"}:
                parts.append(" [unchecked] ")
            else:
                parts.append(" [checkbox state unknown] ")
    return "".join(parts)


def extract_docx(data: bytes) -> list[Block]:
    doc = Document(io.BytesIO(data))
    blocks: list[Block] = []
    section: str | None = None
    p_idx = t_idx = 0
    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            p_idx += 1
            para = Paragraph(child, doc)
            text = _docx_paragraph_text(para).strip()
            if not text:
                continue
            style = para.style.name if para.style is not None and para.style.name else ""
            match = re.match(r"Heading (\d)$", style)
            if match:
                section = text
                text = "#" * int(match.group(1)) + " " + text
            blocks.append(Block(text, "native", locator=f"paragraph {p_idx}", section=section))
        elif child.tag.endswith("}tbl"):
            t_idx += 1
            table = Table(child, doc)
            rows = [
                ["\n".join(_docx_paragraph_text(p) for p in c.paragraphs) for c in row.cells]
                for row in table.rows
            ]
            text = markdown_table(rows)
            if text:
                blocks.append(Block(text, "native", locator=f"table {t_idx}", section=section))
    return blocks


def _formula_text(value: object) -> str | None:
    text = getattr(value, "text", value)  # array formulas wrap the text
    return text if isinstance(text, str) and text.startswith("=") else None


def extract_xlsx(data: bytes, issues: list[ExtractionIssue] | None = None) -> list[Block]:
    """Cached values are used; a formula with no cached value keeps its formula text and is
    reported (``formula_no_cached_value``) so computed content is never silently dropped."""
    issues = issues if issues is not None else []
    wb = load_workbook(io.BytesIO(data), data_only=True)
    wb_formulas = load_workbook(io.BytesIO(data), data_only=False)
    blocks: list[Block] = []
    for ws in wb.worksheets:
        uncached = 0
        merged_rows: list[list[object]] = []
        for values, formulas in zip(
            ws.iter_rows(values_only=True),
            wb_formulas[ws.title].iter_rows(values_only=True),
            strict=False,
        ):
            out_row: list[object] = []
            for value, formula in zip(values, formulas, strict=False):
                if value is None and (text := _formula_text(formula)) is not None:
                    uncached += 1
                    value = text
                out_row.append(value)
            merged_rows.append(out_row)
        if uncached:
            issues.append(
                ExtractionIssue(
                    "formula_no_cached_value",
                    f"{uncached} formula cell(s) in sheet have no cached value; "
                    "formula text kept instead of a result",
                    locator=f"'{ws.title}'",
                )
            )
        rows = [
            (r, vals)
            for r, vals in enumerate(merged_rows, start=1)
            if any(v is not None and str(v).strip() for v in vals)
        ]
        if rows:
            last_col = max(
                max((i for i, v in enumerate(vals, 1) if v is not None and str(v).strip()))
                for _, vals in rows
            )
            header = rows[0][1][:last_col]
            for i in range(0, len(rows), XLSX_ROWS_PER_BLOCK):
                chunk = rows[i : i + XLSX_ROWS_PER_BLOCK]
                body = [vals[:last_col] for _, vals in chunk]
                text = markdown_table(body) if i == 0 else markdown_table(body, header)
                ref = f"A{chunk[0][0]}:{get_column_letter(last_col)}{chunk[-1][0]}"
                blocks.append(
                    Block(text, "native", locator=f"'{ws.title}'!{ref}", section=ws.title)
                )
        for row in ws.iter_rows():
            for cell in row:
                if cell.comment is not None and cell.comment.text.strip():
                    blocks.append(
                        Block(
                            "Note: " + cell.comment.text.strip(),
                            "native",
                            locator=f"'{ws.title}'!{cell.coordinate}",
                            section=ws.title,
                        )
                    )
    return blocks


def extract_text(data: bytes) -> list[Block]:
    lines = data.decode("utf-8-sig", errors="replace").splitlines()
    blocks: list[Block] = []
    for start in range(0, len(lines), TEXT_LINES_PER_BLOCK):
        chunk = lines[start : start + TEXT_LINES_PER_BLOCK]
        if any(line.strip() for line in chunk):
            end = start + len(chunk)
            blocks.append(Block("\n".join(chunk), "native", locator=f"lines {start + 1}-{end}"))
    return blocks


async def extract_paginated(
    data: bytes,
    ext: str,
    layout: LayoutAnalyzer,
    vision: PageTranscriber | None,
    settings: Settings,
    usage: Usage,
    issues: list[ExtractionIssue],
) -> list[Block]:
    blocks: list[Block] = []
    for page in await layout.analyze(data):
        if not is_unreadable(page, settings):
            blocks.append(Block(page.markdown, "layout", page=page.number))
            continue
        replacement: Transcription | None = None
        if vision is None or ext == ".pptx":
            issues.append(
                ExtractionIssue(
                    "page_unreadable", "Page text is unreadable; no vision fallback", page.number
                )
            )
        elif usage.vision_pages >= settings.extract_vision_max_pages:
            issues.append(
                ExtractionIssue(
                    "vision_page_limit", "Vision fallback page limit reached", page.number
                )
            )
        else:
            try:
                png = render_page_png(data, ext, page.number)
            except ValueError:
                issues.append(
                    ExtractionIssue("page_render_failed", "Page could not be rendered", page.number)
                )
            else:
                try:
                    replacement = await vision.transcribe(png)
                except Exception as exc:
                    if not is_content_filter_error(exc):
                        raise
                    # The page is excluded, not retried: nothing of it is indexed or used.
                    usage.vision_pages += 1  # the attempt counts toward the page limit
                    log.warning(
                        "extract.page_excluded",
                        http_status=http_status(exc),
                        error_code=error_code(exc),
                    )
                    issues.append(
                        ExtractionIssue(
                            "page_excluded",
                            "Page was rejected by the content filter and is excluded",
                            page.number,
                        )
                    )
                    continue
                usage.vision_pages += 1
                usage.input_tokens += replacement.input_tokens
                usage.output_tokens += replacement.output_tokens
        if replacement is not None and replacement.legible and replacement.markdown.strip():
            blocks.append(Block(replacement.markdown.strip(), "vision", page=page.number))
            continue
        if replacement is not None:
            issues.append(
                ExtractionIssue("page_unreadable", "Page is unreadable after vision", page.number)
            )
        if page.markdown.strip():
            blocks.append(Block(page.markdown, "layout", page=page.number))
    return blocks


def _parse_local(data: bytes, ext: str, issues: list[ExtractionIssue]) -> list[Block]:
    if ext == ".docx":
        return extract_docx(data)
    if ext == ".xlsx":
        return extract_xlsx(data, issues)
    return extract_text(data)


async def extract_blocks(
    file_id: str,
    data: bytes,
    ext: str,
    layout: LayoutAnalyzer,
    vision: PageTranscriber | None,
    settings: Settings,
    usage: Usage,
    issues: list[ExtractionIssue],
) -> list[Block]:
    """Extract ordered blocks for one file by extension; gaps are appended to ``issues``."""
    if ext in LAYOUT_EXTS:
        blocks = await extract_paginated(data, ext, layout, vision, settings, usage, issues)
    elif ext in (".docx", ".xlsx") or ext in TEXT_EXTS:
        try:
            blocks = await asyncio.to_thread(_parse_local, data, ext, issues)
        except Exception as exc:  # noqa: BLE001 - parser errors vary; never log their text
            log.warning("extract.unreadable", file_id=file_id, error_type=type(exc).__name__)
            blocks = []
            issues.append(ExtractionIssue("file_unreadable", "File could not be parsed"))
    else:
        raise ValueError("Unsupported file type for extraction")
    if not blocks and not issues:
        issues.append(ExtractionIssue("no_content", "No text content was found"))
    return blocks


def build_document(
    package_id: str,
    file: PackageFile,
    blocks: Sequence[Block],
    issues: Sequence[ExtractionIssue],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "extractor_version": EXTRACTOR_VERSION,
        "package_id": package_id,
        "file_id": file.id,
        "name": file.name,
        "sha256": file.sha256,
        "blocks": [
            {
                "page": b.page,
                "locator": b.locator,
                "section": b.section,
                "method": b.method,
                "text": b.text,
            }
            for b in blocks
        ],
        "issues": [
            {"code": i.code, "message": i.message, "page": i.page, "locator": i.locator}
            for i in issues
        ],
        "complete": is_complete(issues),
    }


def is_complete(issues: Sequence[ExtractionIssue]) -> bool:
    return not any(i.code in RETRYABLE_CODES for i in issues)


def _cached_outcome(
    existing: bytes | None, file: PackageFile, path: str
) -> ExtractionOutcome | None:
    if existing is None:
        return None
    try:
        doc = json.loads(existing)
    except ValueError:
        return None
    if not (
        isinstance(doc, dict)
        and doc.get("sha256") == file.sha256
        and doc.get("extractor_version") == EXTRACTOR_VERSION
        and doc.get("schema_version") == SCHEMA_VERSION
        and doc.get("complete") is True
    ):
        return None
    usage = doc.get("usage")
    duration = doc.get("duration_seconds")
    if (
        not isinstance(usage, dict)
        or set(usage) != {"input_tokens", "output_tokens", "vision_pages"}
        or any(type(value) is not int or value < 0 for value in usage.values())
        or isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not isfinite(duration)
        or duration < 0
    ):
        return None
    return ExtractionOutcome(
        file.id, "unchanged", path, usage=Usage(**usage), duration_seconds=duration
    )


async def extract_file(
    *,
    package_id: str,
    file: PackageFile,
    data: bytes,
    store: ExtractionStore,
    layout: LayoutAnalyzer,
    vision: PageTranscriber | None,
    settings: Settings,
) -> ExtractionOutcome:
    """Extract one file and persist its output; safe to re-run (activity body)."""
    started = time.monotonic()
    if file.duplicate_of:
        log.info("extract.skipped_duplicate", package_id=package_id, file_id=file.id)
        return ExtractionOutcome(file.id, "skipped_duplicate")
    if hashlib.sha256(data).hexdigest() != file.sha256:
        raise ValueError("Input bytes do not match the package file SHA-256")
    path = output_path(settings, package_id, file.id)
    cached = _cached_outcome(await store.read(path), file, path)
    if cached is not None:
        log.info("extract.unchanged", package_id=package_id, file_id=file.id)
        return cached

    ext = PurePosixPath(file.name).suffix.lower()
    usage = Usage()
    issues: list[ExtractionIssue] = []
    blocks = await extract_blocks(file.id, data, ext, layout, vision, settings, usage, issues)

    document = build_document(package_id, file, blocks, issues)
    duration_seconds = time.monotonic() - started
    document["usage"] = asdict(usage)
    document["duration_seconds"] = duration_seconds
    payload = json.dumps(document, sort_keys=True, ensure_ascii=False).encode("utf-8")
    await store.write(path, payload)
    log.info(
        "extract.done",
        package_id=package_id,
        file_id=file.id,
        count=len(blocks),
        duration_ms=int((time.monotonic() - started) * 1000),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )
    return ExtractionOutcome(
        file.id,
        "extracted",
        path,
        len(blocks),
        len(issues),
        usage,
        is_complete(issues),
        duration_seconds,
    )
