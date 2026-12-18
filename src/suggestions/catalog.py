"""Manufacturer catalog ingestion (SUG-01): catalog blobs -> embedded chunks in ``catalog-chunks``.

The catalog is the set of PDF/DOCX/XLSX blobs in the ``catalog`` container (admins upload them
through the web app; this module runs in the background and never in the web app). The index is
a mirror of that container:

* Chunk ids are derived from the file SHA-256 and the ingestion version, so re-ingesting the same
  catalog rewrites the same documents (no duplicates), and an unchanged file is skipped without
  another extraction or embedding call.
* Chunks of removed files, replaced content or an older ingestion version are deleted. An empty
  container therefore empties the index without error.
* The index is separate from ``package-chunks`` and is never touched by package retention cleanup.

External services are injected so tests use fakes. Catalog content is never logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any, Protocol
from urllib.parse import urlsplit

from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ServiceRequestError,
    ServiceResponseError,
)

from src.ingestion.extract import (
    Block,
    ExtractionIssue,
    LayoutAnalyzer,
    PageTranscriber,
    Usage,
    extract_blocks,
    is_complete,
)
from src.shared.clients import ConfigurationError
from src.shared.config import Settings
from src.shared.safe_logging import get_logger

INGEST_VERSION = 1
SUPPORTED_EXTS = frozenset({".pdf", ".docx", ".xlsx"})
MAX_CHUNK_CHARS = 2000
EMBED_BATCH = 16
UPSERT_BATCH = 100
MAX_FACETS = 20

log = get_logger("tra.suggestions.catalog")

_MODEL = re.compile(r"\b[A-Z]{1,5}-\d{2,4}(?:-[A-Z0-9]+)+\b")
_PRODUCT_LINE = re.compile(r"\b([A-Z]{1,5}-\d{2,4}) Series\b")
_MATERIAL = re.compile(r"\bA\d{3}(?:\s[A-Z]{1,3}\d*[A-Z]?)?\b")
_SIZE = re.compile(r"\b\d+(?:\.\d+)?\s?(?:inch|in|mm)\b|\b(?:DN|NPS)\s?\d+\b")
_RATING = re.compile(r"\bClass\s?\d{3,4}\b|\b\d+(?:\.\d+)?\s?(?:barg|bara|bar|psig|psi)\b")
_CERTIFICATION = re.compile(
    r"\bISO\s?\d{3,5}(?::\d{4})?|\bAPI\s?\d{3,4}\b|\bEN\s?\d{3,5}(?:-\d+)?"
    r"|\bASME\s+Section\s+[IVX]+(?:\s+Division\s+\d)?|\b(?:ATEX|PED)\b"
)


@dataclass(frozen=True)
class Chunk:
    text: str
    page: int | None
    locator: str | None
    section: str | None


@dataclass(frozen=True)
class IndexedChunk:
    id: str
    chunk_count: int


@dataclass(frozen=True)
class CatalogIssue:
    code: str
    blob_name: str


@dataclass
class CatalogResult:
    sources: int = 0
    ingested: int = 0
    unchanged: int = 0
    chunks_indexed: int = 0
    chunks_deleted: int = 0
    incomplete: int = 0
    issues: list[CatalogIssue] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    embedding_tokens: int = 0
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    input_tokens: int = 0


class CatalogBlobs(Protocol):
    async def list_names(self) -> list[str]: ...

    async def read(self, name: str) -> bytes: ...


class CatalogIndex(Protocol):
    async def existing(self) -> list[IndexedChunk]: ...

    async def upsert(self, documents: list[dict[str, Any]]) -> None: ...

    async def delete(self, ids: list[str]) -> None: ...


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> Embeddings: ...


# --------------------------------------------------------------------------------------
# Deterministic helpers
# --------------------------------------------------------------------------------------


def chunk_prefix(sha256: str, embeddings_deployment: str) -> str:
    """Id prefix of one source's chunks. The hash groups them; the embeddings deployment and the
    ingest version are part of it, so changing either re-ingests and retires the old chunks.
    A model upgrade behind the same deployment name is not detected (use a new name)."""
    tag = hashlib.sha256(embeddings_deployment.encode()).hexdigest()[:6]
    return f"{sha256[:32]}-{tag}-v{INGEST_VERSION}-"


def chunk_id(prefix: str, index: int) -> str:
    return f"{prefix}{index:05d}"


def _hard_split(line: str, limit: int) -> list[str]:
    return [line[i : i + limit] for i in range(0, len(line), limit)] or [""]


def _pack(lines: Sequence[str], prefix: Sequence[str], limit: int) -> list[str]:
    """Greedily pack lines into pieces of at most ``limit`` characters, repeating ``prefix``."""
    head = "\n".join(prefix)
    if head and len(head) + 2 > limit:
        return _pack([*prefix, *lines], [], limit)
    room = limit - len(head) - 1 if head else limit
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for raw in lines:
        for line in _hard_split(raw, room) if len(raw) > room else [raw]:
            if current and size + len(line) + 1 > room:
                pieces.append("\n".join([*prefix, *current]))
                current, size = [], 0
            current.append(line)
            size += len(line) + 1
    if current:
        pieces.append("\n".join([*prefix, *current]))
    return pieces


def split_text(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split one block; markdown tables keep their header row on every piece."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    lines = text.splitlines()
    if len(lines) > 2 and lines[0].lstrip().startswith("|") and set(lines[1]) <= set("|-: "):
        return _pack(lines[2:], lines[:2], limit)
    return _pack(lines, [], limit)


def chunk_blocks(blocks: Iterable[Block], limit: int = MAX_CHUNK_CHARS) -> list[Chunk]:
    return [
        Chunk(piece, block.page, block.locator, block.section)
        for block in blocks
        for piece in split_text(block.text, limit)
    ]


def _find(pattern: re.Pattern[str], text: str) -> list[str]:
    found = {re.sub(r"\s+", " ", m.group(0)).strip() for m in pattern.finditer(text)}
    return sorted(found)[:MAX_FACETS]


def product_line_of(text: str) -> str | None:
    match = _PRODUCT_LINE.search(text)
    return match.group(1) if match else None


def derive_facets(text: str, product_line: str | None) -> dict[str, Any]:
    """Best-effort filter facets from the chunk text. ``content`` stays the only source of
    catalog values; facets are never used as values. ``model`` is set only when unambiguous."""
    models = _find(_MODEL, text)
    return {
        "product_line": product_line,
        "model": models[0] if len(models) == 1 else None,
        "materials": _find(_MATERIAL, text),
        "sizes": _find(_SIZE, text),
        "ratings": _find(_RATING, text),
        "certifications": _find(_CERTIFICATION, text),
    }


def build_documents(
    source_document: str, sha256: str, prefix: str, chunks: Sequence[Chunk], complete: bool
) -> list[dict[str, Any]]:
    """Index documents without vectors. ``chunk_count`` is the source's total chunk count, or 0
    when extraction had retryable gaps so the next run re-ingests instead of skipping it."""
    documents: list[dict[str, Any]] = []
    product_line: str | None = None
    section: str | None = None
    for index, chunk in enumerate(chunks):
        if chunk.section != section:  # a new sheet/section must not inherit the last product line
            section, product_line = chunk.section, None
        product_line = product_line_of(chunk.text) or product_line
        documents.append(
            {
                "id": chunk_id(prefix, index),
                "source_document": source_document,
                "source_hash": sha256,
                "chunk_count": len(chunks) if complete else 0,
                "locator": chunk.locator,
                "page": chunk.page,
                "content": chunk.text,
                **derive_facets(chunk.text, product_line),
            }
        )
    return documents


def indexed_ids(prefix: str, existing: Sequence[IndexedChunk]) -> list[str] | None:
    """Ids of a fully indexed copy of the source for this embeddings deployment, else ``None``."""
    mine = [e for e in existing if e.id.startswith(prefix)]
    if mine and all(e.chunk_count == len(mine) for e in mine):
        return [e.id for e in mine]
    return None


def select_sources(names: Iterable[str]) -> tuple[list[str], list[CatalogIssue]]:
    """Supported blob names (sorted) and issues for unsupported ones; none dropped silently."""
    supported: list[str] = []
    issues: list[CatalogIssue] = []
    for name in sorted(names):
        if PurePosixPath(name).suffix.lower() in SUPPORTED_EXTS:
            supported.append(name)
        else:
            issues.append(CatalogIssue("unsupported_type", name))
    return supported, issues


# --------------------------------------------------------------------------------------
# Ingestion
# --------------------------------------------------------------------------------------


async def _ingest_source(
    name: str,
    data: bytes,
    sha256: str,
    layout: LayoutAnalyzer,
    vision: PageTranscriber | None,
    embedder: Embedder,
    index: CatalogIndex,
    settings: Settings,
    result: CatalogResult,
) -> list[str]:
    path = PurePosixPath(name)
    prefix = chunk_prefix(sha256, settings.embeddings_deployment)
    issues: list[ExtractionIssue] = []
    usage = Usage()
    blocks = await extract_blocks(
        sha256[:16], data, path.suffix.lower(), layout, vision, settings, usage, issues
    )
    result.usage.input_tokens += usage.input_tokens
    result.usage.output_tokens += usage.output_tokens
    result.usage.vision_pages += usage.vision_pages
    complete = is_complete(issues)
    result.issues.extend(CatalogIssue(i.code, name) for i in issues)
    if not complete:
        result.incomplete += 1
    unreadable_pages = {i.page for i in issues if i.page is not None and not is_complete([i])}
    documents = build_documents(
        name,
        sha256,
        prefix,
        chunk_blocks(b for b in blocks if b.page not in unreadable_pages),
        complete,
    )
    for start in range(0, len(documents), EMBED_BATCH):
        batch = documents[start : start + EMBED_BATCH]
        embedded = await embedder.embed([d["content"] for d in batch])
        if len(embedded.vectors) != len(batch):
            raise ValueError("Embedding count does not match chunk count")
        result.embedding_tokens += embedded.input_tokens
        for document, vector in zip(batch, embedded.vectors, strict=True):
            document["vector"] = vector
    for start in range(0, len(documents), UPSERT_BATCH):
        await index.upsert(documents[start : start + UPSERT_BATCH])
    result.chunks_indexed += len(documents)
    return [d["id"] for d in documents]


class CatalogFileTooLarge(ValueError):
    """A catalog blob exceeds ``Settings.catalog_max_file_bytes``; it is reported, not read."""


def is_transient(exc: BaseException) -> bool:
    """Errors that say nothing about one file (auth, throttling, outage, config): abort the run."""
    if isinstance(
        exc, ConfigurationError | ClientAuthenticationError | ServiceRequestError
    ) or isinstance(exc, ServiceResponseError | TimeoutError | ConnectionError):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(exc, HttpResponseError) and (
        status in (401, 403, 408, 429) or (status is not None and status >= 500)
    )


async def ingest_catalog(
    *,
    blobs: CatalogBlobs,
    index: CatalogIndex,
    layout: LayoutAnalyzer,
    vision: PageTranscriber | None,
    embedder: Embedder,
    settings: Settings,
) -> CatalogResult:
    """Make ``catalog-chunks`` mirror the catalog container; safe to re-run (activity body)."""
    started = time.monotonic()
    result = CatalogResult()
    names, unsupported = select_sources(await blobs.list_names())
    result.issues.extend(unsupported)
    existing = await index.existing()

    # Identical content uploaded twice is indexed once, under the first name in sort order.
    seen_hashes: set[str] = set()
    keep: set[str] = set()
    for name in sorted(names, key=lambda n: (PurePosixPath(n).name, n)):
        sha256: str | None = None
        try:
            data = await blobs.read(name)
            sha256 = hashlib.sha256(data).hexdigest()
            if sha256 in seen_hashes:
                continue
            seen_hashes.add(sha256)
            result.sources += 1
            current = indexed_ids(chunk_prefix(sha256, settings.embeddings_deployment), existing)
            if current is not None:
                keep.update(current)
                result.unchanged += 1
                continue
            incomplete_before = result.incomplete
            keep.update(
                await _ingest_source(
                    name, data, sha256, layout, vision, embedder, index, settings, result
                )
            )
            if result.incomplete > incomplete_before:
                keep.update(e.id for e in existing if e.id.startswith(f"{sha256[:32]}-"))
            result.ingested += 1
            log.info("catalog.source_ingested", file_id=sha256[:16])
        except Exception as exc:
            if is_transient(exc):
                raise
            # One bad file must not abort the refresh; its previous chunks are kept.
            result.incomplete += 1
            code = "file_too_large" if isinstance(exc, CatalogFileTooLarge) else "file_failed"
            result.issues.append(CatalogIssue(code, name))
            log.warning("catalog.source_failed", error_type=type(exc).__name__)
            if sha256 is not None:
                keep.update(e.id for e in existing if e.id.startswith(f"{sha256[:32]}-"))

    stale = sorted({e.id for e in existing} - keep)
    for start in range(0, len(stale), UPSERT_BATCH):
        await index.delete(stale[start : start + UPSERT_BATCH])
    result.chunks_deleted = len(stale)
    result.duration_seconds = time.monotonic() - started
    log.info(
        "catalog.vision_usage",
        deployment=settings.classifier_deployment,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
    )
    log.info(
        "catalog.embedding_usage",
        deployment=settings.embeddings_deployment,
        input_tokens=result.embedding_tokens,
    )
    log.info(
        "catalog.ingested", count=result.sources, duration_ms=int(result.duration_seconds * 1000)
    )
    return result


# --------------------------------------------------------------------------------------
# Azure adapters (managed identity clients are created by src.shared.clients)
# --------------------------------------------------------------------------------------


class BlobCatalogSource:
    """Adapter over an async ``ContainerClient`` for the catalog container."""

    def __init__(self, container: Any, max_bytes: int) -> None:
        self._container = container
        self._max_bytes = max_bytes

    async def list_names(self) -> list[str]:
        return [blob.name async for blob in self._container.list_blobs()]

    async def read(self, name: str) -> bytes:
        properties = await self._container.get_blob_client(name).get_blob_properties()
        if properties.size > self._max_bytes:
            raise CatalogFileTooLarge("Catalog file exceeds the size limit")
        downloader = await self._container.download_blob(name)
        data: bytes = await downloader.readall()
        return data


class SearchCatalogIndex:
    """Adapter over an async ``SearchClient`` for ``catalog-chunks``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def existing(self) -> list[IndexedChunk]:
        results = await self._client.search(search_text="*", select=["id", "chunk_count"])
        return [IndexedChunk(r["id"], int(r.get("chunk_count") or 0)) async for r in results]

    async def upsert(self, documents: list[dict[str, Any]]) -> None:
        results = await self._client.merge_or_upload_documents(documents=documents)
        if any(not r.succeeded for r in results):
            raise RuntimeError("Catalog index rejected one or more chunks")

    async def delete(self, ids: list[str]) -> None:
        results = await self._client.delete_documents(documents=[{"id": i} for i in ids])
        if any(not r.succeeded for r in results):
            raise RuntimeError("Catalog index rejected one or more chunk deletions")


