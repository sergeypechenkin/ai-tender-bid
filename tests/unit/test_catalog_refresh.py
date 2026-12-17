"""Scheduled catalog refresh with fake blobs, index, lock and models (no live Azure)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from azure.core.exceptions import HttpResponseError, ResourceExistsError

from src.functions import catalog_refresh
from src.functions.catalog_refresh import BlobRefreshLock, RefreshFailed, run_refresh
from src.ingestion.extract import LayoutPage
from src.shared import clients
from src.shared.config import Settings
from src.suggestions.catalog import CatalogResult, ingest_catalog
from tests.unit.test_catalog_ingestion import (
    FakeBlobs,
    FakeEmbedder,
    FakeIndex,
    PdfTextLayout,
    fixture_files,
)

SETTINGS = Settings()


def http_error(status: int) -> HttpResponseError:
    error = HttpResponseError("synthetic")
    error.status_code = status
    return error


class FakeLease:
    def __init__(self, lock: FakeLock) -> None:
        self.lock = lock
        self.renewals = 0
        self.renew_errors: list[Exception] = []
        self.release_error: Exception | None = None

    async def renew(self) -> None:
        self.renewals += 1
        if self.renew_errors:
            raise self.renew_errors.pop(0)

    async def release(self) -> None:
        self.lock.held = False
        self.lock.releases += 1
        if self.release_error:
            raise self.release_error


class FakeLock:
    def __init__(self) -> None:
        self.held = False
        self.releases = 0
        self.leases: list[FakeLease] = []

    async def acquire(self) -> FakeLease | None:
        if self.held:
            return None
        self.held = True
        lease = FakeLease(self)
        self.leases.append(lease)
        return lease


class CountingLayout(PdfTextLayout):
    def __init__(self) -> None:
        self.calls = 0

    async def analyze(self, data: bytes) -> list[LayoutPage]:
        self.calls += 1
        return await super().analyze(data)


class Catalog:
    """One catalog and its fakes, ingested through the same lock a timer invocation uses."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = fixture_files() if files is None else files
        self.index, self.embedder, self.layout = FakeIndex(), FakeEmbedder(), CountingLayout()
        self.lock = FakeLock()
        self.runs = 0

    async def ingest(self) -> CatalogResult:
        self.runs += 1
        return await ingest_catalog(
            blobs=FakeBlobs(self.files),
            index=self.index,
            layout=self.layout,
            vision=None,
            embedder=self.embedder,
            settings=SETTINGS,
        )

    async def refresh(self) -> CatalogResult | None:
        return await run_refresh(self.lock, self.ingest, renew_seconds=0.01, lease_seconds=0.05)


async def test_each_invocation_runs_the_ingestion_once_and_releases_the_lock() -> None:
    catalog = Catalog()
    result = await catalog.refresh()
    assert result is not None and (result.ingested, result.unchanged) == (2, 0)
    assert catalog.runs == 1 and catalog.index.docs
    assert catalog.lock.releases == 1 and not catalog.lock.held


async def test_unchanged_catalog_makes_no_model_calls() -> None:
    catalog = Catalog()
    await catalog.refresh()
    snapshot = {key: dict(value) for key, value in catalog.index.docs.items()}
    layout_calls, embed_calls = catalog.layout.calls, catalog.embedder.calls

    again = await catalog.refresh()

    assert again is not None
    assert (again.ingested, again.unchanged, again.chunks_indexed, again.chunks_deleted) == (
        0,
        2,
        0,
        0,
    )
    assert (catalog.layout.calls, catalog.embedder.calls) == (layout_calls, embed_calls)
    assert catalog.index.docs == snapshot and catalog.runs == 2


async def test_empty_catalog_follows_the_mirror_semantics_without_model_calls() -> None:
    catalog = Catalog()
    await catalog.refresh()
    layout_calls, embed_calls = catalog.layout.calls, catalog.embedder.calls
    catalog.files.clear()

    emptied = await catalog.refresh()

    assert emptied is not None and emptied.chunks_deleted > 0 and emptied.issues == []
    assert catalog.index.docs == {}
    assert (catalog.layout.calls, catalog.embedder.calls) == (layout_calls, embed_calls)
    again = await catalog.refresh()
    assert again is not None and again.chunks_deleted == 0


async def test_corrupt_file_is_reported_and_skipped_without_failing_the_refresh() -> None:
    files = fixture_files()
    files["u3/broken.xlsx"] = b"this is not a workbook"
    catalog = Catalog(files)

    result = await catalog.refresh()

    assert result is not None
    assert [(i.code, i.blob_name) for i in result.issues] == [("file_unreadable", "u3/broken.xlsx")]
    assert result.incomplete == 1 and result.sources == 3
    assert {d["source_document"] for d in catalog.index.docs.values()} == set(fixture_files())
    assert catalog.lock.releases == 1


