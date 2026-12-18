"""Processing API: start, status, retry, cancel, outputs, source content, catalog admin routes.

Offline: in-memory fakes and synthetic data only. The Durable pipeline (ORC-01/ORC-04) does not
exist yet, so tests drive Job state the way a worker would, by writing to the fake Job store.
"""

from __future__ import annotations

import asyncio
import statistics
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from src.shared.schemas import Job, JobError, JobMessage, JobStatus, PackageFile
from src.webapp.models import PackageDocument
from tests.unit.test_webapp_api import Env, _package, auth

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def env() -> Env:
    return Env()


def _prepare(env: Env, pid: str, status: str = "prepared") -> None:
    doc, etag = env.packages.items[pid]
    doc.preparation_status = status  # type: ignore[assignment]
    doc.files = [
        PackageFile(id="f1", name="Quote.xlsx", sha256="0" * 64, mime_type="x"),
        PackageFile(id="f2", name="spec.pdf", sha256="1" * 64, mime_type="application/pdf"),
        PackageFile(id="f3", name="notes.html", sha256="2" * 64, mime_type="text/html"),
    ]
    env.packages.items[pid] = (doc, etag + 1)


async def _prepared_package(env: Env, c: httpx.AsyncClient) -> str:
    pid = await _package(c)
    _prepare(env, pid)
    return pid


def _set_job(env: Env, job_id: str, **changes: object) -> Job:
    job = env.jobs.items[job_id].model_copy(update=changes)
    env.jobs.items[job_id] = job
    return job


async def _start(c: httpx.AsyncClient, pid: str) -> httpx.Response:
    return await c.post(f"/api/packages/{pid}/start")


