"""Live check of RET-01 deletion against dev. Human-run; never run in CI.

Skipped unless RETENTION_LIVE=1. Uses the caller's Entra credentials (``DefaultAzureCredential``)
and the ``TRA_*`` endpoint settings, so the caller needs worker-equivalent data access (Cosmos
item access, Blob Data Contributor on ``packages``/``outputs``, Search Index Data Contributor) and a
route to private backends if enabled. Seeds one synthetic expired package, runs the cleanup and
checks that blobs, search entries, records and the package document are gone. Durable history
purge is not exercised here (it needs the deployed Durable client); see the worker runbook.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from src.functions.retention import run_cleanup
from src.functions.retention_backends import RetentionBackends
from src.shared.config import Settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("RETENTION_LIVE") != "1", reason="live Azure checks"),
]

PACKAGE_ID = "ret01-live-synthetic"


class NoInstances:
    async def get_status(self, instance_id: str) -> Any:
        return SimpleNamespace(runtime_status=None)

    async def terminate(self, instance_id: str, reason: str) -> None:
        raise AssertionError("no orchestration expected")

    async def purge_instance_history(self, instance_id: str) -> object:
        raise AssertionError("no orchestration expected")


async def test_expired_synthetic_package_is_removed_everywhere() -> None:
    async with RetentionBackends(Settings()) as backend:
        s = backend.settings
        expired = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        await backend.packages.upsert_item(
            {"id": PACKAGE_ID, "retention_until": expired, "name": "synthetic"}
        )
        await backend.jobs.upsert_item({"id": "ret01-job", "package_id": PACKAGE_ID})
        await backend.results.upsert_item({"id": "ret01-result", "package_id": PACKAGE_ID})
        await backend.package_blobs.upload_blob(
            f"{PACKAGE_ID}/uploads/x", b"synthetic", overwrite=True
        )
        await backend.output_blobs.upload_blob(
            f"{s.extract_output_prefix}/{PACKAGE_ID}/f.json", b"{}", overwrite=True
        )
        await backend.search.upload_documents(
            [
                {
                    "id": "ret01-chunk",
                    "package_id": PACKAGE_ID,
                    "file_id": "f",
                    "content": "synthetic",
                }
            ]
        )

        import asyncio

        list_packages = backend.list_package_retention

        async def only_synthetic() -> list[Any]:
            return [row for row in await list_packages() if row.get("id") == PACKAGE_ID]

        async def wait_for_index(expected: set[str]) -> None:
            for _ in range(60):
                rows = await backend.search.search(
                    search_text="*",
                    filter=f"package_id eq '{PACKAGE_ID}'",
                    select=["id"],
                )
                if {row["id"] async for row in rows} == expected:
                    return
                await asyncio.sleep(1)
            pytest.fail("Synthetic search entries did not reach the expected state")

        backend.list_package_retention = only_synthetic  # type: ignore[method-assign]
        await wait_for_index({"ret01-chunk"})
        # The package is future-dated so the deployed timer ignores it while seeding; this run
        # evaluates expiry two days ahead.
        summary = await run_cleanup(backend, NoInstances(), datetime.now(UTC) + timedelta(days=2))

        assert PACKAGE_ID in summary.deleted and not summary.failed
        assert not [b async for b in backend.package_blobs.list_blobs(name_starts_with=PACKAGE_ID)]
        assert not [
            b
            async for b in backend.output_blobs.list_blobs(
                name_starts_with=f"{s.extract_output_prefix}/{PACKAGE_ID}/"
            )
        ]
        for container in (backend.jobs, backend.results, backend.packages):
            rows = container.query_items("SELECT c.id FROM c", partition_key=PACKAGE_ID)
            assert not [row async for row in rows]
        await wait_for_index(set())
