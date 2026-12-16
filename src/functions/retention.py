"""Package deletion (RET-01): expired packages and manual deletion requests.

Blob lifecycle and Cosmos TTL are the backstop. This cleanup removes what they cannot reach
(search entries, orchestration history) and acts promptly on manual deletion requests. Every step
is idempotent and the package document is deleted last, so an interrupted deletion is found and
resumed by the next sweep. Only IDs, counts and durations are logged, never document content.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Protocol

from src.shared.safe_logging import get_logger

log = get_logger("retention")

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\Z")
_TERMINAL = {"Completed", "Failed", "Canceled", "Terminated"}


class DeletionPending(Exception):
    """Deletion cannot finish yet; the package is kept and retried by the next sweep."""


class DurableStatus(Protocol):
    @property
    def runtime_status(self) -> object | None: ...


class OrchestrationHistory(Protocol):
    async def get_status(self, instance_id: str) -> DurableStatus: ...

    async def terminate(self, instance_id: str, reason: str) -> None: ...

    async def purge_instance_history(self, instance_id: str) -> object: ...


class RetentionBackend(Protocol):
    async def list_package_retention(self) -> list[Mapping[str, Any]]:
        """Return ``id``, ``retention_until`` and ``deletion_requested_at`` of every package."""
        ...

    async def list_job_ids(self, package_id: str) -> list[str]: ...
    async def purge_search(self, package_id: str) -> int: ...
    async def delete_blobs(self, package_id: str) -> int: ...
    async def delete_records(self, package_id: str) -> int: ...
    async def delete_package(self, package_id: str) -> None: ...


@dataclass
class CleanupSummary:
    deleted: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def due_package_ids(items: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    """Packages past ``retention_until`` or with a manual deletion request.

    Cosmos TTL restarts on every write, so ``retention_until`` (set once at creation) is the
    authority for expiry, not the TTL.
    """
    due: list[str] = []
    for item in items:
        package_id = item.get("id")
        if not isinstance(package_id, str) or not _ID.fullmatch(package_id):
            continue
        expires = _moment(item.get("retention_until"))
        if item.get("deletion_requested_at") or (expires is not None and expires <= now):
            due.append(package_id)
    return due


def _status_name(status: DurableStatus) -> str | None:
    runtime = status.runtime_status
    if runtime is None:
        return None
    return str(getattr(runtime, "name", getattr(runtime, "value", runtime)))


async def purge_orchestration(history: OrchestrationHistory, instance_id: str) -> None:
    """Terminate a still-running orchestration, then purge its history once it is terminal."""
    name = _status_name(await history.get_status(instance_id))
    if name is None:
        return
    if name not in _TERMINAL:
        await history.terminate(instance_id, "Package deleted")
        name = _status_name(await history.get_status(instance_id))
        if name is not None and name not in _TERMINAL:
            raise DeletionPending("Orchestration is still stopping")
    await history.purge_instance_history(instance_id)


async def delete_package(
    package_id: str, backend: RetentionBackend, history: OrchestrationHistory
) -> None:
    if not _ID.fullmatch(package_id):
        raise ValueError("Invalid package identifier")
    started = perf_counter()
    job_ids = sorted(set(await backend.list_job_ids(package_id)))
    for job_id in job_ids:
        await purge_orchestration(history, job_id)
    search_entries = await backend.purge_search(package_id)
    blobs = await backend.delete_blobs(package_id)
    records = await backend.delete_records(package_id)
    # Last: while the package document exists, an interrupted deletion stays discoverable.
    await backend.delete_package(package_id)
    for step, count in (
        ("orchestrations", len(job_ids)),
        ("search_entries", search_entries),
        ("blobs", blobs),
        ("records", records),
    ):
        log.info("retention.removed", package_id=package_id, step=step, count=count)
    log.info(
        "retention.package_deleted",
        package_id=package_id,
        duration_ms=int((perf_counter() - started) * 1000),
    )


async def run_cleanup(
    backend: RetentionBackend, history: OrchestrationHistory, now: datetime | None = None
) -> CleanupSummary:
    """Delete every due package; one failure never blocks the others."""
    now = now or datetime.now(UTC)
    summary = CleanupSummary()
    for package_id in due_package_ids(await backend.list_package_retention(), now):
        try:
            await delete_package(package_id, backend, history)
        except Exception as exc:
            log.error(
                "retention.package_failed", package_id=package_id, error_type=type(exc).__name__
            )
            summary.failed.append(package_id)
        else:
            summary.deleted.append(package_id)
    for step, count in (("deleted", len(summary.deleted)), ("failed", len(summary.failed))):
        log.info("retention.cleanup_finished", step=step, count=count)
    return summary
