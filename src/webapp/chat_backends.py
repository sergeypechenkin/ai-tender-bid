"""Azure adapters for the chat service. Managed identity only; no keys, SAS or secrets.

Search is queried over its REST data plane with the workload's Entra token (read-only: the web
identity only holds ``Search Index Data Reader``), so this module imports no indexing code or
Search SDK. Embeddings and the streamed answer use the Foundry project client.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import urlsplit

import httpx

from src.webapp.chat import MAX_PASSAGE_CHARS, Embedding, ModelChunk

SEARCH_API_VERSION = "2024-07-01"
SEARCH_SCOPE = "https://search.azure.com/.default"
SEMANTIC_CONFIGURATION = "default"
SEARCH_TIMEOUT_SECONDS = 10
PACKAGE_FALLBACK_CANDIDATES = 50
PACKAGE_SELECT = ["package_id", "file_id", "page", "locator", "content"]
CATALOG_SELECT = ["source_document", "page", "locator", "content"]

_CHECKBOX_MARKER = re.compile(r"\[(?:un)?checked\]", re.IGNORECASE)
_LABEL_SEPARATOR = re.compile(r"[^\w\s]+")


def _package_fallback_hits(
    hits: list[dict[str, Any]], question: str, top: int
) -> list[dict[str, Any]]:
    """Keep direct matches to checkbox labels from being crowded out by prose."""
    words = re.findall(r"\w+", question.casefold())
    if len(words) < 2 or len(hits) <= top:
        return hits[:top]
    question_terms = f" {' '.join(words)} "

    def match_length(hit: dict[str, Any]) -> int:
        content = hit.get("content")
        if not isinstance(content, str):
            return 0
        longest = 0
        for preceding in _CHECKBOX_MARKER.split(content[:MAX_PASSAGE_CHARS])[:-1]:
            label = _LABEL_SEPARATOR.split(preceding)[-1].casefold().split()
            # The label can follow a heading or another answer in the same cell.
            for size in range(min(len(label), len(words)), max(1, longest), -1):
                if f" {' '.join(label[-size:])} " in question_terms:
                    longest = size
                    break
        return longest

    lengths = [match_length(hit) for hit in hits]
    best = max(lengths)
    if best < 2:
        return hits[:top]
    # Reserve room for equally specific evidence, including different selections.
    chosen = sorted(sorted(range(len(hits)), key=lambda i: lengths[i] != best)[:top])
    return [hits[i] for i in chosen]


def _https_origin(endpoint: str, name: str) -> str:
    parts = urlsplit(endpoint)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"An HTTPS {name} is required")
    return f"https://{parts.netloc}"


class RestChunkSearch:
    """Hybrid (keyword + vector + semantic) query of one index; never writes."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        credential: Any,
        endpoint: str,
        index: str,
        select: list[str],
    ) -> None:
        self._http = http
        self._credential = credential
        self._url = (
            f"{_https_origin(endpoint, 'search endpoint')}/indexes/{index}/docs/search"
            f"?api-version={SEARCH_API_VERSION}"
        )
        self._select = ",".join(select)

    async def search(
        self, *, text: str, vector: list[float], filter: str | None, top: int
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "search": text,
            "select": self._select,
            "top": top,
            "vectorQueries": [{"kind": "vector", "vector": vector, "fields": "vector", "k": top}],
        }
        if filter:
            body["filter"] = filter
            body["vectorFilterMode"] = "preFilter"
        token = await self._credential.get_token(SEARCH_SCOPE)
        headers = {"Authorization": f"Bearer {token.token}"}
        semantic = {
            **body,
            "queryType": "semantic",
            "semanticConfiguration": SEMANTIC_CONFIGURATION,
        }
        response = await self._http.post(self._url, json=semantic, headers=headers)
        widened = False
        if response.status_code == 402:  # Free semantic ranker allowance exhausted.
            if filter and top < PACKAGE_FALLBACK_CANDIDATES:
                body["top"] = PACKAGE_FALLBACK_CANDIDATES
                widened = True
            response = await self._http.post(self._url, json=body, headers=headers)
        response.raise_for_status()
        hits = [hit for hit in response.json().get("value", []) if isinstance(hit, dict)]
        return _package_fallback_hits(hits, text, top) if widened else hits


class FoundryEmbedder:
    def __init__(self, project_client: Any, deployment: str, project_endpoint: str) -> None:
        self._project = project_client
        self._deployment = deployment
        # The project route supports chat but not embeddings; same route as the indexer.
        self._base_url = f"{_https_origin(project_endpoint, 'Foundry project endpoint')}/openai/v1/"

    async def embed(self, text: str) -> Embedding:
        async with self._project.get_openai_client(base_url=self._base_url) as openai:
            response = await openai.embeddings.create(model=self._deployment, input=[text])
        usage = response.usage
        return Embedding(
            [float(x) for x in response.data[0].embedding],
            int(getattr(usage, "prompt_tokens", 0) or 0),
        )


class IncompleteAnswer(RuntimeError):
    """The model stopped for a reason other than finishing (length, content filter, ...)."""


class FoundryChatModel:
    def __init__(self, project_client: Any, deployment: str) -> None:
        self._project = project_client
        self._deployment = deployment

    async def stream(self, *, system: str, user: str) -> AsyncGenerator[ModelChunk]:
        async with self._project.get_openai_client() as openai:
            events = await openai.chat.completions.create(
                model=self._deployment,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                stream=True,
                stream_options={"include_usage": True},
            )
            finish: str | None = None
            async for event in events:
                if event.choices:
                    if event.choices[0].delta.content:
                        yield ModelChunk(text=event.choices[0].delta.content)
                    finish = event.choices[0].finish_reason or finish
                if getattr(event, "usage", None):
                    yield ModelChunk(
                        input_tokens=int(event.usage.prompt_tokens or 0),
                        output_tokens=int(event.usage.completion_tokens or 0),
                    )
            if finish != "stop":  # "length", "content_filter" or no finish at all
                raise IncompleteAnswer(finish or "none")
