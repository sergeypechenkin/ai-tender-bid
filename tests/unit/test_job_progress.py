# ruff: noqa: F811  (the imported pytest fixtures are redefined as test arguments)
"""Live stage progress (UX-01): stages, counters and timings recorded on the Job, offline.

The processing tests drive the real orchestrator against the in-memory world of
``test_processing``; the preparation tests drive the real activities against the fakes of
``test_preparation``. Time is a ticking fake clock, so durations are exact.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from src.commercial.summary import GROUPS
from src.functions.preparation import STAGES as PREPARATION_STAGES
from src.functions.preparation import classify, extract, fail_preparation, normalise
from src.functions.processing import STAGES as PROCESSING_STAGES
from src.functions.steps import STEPS
from src.shared.progress import (
    StageDef,
    ensure_stages,
    fail_running,
    finish_stage,
    mark_unit,
    merge_stages,
    reset_unfinished,
    set_total,
    start_stage,
)
from src.shared.schemas import Job, JobMessage, JobStatus, StageProgress, StageStatus
from tests.extraction_harness import PACKAGE_ID
from tests.unit.test_preparation import Backend, Blobs, Layout, Store, Vision, archive
from tests.unit.test_processing import (
    CONTENT_MARKERS,
    JOB_ID,
    World,
    build_world,
    cancel_after,
    functions,  # noqa: F401  (pytest fixture)
    retry_of,
    world_run,  # noqa: F401  (pytest fixture)
)
from tests.unit.test_webapp_api import Env, _package

T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[], datetime]:
    """Every read of the clock is one second later than the previous one."""
    state = {"now": T0}

    def tick() -> datetime:
        state["now"] += timedelta(seconds=1)
        return state["now"]

    monkeypatch.setattr("src.functions.processing.utc_now", tick)
    monkeypatch.setattr("src.functions.preparation.utc_now", tick)
    return tick


def stages(job: Job) -> dict[str, StageProgress]:
    return {s.key: s for s in job.stages}


def assert_consistent(job: Job) -> None:
    for stage in job.stages:
        assert stage.total is None or 0 <= stage.done <= stage.total, stage.key
        assert len(stage.done_units) == len(set(stage.done_units)), stage.key


# --- processing ---------------------------------------------------------------------------------


async def test_every_processing_step_records_label_counts_start_and_duration(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote")
    seen: list[tuple[str, int]] = []

    def hook(name: str, w: World) -> None:
        assert_consistent(w.job)
        if name == "index_activity":
            seen.append(("indexing", stages(w.job)["indexing"].done))
        if name == "extract_group_activity":
            seen.append(("field_extraction", stages(w.job)["field_extraction"].done))

    run = await world_run(world, after=hook)
    assert not run.failed
    job = world.job
    assert job.status is JobStatus.SUCCEEDED
    assert [s.key for s in job.stages] == list(STEPS) == [d.key for d in PROCESSING_STAGES]
    sources = [f for f in world.package.files if f.role.value == "source" and not f.duplicate_of]
    by_key = stages(job)
    for stage in job.stages:
        assert stage.status is StageStatus.DONE, stage.key
        assert stage.label and stage.started_at is not None
        assert stage.duration_seconds is not None and stage.duration_seconds > 0
    assert by_key["indexing"].total == by_key["indexing"].done == len(sources)
    assert by_key["summary"].total == len(GROUPS) == by_key["summary"].done
    groups = by_key["field_extraction"].total
    assert groups and by_key["field_extraction"].done == groups
    assert by_key["writing"].total == len(world.template_ids()) + 1
    # The counters were live: each finished unit moved its stage by exactly one.
    indexing = [done for key, done in seen if key == "indexing"]
    assert indexing == list(range(1, len(sources) + 1))
    extraction = [done for key, done in seen if key == "field_extraction"]
    assert extraction == list(range(1, groups + 1))
    # Stages start in order and each starts when its predecessor ended.
    starts = [s.started_at for s in job.stages if s.started_at is not None]
    assert len(starts) == len(job.stages) and starts == sorted(starts)
    assert job.started_at is not None and job.finished_at is not None
    first_start, last_start = starts[0], starts[-1]
    assert job.started_at <= first_start and last_start <= job.finished_at


async def test_stage_records_hold_counts_and_fixed_labels_only(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote")
    await world_run(world)
    text = json.dumps([s.model_dump(mode="json") for s in world.job.stages])
    assert not any(marker in text for marker in CONTENT_MARKERS)
    assert not any(f.name in text or f.name.rsplit(".", 1)[0] in text for f in world.package.files)
    assert {s.label for s in world.job.stages} == {d.label for d in PROCESSING_STAGES}


async def test_replayed_activities_do_not_double_count(
    functions: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_a_xlsx_quote")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    ids = {"package_id": PACKAGE_ID, "job_id": JOB_ID}
    plan = await functions["processing_start_activity"](ids)
    for file_id in plan["sources"]:
        for _ in range(3):  # a duplicate delivery or a Durable retry runs it again
            await functions["index_activity"]({**ids, "file_id": file_id})
    indexing = stages(world.job)["indexing"]
    assert indexing.status is StageStatus.RUNNING
    assert indexing.done == indexing.total == len(plan["sources"])
    # A re-delivered start keeps the attempt clock, the running stage and its counts.
    clock_before, indexing_before = world.job.started_at, indexing.model_copy(deep=True)
    await functions["processing_start_activity"](ids)
    assert world.job.started_at == clock_before
    assert stages(world.job)["indexing"] == indexing_before
    assert stages(world.job)["template_parsing"].status is StageStatus.DONE
    # Recording the step twice keeps the first duration and starts the next stage once.
    results = [{"usage": [], "seconds": 0.0, "rejections": {}, "issues": []}] * len(plan["sources"])
    for _ in range(2):
        await functions["processing_record_activity"](
            {**ids, "step": "indexing", "results": results}
        )
    after = stages(world.job)
    assert after["indexing"].status is StageStatus.DONE
    assert after["summary"].status is StageStatus.RUNNING
    started = after["summary"].started_at
    await functions["processing_record_activity"]({**ids, "step": "indexing", "results": results})
    assert stages(world.job)["summary"].started_at == started


async def test_a_failed_stage_is_failed_not_stuck_running_and_a_retry_starts_it_again(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote")
    world.field_model.fail = True
    run = await world_run(world)
    assert run.failed
    first = world.job
    by_key = stages(first)
    assert first.status is JobStatus.FAILED and first.finished_at is not None
    assert by_key["field_extraction"].status is StageStatus.FAILED
    assert by_key["field_extraction"].duration_seconds is not None
    assert not any(s.status is StageStatus.RUNNING for s in first.stages)
    assert [s.status for s in first.stages[:3]] == [StageStatus.DONE] * 3
    assert all(s.status is StageStatus.PENDING for s in first.stages[4:])

    world.field_model.fail = False
    retry_of(world, JOB_ID, "proc-2")
    # What the web app's Retry also does: unfinished stages start again from pending.
    reset_unfinished(world.jobs["proc-2"])
    await world_run(world, "proc-2")
    second = world.jobs["proc-2"]
    assert second.status is JobStatus.SUCCEEDED and second.attempt == 2
    assert all(s.status is StageStatus.DONE for s in second.stages)
    # Finished stages keep their recorded start and duration from the earlier attempt.
    for key in ("indexing", "summary"):
        assert stages(second)[key].started_at == by_key[key].started_at
        assert stages(second)[key].duration_seconds == by_key[key].duration_seconds
    assert_consistent(second)


async def test_a_retry_whose_copy_still_shows_a_running_stage_does_not_keep_it_running(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote")
    world.field_model.fail = True
    await world_run(world)
    world.field_model.fail = False
    retry_of(world, JOB_ID, "proc-2")
    # An older web app copies the failed stages as they are, and one is even still "running".
    stuck = stages(world.jobs["proc-2"])["field_extraction"]
    stuck.status, stuck.done_units, stuck.done = StageStatus.RUNNING, ["x:0"], 1
    await world_run(world, "proc-2")
    assert all(s.status is StageStatus.DONE for s in world.jobs["proc-2"].stages)
    assert_consistent(world.jobs["proc-2"])


async def test_a_cancel_leaves_no_running_stage(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote")
    await world_run(world, after=cancel_after("extract_group_activity"))
    job = world.job
    assert job.status is JobStatus.CANCELLED and job.finished_at is not None
    by_key = stages(job)
    assert not any(s.status is StageStatus.RUNNING for s in job.stages)
    assert by_key["field_extraction"].status is StageStatus.DONE
    assert by_key["catalog_suggestions"].status is StageStatus.PENDING
    assert by_key["catalog_suggestions"].started_at is None


async def test_steps_with_nothing_to_do_are_skipped(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote", templates=False)
    await world_run(world)
    by_key = stages(world.job)
    assert world.job.status is JobStatus.SUCCEEDED
    for key in ("field_extraction", "catalog_suggestions", "form_answering"):
        assert by_key[key].status is StageStatus.SKIPPED and by_key[key].total == 0, key
    assert by_key["writing"].status is StageStatus.DONE and by_key["writing"].total == 1


async def test_rejected_templates_fail_the_first_stage(
    world_run: Callable[..., Any],
    clock: Callable[[], datetime],
) -> None:
    world = build_world("package_a_xlsx_quote")
    world.package.preparation_status = "requested"
    await world_run(world)
    job = world.job
    assert job.status is JobStatus.FAILED
    assert stages(job)["template_parsing"].status is StageStatus.FAILED
    assert not any(s.status is StageStatus.RUNNING for s in job.stages)


# --- preparation --------------------------------------------------------------------------------


async def test_preparation_records_stages_counts_and_timings(
    clock: Callable[[], datetime],
) -> None:
    env = Env()
    blobs = Blobs()
    env.app.state.deps.blobs = blobs
    backend, store = Backend(env, blobs), Store()
    async with env.client() as client:
        pid = await _package(client)
        assert (
            await client.put(f"/api/packages/{pid}/uploads?filename=package.zip", content=archive())
        ).status_code == 201
        assert (await client.post(f"/api/packages/{pid}/prepare")).status_code == 202
        message = env.queue.messages[-1]
        ids = await normalise(message, backend, store)
        job = env.jobs.items[message.job_id]
        by_key = stages(job)
        assert [s.key for s in job.stages] == [d.key for d in PREPARATION_STAGES]
        assert by_key["normalisation"].status is StageStatus.DONE
        assert by_key["extraction"].status is StageStatus.RUNNING
        assert by_key["extraction"].total == len(ids) and by_key["extraction"].done == 0
        counts: list[int] = []
        tokens = 0
        for file_id in ids:
            for _ in range(2):  # a replayed extraction never counts twice
                usage = await extract(
                    message, file_id, backend, store, Layout(), Vision(), backend.env.settings
                )
            tokens += usage["input_tokens"]
            counts.append(stages(env.jobs.items[message.job_id])["extraction"].done)
            assert_consistent(env.jobs.items[message.job_id])
        assert counts == list(range(1, len(ids) + 1))
        await classify(message, backend, store, env.settings, tokens, 0, 0.0)
        job = env.jobs.items[message.job_id]
        assert job.status is JobStatus.SUCCEEDED
        for stage in job.stages:
            assert stage.status is StageStatus.DONE and stage.duration_seconds
        assert stages(job)["extraction"].done == len(ids)
        assert job.started_at is not None and job.finished_at is not None
        assert not any(marker in job.model_dump_json() for marker in ("form.docx", "datasheet"))
        # The API serves the stages to the page.
        served = (await client.get(f"/api/packages/{pid}/jobs/{message.job_id}")).json()
        assert [s["key"] for s in served["stages"]] == [
            "normalisation",
            "extraction",
            "classification",
        ]
        assert served["stages"][1]["total"] == len(ids)


async def test_a_failed_preparation_fails_the_running_stage(
    clock: Callable[[], datetime],
) -> None:
    env = Env()
    blobs = Blobs()
    env.app.state.deps.blobs = blobs
    backend, store = Backend(env, blobs), Store()
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=package.zip", content=archive())
        await client.post(f"/api/packages/{pid}/prepare")
        message: JobMessage = env.queue.messages[-1]
        ids = await normalise(message, backend, store)
        await extract(message, ids[0], backend, store, Layout(), Vision(), backend.env.settings)
        await fail_preparation(message, backend)
        job = env.jobs.items[message.job_id]
        by_key = stages(job)
        assert job.status is JobStatus.FAILED and job.finished_at is not None
        assert by_key["extraction"].status is StageStatus.FAILED
        assert by_key["classification"].status is StageStatus.PENDING
        assert not any(s.status is StageStatus.RUNNING for s in job.stages)


# --- the shared helpers and the schema ------------------------------------------------------------


def test_counters_never_exceed_the_total_and_ignore_stages_that_are_not_running() -> None:
    job = Job(job_id="j", package_id="p")
    ensure_stages(job, [StageDef("a", "A", "files")], T0)
    mark_unit(job, "a", "f1")  # pending: not counted
    assert job.stages[0].done == 0
    set_total(job, "a", 2)
    start_stage(job, "a", T0)
    for unit in ("f1", "f1", "f2", "f3"):
        mark_unit(job, "a", unit)
    assert job.stages[0].done == 2 and job.stages[0].done_units == ["f1", "f2"]
    finish_stage(job, "a", T0 + timedelta(seconds=5))
    finish_stage(job, "a", T0 + timedelta(seconds=9))  # repeating keeps the first duration
    mark_unit(job, "a", "f9")
    assert job.stages[0].duration_seconds == 5 and job.stages[0].done == 2
    with pytest.raises(ValueError):
        StageProgress(key="a", label="A", done=3, total=2)


def test_a_job_with_unknown_or_unreadable_stage_data_still_loads() -> None:
    stored = {
        "id": "j",
        "_etag": "x",
        "job_id": "j",
        "package_id": "p",
        "status": "running",
        "from_a_newer_worker": {"anything": 1},
        "stages": [
            {"key": "a", "label": "A", "status": "running", "future_field": 1},
        ],
    }
    job = Job.from_document(stored)
    assert job.stages[0].key == "a" and job.stages[0].status is StageStatus.RUNNING
    stored["stages"] = [{"key": "a", "label": "A", "status": "a_status_from_the_future"}]
    assert Job.from_document(stored).stages == []
    old = Job.from_document({"job_id": "j", "package_id": "p"})  # written before stages existed
    assert old.stages == [] and old.started_at is None and old.finished_at is None


async def test_a_stale_snapshot_never_overwrites_newer_stage_state() -> None:
    from src.functions.preparation_backends import PreparationBackends

    class Container:
        def __init__(self) -> None:
            self.item: dict[str, Any] = {
                "id": "j",
                "_etag": "e0",
                "job_id": "j",
                "package_id": "p",
                "status": "running",
                "stages": [
                    {
                        "key": "indexing",
                        "label": "I",
                        "status": "running",
                        "unit": "files",
                        "total": 3,
                        "started_at": T0.isoformat(),
                    },
                    {"key": "summary", "label": "S", "status": "pending"},
                ],
            }
            self.version = 0

        async def read_item(self, item: str, partition_key: str) -> dict[str, Any]:
            copy: dict[str, Any] = json.loads(json.dumps(self.item))
            return copy

        async def replace_item(self, **kwargs: Any) -> None:
            assert kwargs["etag"] == self.item["_etag"]
            self.version += 1
            self.item = {**kwargs["body"], "_etag": f"e{self.version}"}

    container = Container()
    backend = PreparationBackends.__new__(PreparationBackends)
    backend.jobs = container  # type: ignore[assignment]
    message = JobMessage(job_id="j", package_id="p")

    # A sequential activity loads the Job; overlapping deliveries then count two files.
    snapshot = await backend.get_job(message)

    def count_two(j: Job) -> None:
        mark_unit(j, "indexing", "f1")
        mark_unit(j, "indexing", "f2")

    await backend.update_job(message, count_two)
    start_stage(snapshot, "summary", T0 + timedelta(seconds=5))
    snapshot.progress_percent = 30
    await backend.save_job(snapshot)
    saved = stages(Job.from_document(container.item))
    assert saved["indexing"].done_units == ["f1", "f2"] and saved["indexing"].done == 2
    assert saved["indexing"].started_at == T0
    assert saved["summary"].status is StageStatus.RUNNING
    assert saved["summary"].started_at == T0 + timedelta(seconds=5)

    # Another delivery finishes indexing meanwhile; a stale caller must not reopen or rewrite it.
    stale = await backend.get_job(message)
    await backend.update_job(
        message, lambda j: finish_stage(j, "indexing", T0 + timedelta(seconds=7))
    )
    fail_running(stale, T0 + timedelta(seconds=99))
    await backend.save_job(stale)
    saved = stages(Job.from_document(container.item))
    assert saved["indexing"].status is StageStatus.DONE
    assert saved["indexing"].duration_seconds == 7
    assert saved["summary"].status is StageStatus.FAILED  # the caller's own change still lands


def test_merging_stage_changes_keeps_units_of_both_sides_and_the_earlier_start() -> None:
    def stage(**over: Any) -> StageProgress:
        return StageProgress(key="a", label="A", status=StageStatus.RUNNING, total=5, **over)

    read = [stage(started_at=T0)]
    mine = [stage(started_at=T0 + timedelta(seconds=3), done_units=["x"], done=1)]
    fresh = [stage(started_at=T0, done_units=["y", "x"], done=2)]
    (merged,) = merge_stages(read, mine, fresh)
    assert merged.done_units == ["x", "y"] and merged.done == 2 and merged.started_at == T0
    assert merge_stages(read, read, fresh) == fresh  # an unchanged stage keeps the stored state
    assert merge_stages(read, mine, read) == mine  # nobody else changed it


async def test_worker_writes_keep_fields_a_newer_writer_added() -> None:
    from azure.core import MatchConditions

    from src.functions.preparation_backends import PreparationBackends

    class Container:
        def __init__(self) -> None:
            self.item: dict[str, Any] = {
                "id": "j",
                "_etag": "e1",
                "job_id": "j",
                "package_id": "p",
                "status": "running",
                "added_later": {"keep": True},
                "stages": [
                    {
                        "key": "a",
                        "label": "A",
                        "status": "running",
                        "unit": "files",
                        "total": 2,
                        "stage_added_later": 7,
                    }
                ],
            }
            self.written: list[dict[str, Any]] = []

        async def read_item(self, item: str, partition_key: str) -> dict[str, Any]:
            return dict(self.item)

        async def replace_item(self, **kwargs: Any) -> None:
            assert (
                kwargs["etag"] == "e1"
                and kwargs["match_condition"] is MatchConditions.IfNotModified
            )
            self.written.append(kwargs["body"])

    container = Container()
    backend = PreparationBackends.__new__(PreparationBackends)
    backend.jobs = container  # type: ignore[assignment]
    message = JobMessage(job_id="j", package_id="p")
    await backend.update_job(message, lambda job: mark_unit(job, "a", "f1"))
    job = await backend.get_job(message)
    job.progress_percent = 40
    await backend.save_job(job)
    for body in container.written:
        assert body["added_later"] == {"keep": True}
        assert body["stages"][0]["stage_added_later"] == 7
    assert container.written[0]["stages"][0]["done_units"] == ["f1"]
    assert len(container.written) == 2


async def test_the_web_job_store_reads_documents_from_a_newer_worker() -> None:
    from src.webapp.azure_backends import CosmosJobs

    class Container:
        async def read_item(self, item: str, partition_key: str) -> dict[str, Any]:
            return {
                "id": item,
                "_etag": "e",
                "job_id": item,
                "package_id": partition_key,
                "status": "running",
                "added_later": True,
                "stages": [{"key": "indexing", "label": "L", "unit": "files", "added_later": 1}],
            }

    job = await CosmosJobs(Container()).get("p", "j")
    assert job is not None and job.status is JobStatus.RUNNING and job.stages[0].unit == "files"


async def test_the_web_retry_resets_unfinished_stages_and_the_attempt_clock() -> None:
    env = Env()
    async with env.client() as client:
        pid = await _package(client)
        doc, etag = env.packages.items[pid]
        doc.preparation_status = "prepared"
        doc.processing_job_id = "j1"
        env.packages.items[pid] = (doc, etag + 1)
        done = StageProgress(
            key="indexing", label="I", status=StageStatus.DONE, started_at=T0, duration_seconds=3
        )
        failed = StageProgress(
            key="summary",
            label="S",
            status=StageStatus.FAILED,
            started_at=T0,
            done=1,
            total=4,
            done_units=["x"],
            duration_seconds=1,
        )
        env.jobs.items["j1"] = Job(
            job_id="j1",
            package_id=pid,
            status=JobStatus.FAILED,
            stages=[done, failed],
            started_at=T0,
            finished_at=T0,
        )
        response = await client.post(f"/api/packages/{pid}/jobs/j1/retry")
        assert response.status_code == 202
        body = response.json()
        assert body["started_at"] is None and body["finished_at"] is None
        indexing, summary = body["stages"]
        assert indexing["status"] == "done" and indexing["duration_seconds"] == 3
        assert summary["status"] == "pending" and summary["done"] == 0
        assert summary["started_at"] is None and summary["total"] == 4