async def test_overlapping_invocations_do_not_run_concurrently() -> None:
    catalog = Catalog()
    started, proceed = asyncio.Event(), asyncio.Event()
    running = 0
    peak = 0

    async def slow_ingest() -> CatalogResult:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        started.set()
        await proceed.wait()
        running -= 1
        return CatalogResult()

    first = asyncio.ensure_future(
        run_refresh(catalog.lock, slow_ingest, renew_seconds=0.01, lease_seconds=0.05)
    )
    await started.wait()
    second = await run_refresh(catalog.lock, slow_ingest, renew_seconds=0.01, lease_seconds=0.05)
    proceed.set()

    assert second is None
    assert await first is not None
    assert peak == 1 and catalog.lock.releases == 1
    assert await catalog.refresh() is not None  # the lock is free again


async def test_lease_is_renewed_while_the_ingestion_runs() -> None:
    catalog = Catalog()

    async def slow_ingest() -> CatalogResult:
        await asyncio.sleep(0.1)
        return CatalogResult()

    await run_refresh(catalog.lock, slow_ingest, renew_seconds=0.01, lease_seconds=0.05)

    assert catalog.lock.leases[0].renewals >= 2


async def test_a_lost_lease_cancels_the_ingestion() -> None:
    catalog = Catalog()
    cancelled = asyncio.Event()

    async def ingest() -> CatalogResult:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return CatalogResult()

    original = catalog.lock.acquire

    async def acquire() -> FakeLease | None:
        lease = await original()
        assert lease is not None
        lease.renew_errors = [http_error(412)]
        return lease

    catalog.lock.acquire = acquire  # type: ignore[method-assign]

    with pytest.raises(RefreshFailed) as raised:
        await run_refresh(catalog.lock, ingest, renew_seconds=0.01, lease_seconds=0.05)

    assert raised.value.__cause__ is None
    assert cancelled.is_set() and catalog.lock.releases == 1


async def test_a_stalled_renewal_cancels_the_ingestion_before_the_lease_expires() -> None:
    catalog = Catalog()
    cancelled = asyncio.Event()

    async def ingest() -> CatalogResult:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return CatalogResult()

    original = catalog.lock.acquire

    async def acquire() -> FakeLease | None:
        lease = await original()
        assert lease is not None

        async def stalled() -> None:
            await asyncio.sleep(10)

        lease.renew = stalled  # type: ignore[method-assign]
        return lease

    catalog.lock.acquire = acquire  # type: ignore[method-assign]

    with pytest.raises(RefreshFailed):
        await asyncio.wait_for(
            run_refresh(catalog.lock, ingest, renew_seconds=0.01, lease_seconds=0.1), timeout=2
        )

    assert cancelled.is_set() and catalog.lock.releases == 1


async def test_a_transient_renewal_failure_does_not_abort_a_healthy_run() -> None:
    catalog = Catalog()

    async def ingest() -> CatalogResult:
        await asyncio.sleep(1.0)  # several renewal intervals at the production 1:3 ratio
        return CatalogResult()

    original = catalog.lock.acquire

    async def acquire() -> FakeLease | None:
        lease = await original()
        assert lease is not None
        lease.renew_errors = [http_error(503)]
        return lease

    catalog.lock.acquire = acquire  # type: ignore[method-assign]

    result = await run_refresh(catalog.lock, ingest, renew_seconds=0.2, lease_seconds=0.6)

    assert result is not None and catalog.lock.leases[0].renewals >= 3


async def test_an_acquisition_that_outlives_the_lease_never_starts_the_ingestion() -> None:
    catalog = Catalog()

    class SlowLock:
        async def acquire(self) -> FakeLease | None:
            await asyncio.sleep(10)
            return await catalog.lock.acquire()

    with pytest.raises(RefreshFailed):
        await run_refresh(SlowLock(), catalog.ingest, renew_seconds=0.01, lease_seconds=0.05)

    assert catalog.runs == 0


async def test_failed_release_never_turns_a_successful_refresh_into_a_failure() -> None:
    catalog = Catalog()
    original = catalog.lock.acquire

    async def acquire() -> FakeLease | None:
        lease = await original()
        assert lease is not None
        lease.release_error = http_error(500)
        return lease

    catalog.lock.acquire = acquire  # type: ignore[method-assign]

    result = await catalog.refresh()

    assert result is not None and result.ingested == 2


