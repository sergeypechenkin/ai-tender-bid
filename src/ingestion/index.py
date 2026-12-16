"""Search indexing (ING-03): extracted blocks -> chunks -> embeddings -> ``package-chunks``.

* Chunks never span blocks, so each keeps the block's ``page`` or structural ``locator`` and
  its ``section``. Splitting is deterministic: whole lines, hard split at
  ``index_chunk_max_chars``.
* Idempotent: a chunk id is derived from ``(package_id, file_id, ordinal)`` and written with
  merge-or-upload, then entries of that file that are no longer produced are deleted. Re-indexing
  the same extraction output never creates duplicates and removes stale entries.
* Every retrieval goes through ``search_package``, which always applies the ``package_id``
  filter (identifiers are validated, never interpolated raw) and drops any hit from another package.
* External services are injected so tests use fakes. Document content is never logged.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from src.ingestion.extract import SCHEMA_VERSION, Block, output_path
from src.shared.config import Settings
from src.shared.safe_logging import get_logger
from src.shared.schemas import PackageFile

UPLOAD_BATCH_SIZE = 100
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


class OutputReader(Protocol):
    async def read(self, path: str) -> bytes | None: ...


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> Embeddings: ...


class ChunkIndex(Protocol):
    async def upsert(self, documents: Sequence[dict[str, Any]]) -> None: ...

    async def list_ids(self, filter: str) -> list[str]: ...

    async def delete(self, ids: Sequence[str]) -> None: ...

    async def search(
        self, *, text: str, vector: list[float], filter: str, top: int
    ) -> list[dict[str, Any]]: ...


# --------------------------------------------------------------------------------------
# Azure adapters (managed identity clients are created by src.shared.clients)
# --------------------------------------------------------------------------------------


class FoundryEmbedder:
    """Embeddings through the Foundry project client (``embeddings_deployment``)."""

    def __init__(self, project_client: Any, deployment: str) -> None:
        self._project = project_client
        self._deployment = deployment

    async def embed(self, texts: Sequence[str]) -> Embeddings:
        async with self._project.get_openai_client() as openai:
            response = await openai.embeddings.create(model=self._deployment, input=list(texts))
        items = sorted(response.data, key=lambda item: item.index)
        usage = response.usage
        return Embeddings(
            [[float(x) for x in item.embedding] for item in items],
            int(getattr(usage, "prompt_tokens", 0) or 0),
        )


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

        results = await self._client.search(
            search_text=text,
            vector_queries=[
                VectorizedQuery(vector=vector, k_nearest_neighbors=top, fields="vector")
            ],
            vector_filter_mode=VectorFilterMode.PRE_FILTER,
            filter=filter,
            select=list(RESULT_FIELDS),
            top=top,
            query_type="semantic",
            semantic_configuration_name=SEMANTIC_CONFIGURATION,
        )
        return [dict(item) async for item in results]


# --------------------------------------------------------------------------------------
# Deterministic helpers
# --------------------------------------------------------------------------------------


def _require_id(value: str) -> str:
    if not _SAFE_ID.match(value):
        raise ValueError("Unsafe identifier")
    return value


def package_filter(package_id: str) -> str:
    return f"package_id eq '{_require_id(package_id)}'"


def file_filter(package_id: str, file_id: str) -> str:
    return f"{package_filter(package_id)} and file_id eq '{_require_id(file_id)}'"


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


def chunk_blocks(
    package_id: str, file_id: str, blocks: Sequence[Block], max_chars: int
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for block in blocks:
        for content in split_text(block.text, max_chars):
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


async def embed_texts(
    embedder: Embedder, texts: Sequence[str], settings: Settings
) -> tuple[list[list[float]], int]:
    vectors: list[list[float]] = []
    tokens = 0
    size = settings.index_embedding_batch_size
    for start in range(0, len(texts), size):
        batch = texts[start : start + size]
        result = await embedder.embed(batch)
        if len(result.vectors) != len(batch) or any(
            len(v) != settings.embedding_dimensions for v in result.vectors
        ):
            raise ValueError("Embedding response does not match the request or index dimensions")
        vectors.extend(result.vectors)
        tokens += result.input_tokens
    return vectors, tokens


# --------------------------------------------------------------------------------------
# Activity bodies
# --------------------------------------------------------------------------------------


async def index_file(
    *,
    package_id: str,
    file: PackageFile,
    outputs: OutputReader,
    embedder: Embedder,
    index: ChunkIndex,
    settings: Settings,
) -> IndexOutcome:
    """Index one extracted file into ``package-chunks``; safe to re-run (activity body)."""
    started = time.monotonic()
    if file.duplicate_of:
        log.info("index.skipped_duplicate", package_id=package_id, file_id=file.id)
        return IndexOutcome(file.id, "skipped_duplicate")
    raw = await outputs.read(output_path(settings, package_id, file.id))
    if raw is None:
        raise ValueError("Extraction output not found; extract the file before indexing")
    blocks, complete = blocks_from_output(raw, package_id, file)
    chunks = chunk_blocks(package_id, file.id, blocks, settings.index_chunk_max_chars)
    vectors, tokens = await embed_texts(embedder, [c.content for c in chunks], settings)

    documents = [to_document(c, file, v) for c, v in zip(chunks, vectors, strict=True)]
    for start in range(0, len(documents), UPLOAD_BATCH_SIZE):
        await index.upsert(documents[start : start + UPLOAD_BATCH_SIZE])
    keep = {c.id for c in chunks}
    stale = [i for i in await index.list_ids(file_filter(package_id, file.id)) if i not in keep]
    await index.delete(stale)

    duration = time.monotonic() - started
    log.info(
        "index.done",
        package_id=package_id,
        file_id=file.id,
        count=len(chunks),
        duration_ms=int(duration * 1000),
        input_tokens=tokens,
    )
    return IndexOutcome(file.id, "indexed", len(chunks), len(stale), tokens, complete, duration)


async def search_package(
    *,
    index: ChunkIndex,
    embedder: Embedder,
    settings: Settings,
    package_id: str,
    query: str,
    top: int = 5,
) -> list[dict[str, Any]]:
    """Hybrid retrieval restricted to one package; never returns another package's content."""
    expression = package_filter(package_id)
    vectors, _ = await embed_texts(embedder, [query], settings)
    hits = await index.search(text=query, vector=vectors[0], filter=expression, top=top)
    return [hit for hit in hits if hit.get("package_id") == package_id]
