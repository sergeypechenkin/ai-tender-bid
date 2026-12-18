"""Human-run ORC-03 acceptance through the deployed dev API; never deploys or enables triggers."""

from __future__ import annotations

import asyncio
import io
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from azure.identity.aio import AzureCliCredential

from src.shared.schemas import FileRole, JobStatus, PreparedPackage
from src.webapp.models import JobView

pytestmark = pytest.mark.integration

ClientFactory = Callable[[], AbstractAsyncContextManager[httpx.AsyncClient]]
RecordEvidence = Callable[[str, object], None]
POLL_INTERVAL_SECONDS = 3
PREPARATION_TIMEOUT_SECONDS = 1200
REQUEST_TIMEOUT_SECONDS = 30
FIXTURES = Path(__file__).parents[1] / "fixtures"
SUPPORTED_NAMES = {
    "datasheet_rev_A.txt",
    "datasheet_rev_B.txt",
    "duplicate.txt",
    "form.docx",
    "quote.xlsx",
    "scan.pdf",
}


@dataclass(frozen=True)
class LiveConfig:
    api_url: str
    scope: str

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> LiveConfig:
        if environment.get("ORC03_LIVE") != "1" or environment.get("ORC03_ENVIRONMENT") != "dev":
            raise ValueError("Acceptance requires ORC03_LIVE=1 and ORC03_ENVIRONMENT=dev")
        try:
            url = httpx.URL(environment.get("ORC03_API_URL", ""))
        except httpx.InvalidURL:
            raise ValueError("ORC03_API_URL must be an HTTPS origin without credentials") from None
        if (
            url.scheme != "https"
            or not url.host
            or url.userinfo
            or url.path != "/"
            or url.query
            or url.fragment
        ):
            raise ValueError("ORC03_API_URL must be an HTTPS origin without credentials")
        scope = environment.get("ORC03_API_SCOPE", "")
        if (
            not scope.endswith("/.default")
            or not scope.removesuffix("/.default")
            or any(char.isspace() for char in scope)
        ):
            raise ValueError("ORC03_API_SCOPE must be the API application scope ending /.default")
        return cls(str(url).rstrip("/"), scope)


@pytest.fixture
async def live_client_factory() -> AsyncIterator[ClientFactory]:
    if os.environ.get("ORC03_LIVE") != "1":
        pytest.skip("Set ORC03_LIVE=1 only for explicitly approved human-run dev acceptance")
    config = LiveConfig.from_environment(os.environ)
    async with AzureCliCredential() as credential:

        @asynccontextmanager
        async def connect() -> AsyncIterator[httpx.AsyncClient]:
            token = await credential.get_token(config.scope)
            async with httpx.AsyncClient(
                base_url=config.api_url,
                headers={"Authorization": f"Bearer {token.token}"},
                timeout=REQUEST_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                yield client

        yield connect


def synthetic_archive() -> bytes:
    output = io.BytesIO()
    revision_a = b"Document No: SYN-100\nRevision: A\nDatasheet"
    with ZipFile(output, "w") as archive:
        archive.writestr("datasheet_rev_A.txt", revision_a)
        archive.writestr("datasheet_rev_B.txt", b"Document No: SYN-100\nRevision: B\nDatasheet")
        archive.writestr("duplicate.txt", revision_a)
        archive.write(FIXTURES / "package_b_docx_form" / "template" / "bid_form.docx", "form.docx")
        archive.write(
            FIXTURES / "package_a_xlsx_quote" / "template" / "quote_template.xlsx", "quote.xlsx"
        )
        archive.write(
            FIXTURES / "package_a_xlsx_quote" / "sources" / "datasheet_addendum_scan.pdf",
            "scan.pdf",
        )
        archive.writestr("unsupported.bin", b"synthetic unsupported content")
    return output.getvalue()


def _expect(response: httpx.Response, status: int) -> None:
    if response.status_code != status:
        raise AssertionError(f"API returned HTTP {response.status_code}; expected HTTP {status}")


async def _create_package(client: httpx.AsyncClient, record: RecordEvidence) -> str:
    response = await client.post("/api/packages", json={"name": "Synthetic preparation acceptance"})
    _expect(response, 201)
    package = PreparedPackage.model_validate(response.json())
    record("package_id", package.id)
    assert package.preparation_status == "none"
    return package.id


async def _upload(client: httpx.AsyncClient, package_id: str, name: str, data: bytes) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for offset in range(0, len(data), 65536):
            yield data[offset : offset + 65536]

    response = await client.put(
        f"/api/packages/{package_id}/uploads",
        params={"filename": name},
        headers={"Content-Type": "application/octet-stream"},
        content=chunks(),
    )
    _expect(response, 201)


async def _start(client: httpx.AsyncClient, package_id: str, record: RecordEvidence) -> str:
    response = await client.post(f"/api/packages/{package_id}/prepare")
    _expect(response, 202)
    body = response.json()
    assert body["package_id"] == package_id and body["status"] == "queued"
    job_id = str(body["job_id"])
    record("job_id", job_id)
    return job_id


async def _wait_for_job(
    client: httpx.AsyncClient, package_id: str, job_id: str, expected: JobStatus
) -> JobView:
    deadline = time.monotonic() + PREPARATION_TIMEOUT_SECONDS
    previous_progress = 0
    while True:
        response = await client.get(f"/api/packages/{package_id}/jobs/{job_id}")
        _expect(response, 200)
        job = JobView.model_validate(response.json())
        assert job.package_id == package_id and job.job_id == job_id
        assert job.progress_percent >= previous_progress
        previous_progress = job.progress_percent
        if job.status in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}:
            if job.status != expected:
                raise AssertionError(
                    f"Package {package_id}, job {job_id}: terminal status {job.status}; "
                    f"expected {expected}"
                )
            return job
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"Package {package_id}, job {job_id}: preparation timed out; "
                f"last status {job.status}, progress {job.progress_percent}"
            )
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def _get_package(client: httpx.AsyncClient, package_id: str) -> PreparedPackage:
    response = await client.get(f"/api/packages/{package_id}")
    _expect(response, 200)
    return PreparedPackage.model_validate(response.json())


