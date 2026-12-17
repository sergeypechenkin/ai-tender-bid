"""Human-run ORC-01 acceptance: a synthetic package through the deployed dev API and worker.

Never deploys code, changes settings or permissions, injects queue messages or enables the worker's
starter; it only uses the web API as a signed-in test user (Azure CLI Entra credentials) and a
package assembled in memory from the repository's synthetic fixtures. Marked ``integration``,
deselected by default and gated by ``ORC01_LIVE=1`` plus ``ORC01_ENVIRONMENT=dev``. The deployed
worker must include this code and have the ``package_job_starter`` enabled by an authorised human
(see the worker runbook, "Runnable ORC-01 acceptance"):

    ORC01_LIVE=1 ORC01_ENVIRONMENT=dev ORC01_API_URL=https://<dev web app host> \
    ORC01_API_SCOPE=api://<audience>/.default \
    pytest -m integration tests/integration/test_pipeline_live.py

It checks the acceptance criteria that the API can show: every output exists and opens, the Job
record is complete (all steps, timings, token usage, cost estimate, no errors), every ``extracted``
value in the filled workbook carries a verified quote and location, and a repeated start creates
neither a second run nor additional outputs. Replay and duplicate-delivery safety of the individual
activities is covered by the offline unit tests; it is not forced here.
"""

from __future__ import annotations

import io
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from azure.identity.aio import AzureCliCredential
from docx import Document
from openpyxl import load_workbook

from src.functions.steps import STEPS
from src.shared.schemas import Job, JobStatus, Status
from tests.integration.test_preparation_live import (
    ClientFactory,
    RecordEvidence,
    _create_package,
    _expect,
    _get_package,
    _start,
    _upload,
    _wait_for_job,
    synthetic_archive,
)

pytestmark = pytest.mark.integration
SOURCES_SHEET = "Sources & Issues"
EXPECTED_KINDS = {"filled_template", "draft_answers", "summary_report"}


@pytest.fixture
async def live_client_factory() -> AsyncIterator[ClientFactory]:
    if os.environ.get("ORC01_LIVE") != "1" or os.environ.get("ORC01_ENVIRONMENT") != "dev":
        pytest.skip("Set ORC01_LIVE=1 and ORC01_ENVIRONMENT=dev only for approved dev acceptance")
    url, scope = os.environ.get("ORC01_API_URL", ""), os.environ.get("ORC01_API_SCOPE", "")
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
        pytest.fail("ORC01_API_URL must be an HTTPS origin without credentials or a path")
    if not scope.endswith("/.default") or any(char.isspace() for char in scope):
        pytest.fail("ORC01_API_SCOPE must be the API application scope ending /.default")
    base_url = str(origin).rstrip("/")
    async with AzureCliCredential() as credential:

        @asynccontextmanager
        async def connect() -> AsyncIterator[httpx.AsyncClient]:
            token = await credential.get_token(scope)
            async with httpx.AsyncClient(
                base_url=base_url,
                headers={"Authorization": f"Bearer {token.token}"},
                timeout=30,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                yield client

        yield connect


def _check_filled_workbook(data: bytes) -> int:
    """Every ``extracted`` row of the sources sheet needs a verified quote and a location."""
    workbook = load_workbook(io.BytesIO(data))
    assert SOURCES_SHEET in workbook.sheetnames
    rows = list(workbook[SOURCES_SHEET].iter_rows(values_only=True))
    header_at = next(n for n, row in enumerate(rows) if row and "Status" in row)
    columns = {name: i for i, name in enumerate(rows[header_at]) if name}
    allowed = {status.value for status in Status}
    extracted = 0
    for row in rows[header_at + 1 :]:
        status = row[columns["Status"]]
        if status not in allowed:
            continue  # the legend and blank rows
        if status == Status.EXTRACTED.value:
            extracted += 1
            assert row[columns["Quote verified"]] is True and row[columns["Quote"]]
            assert row[columns["Source document"]]
            assert row[columns["Page"]] is not None or row[columns["Locator"]]
    return extracted


async def accept_processing(connect: ClientFactory, record: RecordEvidence) -> None:
    async with connect() as client:
        package_id = await _create_package(client, record)
        await _upload(client, package_id, "synthetic.zip", synthetic_archive())
        preparation_id = await _start(client, package_id, record)
        await _wait_for_job(client, package_id, preparation_id, JobStatus.SUCCEEDED)
        files = {file.name: file for file in (await _get_package(client, package_id)).files}
        for name in ("form.docx", "quote.xlsx"):
            role = {"role": "template_to_fill"}
            _expect(
                await client.put(
                    f"/api/packages/{package_id}/files/{files[name].id}/role", json=role
                ),
                200,
            )
        _expect(await client.get(f"/api/packages/{package_id}/processing"), 404)
        started = await client.post(f"/api/packages/{package_id}/start")
        _expect(started, 202)
        job_id = str(started.json()["job_id"])
        record("job_id", job_id)

    # A new authenticated connection must recover the run without the starting session.
    async with connect() as client:
        job: Job = await _wait_for_job(client, package_id, job_id, JobStatus.SUCCEEDED)
        assert job.progress_percent == 100 and job.current_step is None and not job.errors
        assert job.completed_steps == list(STEPS) and set(job.timings) == set(STEPS)
        assert job.token_usage and sum(u.input_tokens for u in job.token_usage) > 0
        assert job.cost_estimate is not None and job.cost_estimate > 0
        record("input_tokens", sum(u.input_tokens for u in job.token_usage))
        record("output_tokens", sum(u.output_tokens for u in job.token_usage))
        record("cost_estimate", job.cost_estimate)

        listed = await client.get(f"/api/packages/{package_id}/outputs")
        _expect(listed, 200)
        outputs = listed.json()
        assert {o["kind"] for o in outputs} == EXPECTED_KINDS and len(outputs) == 3
        assert len({o["id"] for o in outputs}) == len(outputs)
        record("output_count", len(outputs))
        for output in outputs:
            download = await client.get(f"/api/packages/{package_id}/outputs/{output['id']}")
            _expect(download, 200)
            assert download.headers["content-disposition"].startswith("attachment")
            assert download.content and len(download.content) == output["size_bytes"]
            if output["kind"] == "filled_template":
                record("extracted_values", _check_filled_workbook(download.content))
            else:
                assert Document(io.BytesIO(download.content)).paragraphs

        # Starting again must neither run again nor add outputs.
        _expect(await client.post(f"/api/packages/{package_id}/start"), 409)
        again = await client.get(f"/api/packages/{package_id}/outputs")
        assert [o["id"] for o in again.json()] == [o["id"] for o in outputs]
        assert await _wait_for_job(client, package_id, job_id, JobStatus.SUCCEEDED) == job
        _expect(await client.delete(f"/api/packages/{package_id}"), 202)


async def test_live_processing_produces_all_outputs_and_a_complete_job(
    live_client_factory: ClientFactory, record_property: RecordEvidence
) -> None:
    await accept_processing(live_client_factory, record_property)
