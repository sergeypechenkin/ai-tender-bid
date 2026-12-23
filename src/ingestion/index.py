"""Search indexing (ING-03): extracted blocks -> chunks -> embeddings -> ``package-chunks``.

* Chunks never span blocks, so each keeps the block's ``page`` or structural ``locator`` and
  its ``section``. Splitting is deterministic: whole lines, hard split at
  ``index_chunk_max_chars``.
* Idempotent: a chunk id is derived from ``(package_id, file_id, ordinal)`` and written with
  merge-or-upload, then entries of that file that are no longer produced are deleted. Re-indexing
  the same extraction output never creates duplicates and removes stale entries.
* Ranked retrieval always applies the ``package_id`` filter (identifiers are validated, never
  interpolated raw). Unranked evidence lookup is restricted to one package, file and page.
* External services are injected so tests use fakes. Document content is never logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

from azure.core.exceptions import HttpResponseError, ResourceExistsError
from azure.storage.blob.aio import BlobClient, BlobLeaseClient, ContainerClient

from src.ingestion.extract import SCHEMA_VERSION, BlobExtractionStore, Block, output_path
from src.shared.config import Settings
from src.shared.safe_logging import get_logger
from src.shared.schemas import PackageFile

UPLOAD_BATCH_SIZE = 100
PUBLICATION_LEASE_SECONDS = 60
SEARCH_WRITE_TIMEOUT_SECONDS = 45
SEMANTIC_CONFIGURATION = "default"
RESULT_FIELDS = (
    "id",
    "package_id",
    "file_id",
    "doc_type",
    "document_number",
    "revision",
    "page",
    "locator",
    "section",
    "content",
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TABLE_SEPARATOR = re.compile(r"\|(?: --- \|)+")
_HEADING = re.compile(r"#{1,6}[ \t]+(\S.*?)(?:[ \t]+#+)?[ \t]*")
MAX_SECTION_CHARS = 200

log = get_logger("tra.ingestion.index")


@dataclass(frozen=True)
class Chunk:
    id: str
    package_id: str
    file_id: str
    ordinal: int
    content: str
    page: int | None = None
    locator: str | None = None
    section: str | None = None


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    input_tokens: int = 0


@dataclass
class IndexOutcome:
    file_id: str
    status: str  # "indexed" | "skipped_duplicate"
    chunk_count: int = 0
    deleted_count: int = 0
    input_tokens: int = 0
    # False = the extraction output holds retryable gaps; re-index after it is re-extracted.
    complete: bool = True
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class SearchOutcome:
    hits: list[dict[str, Any]]
    input_tokens: int


class Publication(Protocol):
    async def renew(self) -> None: ...

    async def read_count(self) -> int: ...

    async def write_count(self, count: int) -> None: ...


class IndexOutputs(Protocol):
    async def read(self, path: str) -> bytes | None: ...

    def publication(self, path: str) -> AbstractAsyncContextManager[Publication]: ...


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> Embeddings: ...


class ChunkIndex(Protocol):
    async def upsert(self, documents: Sequence[dict[str, Any]]) -> None: ...

    async def delete(self, ids: Sequence[str]) -> None: ...

    async def search(
        self, *, text: str, vector: list[float], filter: str, top: int
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class PageChunkIndex(Protocol):
    async def list_page_chunks(self, *, filter: str, top: int) -> list[dict[str, Any]]: ...


# --------------------------------------------------------------------------------------
# Azure adapters (managed identity clients are created by src.shared.clients)
# --------------------------------------------------------------------------------------


class FoundryEmbedder:
    """Embeddings through the Foundry project client (``embeddings_deployment``)."""

    def __init__(self, project_client: Any, deployment: str, project_endpoint: str) -> None:
        self._project = project_client
        self._deployment = deployment
        endpoint = urlsplit(project_endpoint)
        if endpoint.scheme != "https" or not endpoint.hostname:
            raise ValueError("An HTTPS Foundry project endpoint is required")
        # The project route supports chat but not embeddings. Keep the project's credential.
        self._base_url = f"https://{endpoint.netloc}/openai/v1/"

    async def embed(self, texts: Sequence[str]) -> Embeddings:
        async with self._project.get_openai_client(base_url=self._base_url) as openai:
            response = await openai.embeddings.create(model=self._deployment, input=list(texts))
        items = sorted(response.data, key=lambda item: item.index)
        usage = response.usage
        return Embeddings(
            [[float(x) for x in item.embedding] for item in items],
            int(getattr(usage, "prompt_tokens", 0) or 0),
        )


@dataclass(frozen=True)
class _BlobPublication:
    blob: BlobClient
    lease: BlobLeaseClient

    async def renew(self) -> None:
        await self.lease.renew()

    async def read_count(self) -> int:
        payload = await (await self.blob.download_blob(lease=self.lease)).readall()
        count = json.loads(payload)
        if type(count) is not int or count < 0:
            raise ValueError("Invalid search publication count")
        return count

    async def write_count(self, count: int) -> None:
        await self.blob.upload_blob(str(count).encode(), overwrite=True, lease=self.lease)


class AzureIndexOutputs(BlobExtractionStore):
    """Extraction output and per-file publication state in the existing outputs container."""

    def __init__(self, container: ContainerClient) -> None:
        super().__init__(container)
        self._container = container

    @asynccontextmanager
    async def publication(self, path: str) -> AsyncIterator[Publication]:
        blob = self._container.get_blob_client(f"{path}.search-count")
        if not await blob.exists():
            try:
                await blob.upload_blob(b"0", overwrite=False)
            except ResourceExistsError:
                pass
        lease = await blob.acquire_lease(lease_duration=PUBLICATION_LEASE_SECONDS)
        try:
            yield _BlobPublication(blob, lease)
        finally:
            try:
                await lease.release()
            except Exception as exc:  # noqa: BLE001 - the finite lease expires on its own
                log.warning("index.lease_release_failed", error_type=type(exc).__name__)


class AzureSearchChunkIndex:
    """Adapter over an async ``SearchClient`` bound to ``package-chunks``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def upsert(self, documents: Sequence[dict[str, Any]]) -> None:
        results = await self._client.merge_or_upload_documents(documents=list(documents))
        failed = sum(1 for r in results if not r.succeeded)
        if failed:
            raise RuntimeError(f"Search rejected {failed} documents")

    async def list_ids(self, filter: str) -> list[str]:
        results = await self._client.search(search_text="*", filter=filter, select=["id"])
        return [item["id"] async for item in results]

    async def list_page_chunks(self, *, filter: str, top: int) -> list[dict[str, Any]]:
        results = await self._client.search(
            search_text="*", filter=filter, select=list(RESULT_FIELDS), top=top
        )
        return [dict(item) async for item in results]

    async def delete(self, ids: Sequence[str]) -> None:
        for start in range(0, len(ids), UPLOAD_BATCH_SIZE):
            results = await self._client.delete_documents(
                documents=[{"id": i} for i in ids[start : start + UPLOAD_BATCH_SIZE]]
            )
            failed = sum(1 for r in results if not r.succeeded)
            if failed:
                raise RuntimeError(f"Search rejected {failed} document deletions")

    async def search(
        self, *, text: str, vector: list[float], filter: str, top: int
    ) -> list[dict[str, Any]]:
        from azure.search.documents.models import VectorFilterMode, VectorizedQuery

        options = dict(
            search_text=text,
            vector_queries=[
                VectorizedQuery(vector=vector, k_nearest_neighbors=top, fields="vector")
            ],
            vector_filter_mode=VectorFilterMode.PRE_FILTER,
            filter=filter,
            select=list(RESULT_FIELDS),
            top=top,
        )
        try:
            results = await self._client.search(
                **options, query_type="semantic", semantic_configuration_name=SEMANTIC_CONFIGURATION
            )
            return [dict(item) async for item in results]
        except HttpResponseError as exc:
            if exc.status_code != 402:  # Free semantic ranker allowance exhausted.
                raise
        log.warning("index.semantic_quota_exhausted")
        results = await self._client.search(**options)
        return [dict(item) async for item in results]


