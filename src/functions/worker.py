"""ID-only preparation orchestration and retained synthetic hello scaffold."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from typing import Final, Literal, Protocol

import azure.durable_functions as df  # type: ignore[import-untyped]

from src.functions.steps import SKIPPABLE
from src.shared.config import FAILURE_RETRY_DELAYS_SECONDS
from src.shared.safe_logging import get_logger
from src.shared.schemas import JobMessage, JobStatus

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

    def create_timer(self, fire_at: datetime) -> object: ...

    @property
    def current_utc_datetime(self) -> datetime: ...

    @property
    def is_replaying(self) -> bool: ...


class JobNotVisible(Exception):
    """The package does not (yet) name this job; the delivery must be retried, not dropped."""


Route = Literal["preparation", "processing"]
ORCHESTRATORS: Final[dict[Route, str]] = {
    "preparation": "preparation_orchestrator",
    "processing": "processing_orchestrator",
}


class PackagePointers(Protocol):
    """What routing needs of a package: satisfied by ``PreparedPackage`` and by a raw read."""

    @property
    def preparation_job_id(self) -> str | None: ...

    @property
    def processing_job_id(self) -> str | None: ...

    @property
    def deletion_requested_at(self) -> object | None: ...


def delivery_route(
    package: PackagePointers, job_id: str, job_status: JobStatus | None = None
) -> Route | None:
    """Decide what the shared ``package-jobs`` queue does with a message for this package.

    Returns the orchestration to start, or None to acknowledge and drop the message (a deleting
    package, or a finished Job that a retry has since replaced). Any other message that matches
    neither job pointer may be a delivery that this worker read before the API's pointer update
    became visible (Cosmos Session consistency), so it raises and the trigger retries instead of
    losing the delivery.
    """
    if package.deletion_requested_at is not None:
        return None
    if package.preparation_job_id == job_id:
        return "preparation"
    if package.processing_job_id == job_id:
        return "processing"
    if job_status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED):
        return None
    raise JobNotVisible("Package state for this job is not visible yet; retry")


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


async def start_job(
    body: bytes,
    client: DurableClient,
    resolve: Callable[[str, str], Awaitable[Route | None]],
) -> None:
    """Start the preparation or processing orchestration named by the package's job pointers."""
    try:
        message = _message(JobMessage.model_validate_json(body).model_dump())
    except ValueError:
        log.error("worker.message_rejected", error_type="InvalidJobMessage")
        raise ValueError("Invalid ID-only worker message") from None
    # Retention purges Durable history, so a redelivered message must not restart a deleted package.
    route = await resolve(message.package_id, message.job_id)
    if route is None:
        log.info("worker.start_skipped", package_id=message.package_id, job_id=message.job_id)
        return
    if (await client.get_status(message.job_id)).runtime_status is not None:
        return
    try:
        await client.start_new(ORCHESTRATORS[route], message.job_id, _ids(message))
    except Exception:
        # Two deliveries can pass the check above together; the instance id lets only one start.
        if (await client.get_status(message.job_id)).runtime_status is None:
            raise
        log.info("worker.start_duplicate", package_id=message.package_id, job_id=message.job_id)


def _record_failure(
    context: OrchestrationContext, activity: str, payload: Mapping[str, str]
) -> Generator[object, object, None]:
    """Run a failure activity; if even that fails, wait and try again for a bounded time.

    The waits (``FAILURE_RETRY_DELAYS_SECONDS``) grow after each failure, which the SDK's own
    retry options cannot do. When they are used up the error is logged (once, not on replay) and
    raised, so the orchestration ends failed and visible instead of the run being forgotten.
    """
    for delay in (*FAILURE_RETRY_DELAYS_SECONDS, None):
        try:
            yield context.call_activity(activity, payload)
            return
        except Exception:
            if delay is None:
                if not context.is_replaying:
                    log.error("worker.failure_not_recorded", **payload)
                raise
            yield context.create_timer(context.current_utc_datetime + timedelta(seconds=delay))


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
        yield from _record_failure(context, "preparation_failure_activity", _ids(message))


def _retry() -> object:
    # The Durable SDK serialises only the first interval and the attempt count, so retries use a
    # fixed 5 s interval; a ackoff_coefficient would be ignored.
    return df.RetryOptions(first_retry_interval_in_milliseconds=5000, max_number_of_attempts=3)


def _is_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


@dataclass(frozen=True)
class _Plan:
    stop: bool
    done: frozenset[str]
    sources: list[str]
    templates: list[tuple[str, int]]


