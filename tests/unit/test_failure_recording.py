"""ORC-06: a failed run always ends failed, even when the stored documents do not validate.

Offline: an in-memory Cosmos container (ETags, conflicts, outages), synthetic IDs, and the real
orchestrators driven by hand.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosHttpResponseError,
    CosmosResourceNotFoundError,
)

from src.functions.preparation import fail_preparation
from src.functions.preparation_backends import PreparationBackends
from src.functions.processing import fail_processing
from src.functions.processing_backends import ProcessingBackends
from src.functions.worker import preparation_orchestration, processing_orchestration
from src.shared.config import FAILURE_RETRY_DELAYS_SECONDS, Settings
from src.shared.failure import COSMOS_SYSTEM_PROPERTIES, FailureNotRecorded, failure_surfaced
from src.shared.progress import no_progress_minutes
from src.shared.safe_logging import ALLOWED_KEYS
from src.shared.schemas import Job, JobMessage, JobStatus, PreparedPackage

MESSAGE = JobMessage(package_id="p1", job_id="j1")
FIXED_ERROR = "Preparation could not complete. Check the uploaded files and retry."


class Container:
    """A Cosmos container as the raw failure path sees it: dict items under an ETag."""

    def __init__(self, item: dict[str, Any]) -> None:
        self.items = {item["id"]: {**copy.deepcopy(item), "_etag": "1", "_ts": 1}}
        self.replaced = 0
        self.conflicts = 0  # replaces that lose a race before one succeeds
        self.outage: Exception | None = None

    async def read_item(self, item: str, partition_key: str) -> dict[str, Any]:
        if self.outage:
            raise self.outage
        if item not in self.items:
            raise CosmosResourceNotFoundError(message="gone")  # type: ignore[no-untyped-call]
        return copy.deepcopy(self.items[item])

    async def replace_item(
        self, item: str, body: dict[str, Any], etag: str, match_condition: object
    ) -> None:
        if self.outage:
            raise self.outage
        if self.conflicts:
            self.conflicts -= 1
            raise CosmosAccessConditionFailedError(message="conflict")  # type: ignore[no-untyped-call]
        assert etag == self.items[item]["_etag"], "replaced without the ETag that was read"
        assert not COSMOS_SYSTEM_PROPERTIES & body.keys(), "system properties must not be sent"
        self.replaced += 1
        self.items[item] = {**copy.deepcopy(body), "_etag": str(self.replaced + 1), "_ts": 2}

    @property
    def stored(self) -> dict[str, Any]:
        return next(iter(self.items.values()))


def package_doc(**over: Any) -> dict[str, Any]:
    package = PreparedPackage(
        id="p1",
        name="Synthetic RFQ",
        uploaded_by="user-1",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        retention_until=datetime(2026, 2, 1, tzinfo=UTC),
        preparation_status="requested",
        preparation_job_id="j1",
    )
    # Fields a newer web app wrote that this version's PreparedPackage forbids.
    return {
        **package.model_dump(mode="json"),
        "future_package_field": {"a": 1},
        "_metadata": "application data, not a Cosmos property",
        **over,
    }


def job_doc(**over: Any) -> dict[str, Any]:
    job = Job(job_id="j1", package_id="p1", status=JobStatus.RUNNING, progress_percent=30)
    drift = {
        "id": "j1",
        "schema_version": 2,  # not readable by this version: Job.from_document raises
        "future_job_field": ["x"],
        "_future_private": {"keep": True},
        "stages": [{"key": "normalisation", "label": "L", "status": "paused"}],
    }
    return {**job.model_dump(mode="json"), **drift, **over}


def backend[B: PreparationBackends](
    cls: type[B], packages: Container, jobs: Container, monkeypatch: pytest.MonkeyPatch
) -> B:
    monkeypatch.setattr("src.functions.preparation_backends.asyncio.sleep", _no_sleep)
    result: Any = cls.__new__(cls)
    result.packages, result.jobs = packages, jobs
    return result  # type: ignore[no-any-return]


async def _no_sleep(_: float) -> None:
    return None


def unchanged(before: dict[str, Any], after: dict[str, Any], *owned: str) -> bool:
    def view(item: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in item.items() if k not in COSMOS_SYSTEM_PROPERTIES | set(owned)}

    return view(before) == view(after)


class Recorder:
    """Stands in for the safe logger: keeps (event, fields) pairs."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def warning(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))

    error = warning


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr("src.shared.failure.log", recorder)
    monkeypatch.setattr("src.functions.worker.log", recorder)
    return recorder


# --- the tolerant failure path -------------------------------------------------------------------


