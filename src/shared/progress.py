"""Stage progress on the ``Job`` record (UX-01): fixed labels, counts and timings, never content.

Every helper is idempotent so a replayed or duplicated activity cannot double count a unit or
restart a running stage's clock. Callers pass the time in (``utc_now`` is the one place that reads
the clock), and sequential activities remain the only writers of stage *transitions*; parallel
activities only add finished units through ``record_unit``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from src.shared.safe_logging import get_logger
from src.shared.schemas import Job, JobMessage, JobStatus, StageProgress, StageStatus

log = get_logger("progress")

ENDED = (StageStatus.DONE, StageStatus.FAILED, StageStatus.SKIPPED)


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class StageDef:
    key: str
    label: str  # fixed English text, no counts: the page adds "3 of 6 <unit>"
    unit: str | None = None


class JobUpdater(Protocol):
    async def update_job(self, message: JobMessage, change: Callable[[Job], None]) -> None: ...


def _find(job: Job, key: str) -> StageProgress | None:
    return next((s for s in job.stages if s.key == key), None)


def _end(stage: StageProgress, status: StageStatus, now: datetime) -> None:
    stage.status = status
    if stage.started_at is None:
        stage.started_at = now
    stage.duration_seconds = max(0.0, (now - stage.started_at).total_seconds())


def _clear(stage: StageProgress) -> None:
    stage.status, stage.done, stage.done_units = StageStatus.PENDING, 0, []
    stage.started_at = stage.duration_seconds = None


def ensure_stages(job: Job, defs: Sequence[StageDef], now: datetime) -> None:
    """Make the Job list exactly ``defs`` in order, keeping what an earlier attempt finished.

    A stage that ended in the carried-over list (a retry copies the old Job) stays as it was only
    if its step is recorded as completed; every other stage starts again from pending, so a failed
    or interrupted attempt never leaves a stage stuck as running.
    """
    found = {s.key: s for s in job.stages}
    stages: list[StageProgress] = []
    for item in defs:
        stage = found.get(item.key) or StageProgress(key=item.key, label=item.label)
        stage.label, stage.unit = item.label, item.unit
        if item.key in job.completed_steps:
            if stage.status not in (StageStatus.DONE, StageStatus.SKIPPED):
                stage.status, stage.done = StageStatus.DONE, stage.total or 0
                stage.started_at = None
                stage.duration_seconds = job.timings.get(item.key)
        elif stage.status is not StageStatus.PENDING:
            _clear(stage)
        stages.append(stage)
    job.stages = stages


def set_total(job: Job, key: str, total: int) -> None:
    stage = _find(job, key)
    if stage is None or stage.status in ENDED:
        return
    stage.total = total
    stage.done = min(len(stage.done_units), total)


def start_stage(job: Job, key: str, now: datetime) -> None:
    """Start a pending stage; a running stage keeps its start time. A stage with nothing to do ends
    as skipped straight away."""
    stage = _find(job, key)
    if stage is None or stage.status is not StageStatus.PENDING:
        return
    stage.status, stage.started_at = StageStatus.RUNNING, now
    if stage.total == 0:
        _end(stage, StageStatus.SKIPPED, now)


def restart_stage(job: Job, key: str, now: datetime) -> None:
    stage = _find(job, key)
    if stage is not None:
        _clear(stage)
        start_stage(job, key, now)


def finish_stage(job: Job, key: str, now: datetime) -> None:
    stage = _find(job, key)
    if stage is None or stage.status in ENDED:
        return
    if stage.total is not None:
        stage.done = stage.total
    _end(stage, StageStatus.DONE, now)


def fail_running(job: Job, now: datetime) -> None:
    for stage in job.stages:
        if stage.status is StageStatus.RUNNING:
            _end(stage, StageStatus.FAILED, now)


def reset_running(job: Job) -> None:
    """A stage started just before the run stopped (a cancel) goes back to pending."""
    for stage in job.stages:
        if stage.status is StageStatus.RUNNING:
            _clear(stage)


def reset_stage(job: Job, key: str) -> None:
    stage = _find(job, key)
    if stage is not None:
        _clear(stage)


def mark_unit(job: Job, key: str, unit: str) -> None:
    """Count one finished unit of a running stage; repeating a unit changes nothing."""
    stage = _find(job, key)
    if stage is None or stage.status is not StageStatus.RUNNING or unit in stage.done_units:
        return
    if stage.total is not None and len(stage.done_units) >= stage.total:
        return
    stage.done_units.append(unit)
    stage.done = len(stage.done_units)


def finish_job(job: Job, now: datetime) -> None:
    if job.finished_at is None:
        job.finished_at = now


def no_progress_minutes(job: Job, now: datetime, threshold_minutes: int) -> int | None:
    """Whole minutes since an active Job was last written, once that reaches the threshold.

    Read-time only (the web app calls it): there is no background job. A finished Job, or one
    whose write time is unknown, is never reported.
    """
    if job.status not in (JobStatus.QUEUED, JobStatus.RUNNING) or job.modified_at is None:
        return None
    minutes = int((now - job.modified_at).total_seconds() // 60)
    return minutes if minutes >= threshold_minutes else None


def reset_unfinished(job: Job) -> None:
    """For a retry copy: stages that did not finish start again from pending."""
    for stage in job.stages:
        if stage.status not in (StageStatus.DONE, StageStatus.SKIPPED):
            _clear(stage)


def merge_stages(
    read: Sequence[StageProgress], mine: Sequence[StageProgress], fresh: Sequence[StageProgress]
) -> list[StageProgress]:
    """Three-way merge of a caller's stage changes onto the stages stored right now.

    ``read`` is what the caller loaded, ``mine`` what it wants to save, ``fresh`` what is stored
    at save time. A stage the caller did not change keeps its stored (possibly newer) state, so an
    older snapshot never erases counted units, start times or durations written by an overlapping
    delivery. A stage only the caller changed is taken as it is; where both changed, an ended
    stored stage wins and a running one keeps the units of both sides and the earlier start.
    """
    before = {s.key: s for s in read}
    stored = {s.key: s for s in fresh}
    merged: list[StageProgress] = []
    for stage in mine:
        base, now = before.get(stage.key), stored.get(stage.key)
        if now is None or base is None or now == base:
            merged.append(stage)
        elif stage == base:
            merged.append(now)
        elif now.status in ENDED:
            merged.append(now)
        else:
            units = [*stage.done_units, *(u for u in now.done_units if u not in stage.done_units)]
            if stage.total is not None:
                units = units[: stage.total]
            starts = [t for t in (stage.started_at, now.started_at) if t is not None]
            merged.append(
                stage.model_copy(
                    update={
                        "done_units": units,
                        "done": len(units),
                        "started_at": min(starts) if starts else None,
                    },
                    deep=True,
                )
            )
    return merged


async def record_unit(
    backend: JobUpdater, message: JobMessage, key: str, unit: str, *, step: str
) -> None:
    """Best effort: a counter that cannot be written never fails the work it describes.

    The stage is reconciled to its total when its step is recorded, so a missed update only makes
    the live count lag.
    """
    try:
        await backend.update_job(message, lambda job: mark_unit(job, key, unit))
    except Exception as exc:
        log.warning(
            "progress.unit_not_recorded",
            package_id=message.package_id,
            job_id=message.job_id,
            step=step,
            error_type=type(exc).__name__,
        )
