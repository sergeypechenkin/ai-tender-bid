"""Recording a failed run must not depend on the stored documents matching this version (ORC-06).

The web app and the worker are published separately, so a stored Job or package can carry fields
(or values) this version's models reject. The document functions below work on the raw stored
dict and change only the fields the failure handler owns; every other stored field is kept as it
is (the caller reads the item and replaces it under its ETag). ``record_failure`` runs the model
path first and falls back to that raw update; ``failure_surfaced`` makes a failure of both a
distinct, logged, retryable error.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Final

from src.shared.content_filter import error_code, http_status
from src.shared.safe_logging import get_logger
from src.shared.schemas import JobError, JobMessage

log = get_logger("failure")

TERMINAL_JOB_STATUSES: Final = frozenset({"succeeded", "failed", "cancelled"})


class FailureNotRecorded(RuntimeError):
    """Neither the model path nor the raw path could write the failure; retry the activity."""


def _log_error(event: str, message: JobMessage, exc: Exception, *, error: bool) -> None:
    fields = {
        "package_id": message.package_id,
        "job_id": message.job_id,
        "error_type": type(exc).__name__,
        "error_code": error_code(exc),
        "http_status": http_status(exc),
    }
    (log.error if error else log.warning)(event, **fields)


@asynccontextmanager
async def failure_surfaced(message: JobMessage) -> AsyncIterator[None]:
    """Wrap a failure activity's whole body, including opening its clients: whatever escapes is
    logged once (IDs, error type, ``error_code``, ``http_status``) and raised as the distinct
    ``FailureNotRecorded``, which the orchestration retries."""
    try:
        yield
    except FailureNotRecorded:
        raise
    except Exception as exc:
        _log_error("failure.not_recorded", message, exc, error=True)
        raise FailureNotRecorded("The failure could not be recorded; retry") from None


async def record_failure(
    message: JobMessage,
    model_path: Callable[[], Awaitable[None]],
    raw_path: Callable[[], Awaitable[None]],
) -> None:
    """Run the failure handler; if it fails for any reason, fall back to the raw update.

    A failure of both raises ``FailureNotRecorded`` (never swallowed), so the orchestration
    retries the activity. Logs carry IDs, error type, ``error_code`` and ``http_status`` only.
    """
    try:
        await model_path()
        return
    except Exception as exc:
        _log_error("failure.model_path_failed", message, exc, error=False)
    try:
        await raw_path()
    except Exception as exc:
        _log_error("failure.not_recorded", message, exc, error=True)
        raise FailureNotRecorded("The failure could not be recorded; retry") from None


COSMOS_SYSTEM_PROPERTIES: Final = frozenset({"_rid", "_self", "_etag", "_attachments", "_ts"})


def _body(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The stored item without Cosmos system properties, which the service sets itself.

    Other underscore-prefixed names are application data and stay."""
    return {k: v for k, v in stored.items() if k not in COSMOS_SYSTEM_PROPERTIES}


def ended_job_document(
    stored: Mapping[str, Any], error: JobError | None, now: datetime
) -> dict[str, Any] | None:
    """The Job as failed (``error`` given) or succeeded (``None``); None if it is already final.

    Owned fields: ``status``, ``errors``, ``finished_at`` and, for success, ``progress_percent``
    and ``current_step``.
    """
    status = stored.get("status")
    if isinstance(status, str) and status in TERMINAL_JOB_STATUSES:
        return None
    document = _body(stored)
    if error is None:
        document.update(status="succeeded", progress_percent=100, current_step=None)
    else:
        document["status"] = "failed"
        entry = error.model_dump(mode="json")
        errors = document.get("errors")
        errors = errors if isinstance(errors, list) else []
        if not any(
            isinstance(e, dict) and (e.get("step"), e.get("message")) == (error.step, error.message)
            for e in errors
        ):
            errors = [*errors, entry]
        document["errors"] = errors
    if not document.get("finished_at"):
        document["finished_at"] = now.isoformat()
    return document


def failed_package_document(stored: Mapping[str, Any], job_id: str) -> dict[str, Any] | None:
    """The package with preparation marked failed; None when ``job_id`` is not the current run
    or the package is already prepared or failed. Owned field: ``preparation_status``.
    """
    if stored.get("preparation_job_id") != job_id or stored.get("preparation_status") in (
        "prepared",
        "failed",
    ):
        return None
    return {**_body(stored), "preparation_status": "failed"}
