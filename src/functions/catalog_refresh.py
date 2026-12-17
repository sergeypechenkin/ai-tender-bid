"""Scheduled catalog refresh (SUG-03): runs the catalog ingestion from the worker timer.

The ingestion itself (``src/suggestions/catalog.py``) already skips unchanged files without a
Document Intelligence or embedding call and mirrors the ``catalog`` container. This module only
adds what a schedule needs: never two refreshes at once, even when the worker scales out. A blob
lease on a small marker blob serialises runs; a refresh that finds the lease held is skipped (the
next tick retries). The lease is short and renewed while the ingestion runs, so a crashed instance
frees the lock within a minute, and an ingestion that loses the lease is cancelled rather than
left racing a newer run. Logging carries counts, durations, ``error_code`` and ``http_status``
only, never file names or content.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from azure.core.exceptions import HttpResponseError, ResourceExistsError

from src.shared import clients
from src.shared.config import Settings
from src.shared.safe_logging import get_logger
from src.suggestions.catalog import CatalogResult, run_catalog_ingestion

LOCK_BLOB = "locks/catalog-refresh"
LEASE_SECONDS = 60
RENEW_SECONDS = 20

log = get_logger("tra.functions.catalog_refresh")


class RefreshFailed(RuntimeError):
    """Fixed, content-free failure raised to the Functions host.

    SDK and service errors can quote file names or response content, and the host serialises an
    uncaught exception outside the safe logger, so the original is logged by type and status only.
    """


class LeaseLost(RuntimeError):
    """The refresh lock could no longer be held; the ingestion was cancelled."""


class Lease(Protocol):
    async def renew(self) -> None: ...

    async def release(self) -> None: ...


class RefreshLock(Protocol):
    async def acquire(self) -> Lease | None:
        """Return the held lease, or ``None`` when another refresh holds it."""
        ...


class BlobRefreshLock:
    """Lease on a marker blob in an existing container the worker can already write."""

    def __init__(self, container: Any, blob_name: str = LOCK_BLOB) -> None:
        self._container = container
        self._blob_name = blob_name

    async def acquire(self) -> Lease | None:
        blob = self._container.get_blob_client(self._blob_name)
        if not await blob.exists():
            try:
                await blob.upload_blob(b"", overwrite=False)
            except ResourceExistsError:
                pass
        try:
            lease: Lease = await blob.acquire_lease(lease_duration=LEASE_SECONDS)
        except HttpResponseError as exc:
            if exc.status_code == 409:
                return None
            raise
        return lease


def _http_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _error_code(exc: BaseException) -> str | None:
    code = getattr(exc, "error_code", None)
    return code if isinstance(code, str) else None


async def _keep_alive(
    lease: Lease, renew_seconds: float, lease_seconds: float, held_since: float
) -> None:
    """Renew until cancelled; return only once the lease can no longer be assumed held.

    ``held_since`` is when the lease was requested, so the expiry estimate is conservative. A
    failed renewal is retried after a quarter interval, never past one interval before expiry.
    """
    last_renewed = held_since
    delay = max(0.0, held_since + renew_seconds - time.monotonic())
    while True:
        await asyncio.sleep(delay)
        attempt = time.monotonic()
        budget = lease_seconds - renew_seconds - (attempt - last_renewed)
        if budget <= 0:
            return
        try:
            await asyncio.wait_for(lease.renew(), timeout=budget)
        except TimeoutError:
            log.warning("catalog.lease_renew_failed", error_type="TimeoutError")
            return
        except Exception as exc:  # noqa: BLE001 - classified below, never logged with its text
            log.warning(
                "catalog.lease_renew_failed",
                error_type=type(exc).__name__,
                http_status=_http_status(exc),
                error_code=_error_code(exc),
            )
            if _http_status(exc) in (409, 412):
                return
            delay = renew_seconds / 4
        else:
            last_renewed = attempt
            delay = renew_seconds


async def _run_while_held(
    lease: Lease,
    ingest: Callable[[], Awaitable[CatalogResult]],
    renew_seconds: float,
    lease_seconds: float,
    held_since: float,
) -> CatalogResult:
    ingestion = asyncio.ensure_future(ingest())
    keeper = asyncio.ensure_future(_keep_alive(lease, renew_seconds, lease_seconds, held_since))
    try:
        await asyncio.wait({ingestion, keeper}, return_when=asyncio.FIRST_COMPLETED)
        if not ingestion.done():
            raise LeaseLost("Catalog refresh lock was lost")
        return ingestion.result()
    finally:
        for task in (ingestion, keeper):
            task.cancel()
        await asyncio.gather(ingestion, keeper, return_exceptions=True)


def _log_result(result: CatalogResult) -> None:
    for step, count in (
        ("sources", result.sources),
        ("ingested", result.ingested),
        ("unchanged", result.unchanged),
        ("incomplete", result.incomplete),
        ("chunks_indexed", result.chunks_indexed),
        ("chunks_deleted", result.chunks_deleted),
    ):
        log.info("catalog.refresh_counts", step=step, count=count)
    for code, count in sorted(Counter(issue.code for issue in result.issues).items()):
        log.warning("catalog.refresh_issues", error_code=code, count=count)


def _log_failure(exc: BaseException, started: float) -> None:
    log.error(
        "catalog.refresh_failed",
        error_type=type(exc).__name__,
        http_status=_http_status(exc),
        error_code=_error_code(exc),
        duration_ms=int((time.monotonic() - started) * 1000),
    )


async def run_refresh(
    lock: RefreshLock,
    ingest: Callable[[], Awaitable[CatalogResult]],
    *,
    renew_seconds: float = RENEW_SECONDS,
    lease_seconds: float = LEASE_SECONDS,
) -> CatalogResult | None:
    """Run one ingestion while holding the lock; ``None`` when another refresh holds it.

    Any failure (lock, ingestion, lost lease) is logged by type, status and code, then raised as
    a fixed ``RefreshFailed`` so the invocation is visible as failed; the next tick retries. A
    failed lease release never changes the outcome (the lease expires itself).
    """
    started = time.monotonic()
    try:
        # The lease starts when the service grants it, so a slow acquisition must not outlive it.
        lease = await asyncio.wait_for(lock.acquire(), timeout=lease_seconds - renew_seconds)
    except Exception as exc:
        _log_failure(exc, started)
        raise RefreshFailed("Catalog refresh failed") from None
    if lease is None:
        log.info("catalog.refresh_skipped", status="lock_held")
        return None
    try:
        result = await _run_while_held(lease, ingest, renew_seconds, lease_seconds, started)
    except Exception as exc:
        _log_failure(exc, started)
        raise RefreshFailed("Catalog refresh failed") from None
    finally:
        try:
            await lease.release()
        except Exception as exc:  # noqa: BLE001 - the finite lease expires on its own
            log.warning("catalog.lease_release_failed", error_type=type(exc).__name__)
    _log_result(result)
    log.info("catalog.refresh_finished", duration_ms=int((time.monotonic() - started) * 1000))
    return result


async def refresh_catalog(settings: Settings) -> CatalogResult | None:
    """Timer entry point: managed-identity lock, then the SUG-01 ingestion."""
    started = time.monotonic()
    try:
        credential = clients.get_credential(settings)
        async with credential, clients.blob_service_client(settings, credential) as blob_service:
            lock = BlobRefreshLock(blob_service.get_container_client(settings.outputs_container))
            return await run_refresh(lock, lambda: run_catalog_ingestion(settings))
    except RefreshFailed:
        raise
    except Exception as exc:
        _log_failure(exc, started)
        raise RefreshFailed("Catalog refresh failed") from None