async def test_start_requires_a_prepared_live_package(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        assert (await _start(c, pid)).status_code == 409
        _prepare(env, pid)
        env.packages.items[pid][0].deletion_requested_at = datetime.now(UTC)
        assert (await _start(c, pid)).status_code == 409
        assert (await _start(c, "missing")).status_code == 404
        assert not env.jobs.items and not env.queue.messages


async def test_start_creates_queued_job_and_enqueues_ids_only(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        r = await _start(c, pid)
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert r.json()["status"] == "queued"
        assert env.jobs.items[job_id].status is JobStatus.QUEUED
        assert env.queue.messages == [JobMessage(job_id=job_id, package_id=pid)]
        assert env.packages.items[pid][0].processing_job_id == job_id

        latest = await c.get(f"/api/packages/{pid}/processing")
        assert latest.status_code == 200 and latest.json()["job_id"] == job_id


async def test_status_is_404_until_started(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        assert (await c.get(f"/api/packages/{pid}/processing")).status_code == 404


async def test_start_is_retry_safe_after_queue_failure(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        env.queue.fail = True
        failed = await _start(c, pid)
        job_id = next(iter(env.jobs.items))
        assert failed.status_code == 503 and job_id in failed.json()["detail"]
        assert not env.queue.messages

        env.queue.fail = False
        ok = await _start(c, pid)
        assert ok.status_code == 202 and ok.json()["job_id"] == job_id
        assert len(env.jobs.items) == 1
        assert env.queue.messages == [JobMessage(job_id=job_id, package_id=pid)]


async def test_start_reconciles_a_package_recorded_without_a_job(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        doc, etag = env.packages.items[pid]
        doc.processing_job_id = "job-orphan"
        env.packages.items[pid] = (doc, etag + 1)
        r = await _start(c, pid)
        assert r.status_code == 202 and r.json()["job_id"] == "job-orphan"
        assert env.jobs.items["job-orphan"].status is JobStatus.QUEUED
        assert len(env.queue.messages) == 1


async def test_repeated_start_does_not_duplicate_a_running_job(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        _set_job(env, job_id, status=JobStatus.RUNNING)
        again = await _start(c, pid)
        assert again.status_code == 202 and again.json()["job_id"] == job_id
        assert again.json()["status"] == "running"
        assert len(env.queue.messages) == 1 and len(env.jobs.items) == 1

        _set_job(env, job_id, status=JobStatus.FAILED)
        assert (await _start(c, pid)).status_code == 409  # use Retry


async def test_concurrent_starts_share_one_job(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        replace = env.packages.replace
        arrived = asyncio.Barrier(2)
        calls = 0

        async def synchronised(package: PackageDocument, etag: str) -> None:
            nonlocal calls
            calls += 1
            if calls <= 2:  # both requests have read the unclaimed package before either writes
                await arrived.wait()
            await replace(package, etag)

        env.packages.replace = synchronised  # type: ignore[method-assign]
        first, second = await asyncio.gather(_start(c, pid), _start(c, pid))

    assert first.status_code == second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    assert len(env.jobs.items) == 1
    assert {m.job_id for m in env.queue.messages} == {first.json()["job_id"]}
    assert env.packages.items[pid][0].processing_job_id == first.json()["job_id"]


async def test_roles_are_locked_once_processing_started(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        url = f"/api/packages/{pid}/files/f1/role"
        assert (await c.put(url, json={"role": "template_to_fill"})).status_code == 200
        await _start(c, pid)
        assert (await c.put(url, json={"role": "source"})).status_code == 409


async def test_retry_creates_the_next_attempt_from_a_failed_job(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        first = (await _start(c, pid)).json()["job_id"]
        _set_job(env, first, status=JobStatus.RUNNING)
        env.queue.messages.clear()
        assert (await c.post(f"/api/packages/{pid}/jobs/{first}/retry")).status_code == 409
        _set_job(
            env,
            first,
            status=JobStatus.FAILED,
            completed_steps=["classify", "extract"],
            progress_percent=22,
            cost_estimate=0.36,
            errors=[JobError(step="extract_values", message="Synthetic failure")],
        )

        r = await c.post(f"/api/packages/{pid}/jobs/{first}/retry")
        assert r.status_code == 202
        new = r.json()
        assert new["job_id"] != first and new["attempt"] == 2 and new["status"] == "queued"
        assert new["completed_steps"] == ["classify", "extract"] and new["errors"] == []
        assert new["cost_estimate"] == 0.36
        assert env.jobs.items[first].status is JobStatus.FAILED  # history is kept
        assert env.packages.items[pid][0].processing_job_id == new["job_id"]
        assert env.queue.messages == [JobMessage(job_id=new["job_id"], package_id=pid)]
        assert (await c.get(f"/api/packages/{pid}/processing")).json()["job_id"] == new["job_id"]

        again = await c.post(f"/api/packages/{pid}/jobs/{first}/retry")
        assert again.status_code == 409  # not the latest job any more
        assert len(env.jobs.items) == 2
        assert (await c.post(f"/api/packages/{pid}/jobs/nope/retry")).status_code == 404


async def test_retry_is_retry_safe_after_queue_failure_and_works_after_cancel(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        first = (await _start(c, pid)).json()["job_id"]
        _set_job(env, first, status=JobStatus.CANCELLED)
        env.queue.messages.clear()

        env.queue.fail = True
        failed = await c.post(f"/api/packages/{pid}/jobs/{first}/retry")
        assert failed.status_code == 503
        second = env.packages.items[pid][0].processing_job_id
        assert second and second != first and not env.queue.messages

        env.queue.fail = False
        resend = await c.post(f"/api/packages/{pid}/jobs/{second}/retry")
        assert resend.status_code == 202 and resend.json()["job_id"] == second
        assert env.queue.messages == [JobMessage(job_id=second, package_id=pid)]
        assert len(env.jobs.items) == 2


async def test_cancel_records_a_request_for_the_pipeline(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        _set_job(env, job_id, status=JobStatus.RUNNING)
        url = f"/api/packages/{pid}/jobs/{job_id}/cancel"

        r = await c.post(url)
        assert r.status_code == 202
        assert r.json()["cancel_requested"] is True and r.json()["status"] == "running"
        assert env.jobs.items[job_id].cancel_requested is False  # only workers write Jobs
        requested = env.packages.items[pid][0].processing_cancel_requested_at
        assert requested is not None

        assert (await c.post(url)).status_code == 202
        assert env.packages.items[pid][0].processing_cancel_requested_at == requested
        shown = (await c.get(f"/api/packages/{pid}/processing")).json()
        assert shown["cancel_requested"] is True
        by_id = (await c.get(f"/api/packages/{pid}/jobs/{job_id}")).json()
        assert by_id["cancel_requested"] is True

        _set_job(env, job_id, status=JobStatus.CANCELLED)
        assert (await c.post(url)).status_code == 409
        assert (await c.post(f"/api/packages/{pid}/jobs/nope/cancel")).status_code == 404


async def test_cancel_request_is_cleared_for_the_next_attempt(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        await c.post(f"/api/packages/{pid}/jobs/{job_id}/cancel")
        _set_job(env, job_id, status=JobStatus.CANCELLED)
        retried = (await c.post(f"/api/packages/{pid}/jobs/{job_id}/retry")).json()
        assert retried["cancel_requested"] is False
        assert env.packages.items[pid][0].processing_cancel_requested_at is None


async def test_deleting_package_refuses_job_actions(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        await c.delete(f"/api/packages/{pid}")
        for action in ("cancel", "retry"):
            r = await c.post(f"/api/packages/{pid}/jobs/{job_id}/{action}")
            assert r.status_code == 409


def _output(env: Env, pid: str, kind: str, name: str, data: bytes = b"synthetic") -> None:
    env.blobs.put("outputs", f"{kind}/{pid}/{name}", data)


async def test_outputs_are_listed_and_served_only_for_a_succeeded_run(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        other = await _prepared_package(env, c)
        _output(env, pid, "filled_template", "Quote.xlsx", b"xlsx-bytes")
        _output(env, pid, "summary_report", "Tender summary.docx")
        _output(env, other, "draft_answers", "Other.docx")
        env.blobs.put("outputs", f"filled_template/{pid}/nested/ignored.xlsx", b"x")
        url = f"/api/packages/{pid}/outputs"

        assert (await c.get(url)).json() == []  # nothing started
        job_id = (await _start(c, pid)).json()["job_id"]
        _set_job(env, job_id, status=JobStatus.RUNNING)
        assert (await c.get(url)).json() == []  # partial files are never offered
        denied = await c.get(f"{url}/filled_template/Quote.xlsx")
        assert denied.status_code == 404

        _set_job(env, job_id, status=JobStatus.SUCCEEDED)
        listed = (await c.get(url)).json()
        assert [(o["id"], o["kind"], o["name"], o["size_bytes"]) for o in listed] == [
            ("filled_template/Quote.xlsx", "filled_template", "Quote.xlsx", 10),
            ("summary_report/Tender summary.docx", "summary_report", "Tender summary.docx", 9),
        ]

        got = await c.get(f"{url}/filled_template/Quote.xlsx")
        assert got.status_code == 200 and got.content == b"xlsx-bytes"
        assert got.headers["content-type"] == XLSX
        assert got.headers["content-disposition"].startswith("attachment;")
        assert got.headers["x-content-type-options"] == "nosniff"
        assert got.headers["cache-control"] == "no-store"
        assert got.headers["content-length"] == "10"

        for bad in ("filled_template/Missing.xlsx", "unknown_kind/Quote.xlsx"):
            assert (await c.get(f"{url}/{bad}")).status_code == 404
        # Another package's output is not reachable through this package.
        assert (await c.get(f"{url}/draft_answers/Other.docx")).status_code == 404
        assert (await c.get(f"{url}/filled_template/a%2Fb")).status_code == 404
        assert (await c.get(f"{url}/filled_template/%5C..%5Cx")).status_code == 404


async def test_source_content_is_sent_as_a_safe_attachment(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        base = f"/api/packages/{pid}/files"
        env.blobs.put("packages", f"{pid}/prepared/f2", b"%PDF-synthetic")
        env.blobs.put("packages", f"{pid}/prepared/f3", b"<script>alert(1)</script>")

        pdf = await c.get(f"{base}/f2/content")
        assert pdf.status_code == 200 and pdf.content == b"%PDF-synthetic"
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.headers["content-disposition"].startswith("attachment;")
        assert "sandbox" in pdf.headers["content-security-policy"]

        html = await c.get(f"{base}/f3/content")
        assert html.headers["content-type"] == "application/octet-stream"
        assert html.headers["x-content-type-options"] == "nosniff"

        assert (await c.get(f"{base}/f1/content")).status_code == 404  # listed, blob missing
        assert (await c.get(f"{base}/unknown/content")).status_code == 404
        other = await _prepared_package(env, c)
        env.blobs.put("packages", f"{other}/prepared/f2", b"other")
        assert (await c.get(f"/api/packages/{pid}/files/f2/content")).content == b"%PDF-synthetic"

        await c.delete(f"/api/packages/{pid}")
        assert (await c.get(f"{base}/f2/content")).status_code == 409


async def test_content_disposition_neutralises_hostile_names(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        doc, etag = env.packages.items[pid]
        doc.files[0].name = 'a"b\r\nSet-Cookie: x=1;ü.xlsx'
        env.packages.items[pid] = (doc, etag + 1)
        env.blobs.put("packages", f"{pid}/prepared/f1", b"x")
        r = await c.get(f"/api/packages/{pid}/files/f1/content")
        header = r.headers["content-disposition"]
        assert r.status_code == 200 and "\r" not in header and '"b' not in header
        assert "set-cookie" not in r.headers


async def test_catalog_list_and_delete_are_admin_only(env: Env) -> None:
    admin = auth(roles=["Catalog.Admin"])
    async with env.client() as c:
        blob = "0123456789abcdef0123456789abcdef/catalog.xlsx"
        env.blobs.put("catalog", blob, b"abc")
        env.blobs.put("packages", "someone-else", b"x")

        assert (await c.get("/api/catalog/files")).status_code == 403
        assert (await c.delete(f"/api/catalog/files/{blob}")).status_code == 403

        listed = await c.get("/api/catalog/files", headers=admin)
        assert listed.json() == [{"blob_name": blob, "filename": "catalog.xlsx", "size_bytes": 3}]

        assert (await c.delete("/api/catalog/files/..%2Fx", headers=admin)).status_code == 422
        assert (await c.delete("/api/catalog/files/short/a.xlsx", headers=admin)).status_code == 422
        assert (await c.delete(f"/api/catalog/files/{blob}", headers=admin)).status_code == 204
        assert ("catalog", blob) not in env.blobs.blobs
        assert ("packages", "someone-else") in env.blobs.blobs


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/packages/p1/start"),
        ("GET", "/api/packages/p1/processing"),
        ("POST", "/api/packages/p1/jobs/j1/retry"),
        ("POST", "/api/packages/p1/jobs/j1/cancel"),
        ("GET", "/api/packages/p1/outputs"),
        ("GET", "/api/packages/p1/outputs/summary_report/a.docx"),
        ("GET", "/api/packages/p1/files/f1/content"),
        ("GET", "/api/catalog/files"),
    ],
)
async def test_new_routes_require_authentication(env: Env, method: str, path: str) -> None:
    async with env.client() as c:
        none = await c.request(method, path, headers={"Authorization": ""})
        wrong_group = await c.request(method, path, headers=auth(groups=["other"]))
        assert (none.status_code, wrong_group.status_code) == (401, 403)


async def test_non_transfer_routes_answer_well_within_two_seconds(env: Env) -> None:
    """p95 over repeated requests against in-memory ports; live latency is checked by a human."""
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        _set_job(env, job_id, status=JobStatus.SUCCEEDED)
        _output(env, pid, "summary_report", "Report.docx")
        calls = [
            ("GET", f"/api/packages/{pid}/processing"),
            ("GET", f"/api/packages/{pid}/jobs/{job_id}"),
            ("GET", f"/api/packages/{pid}/outputs"),
            ("POST", f"/api/packages/{pid}/start"),  # succeeded: 409, still must be fast
            ("POST", f"/api/packages/{pid}/jobs/{job_id}/cancel"),
        ]
        durations: list[float] = []
        for _ in range(40):
            for method, path in calls:
                started = time.perf_counter()
                await c.request(method, path)
                durations.append(time.perf_counter() - started)
    assert statistics.quantiles(durations, n=20)[-1] < 2.0


async def test_retention_expiry_blocks_starting(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        doc, etag = env.packages.items[pid]
        doc.retention_until = datetime.now(UTC) - timedelta(seconds=1)
        env.packages.items[pid] = (doc, etag + 1)
        assert (await _start(c, pid)).status_code == 409
        assert not env.jobs.items


def _age(env: Env, job_id: str, minutes: float) -> None:
    """Make the stored Job look as if it was last written this many minutes ago."""
    env.jobs.items[job_id]._modified_at = datetime.now(UTC) - timedelta(minutes=minutes)


@pytest.mark.parametrize("status", [JobStatus.QUEUED, JobStatus.RUNNING])
async def test_an_active_job_is_reported_stuck_only_after_the_threshold(
    env: Env, status: JobStatus
) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        _set_job(env, job_id, status=status)
        reads = {
            "processing": f"/api/packages/{pid}/processing",
            "job": f"/api/packages/{pid}/jobs/{job_id}",
        }
        threshold = env.settings.stuck_job_minutes
        assert threshold == 15
        for path in reads.values():
            _age(env, job_id, threshold - 1)
            assert (await c.get(path)).json()["no_progress_minutes"] is None
            _age(env, job_id, threshold + 1)
            assert (await c.get(path)).json()["no_progress_minutes"] == threshold + 1


async def test_finished_or_unstamped_jobs_are_never_reported_stuck(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = (await _start(c, pid)).json()["job_id"]
        path = f"/api/packages/{pid}/processing"
        env.jobs.items[job_id]._modified_at = None
        assert (await c.get(path)).json()["no_progress_minutes"] is None
        for status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED):
            _set_job(env, job_id, status=status)
            _age(env, job_id, 600)
            assert (await c.get(path)).json()["no_progress_minutes"] is None


async def test_a_stuck_running_job_can_be_retried_but_a_busy_one_cannot(env: Env) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        first = (await _start(c, pid)).json()["job_id"]
        _set_job(env, first, status=JobStatus.RUNNING, completed_steps=["indexing"])
        _age(env, first, 5)
        assert (await c.post(f"/api/packages/{pid}/jobs/{first}/retry")).status_code == 409

        _age(env, first, 30)
        r = await c.post(f"/api/packages/{pid}/jobs/{first}/retry")
        assert r.status_code == 202
        second = r.json()["job_id"]
        assert second != first
        assert r.json()["attempt"] == 2 and r.json()["no_progress_minutes"] is None
        assert env.jobs.items[second].completed_steps == ["indexing"]
        assert env.packages.items[pid][0].processing_job_id == second
        assert env.queue.messages[-1] == JobMessage(job_id=second, package_id=pid)
        assert (await c.post(f"/api/packages/{pid}/jobs/{first}/retry")).status_code == 409


async def test_a_stuck_queued_job_gets_a_new_attempt_and_a_fresh_one_is_only_resent(
    env: Env,
) -> None:
    async with env.client() as c:
        pid = await _prepared_package(env, c)
        first = (await _start(c, pid)).json()["job_id"]
        _age(env, first, 2)
        resent = await c.post(f"/api/packages/{pid}/jobs/{first}/retry")
        assert resent.json()["job_id"] == first and len(env.jobs.items) == 1

        _age(env, first, 20)
        again = await c.post(f"/api/packages/{pid}/jobs/{first}/retry")
        assert again.status_code == 202 and again.json()["job_id"] != first
        assert len(env.jobs.items) == 2


async def test_a_stuck_preparation_is_requested_again_under_a_new_job(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        await c.put(f"/api/packages/{pid}/uploads?filename=rfq.zip", content=b"PK" * 10)
        first = (await c.post(f"/api/packages/{pid}/prepare")).json()["job_id"]

        _age(env, first, 3)
        same = await c.post(f"/api/packages/{pid}/prepare")
        assert same.json()["job_id"] == first
        job = (await c.get(f"/api/packages/{pid}/jobs/{first}")).json()
        assert job["no_progress_minutes"] is None

        _age(env, first, 25)
        assert (await c.get(f"/api/packages/{pid}/jobs/{first}")).json()[
            "no_progress_minutes"
        ] == 25
        again = await c.post(f"/api/packages/{pid}/prepare")
        assert again.status_code == 202
        second = again.json()["job_id"]
        assert second != first and env.jobs.items[second].status is JobStatus.QUEUED
        package = env.packages.items[pid][0]
        assert (package.preparation_status, package.preparation_job_id) == ("requested", second)
        assert env.queue.messages[-1] == JobMessage(job_id=second, package_id=pid)


class RawJobs:
    """A Cosmos jobs container holding raw documents, for the web app's real ``CosmosJobs``."""

    def __init__(self, *documents: dict[str, Any]) -> None:
        self.items = {
            d["id"]: {**d, "_etag": "1", "_ts": int(time.time()) - 3600} for d in documents
        }

    async def read_item(self, item: str, partition_key: str) -> dict[str, Any]:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        if item not in self.items:
            raise CosmosResourceNotFoundError(message="gone")  # type: ignore[no-untyped-call]
        return dict(self.items[item])

    async def create_item(self, body: dict[str, Any]) -> None:
        self.items[body["id"]] = {**body, "_etag": "1", "_ts": int(time.time())}


async def test_a_job_the_failure_handler_recorded_raw_can_be_read_and_retried(env: Env) -> None:
    from src.webapp.azure_backends import CosmosJobs

    async with env.client() as c:
        pid = await _prepared_package(env, c)
        job_id = "j-drift"
        doc, etag = env.packages.items[pid]
        doc.processing_job_id = job_id
        env.packages.items[pid] = (doc, etag + 1)
        raw = RawJobs(
            {
                **Job(job_id=job_id, package_id=pid, completed_steps=["indexing"]).model_dump(
                    mode="json"
                ),
                "id": job_id,
                "schema_version": 2,  # a version this build cannot read
                "stages": [{"key": "indexing", "label": "L", "status": "paused"}],
                "future_field": 1,
                "status": "failed",
                "errors": [{"step": "summary", "message": "Processing could not complete."}],
            }
        )
        env.app.state.deps.jobs = CosmosJobs(raw)

        shown = await c.get(f"/api/packages/{pid}/processing")
        assert shown.status_code == 200
        body = shown.json()
        assert body["status"] == "failed" and body["errors"][0]["step"] == "summary"
        assert body["completed_steps"] == ["indexing"] and body["no_progress_minutes"] is None
        assert (await c.get(f"/api/packages/{pid}/jobs/{job_id}")).status_code == 200

        retried = await c.post(f"/api/packages/{pid}/jobs/{job_id}/retry")
        assert retried.status_code == 202 and retried.json()["job_id"] != job_id
        assert retried.json()["completed_steps"] == ["indexing"]
        assert env.packages.items[pid][0].processing_job_id == retried.json()["job_id"]
        assert env.queue.messages[-1].job_id == retried.json()["job_id"]
        assert raw.items[job_id]["future_field"] == 1  # the old document is untouched


async def test_a_queued_job_with_unreadable_fields_is_shown_stuck_and_retried(env: Env) -> None:
    from src.webapp.azure_backends import CosmosJobs

    async with env.client() as c:
        pid = await _prepared_package(env, c)
        doc, etag = env.packages.items[pid]
        doc.processing_job_id = "j-old"
        env.packages.items[pid] = (doc, etag + 1)
        raw = RawJobs(
            {
                **Job(job_id="j-old", package_id=pid).model_dump(mode="json"),
                "id": "j-old",
                "schema_version": 2,
            }
        )
        env.app.state.deps.jobs = CosmosJobs(raw)
        shown = (await c.get(f"/api/packages/{pid}/processing")).json()
        assert shown["status"] == "queued" and shown["no_progress_minutes"] >= 60
        retried = await c.post(f"/api/packages/{pid}/jobs/j-old/retry")
        assert retried.status_code == 202 and retried.json()["job_id"] != "j-old"


async def test_a_requested_preparation_whose_job_already_failed_is_requested_again(
    env: Env,
) -> None:
    async with env.client() as c:
        pid = await _package(c)
        await c.put(f"/api/packages/{pid}/uploads?filename=rfq.zip", content=b"PK" * 10)
        first = (await c.post(f"/api/packages/{pid}/prepare")).json()["job_id"]
        _set_job(env, first, status=JobStatus.FAILED)  # the package update was lost
        again = await c.post(f"/api/packages/{pid}/prepare")
        second = again.json()["job_id"]
        assert again.status_code == 202 and second != first
        assert env.packages.items[pid][0].preparation_job_id == second
        assert env.queue.messages[-1] == JobMessage(job_id=second, package_id=pid)
