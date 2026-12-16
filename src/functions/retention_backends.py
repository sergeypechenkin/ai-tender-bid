"""Managed-identity adapters for package deletion."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AsyncExitStack
from typing import Any

from azure.core.exceptions import ResourceNotFoundError
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from src.functions.retention import DeletionPending
from src.shared import clients
from src.shared.config import Settings

_SEARCH_PAGE = 1000
_SEARCH_ROUNDS = 100


class RetentionBackends:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stack = AsyncExitStack()

    async def __aenter__(self) -> RetentionBackends:
        s = self.settings
        try:
            credential = await self.stack.enter_async_context(clients.get_credential(s))
            cosmos = await self.stack.enter_async_context(clients.cosmos_client(s, credential))
            blobs = await self.stack.enter_async_context(clients.blob_service_client(s, credential))
            self.search = await self.stack.enter_async_context(clients.search_client(s, credential))
        except Exception:
            await self.stack.aclose()
            raise
        database = cosmos.get_database_client(s.cosmos_database)
        self.packages = database.get_container_client(s.cosmos_packages_container)
        self.jobs = database.get_container_client(s.cosmos_jobs_container)
        self.results = database.get_container_client(s.cosmos_results_container)
        self.package_blobs = blobs.get_container_client(s.packages_container)
        self.output_blobs = blobs.get_container_client(s.outputs_container)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stack.aclose()

    async def list_package_retention(self) -> list[Mapping[str, Any]]:
        query = "SELECT c.id, c.retention_until, c.deletion_requested_at FROM c"
        return [item async for item in self.packages.query_items(query)]

    async def list_job_ids(self, package_id: str) -> list[str]:
        ids = {
            item["id"]
            async for item in self.jobs.query_items("SELECT c.id FROM c", partition_key=package_id)
        }
        try:
            package = await self.packages.read_item(item=package_id, partition_key=package_id)
        except CosmosResourceNotFoundError:
            return sorted(ids)
        if isinstance(package.get("preparation_job_id"), str):
            ids.add(package["preparation_job_id"])
        return sorted(ids)

    async def purge_search(self, package_id: str) -> int:
        """Delete index entries; ``package_id`` is validated by the caller.

        Deleted entries can stay query-visible briefly. When a query returns only IDs already
        submitted, stop and let the next sweep finish instead of resubmitting them.
        """
        submitted: set[str] = set()
        for _ in range(_SEARCH_ROUNDS):
            try:
                results = await self.search.search(
                    search_text="*",
                    filter=f"package_id eq '{package_id}'",
                    select=["id"],
                    top=_SEARCH_PAGE,
                )
                ids = {row["id"] async for row in results}
            except ResourceNotFoundError:
                ids = set()
            if not ids:
                return len(submitted)
            fresh = ids - submitted
            if not fresh:
                raise DeletionPending("Search deletes are not yet visible")
            await self.search.delete_documents([{"id": value} for value in sorted(fresh)])
            submitted |= fresh
        raise DeletionPending("Search entries are still being removed")

    async def _delete_prefix(self, container: Any, prefix: str) -> int:
        removed = 0
        async for blob in container.list_blobs(name_starts_with=prefix):
            try:
                await container.delete_blob(blob.name, delete_snapshots="include")
            except ResourceNotFoundError:
                continue
            removed += 1
        return removed

    async def delete_blobs(self, package_id: str) -> int:
        """Uploads and prepared files live under ``<id>/``; outputs under ``<kind>/<id>/`` only.

        Only exact ``<kind>/<package_id>/`` prefixes are removed, so a package whose ID equals an
        output kind cannot delete other packages' blobs.
        """
        removed = await self._delete_prefix(self.package_blobs, f"{package_id}/")
        kinds = [
            item.name
            async for item in self.output_blobs.walk_blobs(delimiter="/")
            if item.name.endswith("/")
        ]
        for kind in kinds:
            removed += await self._delete_prefix(self.output_blobs, f"{kind}{package_id}/")
        return removed

    async def delete_records(self, package_id: str) -> int:
        removed = 0
        for container in (self.jobs, self.results):
            ids = [
                item["id"]
                async for item in container.query_items(
                    "SELECT c.id FROM c", partition_key=package_id
                )
            ]
            for item_id in ids:
                try:
                    await container.delete_item(item=item_id, partition_key=package_id)
                except CosmosResourceNotFoundError:
                    continue
                removed += 1
        return removed

    async def delete_package(self, package_id: str) -> None:
        try:
            await self.packages.delete_item(item=package_id, partition_key=package_id)
        except CosmosResourceNotFoundError:
            return
