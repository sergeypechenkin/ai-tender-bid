"""Live ING-03 check: idempotent indexing and package isolation against a deployed dev environment.

Human-run only; skipped unless INDEXING_LIVE=1. Uses synthetic text, Entra credentials of the
identity under test (it needs Search Index Data Contributor on the service and access to the
embeddings deployment) and the ``TRA_*`` settings (``TRA_SEARCH_ENDPOINT``,
``TRA_FOUNDRY_PROJECT_ENDPOINT``, ``TRA_EMBEDDINGS_DEPLOYMENT``, ``TRA_EMBEDDING_DIMENSIONS``).
Private mode: run from a VNet-connected host. Never run in CI. See docs/ingestion.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

import pytest

from src.ingestion.extract import SCHEMA_VERSION, output_path
from src.ingestion.index import (
    AzureSearchChunkIndex,
    FoundryEmbedder,
    file_filter,
    index_file,
    package_filter,
    search_package,
)
from src.shared.clients import foundry_project_client, get_credential, search_client
from src.shared.config import Settings
from src.shared.schemas import PackageFile

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("INDEXING_LIVE") != "1", reason="live Azure checks"),
]

SHA = "a" * 64


class MemoryOutputs:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self._blobs = blobs

    async def read(self, path: str) -> bytes | None:
        return self._blobs.get(path)


async def test_reindex_is_idempotent_and_search_is_package_scoped() -> None:
    settings = Settings()
    run = uuid.uuid4().hex[:8]
    packages = {f"ing03-{run}-a": "alpha pressure relief", f"ing03-{run}-b": "beta pressure relief"}
    file = PackageFile(id="f1", name="notes.txt", sha256=SHA, mime_type="text/plain")
    blobs: dict[str, bytes] = {}
    for package_id, text in packages.items():
        document = {
            "schema_version": SCHEMA_VERSION,
            "package_id": package_id,
            "file_id": file.id,
            "sha256": SHA,
            "complete": True,
            "blocks": [
                {"page": 1, "locator": None, "section": "Scope", "method": "native", "text": text}
            ],
        }
        blobs[output_path(settings, package_id, file.id)] = json.dumps(document).encode()

    credential = get_credential(settings)
    async with (
        search_client(settings, credential) as client,
        foundry_project_client(settings, credential) as project,
    ):
        index = AzureSearchChunkIndex(client)
        embedder = FoundryEmbedder(project, settings.embeddings_deployment)
        try:
            for _ in range(2):  # the second pass is the re-index
                for package_id in packages:
                    await index_file(
                        package_id=package_id,
                        file=file,
                        outputs=MemoryOutputs(blobs),
                        embedder=embedder,
                        index=index,
                        settings=settings,
                    )
            for package_id in packages:
                deadline = time.monotonic() + 60
                ids: list[str] = []
                while len(ids) != 1 and time.monotonic() < deadline:
                    ids = await index.list_ids(file_filter(package_id, file.id))
                    if len(ids) != 1:
                        await asyncio.sleep(3)
                assert len(ids) == 1, "exactly one entry per chunk after re-indexing"
                hits = await search_package(
                    index=index,
                    embedder=embedder,
                    settings=settings,
                    package_id=package_id,
                    query="pressure relief",
                    top=10,
                )
                assert hits and {h["package_id"] for h in hits} == {package_id}
        finally:
            for package_id in packages:
                await index.delete(await index.list_ids(package_filter(package_id)))
