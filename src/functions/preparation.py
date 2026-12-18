"""Preparation-only activities; orchestration exchanges identifiers, never document text."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from time import perf_counter
from typing import Protocol, TypedDict

from pydantic import BaseModel

from src.ingestion.classify import classify_prepared_files
from src.ingestion.extract import (
    ExtractionStore,
    LayoutAnalyzer,
    PageTranscriber,
    extract_file,
    output_path,
)
from src.ingestion.normalise import InputFile, normalise_package
from src.shared.config import Settings
from src.shared.failure import record_failure
from src.shared.progress import (
    StageDef,
    ensure_stages,
    fail_running,
    finish_job,
    finish_stage,
    record_unit,
    set_total,
    start_stage,
    utc_now,
)
from src.shared.schemas import (
    Job,
    JobError,
    JobMessage,
    JobStatus,
    PackageFile,
    PreparationIssue,
    PreparedPackage,
    TokenUsage,
)

logger = logging.getLogger(__name__)

# The stages the page shows for a preparation run; keys are the Job step names.
STAGES = (
    StageDef("normalisation", "Unpacking archives, normalising files and finding duplicates"),
    StageDef("extraction", "Reading files (text and OCR)", "files"),
    StageDef("classification", "Classifying documents and comparing revisions"),
)


class Manifest(BaseModel):
    files: list[PackageFile]
    issues: list[PreparationIssue]


class ExtractionUsage(TypedDict):
    input_tokens: int
    output_tokens: int
    duration_seconds: float


class PreparationBackend(Protocol):
    async def get_package(self, package_id: str) -> PreparedPackage: ...
    async def publish(
        self, message: JobMessage, files: list[PackageFile], issues: list[PreparationIssue]
    ) -> None: ...
    async def fail_package(self, message: JobMessage, issues: list[PreparationIssue]) -> None: ...
    async def get_job(self, message: JobMessage) -> Job: ...
    async def save_job(self, job: Job) -> None: ...
    async def update_job(self, message: JobMessage, change: Callable[[Job], None]) -> None: ...
    async def record_failure_raw(
        self, message: JobMessage, error: JobError, *, package: bool
    ) -> None: ...
    async def read_upload(self, name: str) -> bytes: ...
    async def read_prepared(self, package_id: str, file_id: str) -> bytes: ...
    async def write_prepared(self, package_id: str, file_id: str, data: bytes) -> None: ...


def _manifest_path(message: JobMessage) -> str:
    return f"preparation/{message.package_id}/{message.job_id}.json"


def _failure_path(message: JobMessage) -> str:
    return f"preparation/{message.package_id}/{message.job_id}.failed.json"


async def _manifest(store: ExtractionStore, message: JobMessage) -> Manifest:
    data = await store.read(_manifest_path(message))
    if data is None:
        raise ValueError("Preparation manifest is missing")
    return Manifest.model_validate_json(data)


async def _current(backend: PreparationBackend, message: JobMessage) -> PreparedPackage:
    package = await backend.get_package(message.package_id)
    if package.preparation_job_id != message.job_id:
        raise ValueError("Preparation job is no longer current")
    return package


def _begin(job: Job, now: datetime) -> None:
    """Open the run: stage list and start time (kept when the activity runs again)."""
    if job.started_at is None:
        job.started_at = now
    if not job.stages:
        ensure_stages(job, STAGES, now)
    start_stage(job, "normalisation", now)


def _normalised(job: Job, files: int, now: datetime) -> None:
    start_stage(job, "normalisation", now)
    finish_stage(job, "normalisation", now)
    set_total(job, "extraction", files)
    start_stage(job, "extraction", now)


def _finish_stages(job: Job) -> None:
    now = utc_now()
    for stage in STAGES:
        start_stage(job, stage.key, now)
        finish_stage(job, stage.key, now)
    finish_job(job, now)


async def normalise(
    message: JobMessage,
    backend: PreparationBackend,
    store: ExtractionStore,
    settings: Settings | None = None,
) -> list[str]:
    started = perf_counter()
    package = await _current(backend, message)
    existing = await store.read(_manifest_path(message))
    if existing is not None:
        job = await backend.get_job(message)
        file_ids = [file.id for file in Manifest.model_validate_json(existing).files]
        if job.status == JobStatus.SUCCEEDED:
            return file_ids
        if "normalisation" not in job.completed_steps:
            job.completed_steps.append("normalisation")
        job.timings.setdefault("normalisation", perf_counter() - started)
        job.status, job.progress_percent, job.current_step = JobStatus.RUNNING, 30, "extraction"
        now = utc_now()
        _begin(job, now)
        _normalised(job, len(file_ids), now)
        await backend.save_job(job)
        return file_ids
    job = await backend.get_job(message)
    job.status, job.current_step = JobStatus.RUNNING, "normalisation"
    _begin(job, utc_now())
    await backend.save_job(job)
    try:
        limits = settings or Settings()
        if sum(upload.size_bytes for upload in package.uploads) > limits.prepare_max_input_bytes:
            raise ValueError("Package exceeds the preparation size limit")
        inputs = [
            InputFile(upload.filename, await backend.read_upload(upload.blob_name))
            for upload in package.uploads
        ]
        result = normalise_package(inputs, max_expanded_bytes=limits.prepare_max_expanded_bytes)
        manifest = Manifest(
            files=[file.to_package_file() for file in result.files],
            issues=[
                PreparationIssue(code=issue.code, message=issue.message, path=issue.path)
                for issue in result.issues
            ],
        )
        if not result.files:
            await store.write(_failure_path(message), manifest.model_dump_json().encode())
            raise ValueError("No usable files available")
        for file in result.files:
            await backend.write_prepared(message.package_id, file.file_id, file.data)
        await store.write(_manifest_path(message), manifest.model_dump_json().encode())
        if "normalisation" not in job.completed_steps:
            job.completed_steps.append("normalisation")
        job.timings["normalisation"] = perf_counter() - started
        job.progress_percent, job.current_step = 30, "extraction"
        _normalised(job, len(manifest.files), utc_now())
        await backend.save_job(job)
        return [file.id for file in manifest.files]
    except Exception:
        raise RuntimeError("Normalisation failed") from None


async def extract(
    message: JobMessage,
    file_id: str,
    backend: PreparationBackend,
    store: ExtractionStore,
    layout: LayoutAnalyzer,
    vision: PageTranscriber | None,
    settings: Settings,
) -> ExtractionUsage:
    await _current(backend, message)
    manifest = await _manifest(store, message)
    file = next((f for f in manifest.files if f.id == file_id), None)
    if file is None:
        raise ValueError("Prepared file not found")
    try:
        data = await backend.read_prepared(message.package_id, file.id)
        outcome = await extract_file(
            package_id=message.package_id,
            file=file,
            data=data,
            store=store,
            layout=layout,
            vision=vision,
            settings=settings,
        )
        await record_unit(backend, message, "extraction", file_id, step="extraction")
        return {
            "input_tokens": outcome.usage.input_tokens,
            "output_tokens": outcome.usage.output_tokens,
            "duration_seconds": outcome.duration_seconds,
        }
    except Exception:
        raise RuntimeError("File extraction failed") from None


async def classify(
    message: JobMessage,
    backend: PreparationBackend,
    store: ExtractionStore,
    settings: Settings,
    input_tokens: int,
    output_tokens: int,
    extraction_seconds: float = 0.0,
) -> None:
    started = perf_counter()
    package = await _current(backend, message)
    job = await backend.get_job(message)
    if input_tokens or output_tokens:
        job.token_usage = [
            TokenUsage(
                deployment=settings.classifier_deployment,
                prompt_version="page_transcription:1",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        ]
    if package.preparation_status != "prepared":
        if "extraction" not in job.completed_steps:
            job.completed_steps.append("extraction")
        job.timings["extraction"] = extraction_seconds
        job.progress_percent, job.current_step = 90, "classification"
        now = utc_now()
        finish_stage(job, "extraction", now)
        start_stage(job, "classification", now)
        await backend.save_job(job)
        manifest = await _manifest(store, message)
        texts: dict[str, str] = {}
        issues = list(manifest.issues)
        excluded_pages: list[PreparationIssue] = []
        for file in manifest.files:
            source_id = file.duplicate_of or file.id
            content = await store.read(output_path(settings, message.package_id, source_id))
            if content is None:
                raise ValueError("Extracted output is missing")
            document = json.loads(content)
            excluded_pages.extend(
                PreparationIssue(
                    code="page_excluded",
                    message=f"'{file.name}': page {issue.get('page')} was rejected by the content "
                    "filter and is excluded; nothing was taken from it.",
                    path=f"page {issue.get('page')}",
                    file_id=file.id,
                )
                for issue in document.get("issues", [])
                if isinstance(issue, dict) and issue.get("code") == "page_excluded"
            )
            if document.get("complete") is not True:
                issues.append(
                    PreparationIssue(
                        code="incomplete_extraction",
                        message="Incomplete extraction; content classification was skipped",
                        file_id=file.id,
                    )
                )
                continue
            texts[file.id] = "\n".join(block["text"] for block in document["blocks"])
        job.issues = excluded_pages
        await backend.publish(
            message, classify_prepared_files(manifest.files, texts), [*issues, *excluded_pages]
        )
    for step in ("normalisation", "extraction", "classification"):
        if step not in job.completed_steps:
            job.completed_steps.append(step)
    job.timings.setdefault("classification", perf_counter() - started)
    job.progress_percent, job.current_step, job.status = 100, None, JobStatus.SUCCEEDED
    _finish_stages(job)
    await backend.save_job(job)


async def fail_preparation(
    message: JobMessage, backend: PreparationBackend, store: ExtractionStore | None = None
) -> None:
    """End the run as failed (or succeeded, if the package was already published).

    If the model path fails, for example because the stored Job or package no longer validates
    against this version, a raw update of the fields this handler owns is made instead; if that
    fails too, ``FailureNotRecorded`` is raised so the orchestration retries the activity.
    """
    await record_failure(
        message,
        lambda: _fail_preparation(message, backend, store),
        lambda: backend.record_failure_raw(message, _failure_error("preparation"), package=True),
    )


def _failure_error(step: str) -> JobError:
    return JobError(
        step=step,
        message="Preparation could not complete. Check the uploaded files and retry.",
    )


async def _fail_preparation(
    message: JobMessage, backend: PreparationBackend, store: ExtractionStore | None
) -> None:
    job = await backend.get_job(message)
    package = await backend.get_package(message.package_id)
    current = package.preparation_job_id == message.job_id
    if current and package.preparation_status == "prepared":
        job.status, job.progress_percent, job.current_step = JobStatus.SUCCEEDED, 100, None
        for step in ("normalisation", "extraction", "classification"):
            if step not in job.completed_steps:
                job.completed_steps.append(step)
        _finish_stages(job)
        await backend.save_job(job)
        return
    job.status = JobStatus.FAILED
    now = utc_now()
    fail_running(job, now)
    finish_job(job, now)
    error = _failure_error(job.current_step or "preparation")
    if error not in job.errors:
        job.errors.append(error)
    # Finalize the Job first so the package never becomes retryable with a Job left running.
    await backend.save_job(job)
    if current:
        issues: list[PreparationIssue] = []
        try:
            data = await store.read(_failure_path(message)) if store else None
            if data is not None:
                issues = Manifest.model_validate_json(data).issues
        except Exception:  # diagnostics are best-effort; the package must still become retryable
            logger.warning("Could not load preparation findings for job %s", message.job_id)
        await backend.fail_package(message, issues)