async def test_failed_ingestion_is_raised_after_releasing_the_lock() -> None:
    catalog = Catalog()

    async def failing() -> CatalogResult:
        raise http_error(429)

    with pytest.raises(RefreshFailed, match="^Catalog refresh failed$") as raised:
        await run_refresh(catalog.lock, failing)

    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert catalog.lock.releases == 1 and not catalog.lock.held


async def test_logs_are_content_free(caplog: pytest.LogCaptureFixture) -> None:
    from src.shared.safe_logging import install_safe_record_factory

    install_safe_record_factory()
    files = {**fixture_files(), "u3/broken.xlsx": b"not a workbook"}
    catalog = Catalog(files)

    async def failing() -> CatalogResult:
        error = http_error(429)
        error.message = "secret catalog content A216"
        raise error

    class DeniedLock:
        async def acquire(self) -> FakeLease | None:
            error = http_error(403)
            error.message = "secret catalog content A216"
            raise error

    with caplog.at_level(logging.DEBUG):
        await catalog.refresh()
        with pytest.raises(RefreshFailed) as raised:
            await run_refresh(FakeLock(), failing)
        with pytest.raises(RefreshFailed):
            await run_refresh(DeniedLock(), failing)
    assert "A216" not in str(raised.value)

    output = " ".join(str(record.__dict__) for record in caplog.records)
    assert "A216" not in output and "product_catalog" not in output and "broken" not in output
    assert "catalog.refresh_failed" in output and "'tra_http_status': 429" in output
    assert "'tra_http_status': 403" in output  # the lock acquisition failure is logged too
    assert "'tra_error_code': 'file_unreadable'" in output


class FakeBlob:
    def __init__(self, container: FakeContainer) -> None:
        self.container = container

    async def exists(self) -> bool:
        return self.container.exists

    async def upload_blob(self, data: bytes, overwrite: bool) -> None:
        assert overwrite is False
        if self.container.create_races:
            raise ResourceExistsError("exists")
        self.container.exists = True
        self.container.created += 1

    async def acquire_lease(self, lease_duration: int) -> FakeBlobLease:
        assert lease_duration == catalog_refresh.LEASE_SECONDS
        if self.container.acquire_error:
            raise self.container.acquire_error
        return self.container.lease


class FakeBlobLease:
    async def renew(self) -> None: ...

    async def release(self) -> None: ...


class FakeContainer:
    def __init__(self) -> None:
        self.lease = FakeBlobLease()
        self.exists = False
        self.created = 0
        self.create_races = False
        self.acquire_error: Exception | None = None
        self.names: list[str] = []

    def get_blob_client(self, name: str) -> Any:
        self.names.append(name)
        return FakeBlob(self)


async def test_blob_lock_creates_the_marker_once_and_leases_it() -> None:
    container = FakeContainer()
    lock = BlobRefreshLock(container)

    assert await lock.acquire() is container.lease
    assert await lock.acquire() is container.lease

    assert container.created == 1 and set(container.names) == {catalog_refresh.LOCK_BLOB}


async def test_blob_lock_tolerates_a_creation_race_and_reports_a_held_lease() -> None:
    container = FakeContainer()
    container.create_races = True
    assert await BlobRefreshLock(container).acquire() is container.lease

    container.acquire_error = http_error(409)
    assert await BlobRefreshLock(container).acquire() is None

    container.acquire_error = http_error(403)
    with pytest.raises(HttpResponseError):
        await BlobRefreshLock(container).acquire()


async def test_refresh_catalog_locks_in_the_outputs_container_with_managed_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    containers: list[str] = []

    class Credential:
        async def __aenter__(self) -> Credential:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    class BlobService(Credential):
        def get_container_client(self, name: str) -> FakeContainer:
            containers.append(name)
            return FakeContainer()

    ingested: list[Settings] = []

    async def ingestion(settings: Settings) -> CatalogResult:
        ingested.append(settings)
        return CatalogResult()

    settings = Settings(outputs_container="synthetic-outputs")
    monkeypatch.setattr(clients, "get_credential", lambda s: Credential())
    monkeypatch.setattr(clients, "blob_service_client", lambda s, c: BlobService())
    monkeypatch.setattr(catalog_refresh, "run_catalog_ingestion", ingestion)

    assert await catalog_refresh.refresh_catalog(settings) is not None
    assert containers == ["synthetic-outputs"] and ingested == [settings]

    def broken(s: Settings, c: object) -> object:
        raise http_error(403)

    monkeypatch.setattr(clients, "blob_service_client", broken)
    with pytest.raises(RefreshFailed):
        await catalog_refresh.refresh_catalog(settings)