# --------------------------------------------------------------------------------------
# Deterministic helpers
# --------------------------------------------------------------------------------------


def _require_id(value: str) -> str:
    if not _SAFE_ID.fullmatch(value):
        raise ValueError("Unsafe identifier")
    return value


def package_filter(package_id: str) -> str:
    return f"package_id eq '{_require_id(package_id)}'"


def file_filter(package_id: str, file_id: str) -> str:
    return f"{package_filter(package_id)} and file_id eq '{_require_id(file_id)}'"


async def read_indexed_page(
    index: PageChunkIndex, *, package_id: str, file_id: str, page: int, limit: int
) -> list[dict[str, Any]]:
    """Read a complete page within the cap, or return no evidence if it cannot be trusted."""
    if type(page) is not int or page < 1:
        raise ValueError("Expected a positive page number")
    expression = f"{file_filter(package_id, file_id)} and page eq {page}"
    rows = await index.list_page_chunks(filter=expression, top=limit + 1)
    if len(rows) > limit or any(
        h.get("package_id") != package_id
        or h.get("file_id") != file_id
        or h.get("page") != page
        or not h.get("id")
        or not h.get("content")
        for h in rows
    ):
        return []
    return rows if len({h["id"] for h in rows}) == len(rows) else []


def chunk_id(package_id: str, file_id: str, ordinal: int) -> str:
    """Stable search key (hex only, so it is valid for any ids)."""
    return hashlib.sha256(f"{package_id}\x00{file_id}\x00{ordinal}".encode()).hexdigest()