class FoundryEmbedder:
    """Embeddings through the Foundry project client and the embeddings deployment."""

    def __init__(self, project_client: Any, deployment: str, project_endpoint: str) -> None:
        self._project = project_client
        self._deployment = deployment
        endpoint = urlsplit(project_endpoint)
        if endpoint.scheme != "https" or not endpoint.hostname:
            raise ValueError("An HTTPS Foundry project endpoint is required")
        # The project route supports chat but not embeddings (the service answers 403): call the
        # account's OpenAI v1 route with the project's credential, as the package indexing does.
        self._base_url = f"https://{endpoint.netloc}/openai/v1/"

    async def embed(self, texts: list[str]) -> Embeddings:
        async with self._project.get_openai_client(base_url=self._base_url) as openai:
            response = await openai.embeddings.create(model=self._deployment, input=texts)
        ordered = sorted(response.data, key=lambda item: item.index)
        usage = getattr(response, "usage", None)
        return Embeddings(
            [list(item.embedding) for item in ordered],
            int(getattr(usage, "prompt_tokens", 0) or 0),
        )


async def run_catalog_ingestion(settings: Settings) -> CatalogResult:
    """Compose the Azure backends with managed identity and ingest the catalog."""
    from src.ingestion.extract import DocumentIntelligenceLayout, FoundryPageTranscriber
    from src.shared import clients

    credential = clients.get_credential(settings)
    async with (
        credential,
        clients.blob_service_client(settings, credential) as blob_service,
        clients.search_client(settings, credential, settings.catalog_search_index) as search,
        clients.document_intelligence_client(settings, credential) as document_intelligence,
        clients.foundry_project_client(settings, credential) as project,
    ):
        return await ingest_catalog(
            blobs=BlobCatalogSource(
                blob_service.get_container_client(settings.catalog_container),
                settings.catalog_max_file_bytes,
            ),
            index=SearchCatalogIndex(search),
            layout=DocumentIntelligenceLayout(document_intelligence),
            vision=FoundryPageTranscriber(project, settings.classifier_deployment),
            embedder=FoundryEmbedder(
                project, settings.embeddings_deployment, settings.foundry_project_endpoint or ""
            ),
            settings=settings,
        )


def main() -> None:
    """Human/worker entry point: ``python -m src.suggestions.catalog`` prints counts only."""
    from src.shared.config import get_settings
    from src.shared.safe_logging import configure_logging

    configure_logging()
    result = asyncio.run(run_catalog_ingestion(get_settings()))
    summary = asdict(result)
    summary["issues"] = [
        {
            "code": i.code,
            "file_id": hashlib.sha256(i.blob_name.encode("utf-8")).hexdigest()[:16],
        }
        for i in result.issues
    ]
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
