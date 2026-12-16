"""Exercise the human-run live scenario offline, without tokens or Azure service calls."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from src.functions.preparation import fail_preparation
from src.shared.schemas import Job, JobStatus
from tests.integration import test_preparation_live as acceptance
from tests.unit.test_preparation import Backend, Blobs, Store, run_preparation
from tests.unit.test_webapp_api import Env

VALID_ENVIRONMENT = {
    "ORC03_LIVE": "1",
    "ORC03_ENVIRONMENT": "dev",
    "ORC03_API_URL": "https://synthetic.invalid",
    "ORC03_API_SCOPE": "api://synthetic/.default",
}


def test_approved_dev_configuration_preserves_the_api_scope() -> None:
    config = acceptance.LiveConfig.from_environment(
        {**VALID_ENVIRONMENT, "ORC03_API_URL": "https://synthetic.invalid/"}
    )
    assert config.api_url == "https://synthetic.invalid"
    assert config.scope == VALID_ENVIRONMENT["ORC03_API_SCOPE"]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ORC03_LIVE", ""),
        ("ORC03_ENVIRONMENT", ""),
        ("ORC03_ENVIRONMENT", "demo"),
        ("ORC03_API_URL", ""),
        ("ORC03_API_URL", "http://synthetic.invalid"),
        ("ORC03_API_URL", "https://user:password@synthetic.invalid"),
        ("ORC03_API_URL", "https://synthetic.invalid?sig=synthetic"),
        ("ORC03_API_URL", "https://synthetic.invalid#fragment"),
        ("ORC03_API_URL", "https://synthetic.invalid/api"),
        ("ORC03_API_SCOPE", ""),
        ("ORC03_API_SCOPE", "/.default"),
        ("ORC03_API_SCOPE", "api://synthetic/.default api://other/.default"),
    ],
)
def test_live_configuration_fails_closed(name: str, value: str) -> None:
    with pytest.raises(ValueError):
        acceptance.LiveConfig.from_environment({**VALID_ENVIRONMENT, name: value})


@pytest.mark.parametrize(
    ("scenario", "job_count"),
    [(acceptance.accept_preparation, 1), (acceptance.accept_failure_retry, 2)],
)
async def test_live_scenarios_against_fake_backed_api(
    scenario: Callable[[acceptance.ClientFactory, acceptance.RecordEvidence], Awaitable[None]],
    job_count: int,
) -> None:
    env, blobs, store = Env(), Blobs(), Store()
    env.app.state.deps.blobs = blobs
    backend = Backend(env, blobs)
    connections = 0
    evidence: list[tuple[str, object]] = []

    @asynccontextmanager
    async def connect() -> AsyncIterator[httpx.AsyncClient]:
        nonlocal connections
        connections += 1
        for message in list(env.queue.messages):
            if env.jobs.items[message.job_id].status == JobStatus.QUEUED:
                try:
                    await run_preparation(message, backend, store)
                except RuntimeError as error:
                    assert str(error) == "Normalisation failed"
                    await fail_preparation(message, backend)
        async with env.client() as client:
            yield client

    await scenario(connect, lambda name, value: evidence.append((name, value)))
    assert connections == 3
    assert len(env.jobs.items) == job_count
    assert sum(job.status == JobStatus.SUCCEEDED for job in env.jobs.items.values()) == 1
    assert any(name == "package_id" for name, _ in evidence)


@pytest.mark.parametrize("terminal", [JobStatus.FAILED, JobStatus.CANCELLED])
async def test_polling_rejects_unexpected_terminal_state(terminal: JobStatus) -> None:
    job = Job(job_id="j1", package_id="p1", status=terminal)
    async with httpx.AsyncClient(
        base_url="https://synthetic.invalid",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=job.model_dump())),
    ) as client:
        with pytest.raises(AssertionError, match=f"terminal status {terminal}"):
            await acceptance._wait_for_job(client, "p1", "j1", JobStatus.SUCCEEDED)


async def test_polling_has_bounded_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acceptance, "PREPARATION_TIMEOUT_SECONDS", 0)
    job = Job(job_id="j1", package_id="p1")
    async with httpx.AsyncClient(
        base_url="https://synthetic.invalid",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=job.model_dump())),
    ) as client:
        with pytest.raises(AssertionError, match="Package p1, job j1: preparation timed out"):
            await acceptance._wait_for_job(client, "p1", "j1", JobStatus.SUCCEEDED)


async def test_polling_preserves_request_errors_without_logging_response_content() -> None:
    async with httpx.AsyncClient(
        base_url="https://synthetic.invalid",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(403, text="synthetic response not to log")
        ),
    ) as client:
        with pytest.raises(AssertionError, match="API returned HTTP 403") as error:
            await acceptance._wait_for_job(client, "p1", "j1", JobStatus.SUCCEEDED)
        assert "synthetic response not to log" not in str(error.value)


async def test_polling_reads_progress_until_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("tests.integration.test_preparation_live.asyncio.sleep", sleep)
    jobs = iter(
        [
            Job(job_id="j1", package_id="p1"),
            Job(job_id="j1", package_id="p1", status=JobStatus.RUNNING, progress_percent=30),
            Job(job_id="j1", package_id="p1", status=JobStatus.SUCCEEDED, progress_percent=100),
        ]
    )
    async with httpx.AsyncClient(
        base_url="https://synthetic.invalid",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=next(jobs).model_dump())),
    ) as client:
        result = await acceptance._wait_for_job(client, "p1", "j1", JobStatus.SUCCEEDED)
    assert result.progress_percent == 100
    assert sleep.await_count == 2