async def test_preparation_ends_failed_and_keeps_every_other_stored_field(
    monkeypatch: pytest.MonkeyPatch, logs: Recorder
) -> None:
    packages, jobs = Container(package_doc()), Container(job_doc())
    before_package, before_job = packages.stored, jobs.stored
    with pytest.raises(ValueError):  # the situation under test: the model path cannot read it
        Job.from_document(before_job)
    store = backend(PreparationBackends, packages, jobs, monkeypatch)
    await fail_preparation(MESSAGE, store)
    await fail_preparation(MESSAGE, store)  # idempotent

    job, package = jobs.stored, packages.stored
    assert job["status"] == "failed" and job["finished_at"]
    assert [(e["step"], e["message"]) for e in job["errors"]] == [("preparation", FIXED_ERROR)]
    assert unchanged(before_job, job, "status", "errors", "finished_at")
    assert package["preparation_status"] == "failed"
    assert unchanged(before_package, package, "preparation_status")
    assert package["future_package_field"] == {"a": 1} and job["future_job_field"] == ["x"]
    assert job["_future_private"] == {"keep": True} and "_metadata" in package
    assert (jobs.replaced, packages.replaced) == (1, 1)
    assert [event for event, _ in logs.events] == ["failure.model_path_failed"] * 2


async def test_processing_ends_failed_with_the_fixed_step_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages, jobs = Container(package_doc()), Container(job_doc())
    before = jobs.stored
    store = backend(ProcessingBackends, packages, jobs, monkeypatch)
    await fail_processing(MESSAGE, "summary", store, Settings())
    await fail_processing(MESSAGE, "summary", store, Settings())

    job = jobs.stored
    assert job["status"] == "failed" and job["finished_at"]
    assert len(job["errors"]) == 1 and job["errors"][0]["step"] == "summary"
    assert job["errors"][0]["message"].startswith("Processing could not complete at the ")
    assert unchanged(before, job, "status", "errors", "finished_at")
    assert packages.replaced == 0  # processing never touches the package here


async def test_a_run_already_published_as_prepared_ends_succeeded_not_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages = Container(package_doc(preparation_status="prepared"))
    jobs = Container(job_doc())
    await fail_preparation(MESSAGE, backend(PreparationBackends, packages, jobs, monkeypatch))
    assert jobs.stored["status"] == "succeeded" and jobs.stored["progress_percent"] == 100
    assert jobs.stored["errors"] == [] and packages.replaced == 0


async def test_a_package_with_unknown_fields_is_still_routed_to_its_orchestration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.functions.worker import delivery_route

    package = Container(package_doc(processing_job_id="j9"))
    store = backend(PreparationBackends, package, Container(job_doc()), monkeypatch)
    with pytest.raises(ValueError):  # the strict read the starter used to make
        await store.get_package("p1")
    pointers = await store.get_pointers("p1")
    assert delivery_route(pointers, "j1") == "preparation"
    assert delivery_route(pointers, "j9") == "processing"
    package.items["p1"]["deletion_requested_at"] = "2026-01-01T00:00:00Z"
    assert delivery_route(await store.get_pointers("p1"), "j1") is None


async def test_a_stored_status_of_an_unexpected_shape_still_ends_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages, jobs = Container(package_doc()), Container(job_doc(status=["running"]))
    await fail_preparation(MESSAGE, backend(PreparationBackends, packages, jobs, monkeypatch))
    assert jobs.stored["status"] == "failed" and packages.stored["preparation_status"] == "failed"


async def test_a_final_job_or_a_superseded_run_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = Container(job_doc(status="succeeded"))
    other_run = Container(package_doc(preparation_job_id="j2"))
    await fail_preparation(MESSAGE, backend(PreparationBackends, other_run, done, monkeypatch))
    assert done.replaced == 0 and other_run.replaced == 0
    assert other_run.stored["preparation_status"] == "requested"


async def test_the_failure_survives_etag_conflicts_and_deleted_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages, jobs = Container(package_doc()), Container(job_doc())
    jobs.conflicts = 2
    await fail_preparation(MESSAGE, backend(PreparationBackends, packages, jobs, monkeypatch))
    assert jobs.stored["status"] == "failed" and packages.stored["preparation_status"] == "failed"

    gone = Container(package_doc())
    gone.items.clear()
    await fail_preparation(  # retention removed the package meanwhile: nothing left to mark
        MESSAGE, backend(PreparationBackends, gone, Container(job_doc()), monkeypatch)
    )


@pytest.mark.parametrize(
    "outage",
    [
        CosmosHttpResponseError(status_code=503, message="synthetic outage text"),  # type: ignore[no-untyped-call]
        ConnectionError("synthetic outage text"),
    ],
)
async def test_a_cosmos_outage_is_surfaced_as_a_distinct_error_without_content(
    monkeypatch: pytest.MonkeyPatch, logs: Recorder, outage: Exception
) -> None:
    packages, jobs = Container(package_doc()), Container(job_doc())
    jobs.outage = packages.outage = outage
    with pytest.raises(FailureNotRecorded) as raised:
        await fail_preparation(MESSAGE, backend(PreparationBackends, packages, jobs, monkeypatch))
    assert "synthetic" not in str(raised.value) and raised.value.__cause__ is None

    events = dict(logs.events)
    assert set(events) == {"failure.model_path_failed", "failure.not_recorded"}
    final = events["failure.not_recorded"]
    assert final["error_type"] == type(outage).__name__
    assert final["http_status"] == (503 if isinstance(outage, CosmosHttpResponseError) else None)
    assert set(final) <= ALLOWED_KEYS | {"error_type"}
    assert all("synthetic" not in str(value) for value in final.values())
    assert jobs.replaced == packages.replaced == 0