async def accept_preparation(connect: ClientFactory, record: RecordEvidence) -> None:
    async with connect() as client:
        package_id = await _create_package(client, record)
        await _upload(client, package_id, "synthetic.zip", synthetic_archive())
        response = await client.put(
            f"/api/packages/{package_id}/files/not-prepared/role",
            json={"role": "template_to_fill"},
        )
        _expect(response, 409)
        job_id = await _start(client, package_id, record)

    # A new authenticated connection must recover state without keeping the upload session alive.
    async with connect() as client:
        job = await _wait_for_job(client, package_id, job_id, JobStatus.SUCCEEDED)
        assert job.progress_percent == 100 and not job.errors
        assert set(job.completed_steps) == {"normalisation", "extraction", "classification"}
        assert set(job.timings) == {"normalisation", "extraction", "classification"}
        package = await _get_package(client, package_id)
        assert package.preparation_status == "prepared"
        assert package.preparation_job_id == job_id
        assert {file.name for file in package.files} == SUPPORTED_NAMES
        assert len(package.files) == len(SUPPORTED_NAMES)
        assert all(file.role == FileRole.SOURCE for file in package.files)
        assert [issue.code for issue in package.preparation_issues] == ["unsupported_type"]
        files = {file.name: file for file in package.files}
        assert files["duplicate.txt"].duplicate_of == files["datasheet_rev_A.txt"].id
        assert files["duplicate.txt"].sha256 == files["datasheet_rev_A.txt"].sha256
        for name, revision in (("datasheet_rev_A.txt", "A"), ("datasheet_rev_B.txt", "B")):
            file = files[name]
            assert file.document_number == "SYN-100" and file.revision == revision
            assert file.doc_type == "datasheet" and file.revision_flags == ["conflicting"]

        for name in ("form.docx", "quote.xlsx"):
            path = f"/api/packages/{package_id}/files/{files[name].id}/role"
            for _ in range(2):
                _expect(await client.put(path, json={"role": "template_to_fill"}), 200)
        _expect(
            await client.put(
                f"/api/packages/{package_id}/files/{files['scan.pdf'].id}/role",
                json={"role": "template_to_fill"},
            ),
            422,
        )
        _expect(await client.post(f"/api/packages/{package_id}/prepare"), 409)

    async with connect() as client:
        returned = await _get_package(client, package_id)
        assert returned.preparation_job_id == job_id
        assert [file.model_dump(exclude={"role"}) for file in returned.files] == [
            file.model_dump(exclude={"role"}) for file in package.files
        ]
        assert {file.name for file in returned.files if file.role == FileRole.TEMPLATE_TO_FILL} == {
            "form.docx",
            "quote.xlsx",
        }
        unchanged = await _wait_for_job(client, package_id, job_id, JobStatus.SUCCEEDED)
        assert unchanged == job
        record("file_count", len(returned.files))
        record("input_tokens", sum(usage.input_tokens for usage in job.token_usage))
        record("output_tokens", sum(usage.output_tokens for usage in job.token_usage))


async def accept_failure_retry(connect: ClientFactory, record: RecordEvidence) -> None:
    async with connect() as client:
        package_id = await _create_package(client, record)
        await _upload(client, package_id, "unsupported.zip", _unsupported_archive())
        failed_id = await _start(client, package_id, record)
        record("failed_job_id", failed_id)
    async with connect() as client:
        failed = await _wait_for_job(client, package_id, failed_id, JobStatus.FAILED)
        assert failed.errors
        assert (await _get_package(client, package_id)).preparation_status == "failed"
        await _upload(client, package_id, "source.txt", b"Document No: SYN-200\nDatasheet")
        retry_id = await _start(client, package_id, record)
        record("retry_job_id", retry_id)
        assert retry_id != failed_id
    async with connect() as client:
        await _wait_for_job(client, package_id, retry_id, JobStatus.SUCCEEDED)
        package = await _get_package(client, package_id)
        assert package.preparation_status == "prepared" and package.preparation_job_id == retry_id
        assert [file.name for file in package.files] == ["source.txt"]
        assert [issue.code for issue in package.preparation_issues] == ["unsupported_type"]
        original = await _wait_for_job(client, package_id, failed_id, JobStatus.FAILED)
        assert original == failed


def _unsupported_archive() -> bytes:
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("unsupported.bin", b"synthetic unsupported content")
    return output.getvalue()


async def test_live_zip_preparation_and_roles(
    live_client_factory: ClientFactory, record_property: RecordEvidence
) -> None:
    await accept_preparation(live_client_factory, record_property)


async def test_live_failed_preparation_can_be_retried(
    live_client_factory: ClientFactory, record_property: RecordEvidence
) -> None:
    await accept_failure_retry(live_client_factory, record_property)