def _hard_split(line: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    start = 0
    while len(line) - start > max_chars:
        cut = line.rfind(" ", start + 1, start + max_chars + 1)
        if cut <= start:
            cut = start + max_chars
        pieces.append(line[start:cut])
        start = cut
        while start < len(line) and line[start] == " ":
            start += 1
    pieces.append(line[start:])
    return pieces


def split_text(text: str, max_chars: int) -> list[str]:
    """Pack whole lines (so table rows stay intact) into pieces of at most ``max_chars``."""
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        for part in _hard_split(line, max_chars):
            added = len(part) + (1 if current else 0)
            if current and size + added > max_chars:
                pieces.append("\n".join(current))
                current, size, added = [], 0, len(part)
            current.append(part)
            size += added
    if current:
        pieces.append("\n".join(current))
    return [p.strip() for p in pieces if p.strip()]


def _split_block(text: str, max_chars: int) -> list[str]:
    lines = text.split("\n", 2)
    if len(lines) == 3 and lines[0].startswith("| ") and _TABLE_SEPARATOR.fullmatch(lines[1]):
        header = "\n".join(lines[:2])
        row_budget = max_chars - len(header) - 1
        # A header that leaves little room is not repeated: tiny row chunks would multiply
        # embedding work and lose their column context anyway.
        if row_budget >= max_chars // 2:
            rows = split_text(lines[2], row_budget)
            return [f"{header}\n{piece}" for piece in rows] if rows else [header]
    return split_text(text, max_chars)


def _sections(blocks: Sequence[Block]) -> list[tuple[str, Block]]:
    """Split paginated Markdown at headings; the last heading carries over to later blocks."""
    parts: list[tuple[str, Block]] = []
    current: str | None = None
    for block in blocks:
        if block.section is not None or block.page is None:
            parts.append((block.text, block))
            continue
        segment: list[str] = []
        for line in block.text.split("\n"):
            heading = _HEADING.fullmatch(line)
            if heading:
                if segment:
                    parts.append(("\n".join(segment), replace(block, section=current)))
                segment = []
                current = heading.group(1).strip()[:MAX_SECTION_CHARS]
            segment.append(line)
        if segment:
            parts.append(("\n".join(segment), replace(block, section=current)))
    return parts


def chunk_blocks(
    package_id: str, file_id: str, blocks: Sequence[Block], max_chars: int
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for text, block in _sections(blocks):
        for content in _split_block(text, max_chars):
            chunks.append(
                Chunk(
                    chunk_id(package_id, file_id, len(chunks)),
                    package_id,
                    file_id,
                    len(chunks),
                    content,
                    block.page,
                    block.locator,
                    block.section,
                )
            )
    return chunks


def to_document(chunk: Chunk, file: PackageFile, vector: list[float]) -> dict[str, Any]:
    return {
        "id": chunk.id,
        "package_id": chunk.package_id,
        "file_id": chunk.file_id,
        "doc_type": file.doc_type,
        "document_number": file.document_number,
        "revision": file.revision,
        "page": chunk.page,
        "locator": chunk.locator,
        "section": chunk.section,
        "line_item_keys": [],
        "content": chunk.content,
        "vector": vector,
    }


def blocks_from_output(raw: bytes, package_id: str, file: PackageFile) -> tuple[list[Block], bool]:
    """Parse an ING-02 output and check it belongs to this package file."""
    doc = json.loads(raw)
    if not (
        isinstance(doc, dict)
        and doc.get("schema_version") == SCHEMA_VERSION
        and doc.get("package_id") == package_id
        and doc.get("file_id") == file.id
        and doc.get("sha256") == file.sha256
        and isinstance(doc.get("blocks"), list)
    ):
        raise ValueError("Extraction output does not match the package file")
    blocks = [
        Block(
            text=str(b["text"]),
            method=str(b.get("method", "")),
            page=b.get("page"),
            locator=b.get("locator"),
            section=b.get("section"),
        )
        for b in doc["blocks"]
    ]
    return blocks, doc.get("complete") is True


async def _embed_batch(embedder: Embedder, texts: Sequence[str], settings: Settings) -> Embeddings:
    result = await embedder.embed(texts)
    if len(result.vectors) != len(texts) or any(
        len(v) != settings.embedding_dimensions for v in result.vectors
    ):
        raise ValueError("Embedding response does not match the request or index dimensions")
    return result


# --------------------------------------------------------------------------------------
# Activity bodies
# --------------------------------------------------------------------------------------


async def index_file(
    *,
    package_id: str,
    file: PackageFile,
    outputs: IndexOutputs,
    embedder: Embedder,
    index: ChunkIndex,
    settings: Settings,
) -> IndexOutcome:
    """Index one extracted file into ``package-chunks``; safe to re-run (activity body)."""
    started = time.monotonic()
    if file.duplicate_of:
        log.info("index.skipped_duplicate", package_id=package_id, file_id=file.id)
        return IndexOutcome(file.id, "skipped_duplicate")
    path = output_path(settings, _require_id(package_id), _require_id(file.id))
    async with outputs.publication(path) as publication:
        # Read the current extraction after acquiring the guard, never before waiting for it.
        raw = await outputs.read(path)
        if raw is None:
            raise ValueError("Extraction output not found; extract the file before indexing")
        blocks, complete = blocks_from_output(raw, package_id, file)
        del raw
        chunks = chunk_blocks(package_id, file.id, blocks, settings.index_chunk_max_chars)
        del blocks
        await publication.renew()
        previous_count = await publication.read_count()
        count = len(chunks)
        high_water = max(previous_count, count)
        size = min(settings.index_embedding_batch_size, UPLOAD_BATCH_SIZE)
        tokens = 0
        for start in range(0, count, size):
            batch = chunks[start : start + size]
            result = await _embed_batch(embedder, [c.content for c in batch], settings)
            await publication.renew()
            if start == 0 and high_water > previous_count:
                # Record possible IDs before the first write, including writes that only partly
                # succeed or are not yet visible to Search queries.
                await publication.write_count(high_water)
                await publication.renew()
            async with asyncio.timeout(SEARCH_WRITE_TIMEOUT_SECONDS):
                await index.upsert(
                    [to_document(c, file, v) for c, v in zip(batch, result.vectors, strict=True)]
                )
            tokens += result.input_tokens
        for start in range(count, high_water, UPLOAD_BATCH_SIZE):
            stale = [
                chunk_id(package_id, file.id, ordinal)
                for ordinal in range(start, min(start + UPLOAD_BATCH_SIZE, high_water))
            ]
            await publication.renew()
            async with asyncio.timeout(SEARCH_WRITE_TIMEOUT_SECONDS):
                await index.delete(stale)
        if count < high_water:
            await publication.renew()
            await publication.write_count(count)

    duration = time.monotonic() - started
    log.info(
        "index.done",
        package_id=package_id,
        file_id=file.id,
        count=len(chunks),
        duration_ms=int(duration * 1000),
        input_tokens=tokens,
    )
    return IndexOutcome(file.id, "indexed", count, high_water - count, tokens, complete, duration)


async def search_package(
    *,
    index: ChunkIndex,
    embedder: Embedder,
    settings: Settings,
    package_id: str,
    query: str,
    top: int = 5,
) -> SearchOutcome:
    """Hybrid retrieval restricted to one package; never returns another package's content."""
    expression = package_filter(package_id)
    result = await _embed_batch(embedder, [query], settings)
    hits = await index.search(text=query, vector=result.vectors[0], filter=expression, top=top)
    return SearchOutcome(
        [hit for hit in hits if hit.get("package_id") == package_id], result.input_tokens
    )
