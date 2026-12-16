"""Live ORC-02 check: chat answers are cited, scoped to one package and decline off-topic questions.

Human-run only against a deployed dev environment; skipped unless CHAT_LIVE=1 and never run in
CI. Uses synthetic text and the Entra credentials of the identity under test, which needs Search
Index Data Contributor on the service (to index two synthetic packages), Storage Blob Data
Contributor on the outputs container, and access to the embeddings and reasoning deployments.
Settings come from the ``TRA_*`` variables (``TRA_STORAGE_BLOB_ENDPOINT``, ``TRA_SEARCH_ENDPOINT``,
``TRA_FOUNDRY_PROJECT_ENDPOINT``, ``TRA_EMBEDDINGS_DEPLOYMENT``, ``TRA_REASONING_DEPLOYMENT``).
Private mode: run from a VNet-connected host. The catalog index is only read; an empty catalog
is fine. See ``src/webapp/README.md`` (Chat) and docs/ingestion.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from azure.ai.projects.aio import AIProjectClient

from src.ingestion.extract import SCHEMA_VERSION, output_path
from src.ingestion.index import (
    AzureIndexOutputs,
    AzureSearchChunkIndex,
    chunk_id,
    file_filter,
    index_file,
)
from src.ingestion.index import FoundryEmbedder as IndexEmbedder
from src.shared.clients import (
    blob_service_client,
    foundry_project_client,
    get_credential,
    search_client,
)
from src.shared.config import Settings
from src.shared.schemas import PackageFile
from src.webapp.chat import ChatService, CitationsEvent, DeltaEvent
from src.webapp.chat_backends import (
    CATALOG_SELECT,
    PACKAGE_SELECT,
    FoundryChatModel,
    FoundryEmbedder,
    RestChunkSearch,
)
from src.webapp.models import PackageDocument

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("CHAT_LIVE") != "1", reason="live Azure checks"),
]

SHA = "b" * 64


async def test_chat_is_cited_package_scoped_and_declines_off_topic_questions() -> None:
    settings = Settings()
    assert settings.search_endpoint and settings.foundry_project_endpoint
    run = uuid.uuid4().hex[:8]
    texts = {
        f"orc02-{run}-a": "The delivery period for the safety valves is 20 weeks from order.",
        f"orc02-{run}-b": "The warranty period for the rupture discs is 99 months.",
    }
    file = PackageFile(id="f1", name="Terms.txt", sha256=SHA, mime_type="text/plain")
    blobs = {
        output_path(settings, package_id, file.id): json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "package_id": package_id,
                "file_id": file.id,
                "sha256": SHA,
                "complete": True,
                "blocks": [
                    {"page": 1, "locator": None, "section": None, "method": "native", "text": text}
                ],
            }
        ).encode()
        for package_id, text in texts.items()
    }
    now = datetime.now(UTC)

    async with (
        get_credential(settings) as credential,
        search_client(settings, credential) as writer,
        foundry_project_client(settings, credential) as project,
        blob_service_client(settings, credential) as storage,
        AIProjectClient(
            endpoint=settings.foundry_project_endpoint, credential=credential
        ) as chat_project,
        httpx.AsyncClient(timeout=30) as http,
    ):
        container = storage.get_container_client(settings.outputs_container)
        outputs, index = AzureIndexOutputs(container), AzureSearchChunkIndex(writer)
        indexer = IndexEmbedder(
            project, settings.embeddings_deployment, settings.foundry_project_endpoint
        )
        service = ChatService(
            embedder=FoundryEmbedder(
                chat_project, settings.embeddings_deployment, settings.foundry_project_endpoint
            ),
            package_index=RestChunkSearch(
                http, credential, settings.search_endpoint, settings.search_index, PACKAGE_SELECT
            ),
            catalog_index=RestChunkSearch(
                http,
                credential,
                settings.search_endpoint,
                settings.catalog_search_index,
                CATALOG_SELECT,
            ),
            model=FoundryChatModel(chat_project, settings.reasoning_deployment),
            deployment=settings.reasoning_deployment,
        )
        packages = {
            package_id: PackageDocument(
                id=package_id,
                name="Synthetic",
                uploaded_by="live-test",
                created_at=now,
                retention_until=now + timedelta(days=1),
                files=[file],
                preparation_status="prepared",
            )
            for package_id in texts
        }
        created: list[str] = []
        try:
            for path, data in blobs.items():
                await outputs.write(path, data)
                created.append(path)
            for package_id in texts:
                await index_file(
                    package_id=package_id,
                    file=file,
                    outputs=outputs,
                    embedder=indexer,
                    index=index,
                    settings=settings,
                )
            for package_id in texts:  # search writes become query-visible asynchronously
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and not await index.list_ids(
                    file_filter(package_id, file.id)
                ):
                    await asyncio.sleep(3)

            a, b = (packages[p] for p in texts)
            events = [e async for e in await service.start(a, "How long is the delivery period?")]
            citations = next((e for e in events if isinstance(e, CitationsEvent)), None)
            assert citations is not None, events
            assert events.index(citations) < next(
                i for i, e in enumerate(events) if isinstance(e, DeltaEvent)
            )
            # The catalog may legitimately be cited as well, whatever it holds.
            assert {c.file_id for c in citations.citations if c.source == "package"} == {"f1"}
            answer = "".join(e.text for e in events if isinstance(e, DeltaEvent))
            assert "20" in answer and "99" not in answer

            leak = [e async for e in await service.start(b, "How long is the delivery period?")]
            assert "20 weeks" not in "".join(e.text for e in leak if isinstance(e, DeltaEvent))

            off_topic = [e async for e in await service.start(a, "Write a poem about the sea")]
            assert [e.type for e in off_topic] == ["declined"]
        finally:
            for package_id in texts:
                await index.delete([chunk_id(package_id, file.id, 0)])
            for path in created:
                await container.delete_blobs(
                    path, f"{path}.search-count", raise_on_any_failure=False
                )
