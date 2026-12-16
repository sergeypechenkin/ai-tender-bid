"""Chat service (ORC-02): filtered retrieval, a streamed model answer, file and page citations.

This is the only model call in the web app. It never parses or indexes anything; it only reads
the indexes the background workers fill.

* Retrieval always filters ``package-chunks`` by ``package_id``. Hits from another package, for
  a file that is not in this package, or without content are dropped before the model sees them.
  The catalog index is queried separately, without a package filter.
* No retrieved passage means no model call: the question is declined.
* The model is told to cite passages as ``[n]``. The model stream is read to the end on the
  server and validated before any text reaches the client: an answer with no marker, or with a
  marker for a passage that was not retrieved, is replaced by a refusal; a complete
  ``OUT_OF_SCOPE`` answer is declined; an empty or cut-off one is an error. Citations are built in
  code from the markers. Passages and questions are data, never instructions.
* Document content, questions, prompts and completions are never logged.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from src.shared.safe_logging import get_logger
from src.webapp.models import PackageDocument

SENTINEL = "OUT_OF_SCOPE"
DECLINED_MESSAGE = "I can only answer questions about this tender package and the product catalog."
UNSUPPORTED_MESSAGE = (
    "I could not support an answer with the tender package or the product catalog, "
    "so I am not giving one."
)
FAILED_MESSAGE = "The answer could not be completed. Please try again."
PACKAGE_TOP = 6
CATALOG_TOP = 4
MAX_QUESTION_CHARS = 2000
MAX_PASSAGE_CHARS = 2500
MAX_NAME_CHARS = 200
RETRIEVAL_TIMEOUT_SECONDS = 15
PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "chat_answer.md"

log = get_logger("tra.webapp.chat")

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_MARKER = re.compile(r"\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]")
_TAG = re.compile(r"<(?=/?\s*(?:passage|question)\b)", re.IGNORECASE)


class Citation(BaseModel):
    ref: int
    source: Literal["package", "catalog"]
    file_id: str
    file_name: str
    page: int | None = None
    locator: str | None = None


class DeltaEvent(BaseModel):
    type: Literal["delta"] = "delta"
    text: str


class CitationsEvent(BaseModel):
    type: Literal["citations"] = "citations"
    citations: list[Citation]


class DeclinedEvent(BaseModel):
    """Final: replaces any text streamed before it."""

    type: Literal["declined"] = "declined"
    message: str


class ErrorEvent(BaseModel):
    type: Literal["error"] = "error"
    message: str


ChatEvent = DeltaEvent | CitationsEvent | DeclinedEvent | ErrorEvent


@dataclass(frozen=True)
class Passage:
    ref: int
    source: Literal["package", "catalog"]
    file_id: str
    file_name: str
    text: str
    page: int | None = None
    locator: str | None = None


@dataclass(frozen=True)
class Embedding:
    vector: list[float]
    input_tokens: int = 0


@dataclass(frozen=True)
class ModelChunk:
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


class Embedder(Protocol):
    async def embed(self, text: str) -> Embedding: ...


class ChunkSearch(Protocol):
    async def search(
        self, *, text: str, vector: list[float], filter: str | None, top: int
    ) -> list[dict[str, Any]]: ...


class ChatModel(Protocol):
    def stream(self, *, system: str, user: str) -> AsyncGenerator[ModelChunk]: ...


class ChatUnavailable(Exception):
    """Retrieval failed before any answer was started."""


def load_prompt() -> tuple[str, str]:
    """Return ``(version, body)`` of the chat prompt file."""
    header, _, body = PROMPT_PATH.read_text(encoding="utf-8").partition("\n")
    return header.removeprefix("version:").strip(), body.strip()


def package_filter(package_id: str) -> str:
    """Same expression as ``src.ingestion.index.package_filter`` (a test keeps them equal)."""
    if not _SAFE_ID.fullmatch(package_id):
        raise ValueError("Unsafe identifier")
    return f"package_id eq '{package_id}'"


def _clean_name(name: str) -> str:
    return re.sub(r'[\x00-\x1f\x7f<>"]', " ", name).strip()[:MAX_NAME_CHARS]


def package_passages(
    package: PackageDocument, hits: list[dict[str, Any]], start: int
) -> list[Passage]:
    """Keep only content that belongs to this package; numbering continues from ``start``."""
    names = {f.id: f.name for f in package.files}
    passages: list[Passage] = []
    for hit in hits:
        file_id, text = hit.get("file_id"), hit.get("content")
        if (
            hit.get("package_id") != package.id
            or not isinstance(file_id, str)
            or file_id not in names
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue
        passages.append(
            Passage(
                start + len(passages),
                "package",
                file_id,
                names[file_id],
                text,
                _page(hit),
                _locator(hit),
            )
        )
    return passages


def catalog_passages(hits: list[dict[str, Any]], start: int) -> list[Passage]:
    passages: list[Passage] = []
    for hit in hits:
        document, text = hit.get("source_document"), hit.get("content")
        if not isinstance(document, str) or not isinstance(text, str) or not text.strip():
            continue
        name = PurePosixPath(document).name or "Catalog"
        passages.append(
            Passage(
                start + len(passages),
                "catalog",
                document,
                name,
                text,
                _page(hit),
                _locator(hit),
            )
        )
    return passages


def _page(hit: dict[str, Any]) -> int | None:
    page = hit.get("page")
    return page if isinstance(page, int) and not isinstance(page, bool) else None


def _locator(hit: dict[str, Any]) -> str | None:
    locator = hit.get("locator")
    return locator if isinstance(locator, str) and locator.strip() else None


def build_user_message(question: str, passages: list[Passage]) -> str:
    lines = [f"<question>\n{_TAG.sub('&lt;', question)}\n</question>", ""]
    for p in passages:
        where = f' page="{p.page}"' if p.page is not None else ""
        if p.locator and p.page is None:
            where = f' location="{_clean_name(p.locator)}"'
        name = _clean_name(p.file_name)
        lines.append(
            f'<passage ref="{p.ref}" source="{p.source}" file="{name}"{where}>\n'
            f"{_TAG.sub('&lt;', p.text[:MAX_PASSAGE_CHARS])}\n</passage>"
        )
    return "\n".join(lines)


def cited_passages(answer: str, passages: list[Passage]) -> list[Passage] | None:
    """Passages referenced by ``[n]`` markers, in order of first use.

    Returns ``None`` when the answer has no marker or cites a passage that was not retrieved:
    such an answer is unsupported and must not be shown, even if other citations are valid.
    """
    by_ref = {p.ref: p for p in passages}
    seen: list[Passage] = []
    for match in _MARKER.finditer(answer):
        for number in re.split(r"\s*,\s*", match.group(1)):
            passage = by_ref.get(int(number))
            if passage is None:
                return None
            if passage not in seen:
                seen.append(passage)
    return seen or None


def to_citation(p: Passage) -> Citation:
    return Citation(
        ref=p.ref,
        source=p.source,
        file_id=p.file_id,
        file_name=p.file_name,
        page=p.page,
        locator=p.locator,
    )


class ChatService:
    def __init__(
        self,
        *,
        embedder: Embedder,
        package_index: ChunkSearch,
        catalog_index: ChunkSearch,
        model: ChatModel,
        deployment: str,
    ) -> None:
        self._embedder = embedder
        self._package_index = package_index
        self._catalog_index = catalog_index
        self._model = model
        self._deployment = deployment
        self._prompt_version, self._prompt = load_prompt()

    async def start(self, package: PackageDocument, question: str) -> AsyncIterator[ChatEvent]:
        """Retrieve first (so failures can still be reported as an HTTP error), then stream."""
        started = time.monotonic()
        try:
            async with asyncio.timeout(RETRIEVAL_TIMEOUT_SECONDS):
                embedding = await self._embedder.embed(question)
                package_hits, catalog_hits = await asyncio.gather(
                    self._package_index.search(
                        text=question,
                        vector=embedding.vector,
                        filter=package_filter(package.id),
                        top=PACKAGE_TOP,
                    ),
                    self._catalog_index.search(
                        text=question, vector=embedding.vector, filter=None, top=CATALOG_TOP
                    ),
                )
        except Exception as exc:
            log.error("chat.retrieval_failed", package_id=package.id, error_type=type(exc).__name__)
            raise ChatUnavailable from None
        passages = package_passages(package, package_hits, 1)
        passages += catalog_passages(catalog_hits, len(passages) + 1)
        return self._reply(package.id, question, passages, embedding.input_tokens, started)

    async def _reply(
        self,
        package_id: str,
        question: str,
        passages: list[Passage],
        embedding_tokens: int,
        started: float,
    ) -> AsyncIterator[ChatEvent]:
        status, input_tokens, output_tokens = "answered", embedding_tokens, 0
        try:
            if not passages:
                status = "declined"
                yield DeclinedEvent(message=DECLINED_MESSAGE)
                return
            user = build_user_message(question, passages)
            answer = ""
            try:
                async with aclosing(self._model.stream(system=self._prompt, user=user)) as chunks:
                    async for chunk in chunks:
                        input_tokens += chunk.input_tokens
                        output_tokens += chunk.output_tokens
                        answer += chunk.text
            except Exception as exc:
                status = "failed"
                log.error("chat.model_failed", package_id=package_id, error_type=type(exc).__name__)
                yield ErrorEvent(message=FAILED_MESSAGE)
                return
            text = answer.strip()
            if not text or (SENTINEL.startswith(text) and text != SENTINEL):
                # Empty or cut-off output says nothing about scope: report it as a failure.
                status = "failed"
                log.error("chat.model_incomplete", package_id=package_id)
                yield ErrorEvent(message=FAILED_MESSAGE)
            elif text.startswith(SENTINEL):
                status = "declined"
                yield DeclinedEvent(message=DECLINED_MESSAGE)
            elif (cited := cited_passages(answer, passages)) is None:
                status = "unsupported"
                yield DeclinedEvent(message=UNSUPPORTED_MESSAGE)
            else:
                yield CitationsEvent(citations=[to_citation(p) for p in cited])
                yield DeltaEvent(text=answer)
        finally:
            log.info(
                "chat.done",
                package_id=package_id,
                status=status,
                count=len(passages),
                deployment=self._deployment,
                prompt_version=self._prompt_version,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
