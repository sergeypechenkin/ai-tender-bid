"""Human-run WEB-03 acceptance of the job and output API against an approved public dev API.

Uses a test user's Azure CLI Entra credentials and only synthetic uploads. It never deploys or
enables anything. Marked ``integration``, deselected by default and gated by ``WEB03_LIVE=1``:

    WEB03_LIVE=1 WEB03_API_URL=https://<dev web app host> \
    WEB03_API_SCOPE=api://<audience>/.default \
    pytest -m integration tests/integration/test_processing_live.py

The Durable pipeline (ORC-01) is not enabled where this test is run: it expects the started Job to
stay ``queued`` (the worker's ``package_job_starter`` disabled, as in WEB-03 acceptance). With the
pipeline enabled the Job may finish before the cancel request and the test fails by design; use
``test_pipeline_live.py`` for that case. It
checks the handoff, status, repeat-safety, cancel request, role lock, outputs and deletion, and the
under-2-second target for non-transfer routes. It does not check processing results.
"""

from __future__ import annotations

import asyncio
import os
import statistics
import time
from collections.abc import AsyncIterator

import httpx
import pytest
from azure.identity.aio import AzureCliCredential

from src.shared.schemas import JobStatus, PreparedPackage
from src.webapp.models import JobView
from tests.integration.test_preparation_live import (
    POLL_INTERVAL_SECONDS,
    PREPARATION_TIMEOUT_SECONDS,
    _create_package,
    _expect,
    _upload,
)

pytestmark = pytest.mark.integration
REPEATS = 20


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    if os.environ.get("WEB03_LIVE") != "1":
        pytest.skip("Set WEB03_LIVE=1 only for explicitly approved human-run dev acceptance")
    url, scope = os.environ.get("WEB03_API_URL", ""), os.environ.get("WEB03_API_SCOPE", "")
    origin = httpx.URL(url)
    # Validate before acquiring a token so it can never be sent over plaintext or elsewhere.
    if (
        origin.scheme != "https"
        or not origin.host
        or origin.userinfo
        or origin.path != "/"
        or origin.query
        or origin.fragment
    ):
        pytest.fail("WEB03_API_URL must be an HTTPS origin without credentials or a path")
    if not scope.endswith("/.default") or any(char.isspace() for char in scope):
        pytest.fail("WEB03_API_SCOPE must be the API application scope ending /.default")
    url = str(origin).rstrip("/")
    async with AzureCliCredential() as credential:
        token = await credential.get_token(scope)
        async with httpx.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {token.token}"},
            timeout=30,
            follow_redirects=False,
            trust_env=False,
        ) as http:
            yield http


async def _prepared_package(http: httpx.AsyncClient) -> str:
    package_id = await _create_package(http, lambda *_: None)
    await _upload(http, package_id, "source.txt", b"Document No: SYN-300\nDatasheet")
    _expect(await http.post(f"/api/packages/{package_id}/prepare"), 202)
    deadline = time.monotonic() + PREPARATION_TIMEOUT_SECONDS
    while True:
        package = PreparedPackage.model_validate(
            (await http.get(f"/api/packages/{package_id}")).json()
        )
        if package.preparation_status == "prepared":
            return package_id
        assert package.preparation_status != "failed" and time.monotonic() < deadline
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def test_live_start_status_cancel_outputs_and_delete(client: httpx.AsyncClient) -> None:
    package_id = await _prepared_package(client)
    base = f"/api/packages/{package_id}"
    _expect(await client.get(f"{base}/processing"), 404)

    started = await client.post(f"{base}/start")
    _expect(started, 202)
    job_id = started.json()["job_id"]
    again = await client.post(f"{base}/start")
    _expect(again, 202)
    assert again.json()["job_id"] == job_id  # a repeat re-sends the same job, never a second run

    job = JobView.model_validate((await client.get(f"{base}/processing")).json())
    assert job.job_id == job_id and job.status in {JobStatus.QUEUED, JobStatus.RUNNING}
    _expect(await client.get(f"{base}/outputs"), 200)
    assert (await client.get(f"{base}/outputs")).json() == []  # nothing before a succeeded run

    file_id = (await client.get(base)).json()["files"][0]["id"]
    _expect(await client.put(f"{base}/files/{file_id}/role", json={"role": "source"}), 409)
    source = await client.get(f"{base}/files/{file_id}/content")
    _expect(source, 200)
    assert source.headers["content-disposition"].startswith("attachment")

    cancelled = await client.post(f"{base}/jobs/{job_id}/cancel")
    _expect(cancelled, 202)
    assert cancelled.json()["cancel_requested"] is True

    durations: list[float] = []
    for _ in range(REPEATS):
        for path in (f"{base}/processing", f"{base}/outputs", f"{base}/jobs/{job_id}"):
            started_at = time.perf_counter()
            _expect(await client.get(path), 200)
            durations.append(time.perf_counter() - started_at)
    assert statistics.quantiles(durations, n=20)[-1] < 2.0

    _expect(await client.delete(base), 202)
    _expect(await client.post(f"{base}/jobs/{job_id}/retry"), 409)
