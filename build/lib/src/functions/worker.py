"""ID-only, side-effect-free hello scaffold. Production Job transitions belong to ORC-01."""

from __future__ import annotations

import re
from collections.abc import Generator
from typing import Protocol

from src.shared.safe_logging import get_logger
from src.shared.schemas import JobMessage

log = get_logger("worker")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\Z")


class DurableStatus(Protocol):
    @property
    def runtime_status(self) -> object | None: ...


class DurableClient(Protocol):
    async def get_status(self, instance_id: str) -> DurableStatus: ...

    async def start_new(
        self, orchestration_function_name: str, instance_id: str, client_input: object
    ) -> str: ...


class OrchestrationContext(Protocol):
    def get_input(self) -> object: ...

    def call_activity(self, name: str, input_: object) -> object: ...


def _message(payload: object) -> JobMessage:
    try:
        message = JobMessage.model_validate(payload)
        if not all(_ID.fullmatch(value) for value in (message.package_id, message.job_id)):
            raise ValueError
    except ValueError:
        # Do not put validation input or Pydantic error text into host logs or Durable history.
        raise ValueError("Invalid ID-only worker message") from None
    return message


def _ids(message: JobMessage) -> dict[str, str]:
    return {"package_id": message.package_id, "job_id": message.job_id}


async def start_hello(body: bytes, client: DurableClient) -> None:
    try:
        message = _message(JobMessage.model_validate_json(body).model_dump())
    except ValueError:
        log.error("worker.message_rejected", error_type="InvalidJobMessage")
        raise ValueError("Invalid ID-only worker message") from None
    ids = _ids(message)
    # Include terminal instances: queue redelivery must not restart a completed hello.
    status = await client.get_status(message.job_id)
    if status.runtime_status is not None:
        log.info("worker.hello_duplicate", **ids)
        return
    await client.start_new("infra_hello_orchestrator", message.job_id, ids)
    log.info("worker.hello_started", **ids)


def hello_orchestration(
    context: OrchestrationContext,
) -> Generator[object, object, dict[str, str]]:
    message = _message(context.get_input())
    yield context.call_activity("infra_hello_activity", _ids(message))
    return {**_ids(message), "status": "synthetic_hello"}


def hello_activity(payload: object) -> dict[str, str]:
    message = _message(payload)
    log.info("worker.hello_activity", **_ids(message))
    return {**_ids(message), "status": "synthetic_hello"}