async def test_any_error_escaping_a_failure_activity_becomes_the_distinct_error(
    logs: Recorder,
) -> None:
    with pytest.raises(FailureNotRecorded):
        async with failure_surfaced(MESSAGE):
            raise CosmosHttpResponseError(status_code=429, message="synthetic text")  # type: ignore[no-untyped-call]
    with pytest.raises(FailureNotRecorded):  # already distinct: passed on, logged only once
        async with failure_surfaced(MESSAGE):
            raise FailureNotRecorded("x")
    assert [(e, f["http_status"]) for e, f in logs.events] == [("failure.not_recorded", 429)]


# --- the orchestration retries it with backoff for a bounded time --------------------------------


class Context:
    current_utc_datetime = datetime(2026, 1, 1, tzinfo=UTC)

    def __init__(self, replaying: bool = False) -> None:
        self.is_replaying = replaying

    def get_input(self) -> object:
        return {"package_id": "p1", "job_id": "j1"}

    def call_activity(self, name: str, input_: object) -> object:
        return ("call", name, input_)

    def call_activity_with_retry(self, name: str, retry_options: object, input_: object) -> object:
        return ("retry", name, input_)

    def create_timer(self, fire_at: datetime) -> object:
        return ("timer", fire_at - self.current_utc_datetime)

    def task_all(self, tasks: list[object]) -> object:
        return tasks


Orchestration = Callable[[Any], Any]


@pytest.mark.parametrize(
    ("orchestration", "failure_activity"),
    [
        (preparation_orchestration, "preparation_failure_activity"),
        (processing_orchestration, "processing_failure_activity"),
    ],
)
def test_failure_activity_is_retried_with_growing_waits_then_raised_and_logged(
    orchestration: Orchestration, failure_activity: str, logs: Recorder
) -> None:
    run = orchestration(Context())
    next(run)  # the first activity ...
    step = run.throw(RuntimeError("boom"))  # ... fails
    waits: list[timedelta] = []
    for _ in FAILURE_RETRY_DELAYS_SECONDS:
        assert step[:2] == ("call", failure_activity)
        timer = run.throw(FailureNotRecorded("down"))
        assert timer[0] == "timer"
        waits.append(timer[1])
        step = run.send(None)
    assert waits == [timedelta(seconds=s) for s in FAILURE_RETRY_DELAYS_SECONDS]
    assert waits == sorted(waits) and len(set(waits)) == len(waits)
    with pytest.raises(FailureNotRecorded):  # the bounded time is over: surfaced, not swallowed
        run.throw(FailureNotRecorded("down"))
    [(event, fields)] = logs.events
    assert event == "worker.failure_not_recorded"
    assert set(fields) <= {"package_id", "job_id", "step"}


def test_failure_activity_that_succeeds_on_a_later_attempt_ends_the_orchestration_quietly(
    logs: Recorder,
) -> None:
    run = preparation_orchestration(Context())
    next(run)
    run.throw(RuntimeError("boom"))
    run.throw(FailureNotRecorded("down"))  # first wait
    run.send(None)  # second attempt
    with pytest.raises(StopIteration):
        run.send(None)  # ... succeeds
    assert not logs.events


def test_the_final_failure_is_not_logged_again_on_replay(logs: Recorder) -> None:
    run = preparation_orchestration(Context(replaying=True))
    next(run)
    run.throw(RuntimeError("boom"))
    for _ in FAILURE_RETRY_DELAYS_SECONDS:
        run.throw(FailureNotRecorded("down"))
        run.send(None)
    with pytest.raises(FailureNotRecorded):
        run.throw(FailureNotRecorded("down"))
    assert not logs.events


# --- stuck detection from stored timestamps ------------------------------------------------------


def _stored(status: str, age_minutes: float) -> Job:
    stamp = (datetime.now(UTC) - timedelta(minutes=age_minutes)).timestamp()
    return Job.from_document({**job_doc(status=status, schema_version=1), "_ts": int(stamp)})


@pytest.mark.parametrize("status", ["queued", "running"])
def test_no_progress_is_reported_from_the_threshold_on(status: str) -> None:
    now = datetime.now(UTC)
    assert no_progress_minutes(_stored(status, 14), now, 15) is None
    assert no_progress_minutes(_stored(status, 16), now, 15) in (16, 15)  # whole minutes
    assert no_progress_minutes(_stored(status, 16), now, 30) is None


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_a_finished_job_has_no_stuck_state(status: str) -> None:
    assert no_progress_minutes(_stored(status, 600), datetime.now(UTC), 15) is None


def test_a_job_without_a_write_time_is_never_stuck() -> None:
    job = Job.from_document({k: v for k, v in job_doc(schema_version=1).items()})
    assert job.modified_at is None
    assert no_progress_minutes(job, datetime.now(UTC) + timedelta(days=1), 15) is None
