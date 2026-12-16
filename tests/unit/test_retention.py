"""Offline tests of package deletion with in-memory fakes; no Azure access."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from azure.core.exceptions import ResourceNotFoundError
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from src.functions.retention import (
    DeletionPending,
    delete_package,
    due_package_ids,
    purge_orchestration,
    run_cleanup,
)
from src.functions.retention_backends import RetentionBackends
from src.shared.config import DEFAULT_RETENTION_DAYS, Settings

NOW = datetime(2026, 1, 31, 12, tzinfo=UTC)


def test_due_packages_use_retention_until_or_a_deletion_request() -> None:
    items: list[Mapping[str, Any]] = [
        {"id": "expired", "retention_until": "2026-01-31T11:59:59Z"},
        {"id": "boundary", "retention_until": "2026-01-31T12:00:00+00:00"},
        {"id": "active", "retention_until": "2026-02-01T00:00:00Z"},
        {
            "id": "requested",
            "retention_until": "2026-03-01T00:00:00Z",
            "deletion_requested_at": "x",
        },
        {"id": "naive-expired", "retention_until": "2026-01-01T00:00:00"},
        {"id": "no-date"},
        {"id": "bad date", "retention_until": "2020-01-01T00:00:00Z"},
        {"retention_until": "2020-01-01T00:00:00Z"},
        {"id": "garbled", "retention_until": "not-a-date"},
    ]
    assert due_package_ids(items, NOW) == ["expired", "boundary", "requested", "naive-expired"]


def test_default_retention_matches_the_documented_30_days() -> None:
    assert Settings().retention_days == DEFAULT_RETENTION_DAYS == 30
    created = NOW - timedelta(days=DEFAULT_RETENTION_DAYS)
    stored = {"id": "p1", "retention_until": (created + timedelta(days=30)).isoformat()}
    assert due_package_ids([stored], NOW) == ["p1"]


class FakeHistory:
    def __init__(self, states: dict[str, list[str | None]] | None = None) -> None:
        self.states = states or {}
        self.terminated: list[str] = []
        self.purged: list[str] = []

    async def get_status(self, instance_id: str) -> Any:
        sequence = self.states.get(instance_id, [None])
        value = sequence.pop(0) if len(sequence) > 1 else sequence[0]
        return SimpleNamespace(runtime_status=SimpleNamespace(value=value) if value else None)

    async def terminate(self, instance_id: str, reason: str) -> None:
        self.terminated.append(instance_id)

    async def purge_instance_history(self, instance_id: str) -> object:
        self.purged.append(instance_id)
        return object()


class FakeBackend:
    def __init__(self, packages: list[Mapping[str, Any]], jobs: dict[str, list[str]]) -> None:
        self.packages = packages
        self.jobs = jobs
        self.calls: list[tuple[str, str]] = []
        self.fail_on: tuple[str, str] | None = None

    async def list_package_retention(self) -> list[Mapping[str, Any]]:
        return self.packages

    async def _step(self, name: str, package_id: str) -> int:
        if self.fail_on == (name, package_id):
            raise RuntimeError("boom")
        self.calls.append((name, package_id))
        return 2

    async def list_job_ids(self, package_id: str) -> list[str]:
        return self.jobs.get(package_id, [])

    async def purge_search(self, package_id: str) -> int:
        return await self._step("search", package_id)

    async def delete_blobs(self, package_id: str) -> int:
        return await self._step("blobs", package_id)

    async def delete_records(self, package_id: str) -> int:
        return await self._step("records", package_id)

    async def delete_package(self, package_id: str) -> None:
        await self._step("package", package_id)


async def test_purge_orchestration_terminates_running_and_purges_terminal() -> None:
    history = FakeHistory({"running": ["Running", "Terminated"], "done": ["Completed"]})
    await purge_orchestration(history, "running")
    await purge_orchestration(history, "done")
    await purge_orchestration(history, "unknown")
    assert history.terminated == ["running"]
    assert history.purged == ["running", "done"]


async def test_purge_orchestration_defers_while_termination_is_pending() -> None:
    history = FakeHistory({"slow": ["Running"]})
    with pytest.raises(DeletionPending):
        await purge_orchestration(history, "slow")
    assert history.purged == []


async def test_package_document_is_deleted_last() -> None:
    backend = FakeBackend([], {"p1": ["j2", "j1", "j1"]})
    history = FakeHistory({"j1": ["Completed"], "j2": ["Failed"]})
    await delete_package("p1", backend, history)
    assert [name for name, _ in backend.calls] == ["search", "blobs", "records", "package"]
    assert history.purged == ["j1", "j2"]


async def test_interrupted_deletion_keeps_the_package_for_the_next_sweep() -> None:
    packages: list[Mapping[str, Any]] = [{"id": "p1", "deletion_requested_at": "x"}]
    backend = FakeBackend(packages, {})
    backend.fail_on = ("records", "p1")
    first = await run_cleanup(backend, FakeHistory(), NOW)
    assert first.failed == ["p1"] and ("package", "p1") not in backend.calls

    backend.fail_on = None
    second = await run_cleanup(backend, FakeHistory(), NOW)
    assert second.deleted == ["p1"] and ("package", "p1") in backend.calls


async def test_one_failing_package_does_not_block_others() -> None:
    packages: list[Mapping[str, Any]] = [
        {"id": "bad", "deletion_requested_at": "x"},
        {"id": "good", "retention_until": "2026-01-01T00:00:00Z"},
        {"id": "kept", "retention_until": "2026-06-01T00:00:00Z"},
    ]
    backend = FakeBackend(packages, {})
    backend.fail_on = ("search", "bad")
    summary = await run_cleanup(backend, FakeHistory(), NOW)
    assert (summary.deleted, summary.failed) == (["good"], ["bad"])


async def test_invalid_package_id_is_rejected_before_any_deletion() -> None:
    backend = FakeBackend([], {})
    with pytest.raises(ValueError):
        await delete_package("a' or 1 eq 1 or package_id eq 'b", backend, FakeHistory())
    assert backend.calls == []


# --- Azure adapters over in-memory containers ------------------------------------------------


class FakeSearch:
    def __init__(self, entries: dict[str, str], sticky: bool = False) -> None:
        self.entries = entries  # id -> package_id
        self.sticky = sticky
        self.filters: list[str] = []

    async def search(self, **kwargs: Any) -> AsyncIterator[dict[str, str]]:
        self.filters.append(kwargs["filter"])
        package_id = kwargs["filter"].split("'")[1]
        rows = [{"id": i} for i, p in self.entries.items() if p == package_id]

        async def rows_iter() -> AsyncIterator[dict[str, str]]:
            for row in rows[: kwargs["top"]]:
                yield row

        return rows_iter()

    async def delete_documents(self, documents: list[dict[str, str]]) -> None:
        if not self.sticky:
            for document in documents:
                self.entries.pop(document["id"], None)


class FakeBlobContainer:
    def __init__(self, names: list[str]) -> None:
        self.names = names

    async def list_blobs(self, name_starts_with: str = "") -> AsyncIterator[Any]:
        for name in list(self.names):
            if name.startswith(name_starts_with):
                yield SimpleNamespace(name=name)

    async def walk_blobs(self, delimiter: str = "/") -> AsyncIterator[Any]:
        seen: set[str] = set()
        for name in self.names:
            top = name.split(delimiter, 1)[0] + delimiter
            if top not in seen:
                seen.add(top)
                yield SimpleNamespace(name=top)

    async def delete_blob(self, name: str, delete_snapshots: str | None = None) -> None:
        if name not in self.names:
            raise ResourceNotFoundError("gone")
        self.names.remove(name)


def _adapter(**parts: Any) -> RetentionBackends:
    backend = RetentionBackends(Settings())
    for key, value in parts.items():
        setattr(backend, key, value)
    return backend


async def test_search_entries_are_removed_by_package_filter() -> None:
    search = FakeSearch({"1": "p1", "2": "p1", "3": "other"})
    assert await _adapter(search=search).purge_search("p1") == 2
    assert search.entries == {"3": "other"}
    assert search.filters == ["package_id eq 'p1'", "package_id eq 'p1'"]


async def test_search_deletes_that_are_not_yet_visible_are_not_resubmitted() -> None:
    search = FakeSearch({"1": "p1"}, sticky=True)
    submitted: list[list[dict[str, str]]] = []
    original = search.delete_documents

    async def record(documents: list[dict[str, str]]) -> None:
        submitted.append(documents)
        await original(documents)

    search.delete_documents = record  # type: ignore[method-assign]
    with pytest.raises(DeletionPending):
        await _adapter(search=search).purge_search("p1")
    assert submitted == [[{"id": "1"}]]


async def test_blobs_are_removed_from_uploads_prepared_and_every_output_kind() -> None:
    packages = FakeBlobContainer(["p1/uploads/a", "p1/prepared/b", "p2/uploads/c"])
    outputs = FakeBlobContainer(["extracted/p1/f.json", "preparation/p1/j.json", "extracted/p2/f"])
    removed = await _adapter(package_blobs=packages, output_blobs=outputs).delete_blobs("p1")
    assert removed == 4
    assert packages.names == ["p2/uploads/c"]
    assert outputs.names == ["extracted/p2/f"]


async def test_package_id_equal_to_an_output_kind_deletes_only_its_own_blobs() -> None:
    outputs = FakeBlobContainer(
        ["preparation/preparation/j.json", "preparation/other/j.json", "extracted/other/f.json"]
    )
    packages = FakeBlobContainer(["preparation/uploads/a", "other/uploads/b"])
    removed = await _adapter(package_blobs=packages, output_blobs=outputs).delete_blobs(
        "preparation"
    )
    assert removed == 2
    assert packages.names == ["other/uploads/b"]
    assert outputs.names == ["preparation/other/j.json", "extracted/other/f.json"]


class FakeContainer:
    """Cosmos container keyed by (partition key, id); ``query_items`` is partition-scoped."""

    def __init__(self, items: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.items = items
        self.queried: list[str | None] = []

    def query_items(self, query: str, partition_key: str | None = None) -> AsyncIterator[Any]:
        self.queried.append(partition_key)

        async def rows() -> AsyncIterator[Any]:
            for (pk, _), item in list(self.items.items()):
                if partition_key is None or pk == partition_key:
                    yield item

        return rows()

    async def read_item(self, item: str, partition_key: str) -> dict[str, Any]:
        try:
            return self.items[(partition_key, item)]
        except KeyError:
            raise CosmosResourceNotFoundError(message="gone") from None  # type: ignore[no-untyped-call]

    async def delete_item(self, item: str, partition_key: str) -> None:
        try:
            del self.items[(partition_key, item)]
        except KeyError:
            raise CosmosResourceNotFoundError(message="gone") from None  # type: ignore[no-untyped-call]


async def test_job_ids_merge_jobs_with_the_preparation_job_without_duplicates() -> None:
    jobs = FakeContainer(
        {("p1", "j1"): {"id": "j1"}, ("p1", "j2"): {"id": "j2"}, ("p2", "jx"): {"id": "jx"}}
    )
    packages = FakeContainer({("p1", "p1"): {"id": "p1", "preparation_job_id": "j2"}})
    backend = _adapter(jobs=jobs, packages=packages)
    assert await backend.list_job_ids("p1") == ["j1", "j2"]
    packages.items[("p1", "p1")]["preparation_job_id"] = "j3"
    assert await backend.list_job_ids("p1") == ["j1", "j2", "j3"]
    assert jobs.queried == ["p1", "p1"]


async def test_job_ids_survive_a_missing_package_or_preparation_job() -> None:
    jobs = FakeContainer({("p1", "j1"): {"id": "j1"}})
    backend = _adapter(jobs=jobs, packages=FakeContainer({}))
    assert await backend.list_job_ids("p1") == ["j1"]
    backend = _adapter(jobs=jobs, packages=FakeContainer({("p1", "p1"): {"id": "p1"}}))
    assert await backend.list_job_ids("p1") == ["j1"]


async def test_records_and_package_are_deleted_per_partition_and_tolerate_missing() -> None:
    jobs = FakeContainer({("p1", "j1"): {"id": "j1"}, ("p2", "j2"): {"id": "j2"}})
    results = FakeContainer({("p1", "r1"): {"id": "r1"}, ("p1", "r2"): {"id": "r2"}})
    packages = FakeContainer({("p1", "p1"): {"id": "p1"}, ("p2", "p2"): {"id": "p2"}})
    backend = _adapter(jobs=jobs, results=results, packages=packages)
    assert await backend.delete_records("p1") == 3
    assert list(jobs.items) == [("p2", "j2")] and not results.items
    await backend.delete_package("p1")
    await backend.delete_package("p1")  # already gone
    assert list(packages.items) == [("p2", "p2")]
    assert await backend.delete_records("p1") == 0
