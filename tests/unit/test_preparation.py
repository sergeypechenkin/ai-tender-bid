"""Offline preparation acceptance using synthetic files and in-memory services."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock
from zipfile import ZipFile

import pytest
from docx import Document

from src.functions.preparation import classify, extract, fail_preparation, normalise
from src.functions.preparation_backends import PreparationBackends
from src.functions.worker import preparation_orchestration
from src.ingestion.extract import ExtractionOutcome, LayoutPage, Transcription, Usage, output_path
from src.shared.config import Settings
from src.shared.schemas import (
    Job,
    JobError,
    JobMessage,
    JobStatus,
    PackageFile,
    PreparationIssue,
    PreparedPackage,
)
from tests.unit.test_webapp_api import Env, FakeBlobs, _package


class Blobs(FakeBlobs):
    def __init__(self) -> None:
        super().__init__()
        self.data: dict[tuple[str, str], bytes] = {}

    async def upload(
        self, container: str, blob_name: str, chunks: AsyncIterator[bytes], content_type: str | None
    ) -> None:
        self.data[container, blob_name] = b"".join([part async for part in chunks])


class Store:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    async def read(self, path: str) -> bytes | None:
        return self.data.get(path)

    async def write(self, path: str, data: bytes) -> None:
        self.data[path] = data


class Layout:
    async def analyze(self, data: bytes) -> list[LayoutPage]:
        return [LayoutPage(1, "Document No: ABC-123\nRevision: A\nDatasheet")]


class Vision:
    async def transcribe(self, png: bytes) -> Transcription:
        raise AssertionError("Unexpected vision call")


class Backend:
    def __init__(self, env: Env, blobs: Blobs) -> None:
        self.env, self.blobs = env, blobs
        self.fail_write = False

    async def get_package(self, package_id: str) -> PreparedPackage:
        found = await self.env.packages.get(package_id)
        assert found
        return found[0]

    async def publish(
        self, message: JobMessage, files: list[PackageFile], issues: list[PreparationIssue]
    ) -> None:
        found = await self.env.packages.get(message.package_id)
        assert found and found[0].preparation_job_id == message.job_id
        package, etag = found
        package.files, package.preparation_status = files, "prepared"
        package.preparation_issues = issues
        await self.env.packages.replace(package, etag)

    async def fail_package(self, message: JobMessage, issues: list[PreparationIssue]) -> None:
        found = await self.env.packages.get(message.package_id)
        assert found
        package, etag = found
        if (
            package.preparation_job_id == message.job_id
            and package.preparation_status != "prepared"
        ):
            package.preparation_status = "failed"
            package.preparation_issues = issues
            await self.env.packages.replace(package, etag)

    async def get_job(self, message: JobMessage) -> Job:
        return self.env.jobs.items[message.job_id].model_copy(deep=True)

    async def save_job(self, job: Job) -> None:
        self.env.jobs.items[job.job_id] = job.model_copy(deep=True)

    async def update_job(self, message: JobMessage, change: Callable[[Job], None]) -> None:
        job = self.env.jobs.items[message.job_id]
        if job.status not in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED):
            change(job)

    async def record_failure_raw(
        self, message: JobMessage, error: JobError, *, package: bool
    ) -> None:
        raise AssertionError("the model path should not need the raw fallback here")

    async def read_upload(self, name: str) -> bytes:
        return self.blobs.data["packages", name]

    async def read_prepared(self, package_id: str, file_id: str) -> bytes:
        return self.blobs.data["packages", f"{package_id}/prepared/{file_id}"]

    async def write_prepared(self, package_id: str, file_id: str, data: bytes) -> None:
        if self.fail_write:
            self.fail_write = False
            raise RuntimeError("synthetic failure")
        self.blobs.data["packages", f"{package_id}/prepared/{file_id}"] = data


def archive() -> bytes:
    output = io.BytesIO()
    form = io.BytesIO()
    document = Document()
    document.add_paragraph("Synthetic form")
    document.save(form)
    with ZipFile(output, "w") as z:
        z.writestr("datasheet_rev_A.txt", "Document No: ABC-123\nRevision: A\nDatasheet")
        z.writestr("datasheet_rev_B.txt", "Document No: ABC-123\nRevision: B\nDatasheet")
        z.writestr("copy.txt", "Document No: ABC-123\nRevision: A\nDatasheet")
        z.writestr("form.docx", form.getvalue())
        z.writestr("unsupported.bin", b"synthetic")
    return output.getvalue()


async def run_preparation(message: JobMessage, backend: Backend, store: Store) -> None:
    ids = await normalise(message, backend, store)
    input_tokens = output_tokens = 0
    extraction_seconds = 0.0
    for file_id in ids:
        usage = await extract(
            message, file_id, backend, store, Layout(), Vision(), backend.env.settings
        )
        input_tokens += usage["input_tokens"]
        output_tokens += usage["output_tokens"]
        extraction_seconds += usage["duration_seconds"]
    await classify(
        message,
        backend,
        store,
        backend.env.settings,
        input_tokens,
        output_tokens,
        extraction_seconds,
    )


async def test_upload_return_prepare_retry_and_assign_role() -> None:
    env = Env()
    blobs = Blobs()
    env.app.state.deps.blobs = blobs
    backend, store = Backend(env, blobs), Store()
    async with env.client() as client:
        pid = await _package(client)
        response = await client.put(
            f"/api/packages/{pid}/uploads?filename=package.zip", content=archive()
        )
        assert response.status_code == 201
        response = await client.post(f"/api/packages/{pid}/prepare")
        assert response.status_code == 202
        first = env.queue.messages[-1]
        backend.fail_write = True
        with pytest.raises(RuntimeError, match="Normalisation failed"):
            await run_preparation(first, backend, store)
        await fail_preparation(first, backend)
        await fail_preparation(first, backend)
        assert (await client.get(f"/api/packages/{pid}")).json()["preparation_status"] == "failed"
        failed_job = (await client.get(f"/api/packages/{pid}/jobs/{first.job_id}")).json()
        assert failed_job["status"] == "failed"
        assert len(failed_job["errors"]) == 1
        assert (await client.post(f"/api/packages/{pid}/prepare")).status_code == 202
        message = env.queue.messages[-1]
        await run_preparation(message, backend, store)
        before = dict(blobs.data), dict(store.data)
        await classify(message, backend, store, env.settings, 0, 0)
        assert before == (blobs.data, store.data)
        package = (await client.get(f"/api/packages/{pid}")).json()
        assert package["preparation_status"] == "prepared"
        assert len(package["files"]) == 4
        assert [issue["code"] for issue in package["preparation_issues"]] == ["unsupported_type"]
        revisions = [f for f in package["files"] if f["document_number"] == "ABC-123"]
        assert len(revisions) == 3
        assert {f["revision"] for f in revisions} == {"A", "B"}
        assert sum("conflicting" in f["revision_flags"] for f in revisions) == 2
        file_id = next(f["id"] for f in package["files"] if f["name"] == "form.docx")
        response = await client.put(
            f"/api/packages/{pid}/files/{file_id}/role", json={"role": "template_to_fill"}
        )
        assert response.status_code == 200
        job = (await client.get(f"/api/packages/{pid}/jobs/{message.job_id}")).json()
        assert job["status"] == JobStatus.SUCCEEDED and job["progress_percent"] == 100
        assert set(job["timings"]) == {"normalisation", "extraction", "classification"}


async def test_incomplete_content_is_not_used_for_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = Env()
    blobs = Blobs()
    env.app.state.deps.blobs = blobs
    store = Store()

    async def incomplete(**kwargs: object) -> ExtractionOutcome:
        file = kwargs["file"]
        assert isinstance(file, PackageFile)
        package_id = kwargs["package_id"]
        settings = kwargs["settings"]
        assert isinstance(package_id, str)
        assert isinstance(settings, Settings)
        path = output_path(settings, package_id, file.id)
        await store.write(path, b'{"blocks":[{"text":"Revision: Z"}]}')
        return ExtractionOutcome(file.id, "extracted", path, complete=False)

    monkeypatch.setattr("src.functions.preparation.extract_file", incomplete)
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        await run_preparation(env.queue.messages[-1], Backend(env, blobs), store)
        package = (await client.get(f"/api/packages/{pid}")).json()
        assert package["files"][0]["revision"] is None
        assert package["preparation_issues"][0]["code"] == "incomplete_extraction"


async def test_a_page_excluded_by_the_content_filter_is_reported_on_the_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = Env()
    blobs = Blobs()
    env.app.state.deps.blobs = blobs
    store = Store()

    async def excluded(**kwargs: object) -> ExtractionOutcome:
        file = kwargs["file"]
        package_id, settings = kwargs["package_id"], kwargs["settings"]
        assert isinstance(file, PackageFile)
        assert isinstance(package_id, str) and isinstance(settings, Settings)
        path = output_path(settings, package_id, file.id)
        document = {
            "complete": True,
            "blocks": [{"text": "Datasheet"}],
            "issues": [{"code": "page_excluded", "message": "x", "page": 2, "locator": None}],
        }
        await store.write(path, json.dumps(document).encode())
        return ExtractionOutcome(file.id, "extracted", path, complete=True)

    monkeypatch.setattr("src.functions.preparation.extract_file", excluded)
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
        await run_preparation(message, Backend(env, blobs), store)
        package = (await client.get(f"/api/packages/{pid}")).json()
        assert package["preparation_status"] == "prepared"
        (issue,) = package["preparation_issues"]
        assert (issue["code"], issue["path"], issue["file_id"]) == (
            "page_excluded",
            "page 2",
            package["files"][0]["id"],
        )
        job = (await client.get(f"/api/packages/{pid}/jobs/{message.job_id}")).json()
        assert [i["code"] for i in job["issues"]] == ["page_excluded"]


def test_orchestration_retries_and_records_exhausted_failure() -> None:
    ids = {"package_id": "package-1", "job_id": "job-1"}
    context = Mock(get_input=Mock(return_value=ids), call_activity_with_retry=Mock())
    orchestration = preparation_orchestration(context)
    next(orchestration)
    args = context.call_activity_with_retry.call_args.args
    assert args[0] == "normalise_activity" and args[2] == ids
    assert args[1].max_number_of_attempts == 3
    orchestration.throw(RuntimeError("failure"))
    assert context.call_activity.call_args.args == ("preparation_failure_activity", ids)
    with pytest.raises(StopIteration):
        next(orchestration)


def test_orchestration_fans_out_file_ids_before_classification() -> None:
    ids = {"package_id": "package-1", "job_id": "job-1"}
    context = Mock(get_input=Mock(return_value=ids))
    normalise_task, first, second, joined, classify_task = (object() for _ in range(5))
    context.call_activity_with_retry.side_effect = [normalise_task, first, second, classify_task]
    context.task_all.return_value = joined
    orchestration = preparation_orchestration(context)

    assert next(orchestration) is normalise_task
    assert orchestration.send(["file-1", "file-2"]) is joined
    calls = context.call_activity_with_retry.call_args_list
    assert [call.args[0] for call in calls] == [
        "normalise_activity",
        "extract_activity",
        "extract_activity",
    ]
    assert calls[0].args[2] == ids
    assert [call.args[2] for call in calls[1:]] == [
        {**ids, "file_id": "file-1"},
        {**ids, "file_id": "file-2"},
    ]
    context.task_all.assert_called_once_with([first, second])
    assert (
        orchestration.send(
            [
                {"input_tokens": 10, "output_tokens": 3, "duration_seconds": 0.2},
                {"input_tokens": 5, "output_tokens": 2, "duration_seconds": 0.3},
            ]
        )
        is classify_task
    )
    assert context.call_activity_with_retry.call_args.args[0::2] == (
        "classify_activity",
        {**ids, "input_tokens": 15, "output_tokens": 5, "extraction_seconds": 0.5},
    )
    with pytest.raises(StopIteration):
        next(orchestration)


async def test_vision_usage_is_recorded_once_across_classification_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, blobs, store = Env(), Blobs(), Store()
    env.app.state.deps.blobs = blobs

    async def with_usage(**kwargs: object) -> ExtractionOutcome:
        file, package_id, settings = kwargs["file"], kwargs["package_id"], kwargs["settings"]
        assert isinstance(file, PackageFile) and isinstance(package_id, str)
        assert isinstance(settings, Settings)
        path = output_path(settings, package_id, file.id)
        await store.write(path, b'{"complete":true,"blocks":[{"text":"synthetic"}]}')
        return ExtractionOutcome(file.id, "extracted", path, usage=Usage(12, 4, 1))

    monkeypatch.setattr("src.functions.preparation.extract_file", with_usage)
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
        backend = Backend(env, blobs)
        await run_preparation(message, backend, store)
        await classify(message, backend, store, env.settings, 12, 4)
        usage = env.jobs.items[message.job_id].token_usage
        assert len(usage) == 1
        assert (usage[0].input_tokens, usage[0].output_tokens) == (12, 4)
        assert usage[0].deployment == env.settings.classifier_deployment


async def test_classification_persists_usage_before_outputs_and_failure_is_idempotent() -> None:
    env, blobs, store = Env(), Blobs(), Store()
    env.app.state.deps.blobs = blobs
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
        backend = Backend(env, blobs)
        await normalise(message, backend, store)
        with pytest.raises(ValueError, match="Extracted output is missing"):
            await classify(message, backend, store, env.settings, 12, 4, 0.25)
        job = env.jobs.items[message.job_id]
        assert len(job.token_usage) == 1
        assert job.timings["extraction"] == 0.25
        await fail_preparation(message, backend)
        await fail_preparation(message, backend)
        assert len(env.jobs.items[message.job_id].errors) == 1


async def test_oversized_package_is_rejected_before_any_download() -> None:
    env, blobs, store = Env(), Blobs(), Store()
    env.app.state.deps.blobs = blobs
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
        backend = Backend(env, blobs)
        backend.read_upload = AsyncMock(side_effect=AssertionError("must not download"))  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="Normalisation failed"):
            await normalise(message, backend, store, Settings(prepare_max_input_bytes=4))
        backend.read_upload.assert_not_called()


async def test_failure_persists_normalisation_issues_and_finalizes_superseded_job() -> None:
    env, blobs, store = Env(), Blobs(), Store()
    env.app.state.deps.blobs = blobs
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.bin", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        first = env.queue.messages[-1]
        backend = Backend(env, blobs)
        with pytest.raises(RuntimeError, match="Normalisation failed"):
            await normalise(first, backend, store)
        await fail_preparation(first, backend, store)
        package = (await client.get(f"/api/packages/{pid}")).json()
        assert package["preparation_status"] == "failed"
        assert [i["code"] for i in package["preparation_issues"]] == ["unsupported_type"]
        # A retry supersedes the first job; finalizing the first must still succeed.
        await client.post(f"/api/packages/{pid}/prepare")
        second = env.queue.messages[-1]
        assert second.job_id != first.job_id
        env.jobs.items[first.job_id].status = JobStatus.RUNNING
        await fail_preparation(first, backend, store)
        assert env.jobs.items[first.job_id].status == JobStatus.FAILED
        package = (await client.get(f"/api/packages/{pid}")).json()
        assert package["preparation_job_id"] == second.job_id
        assert package["preparation_status"] != "failed"


async def test_cached_extraction_usage_reaches_job_once_after_activity_interruption() -> None:
    class InterruptedStore(Store):
        interrupted = False

        async def write(self, path: str, data: bytes) -> None:
            await super().write(path, data)
            if path.startswith("extracted/") and not self.interrupted:
                self.interrupted = True
                raise RuntimeError("Activity interrupted after output write")

    env, blobs, store = Env(), Blobs(), InterruptedStore()
    env.app.state.deps.blobs = blobs
    layout = Mock(analyze=AsyncMock(return_value=[LayoutPage(1, "")]))
    vision = Mock(
        transcribe=AsyncMock(return_value=Transcription("Synthetic scanned text", True, 12, 4))
    )
    fixture = (
        Path(__file__).parents[1]
        / "fixtures"
        / "package_a_xlsx_quote"
        / "sources"
        / "datasheet_addendum_scan.pdf"
    )
    async with env.client() as client:
        pid = await _package(client)
        await client.put(
            f"/api/packages/{pid}/uploads?filename=scan.pdf", content=fixture.read_bytes()
        )
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
        backend = Backend(env, blobs)
        (file_id,) = await normalise(message, backend, store)
        with pytest.raises(RuntimeError, match="File extraction failed"):
            await extract(message, file_id, backend, store, layout, vision, env.settings)
        usage = await extract(message, file_id, backend, store, layout, vision, env.settings)
        for _ in range(2):
            await classify(
                message,
                backend,
                store,
                env.settings,
                usage["input_tokens"],
                usage["output_tokens"],
                usage["duration_seconds"],
            )
        job = env.jobs.items[message.job_id]
        assert len(job.token_usage) == 1
        assert (job.token_usage[0].input_tokens, job.token_usage[0].output_tokens) == (12, 4)
        assert job.timings["extraction"] == usage["duration_seconds"] > 0
        layout.analyze.assert_awaited_once()
        vision.transcribe.assert_awaited_once()


async def test_failure_state_does_not_initialize_extraction_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, blobs = Env(), Blobs()
    env.app.state.deps.blobs = blobs
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
    package = env.packages.items[pid][0].model_dump(mode="json")
    package["_etag"] = "1"
    job = {
        **env.jobs.items[message.job_id].model_dump(mode="json"),
        "id": message.job_id,
        "_etag": "1",
    }
    packages = MagicMock(read_item=AsyncMock(return_value=package), replace_item=AsyncMock())
    jobs = MagicMock(read_item=AsyncMock(return_value=job), replace_item=AsyncMock())
    database = MagicMock()
    database.get_container_client.side_effect = lambda name: (
        packages if name == "packages" else jobs
    )
    cosmos = MagicMock()
    cosmos.get_database_client.return_value = database

    def context(value: object) -> MagicMock:
        result = MagicMock()
        result.__aenter__ = AsyncMock(return_value=value)
        result.__aexit__ = AsyncMock(return_value=None)
        return result

    monkeypatch.setattr("src.shared.clients.get_credential", lambda _: context(object()))
    monkeypatch.setattr("src.shared.clients.cosmos_client", lambda *_: context(cosmos))
    blob = Mock(side_effect=RuntimeError("unexpected blob initialization"))
    di = Mock(side_effect=RuntimeError("extraction configuration unavailable"))
    monkeypatch.setattr("src.shared.clients.blob_service_client", blob)
    monkeypatch.setattr("src.shared.clients.document_intelligence_client", di)
    async with PreparationBackends(env.settings) as backend:
        with pytest.raises(RuntimeError, match="extraction configuration unavailable"):
            await backend.initialize_extraction()
    async with PreparationBackends(env.settings) as backend:
        await fail_preparation(message, backend)
    blob.assert_not_called()
    di.assert_called_once()
    assert packages.replace_item.await_args.kwargs["body"]["preparation_status"] == "failed"
    assert jobs.replace_item.await_args.kwargs["body"]["status"] == "failed"


async def _job_backend(
    stored_status: str, stored_progress: int, replace: AsyncMock
) -> PreparationBackends:
    stored = {
        "job_id": "j1",
        "package_id": "p1",
        "id": "j1",
        "status": stored_status,
        "progress_percent": stored_progress,
        "_etag": "e1",
    }
    backend = PreparationBackends.__new__(PreparationBackends)
    backend.jobs = MagicMock(read_item=AsyncMock(return_value=stored), replace_item=replace)
    return backend


async def test_save_job_does_not_overwrite_terminal_or_regress_progress() -> None:
    stale = Job(job_id="j1", package_id="p1", status=JobStatus.RUNNING, progress_percent=30)
    replace = AsyncMock()
    await (await _job_backend("succeeded", 100, replace)).save_job(stale)
    await (await _job_backend("failed", 30, replace)).save_job(stale)
    await (await _job_backend("cancelled", 30, replace)).save_job(stale)
    await (await _job_backend("running", 90, replace)).save_job(stale)
    replace.assert_not_awaited()


async def test_processing_outputs_delete_only_the_given_prefix() -> None:
    from azure.core.exceptions import ResourceNotFoundError

    from src.functions.processing_backends import ProcessingOutputs

    class Blob:
        def __init__(self, name: str) -> None:
            self.name = name

    class Container:
        def __init__(self) -> None:
            self.listed: list[str] = []
            self.deleted: list[str] = []

        async def list_blobs(self, name_starts_with: str) -> AsyncIterator[Blob]:
            self.listed.append(name_starts_with)
            for name in ("draft_answers/p1/a.docx", "draft_answers/p1/gone.docx"):
                yield Blob(name)

        async def delete_blob(self, name: str, delete_snapshots: str) -> None:
            if name.endswith("gone.docx"):
                raise ResourceNotFoundError("already deleted")
            self.deleted.append(name)

    container = Container()
    await ProcessingOutputs(container).delete_prefix("draft_answers/p1/")  # type: ignore[arg-type]
    assert container.listed == ["draft_answers/p1/"]
    assert container.deleted == ["draft_answers/p1/a.docx"]  # a missing blob is not an error


async def test_save_job_uses_etag_and_retries_on_conflict() -> None:
    from azure.cosmos.exceptions import CosmosAccessConditionFailedError

    job = Job(job_id="j1", package_id="p1", status=JobStatus.RUNNING, progress_percent=30)
    conflict = CosmosAccessConditionFailedError(message="conflict")  # type: ignore[no-untyped-call]
    replace = AsyncMock(side_effect=[conflict, None])
    await (await _job_backend("running", 10, replace)).save_job(job)
    assert replace.await_count == 2
    assert replace.await_args is not None
    assert replace.await_args.kwargs["etag"] == "e1"


async def test_failure_marks_package_failed_when_diagnostics_unreadable() -> None:
    env, blobs = Env(), Blobs()
    env.app.state.deps.blobs = blobs
    async with env.client() as client:
        pid = await _package(client)
        await client.put(f"/api/packages/{pid}/uploads?filename=data.txt", content=b"synthetic")
        await client.post(f"/api/packages/{pid}/prepare")
        message = env.queue.messages[-1]
    store = MagicMock(read=AsyncMock(side_effect=RuntimeError("storage unavailable")))
    await fail_preparation(message, Backend(env, blobs), store)
    assert env.packages.items[pid][0].preparation_status == "failed"
