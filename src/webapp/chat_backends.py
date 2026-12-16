"""Azure adapters for the chat service. Managed identity only; no keys, SAS or secrets.

Search is queried over its REST data plane with the workload's Entra token (read-only: the web
identity only holds ``Search Index Data Reader``), so this module imports no indexing code or
Search SDK. Embeddings and the streamed answer use the Foundry project client.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import urlsplit

import httpx

from src.webapp.chat import Embedding, ModelChunk

SEARCH_API_VERSION = "2024-07-01"
SEARCH_SCOPE = "https://search.azure.com/.default"
SEMANTIC_CONFIGURATION = "default"
SEARCH_TIMEOUT_SECONDS = 10
PACKAGE_SELECT = ["package_id", "file_id", "page", "locator", "content"]
CATALOG_SELECT = ["source_document", "page", "locator", "content"]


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
        if response.status_code == 402:  # Free semantic ranker allowance exhausted.
            response = await self._http.post(self._url, json=body, headers=headers)
        response.raise_for_status()
        hits = response.json().get("value", [])
        return [hit for hit in hits if isinstance(hit, dict)]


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
