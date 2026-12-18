"""FastAPI backend. Authenticates, streams uploads to Blob, enqueues IDs, reads state.

Boundary (docs/architecture.md section 3): this package never parses, OCRs, indexes, extracts or
writes documents. ``tests/unit/test_webapp_boundary.py`` enforces the import boundary.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path as FsPath
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.shared.config import Settings
from src.shared.progress import no_progress_minutes, reset_unfinished
from src.shared.safe_logging import get_logger
from src.shared.schemas import FileRole, Job, JobMessage, JobStatus
from src.webapp.auth import Principal, TokenVerifier, current_principal, require_admin
from src.webapp.chat import ChatEvent, ChatService, ChatUnavailable
from src.webapp.models import (
    CatalogFile,
    CatalogUploadResponse,
    ChatRequest,
    CreatePackageRequest,
    DeleteResponse,
    JobView,
    OutputFile,
    OutputKind,
    PackageDocument,
    PrepareResponse,
    ProcessingResponse,
    SetRoleRequest,
    UploadRecord,
    UploadResponse,
)
from src.webapp.ports import (
    AlreadyExists,
    BlobContent,
    BlobStorage,
    EtagConflict,
    JobQueue,
    JobRepository,
    NotFound,
    PackageGone,
    PackageRepository,
)

log = get_logger("webapp")

FILLABLE_EXTENSIONS = (".xlsx", ".docx")
FRONTEND_DIST = FsPath(__file__).parent / "frontend" / "dist"
LIST_LIMIT = 100
BLOB_LIST_LIMIT = 500
_MAX_RETRIES = 5
_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"
_CATALOG_BLOB = r"^[0-9a-f]{32}/[^/\\\x00-\x1f\x7f]{1,255}$"
ACTIVE_JOB = (JobStatus.QUEUED, JobStatus.RUNNING)
# Served types come from this allowlist (by file extension), never from stored metadata, so a
# package-supplied type cannot make a browser render uploaded content.
_DOWNLOAD_TYPES = {
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
PackageId = Annotated[str, Path(pattern=_ID)]
FileId = Annotated[str, Path(min_length=1, max_length=200)]
User = Annotated[Principal, Depends(current_principal)]
Admin = Annotated[Principal, Depends(require_admin)]


@dataclass
class Deps:
    packages: PackageRepository
    jobs: JobRepository
    blobs: BlobStorage
    queue: JobQueue
    chat: ChatService | None = None


class UploadTooLarge(Exception):
    pass


def _clean_filename(raw: str) -> str:
    name = re.split(r"[\\/]", raw)[-1].strip()
    if not name or name in {".", ".."} or len(name) > 255 or re.search(r"[\x00-\x1f\x7f]", name):
        raise HTTPException(400, "A valid filename is required")
    return name


async def _limited(
    stream: AsyncIterator[bytes], limit: int, counter: list[int]
) -> AsyncIterator[bytes]:
    """Forward chunks as they arrive; nothing is buffered or inspected."""
    async for chunk in stream:
        if not chunk:
            continue
        counter[0] += len(chunk)
        if counter[0] > limit:
            raise UploadTooLarge
        yield chunk


async def _stream_to_blob(request: Request, container: str, blob_name: str, limit: int) -> int:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, "File is too large")
    deps = _deps(request)
    counter = [0]
    try:
        await deps.blobs.upload(
            container,
            blob_name,
            _limited(request.stream(), limit, counter),
            request.headers.get("content-type"),
        )
    except UploadTooLarge:
        raise HTTPException(413, "File is too large") from None
    except AlreadyExists:
        raise HTTPException(409, "Upload already exists") from None
    if counter[0] == 0:
        await deps.blobs.delete(container, blob_name)
        raise HTTPException(400, "Empty upload")
    return counter[0]


def _reject_if_deleting(package: PackageDocument) -> None:
    if package.deletion_requested_at is not None:
        raise HTTPException(409, "Package deletion has been requested")
    expires = package.retention_until
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if expires <= datetime.now(UTC):
        raise HTTPException(409, "Package retention has expired")


async def _ndjson(events: AsyncIterator[ChatEvent]) -> AsyncIterator[str]:
    async for event in events:
        yield event.model_dump_json() + "\n"


def _deps(request: Request) -> Deps:
    deps: Deps = request.app.state.deps
    return deps


async def _load(request: Request, package_id: str) -> tuple[PackageDocument, str]:
    found = await _deps(request).packages.get(package_id)
    if found is None:
        raise HTTPException(404, "Package not found")
    return found


async def _mutate(
    request: Request, package_id: str, change: Callable[[PackageDocument], None]
) -> PackageDocument:
    """Read-modify-write with optimistic concurrency; workers may update the same item."""
    for _ in range(_MAX_RETRIES):
        package, etag = await _load(request, package_id)
        change(package)
        try:
            await _deps(request).packages.replace(package, etag)
        except EtagConflict:
            continue
        except PackageGone:
            raise HTTPException(404, "Package not found") from None
        return package
    raise HTTPException(409, "Package is being updated; retry")


def _with_cancel_flag(package: PackageDocument, job: Job) -> Job:
    """Show a recorded cancel request on the Job the user is looking at (workers own the Job)."""
    if (
        job.job_id == package.processing_job_id
        and package.processing_cancel_requested_at is not None
        and job.status in ACTIVE_JOB
    ):
        return job.model_copy(update={"cancel_requested": True})
    return job


def _stuck(settings: Settings, job: Job) -> int | None:
    """Minutes without progress if the Job looks stuck (read time only), else None."""
    return no_progress_minutes(job, datetime.now(UTC), settings.stuck_job_minutes)


def _job_view(settings: Settings, package: PackageDocument, job: Job) -> JobView:
    job = _with_cancel_flag(package, job)
    return JobView.model_validate(
        {**job.model_dump(), "no_progress_minutes": _stuck(settings, job)}
    )


async def _create_job(request: Request, job: Job) -> None:
    try:
        await _deps(request).jobs.create(job)
    except AlreadyExists:
        pass  # a repeated request after a partial handoff reuses the recorded Job


async def _enqueue(request: Request, package_id: str, job_id: str) -> None:
    """Re-sending is safe: the starter de-duplicates on the job id."""
    try:
        await _deps(request).queue.send(JobMessage(job_id=job_id, package_id=package_id))
    except Exception:
        log.error("api.enqueue_failed", package_id=package_id, job_id=job_id)
        raise HTTPException(
            503, f"Processing is recorded but could not be queued; retry (job {job_id})"
        ) from None


async def _succeeded_run(request: Request, package: PackageDocument) -> bool:
    """Outputs are only served for a finished run, so a retry never exposes partial files."""
    if package.processing_job_id is None:
        return False
    job = await _deps(request).jobs.get(package.id, package.processing_job_id)
    return job is not None and job.status is JobStatus.SUCCEEDED


def _download(content: BlobContent, name: str) -> StreamingResponse:
    extension = name[name.rfind(".") :].lower() if "." in name else ""
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
    return StreamingResponse(
        content.chunks,
        media_type=_DOWNLOAD_TYPES.get(extension, "application/octet-stream"),
        headers={
            "Content-Length": str(content.size_bytes),
            "Content-Disposition": f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "no-store",
        },
    )


def _output_name(name: str) -> str:
    if not name or name in {".", ".."} or len(name) > 255 or re.search(r"[\\/\x00-\x1f\x7f]", name):
        raise HTTPException(404, "Output not found")
    return name


def create_app(
    settings: Settings,
    verifier: TokenVerifier,
    deps: Deps | None = None,
    frontend_dir: FsPath | None = FRONTEND_DIST,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if deps is not None:
            app.state.deps = deps
            yield
            return
        from src.webapp.azure_backends import Backends

        async with Backends(settings) as b:
            app.state.deps = Deps(b.packages, b.jobs, b.blobs, b.queue, b.chat)
            yield

    app = FastAPI(title="Tender Response Assistant API", lifespan=lifespan)
    app.state.settings = settings
    if deps is not None:
        app.state.deps = deps
    app.state.verifier = verifier

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/packages", status_code=201)
    async def create_package(
        body: CreatePackageRequest, request: Request, principal: User
    ) -> PackageDocument:
        now = datetime.now(UTC)
        package = PackageDocument(
            id=uuid.uuid4().hex,
            name=body.name.strip(),
            uploaded_by=principal.user_id,
            created_at=now,
            retention_until=now + timedelta(days=settings.retention_days),
        )
        await _deps(request).packages.create(package)
        log.info("api.package_created", package_id=package.id)
        return package

    @app.get("/api/packages")
    async def list_packages(request: Request, _: User) -> list[PackageDocument]:
        return await _deps(request).packages.list(LIST_LIMIT)

    @app.get("/api/packages/{package_id}")
    async def get_package(package_id: PackageId, request: Request, _: User) -> PackageDocument:
        return (await _load(request, package_id))[0]

    @app.put("/api/packages/{package_id}/uploads", status_code=201)
    async def upload_file(
        package_id: PackageId,
        request: Request,
        _: User,
        filename: Annotated[str, Query(min_length=1, max_length=1024)],
    ) -> UploadResponse:
        """Raw request body is streamed to Blob chunk by chunk; ZIPs are stored untouched."""
        name = _clean_filename(filename)
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        if package.preparation_status in ("requested", "prepared"):
            raise HTTPException(409, "Uploads are closed once preparation has been requested")
        upload_id = uuid.uuid4().hex
        blob_name = f"{package_id}/uploads/{upload_id}"
        started = time.monotonic()
        size = await _stream_to_blob(
            request, settings.packages_container, blob_name, settings.max_upload_bytes
        )
        record = UploadRecord(
            upload_id=upload_id,
            filename=name,
            size_bytes=size,
            content_type=request.headers.get("content-type"),
            blob_name=blob_name,
            uploaded_at=datetime.now(UTC),
        )

        def add(doc: PackageDocument) -> None:
            _reject_if_deleting(doc)
            if doc.preparation_status in ("requested", "prepared"):
                raise HTTPException(409, "Uploads are closed once preparation has been requested")
            doc.uploads.append(record)

        try:
            await _mutate(request, package_id, add)
        except BaseException:
            await _deps(request).blobs.delete(settings.packages_container, blob_name)
            raise
        log.info(
            "api.upload_stored",
            package_id=package_id,
            file_id=upload_id,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return UploadResponse(
            upload_id=upload_id,
            filename=name,
            size_bytes=size,
            content_type=record.content_type,
        )

    @app.post("/api/packages/{package_id}/prepare", status_code=202)
    async def prepare(package_id: PackageId, request: Request, _: User) -> PrepareResponse:
        """Request background ZIP expansion/classification. Safe to repeat after a failure."""
        deps_ = _deps(request)
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        if not package.uploads:
            raise HTTPException(409, "Upload at least one file first")
        if package.preparation_status == "prepared":
            raise HTTPException(409, "Package is already prepared")
        previous = package.preparation_job_id if package.preparation_status == "requested" else None
        job_id = previous
        if job_id is not None:
            recorded = await deps_.jobs.get(package_id, job_id)
            if recorded is not None and (
                recorded.status not in ACTIVE_JOB or _stuck(settings, recorded) is not None
            ):
                # An ended Job whose package update was lost, or a run with no progress: a
                # re-sent message would hit the ended instance, so start a new run.
                job_id = None
        if job_id is None:
            job_id = new_id = uuid.uuid4().hex

            def request_prep(doc: PackageDocument) -> None:
                _reject_if_deleting(doc)
                if doc.preparation_status == "prepared" or (
                    doc.preparation_status == "requested" and doc.preparation_job_id != previous
                ):
                    raise HTTPException(409, "Preparation was already requested; retry")
                doc.preparation_status = "requested"
                doc.preparation_job_id = new_id

            await _mutate(request, package_id, request_prep)
        try:
            await deps_.jobs.create(Job(job_id=job_id, package_id=package_id))
        except AlreadyExists:
            pass
        try:
            await deps_.queue.send(JobMessage(job_id=job_id, package_id=package_id))
        except Exception:
            log.error("api.enqueue_failed", package_id=package_id, job_id=job_id)
            raise HTTPException(
                503, f"Preparation is recorded but could not be queued; retry (job {job_id})"
            ) from None
        log.info("api.prepare_queued", package_id=package_id, job_id=job_id)
        return PrepareResponse(package_id=package_id, job_id=job_id)

    @app.delete("/api/packages/{package_id}", status_code=202)
    async def delete_package(package_id: PackageId, request: Request, _: User) -> DeleteResponse:
        """Record a deletion request; the background cleanup removes the data asynchronously.

        The web identity cannot delete Cosmos items, search entries or orchestration history.
        Repeating the request keeps the original request time.
        """

        def mark(doc: PackageDocument) -> None:
            if doc.deletion_requested_at is None:
                doc.deletion_requested_at = datetime.now(UTC)

        package = await _mutate(request, package_id, mark)
        log.info("api.delete_requested", package_id=package_id)
        return DeleteResponse(
            package_id=package_id, requested_at=package.deletion_requested_at or datetime.now(UTC)
        )

    @app.get("/api/packages/{package_id}/jobs/{job_id}")
    async def get_job(
        package_id: PackageId, job_id: PackageId, request: Request, _: User
    ) -> JobView:
        package, _etag = await _load(request, package_id)
        job = await _deps(request).jobs.get(package_id, job_id)
        if job is None:
            raise HTTPException(404, "Job not found")
        return _job_view(settings, package, job)

    @app.post("/api/packages/{package_id}/start", status_code=202)
    async def start_processing(
        package_id: PackageId, request: Request, _: User
    ) -> ProcessingResponse:
        """Hand a processing run to the background: record it, create ``Job(queued)``, enqueue.

        Each step is recorded before the next, so repeating the request after a failure picks the
        handoff up where it stopped; the same job id is re-sent and never duplicated.
        """
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        if package.preparation_status != "prepared":
            raise HTTPException(409, "Prepare the package before starting processing")
        if package.processing_job_id is None:
            new_id = uuid.uuid4().hex

            def claim(doc: PackageDocument) -> None:
                _reject_if_deleting(doc)
                if doc.preparation_status != "prepared":
                    raise HTTPException(409, "Prepare the package before starting processing")
                if doc.processing_job_id is None:
                    doc.processing_job_id = new_id

            package = await _mutate(request, package_id, claim)
        job_id = package.processing_job_id
        if job_id is None:
            raise HTTPException(409, "Package is being updated; retry")
        job = await _deps(request).jobs.get(package_id, job_id)
        if job is not None and job.status not in ACTIVE_JOB:
            raise HTTPException(
                409, "Processing has already run for this package; use Retry for a failed run"
            )
        if job is None:
            job = Job(job_id=job_id, package_id=package_id)
            await _create_job(request, job)
        if job.status is JobStatus.QUEUED:
            await _enqueue(request, package_id, job_id)
        log.info("api.processing_queued", package_id=package_id, job_id=job_id)
        return ProcessingResponse(package_id=package_id, job_id=job_id, status=job.status)

    @app.get("/api/packages/{package_id}/processing")
    async def get_processing_job(package_id: PackageId, request: Request, _: User) -> JobView:
        """The latest processing Job; 404 until processing has been started."""
        package, _etag = await _load(request, package_id)
        job = (
            await _deps(request).jobs.get(package_id, package.processing_job_id)
            if package.processing_job_id
            else None
        )
        if job is None:
            raise HTTPException(404, "Processing has not been started")
        return _job_view(settings, package, job)

    async def _current_job(
        request: Request, package_id: str, job_id: str
    ) -> tuple[PackageDocument, Job]:
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        job = await _deps(request).jobs.get(package_id, job_id)
        if job is None:
            raise HTTPException(404, "Job not found")
        if package.processing_job_id != job_id:
            raise HTTPException(409, "This is not the latest processing job; refresh and retry")
        return package, job

    @app.post("/api/packages/{package_id}/jobs/{job_id}/retry", status_code=202)
    async def retry_job(
        package_id: PackageId, job_id: PackageId, request: Request, _: User
    ) -> JobView:
        """Create the next attempt from a failed, cancelled or stuck Job, or re-send a queued one.

        A queued Job that has made progress recently is only re-sent (same job id). A Job shown
        as stuck (no write for ``stuck_job_minutes``) is superseded by a new attempt like a failed
        one: re-sending would do nothing if its orchestration had already ended. The new Job
        carries over the recorded progress (completed steps, timings, tokens and cost) so the
        pipeline can skip finished steps; its errors start empty.
        """
        package, job = await _current_job(request, package_id, job_id)
        stuck = _stuck(settings, job) is not None
        if job.status is JobStatus.QUEUED and not stuck:
            await _enqueue(request, package_id, job_id)
            return _job_view(settings, package, job)
        if job.status not in (JobStatus.FAILED, JobStatus.CANCELLED) and not stuck:
            raise HTTPException(409, "Only a failed, cancelled or stuck job can be retried")
        retry = job.model_copy(
            update={
                "job_id": uuid.uuid4().hex,
                "status": JobStatus.QUEUED,
                "current_step": None,
                "attempt": job.attempt + 1,
                "cancel_requested": False,
                "errors": [],
                "started_at": None,
                "finished_at": None,
            },
            deep=True,
        )
        reset_unfinished(retry)
        # The Job exists before the package points at it; one that is never claimed is inert
        # (nothing is enqueued for it) and is removed with the package.
        await _create_job(request, retry)

        def move(doc: PackageDocument) -> None:
            _reject_if_deleting(doc)
            if doc.processing_job_id != job_id:
                raise HTTPException(409, "This job was already retried; refresh")
            doc.processing_job_id = retry.job_id
            doc.processing_cancel_requested_at = None

        await _mutate(request, package_id, move)
        await _enqueue(request, package_id, retry.job_id)
        log.info("api.retry_queued", package_id=package_id, job_id=retry.job_id)
        return JobView.model_validate(retry.model_dump())

    @app.post("/api/packages/{package_id}/jobs/{job_id}/cancel", status_code=202)
    async def cancel_job(
        package_id: PackageId, job_id: PackageId, request: Request, _: User
    ) -> Job:
        """Record a cancel request on the package; the pipeline honours it (ORC-04).

        The web identity cannot update Job items, so the Job itself changes only when the
        pipeline acts on the request. Repeating the request keeps the first request time.
        """
        package, job = await _current_job(request, package_id, job_id)
        if job.status not in ACTIVE_JOB:
            raise HTTPException(409, "The job has already finished")

        def mark(doc: PackageDocument) -> None:
            _reject_if_deleting(doc)
            if doc.processing_job_id != job_id:
                raise HTTPException(409, "This is not the latest processing job; refresh")
            if doc.processing_cancel_requested_at is None:
                doc.processing_cancel_requested_at = datetime.now(UTC)

        package = await _mutate(request, package_id, mark)
        log.info("api.cancel_requested", package_id=package_id, job_id=job_id)
        return _with_cancel_flag(package, job)

    @app.get("/api/packages/{package_id}/outputs")
    async def list_outputs(package_id: PackageId, request: Request, _: User) -> list[OutputFile]:
        """Files written by the latest run, only once that run has succeeded."""
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        if not await _succeeded_run(request, package):
            return []
        outputs: list[OutputFile] = []
        for kind in OutputKind:
            prefix = f"{kind.value}/{package_id}/"
            for blob in await _deps(request).blobs.list(
                settings.outputs_container, prefix, BLOB_LIST_LIMIT
            ):
                name = blob.name.removeprefix(prefix)
                if name and "/" not in name:
                    outputs.append(
                        OutputFile(
                            id=f"{kind.value}/{name}",
                            name=name,
                            kind=kind,
                            size_bytes=blob.size_bytes,
                        )
                    )
        return outputs

    @app.get("/api/packages/{package_id}/outputs/{kind}/{name}")
    async def download_output(
        package_id: PackageId, kind: str, name: str, request: Request, _: User
    ) -> StreamingResponse:
        if kind not in {k.value for k in OutputKind}:
            raise HTTPException(404, "Output not found")
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        if not await _succeeded_run(request, package):
            raise HTTPException(404, "Output not found")
        name = _output_name(name)
        try:
            content = await _deps(request).blobs.download(
                settings.outputs_container, f"{kind}/{package_id}/{name}"
            )
        except NotFound:
            raise HTTPException(404, "Output not found") from None
        log.info("api.output_download", package_id=package_id, kind=kind)
        return _download(content, name)

    @app.get("/api/packages/{package_id}/files/{file_id}/content")
    async def get_file_content(
        package_id: PackageId, file_id: FileId, request: Request, _: User
    ) -> StreamingResponse:
        """A prepared package file, for opening a chat citation. Always sent as an attachment."""
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        target = next((f for f in package.files if f.id == file_id), None)
        if target is None:
            raise HTTPException(404, "File not found in the prepared package")
        try:
            content = await _deps(request).blobs.download(
                settings.packages_container, f"{package_id}/prepared/{target.id}"
            )
        except NotFound:
            raise HTTPException(404, "File content not found") from None
        log.info("api.file_download", package_id=package_id, file_id=target.id)
        return _download(content, target.name)

    @app.put("/api/packages/{package_id}/files/{file_id}/role")
    async def set_role(
        package_id: PackageId,
        file_id: FileId,
        body: SetRoleRequest,
        request: Request,
        _: User,
    ) -> PackageDocument:
        def assign(doc: PackageDocument) -> None:
            _reject_if_deleting(doc)
            if doc.preparation_status != "prepared":
                raise HTTPException(409, "Roles can only be set after preparation has finished")
            if doc.processing_job_id is not None:
                raise HTTPException(409, "Roles are locked once processing has started")
            target = next((f for f in doc.files if f.id == file_id), None)
            if target is None:
                raise HTTPException(404, "File not found in the prepared package")
            if body.role is FileRole.TEMPLATE_TO_FILL and not target.name.lower().endswith(
                FILLABLE_EXTENSIONS
            ):
                raise HTTPException(
                    422,
                    "Only XLSX and DOCX forms can be filled; other formats can be used as sources",
                )
            target.role = body.role

        return await _mutate(request, package_id, assign)

    @app.post("/api/packages/{package_id}/chat")
    async def chat(
        package_id: PackageId, body: ChatRequest, request: Request, _: User
    ) -> StreamingResponse:
        """Answer from this package and the catalog as NDJSON events (delta, citations, ...)."""
        service = _deps(request).chat
        if service is None:
            raise HTTPException(503, "Chat is not configured")
        package, _etag = await _load(request, package_id)
        _reject_if_deleting(package)
        try:
            events = await service.start(package, body.question)
        except ChatUnavailable:
            raise HTTPException(503, "Chat is temporarily unavailable; retry") from None
        return StreamingResponse(_ndjson(events), media_type="application/x-ndjson")

    @app.put("/api/catalog/uploads", status_code=201)
    async def upload_catalog(
        request: Request,
        _: Admin,
        filename: Annotated[str, Query(min_length=1, max_length=1024)],
    ) -> CatalogUploadResponse:
        name = _clean_filename(filename)
        blob_name = f"{uuid.uuid4().hex}/{name}"
        size = await _stream_to_blob(
            request, settings.catalog_container, blob_name, settings.max_upload_bytes
        )
        log.info("api.catalog_uploaded", file_id=blob_name.split("/")[0])
        return CatalogUploadResponse(blob_name=blob_name, filename=name, size_bytes=size)

    @app.get("/api/catalog/files")
    async def list_catalog(request: Request, _: Admin) -> list[CatalogFile]:
        blobs = await _deps(request).blobs.list(settings.catalog_container, "", BLOB_LIST_LIMIT)
        return [
            CatalogFile(
                blob_name=b.name, filename=b.name.rsplit("/", 1)[-1], size_bytes=b.size_bytes
            )
            for b in blobs
        ]

    @app.delete("/api/catalog/files/{blob_name:path}", status_code=204)
    async def delete_catalog_file(
        blob_name: Annotated[str, Path(pattern=_CATALOG_BLOB)], request: Request, _: Admin
    ) -> None:
        """Remove an uploaded catalog file; ``catalog-chunks`` follows on the next ingestion run."""
        await _deps(request).blobs.delete(settings.catalog_container, blob_name)
        log.info("api.catalog_deleted", file_id=blob_name.split("/")[0])

    # Serve the built single-page frontend (static files only; mounted last so /api wins).
    if frontend_dir is not None and frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")

    return app
