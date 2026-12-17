"""ID-only preparation orchestration and retained synthetic hello scaffold."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Generator
from math import isfinite
from typing import Protocol

import azure.durable_functions as df  # type: ignore[import-untyped]

from src.shared.safe_logging import get_logger
from src.shared.schemas import JobMessage, PreparedPackage

log = get_logger("worker")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\Z")


class DurableStatus(Protocol):
    @property
    def runtime_status(self) -> object | None: ...


class DurableClient(Protocol):
    async def get_status(self, instance_id: str) -> DurableStatus: ...

    async def start_new(
        self, orchestration_function_name: str, instance_id: str, client_input: object
    ) -> str: ...


class OrchestrationContext(Protocol):
    def get_input(self) -> object: ...

    def call_activity(self, name: str, input_: object) -> object: ...

    def call_activity_with_retry(
        self, name: str, retry_options: object, input_: object
    ) -> object: ...

    def task_all(self, tasks: list[object]) -> object: ...


class PreparationNotVisible(Exception):
    """The package does not (yet) name this job; the delivery must be retried, not dropped."""


def preparation_delivery(package: PreparedPackage, job_id: str) -> bool:
    """Decide what the shared ``package-jobs`` queue does with a message for this package.

    True starts preparation. False acknowledges it: a deleting package, or a processing job (there
    is no consumer until ORC-01; the user re-sends it). Any other mismatch may be a preparation
    delivery that this worker read before the API's pointer update became visible (Cosmos Session
    consistency), so it raises and the trigger retries instead of losing the delivery.
    """
    if package.deletion_requested_at is not None:
        return False
    if package.preparation_job_id == job_id:
        return True
    if package.processing_job_id == job_id:
        return False
    raise PreparationNotVisible("Package state for this job is not visible yet; retry")


def _message(payload: object) -> JobMessage:
    try:
        message = JobMessage.model_validate(payload)
        if not all(_ID.fullmatch(value) for value in (message.package_id, message.job_id)):
            raise ValueError
    except ValueError:
        # Do not put validation input or Pydantic error text into host logs or Durable history.
        raise ValueError("Invalid ID-only worker message") from None
    return message


def _ids(message: JobMessage) -> dict[str, str]:
    return {"package_id": message.package_id, "job_id": message.job_id}


async def start_hello(body: bytes, client: DurableClient) -> None:
    try:
        message = _message(JobMessage.model_validate_json(body).model_dump())
    except ValueError:
        log.error("worker.message_rejected", error_type="InvalidJobMessage")
        raise ValueError("Invalid ID-only worker message") from None
    ids = _ids(message)
    # Include terminal instances: queue redelivery must not restart a completed hello.
    status = await client.get_status(message.job_id)
    if status.runtime_status is not None:
        log.info("worker.hello_duplicate", **ids)
        return
    await client.start_new("infra_hello_orchestrator", message.job_id, ids)
    log.info("worker.hello_started", **ids)


async def start_preparation(
    body: bytes,
    client: DurableClient,
    package_available: Callable[[str], Awaitable[bool]] | None = None,
) -> None:
    try:
        message = _message(JobMessage.model_validate_json(body).model_dump())
    except ValueError:
        log.error("worker.message_rejected", error_type="InvalidJobMessage")
        raise ValueError("Invalid ID-only worker message") from None
    # Retention purges Durable history, so a redelivered message must not restart a deleted package.
    if package_available is not None and not await package_available(message.package_id):
        log.info("worker.start_skipped", package_id=message.package_id, job_id=message.job_id)
        return
    if (await client.get_status(message.job_id)).runtime_status is not None:
        return
    await client.start_new("preparation_orchestrator", message.job_id, _ids(message))


def preparation_orchestration(context: OrchestrationContext) -> Generator[object, object, None]:
    message = _message(context.get_input())
    retry = df.RetryOptions(first_retry_interval_in_milliseconds=5000, max_number_of_attempts=3)
    retry.backoff_coefficient = 2
    try:
        file_ids = yield context.call_activity_with_retry(
            "normalise_activity", retry, _ids(message)
        )
        if not isinstance(file_ids, list) or not all(
            isinstance(file_id, str) and _ID.fullmatch(file_id) for file_id in file_ids
        ):
            raise ValueError("Invalid prepared file identifiers")
        tasks = [
            context.call_activity_with_retry(
                "extract_activity", retry, {**_ids(message), "file_id": file_id}
            )
            for file_id in file_ids
        ]
        results = yield context.task_all(tasks)
        if not isinstance(results, list) or len(results) != len(file_ids):
            raise ValueError("Invalid extraction usage summaries")
        input_tokens, output_tokens, extraction_seconds = 0, 0, 0.0
        for result in results:
            if (
                not isinstance(result, dict)
                or set(result) != {"input_tokens", "output_tokens", "duration_seconds"}
                or type(result["input_tokens"]) is not int
                or result["input_tokens"] < 0
                or type(result["output_tokens"]) is not int
                or result["output_tokens"] < 0
                or type(result["duration_seconds"]) not in (int, float)
                or not isfinite(result["duration_seconds"])
                or result["duration_seconds"] < 0
            ):
                raise ValueError("Invalid extraction usage summaries")
            input_tokens += result["input_tokens"]
            output_tokens += result["output_tokens"]
            extraction_seconds += result["duration_seconds"]
        yield context.call_activity_with_retry(
            "classify_activity",
            retry,
            {
                **_ids(message),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "extraction_seconds": extraction_seconds,
            },
        )
    except Exception:
        yield context.call_activity_with_retry("preparation_failure_activity", retry, _ids(message))


def hello_orchestration(
    context: OrchestrationContext,
) -> Generator[object, object, dict[str, str]]:
    message = _message(context.get_input())
    yield context.call_activity("infra_hello_activity", _ids(message))
    return {**_ids(message), "status": "synthetic_hello"}


def hello_activity(payload: object) -> dict[str, str]:
    message = _message(payload)
    log.info("worker.hello_activity", **_ids(message))
    return {**_ids(message), "status": "synthetic_hello"}