def _plan(value: object) -> _Plan:
    """Validate the start activity's result; it holds IDs and counts only."""
    if not isinstance(value, dict) or set(value) != {"stop", "done", "sources", "templates"}:
        raise ValueError("Invalid processing plan")
    done, sources, templates = value["done"], value["sources"], value["templates"]
    if (
        type(value["stop"]) is not bool
        or not isinstance(done, list)
        or not all(step in SKIPPABLE for step in done)
        or not isinstance(sources, list)
        or not all(_is_id(file_id) for file_id in sources)
        or not isinstance(templates, list)
        or not all(
            isinstance(t, dict)
            and set(t) == {"id", "groups"}
            and _is_id(t["id"])
            and type(t["groups"]) is int
            and t["groups"] >= 0
            for t in templates
        )
    ):
        raise ValueError("Invalid processing plan")
    return _Plan(
        value["stop"],
        frozenset(done),
        list(sources),
        [(t["id"], t["groups"]) for t in templates],
    )


def _proceeds(value: object) -> bool:
    """The record activity's answer: False once the Job is cancelled or otherwise finished."""
    if type(value) is not bool:
        raise ValueError("Invalid step record result")
    return value


def _fan_out(
    context: OrchestrationContext, retry: object, calls: Sequence[tuple[str, Mapping[str, object]]]
) -> Generator[object, object, list[object]]:
    """Run the activities in parallel and return their results in call order."""
    if not calls:
        return []
    results = yield context.task_all(
        [context.call_activity_with_retry(name, retry, payload) for name, payload in calls]
    )
    if not isinstance(results, list) or len(results) != len(calls):
        raise ValueError("Invalid step results")
    return results


def processing_orchestration(context: OrchestrationContext) -> Generator[object, object, None]:
    """Index, summarise, extract, suggest, answer and write; the Job moves only in activities.

    Steps already recorded by an earlier attempt are skipped (see ``steps.SKIPPABLE``); the
    orchestrator itself holds only IDs, counts and token summaries. Each step ends in a record
    activity that also honours a recorded cancel request, and the orchestration then simply ends:
    nothing is terminated mid-step.
    """
    message = _message(context.get_input())
    ids = _ids(message)
    retry = _retry()
    step = "template_parsing"

    def record(name: str, results: list[object]) -> object:
        return context.call_activity_with_retry(
            "processing_record_activity", retry, {**ids, "step": name, "results": results}
        )

    try:
        plan = _plan(
            (yield context.call_activity_with_retry("processing_start_activity", retry, ids))
        )
        if plan.stop:
            return
        templates = plan.templates
        per_template = (
            ("catalog_suggestions", "suggest_activity"),
            ("form_answering", "answer_activity"),
        )
        if "indexing" not in plan.done:
            step = "indexing"
            results = yield from _fan_out(
                context, retry, [("index_activity", {**ids, "file_id": f}) for f in plan.sources]
            )
            if not _proceeds((yield record(step, results))):
                return
        if "summary" not in plan.done:
            step = "summary"
            summary = yield context.call_activity_with_retry("summary_activity", retry, ids)
            if not _proceeds((yield record(step, [summary]))):
                return
        if "field_extraction" not in plan.done:
            step = "field_extraction"
            results = yield from _fan_out(
                context,
                retry,
                [
                    ("extract_group_activity", {**ids, "file_id": file_id, "group": number})
                    for file_id, groups in templates
                    for number in range(groups)
                ],
            )
            if not _proceeds((yield record(step, results))):
                return
        for step, activity in per_template:
            if step not in plan.done:
                results = yield from _fan_out(
                    context,
                    retry,
                    [(activity, {**ids, "file_id": file_id}) for file_id, _ in templates],
                )
                if not _proceeds((yield record(step, results))):
                    return
        step = "writing"
        templates_written = yield from _fan_out(
            context,
            retry,
            [("write_template_activity", {**ids, "file_id": file_id}) for file_id, _ in templates],
        )
        # The report reads the coverage each template write stored, so it runs after them.
        report_written = yield from _fan_out(context, retry, [("write_report_activity", dict(ids))])
        if not _proceeds((yield record(step, templates_written + report_written))):
            return
        step = "completion"
        yield context.call_activity_with_retry("processing_complete_activity", retry, ids)
    except Exception:
        yield from _record_failure(context, "processing_failure_activity", {**ids, "step": step})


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
