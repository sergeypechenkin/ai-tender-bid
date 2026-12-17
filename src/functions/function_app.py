"""Disabled-by-default preparation worker; deployment acceptance remains outstanding."""

from collections.abc import Generator
from math import isfinite

import azure.durable_functions as df  # type: ignore[import-untyped]
import azure.functions as func
from azure.identity import ManagedIdentityCredential

from src.functions.retention import OrchestrationHistory
from src.functions.worker import (
    DurableClient,
    OrchestrationContext,
    hello_activity,
    hello_orchestration,
    preparation_orchestration,
    start_preparation,
)
from src.shared.config import get_settings
from src.shared.safe_logging import configure_logging
from src.shared.schemas import JobMessage
from src.shared.telemetry import configure_telemetry

configure_logging()
settings = get_settings()
configure_telemetry(
    settings,
    credential=ManagedIdentityCredential(client_id=settings.managed_identity_client_id),
)

app = df.DFApp()


@app.queue_trigger(arg_name="message", queue_name=settings.job_queue, connection="PackageJobs")
@app.durable_client_input(client_name="client")
async def package_job_starter(message: func.QueueMessage, client: DurableClient) -> None:
    from azure.cosmos.exceptions import CosmosResourceNotFoundError

    from src.functions.preparation_backends import PreparationBackends

    async with PreparationBackends(settings) as backend:
        try:
            job_id = JobMessage.model_validate_json(message.get_body()).job_id
        except ValueError:
            job_id = None  # start_preparation rejects the malformed message

        async def package_available(package_id: str) -> bool:
            try:
                package = await backend.get_package(package_id)
            except CosmosResourceNotFoundError:
                return False
            # Processing jobs share this queue and are not preparation runs. There is no consumer
            # for them until the pipeline (ORC-01); they are dropped here and re-sent by the user.
            return package.deletion_requested_at is None and package.preparation_job_id == job_id

        await start_preparation(message.get_body(), client, package_available)


@app.orchestration_trigger(context_name="context")
def preparation_orchestrator(context: OrchestrationContext) -> Generator[object, object, None]:
    return (yield from preparation_orchestration(context))


@app.activity_trigger(input_name="payload")
async def normalise_activity(payload: object) -> list[str]:
    from src.functions.preparation import normalise
    from src.functions.preparation_backends import PreparationBackends
    from src.functions.worker import _message

    async with PreparationBackends(settings) as backend:
        await backend.initialize_storage()
        return await normalise(_message(payload), backend, backend.store, settings)


@app.activity_trigger(input_name="payload")
async def extract_activity(payload: object) -> dict[str, int | float]:
    from src.functions.preparation import extract
    from src.functions.preparation_backends import PreparationBackends
    from src.functions.worker import _ID, _message

    if not isinstance(payload, dict) or set(payload) != {"package_id", "job_id", "file_id"}:
        raise ValueError("Invalid ID-only worker message")
    file_id = payload["file_id"]
    if not isinstance(file_id, str) or not _ID.fullmatch(file_id):
        raise ValueError("Invalid ID-only worker message")
    message = _message({key: payload[key] for key in ("package_id", "job_id")})
    async with PreparationBackends(settings) as backend:
        await backend.initialize_storage()
        await backend.initialize_extraction()
        usage = await extract(
            message, file_id, backend, backend.store, backend.layout, backend.vision, settings
        )
        return {
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
            "duration_seconds": usage["duration_seconds"],
        }


@app.activity_trigger(input_name="payload")
async def classify_activity(payload: object) -> None:
    from src.functions.preparation import classify
    from src.functions.preparation_backends import PreparationBackends
    from src.functions.worker import _message

    if not isinstance(payload, dict) or set(payload) != {
        "package_id",
        "job_id",
        "input_tokens",
        "output_tokens",
        "extraction_seconds",
    }:
        raise ValueError("Invalid preparation summary")
    input_tokens, output_tokens = payload["input_tokens"], payload["output_tokens"]
    extraction_seconds = payload["extraction_seconds"]
    if (
        any(type(value) is not int or value < 0 for value in (input_tokens, output_tokens))
        or type(extraction_seconds) not in (int, float)
        or not isfinite(extraction_seconds)
        or extraction_seconds < 0
    ):
        raise ValueError("Invalid preparation summary")
    message = _message({key: payload[key] for key in ("package_id", "job_id")})
    async with PreparationBackends(settings) as backend:
        await backend.initialize_storage()
        await classify(
            message,
            backend,
            backend.store,
            settings,
            input_tokens,
            output_tokens,
            extraction_seconds,
        )


@app.activity_trigger(input_name="payload")
async def preparation_failure_activity(payload: object) -> None:
    from src.functions.preparation import fail_preparation
    from src.functions.preparation_backends import PreparationBackends
    from src.functions.worker import _message

    async with PreparationBackends(settings) as backend:
        await backend.initialize_storage()
        await fail_preparation(_message(payload), backend, backend.store)


@app.timer_trigger(arg_name="timer", schedule=settings.cleanup_schedule, run_on_startup=False)
@app.durable_client_input(client_name="client")
async def package_cleanup(timer: func.TimerRequest, client: OrchestrationHistory) -> None:
    from src.functions.retention import run_cleanup
    from src.functions.retention_backends import RetentionBackends

    async with RetentionBackends(settings) as backend:
        summary = await run_cleanup(backend, client)
    if summary.failed:
        # Fail the invocation so the failure is visible; the next sweep retries those packages.
        raise RuntimeError("Some packages could not be deleted yet")


@app.orchestration_trigger(context_name="context")
def infra_hello_orchestrator(
    context: OrchestrationContext,
) -> Generator[object, object, dict[str, str]]:
    return (yield from hello_orchestration(context))


@app.activity_trigger(input_name="payload")
def infra_hello_activity(payload: object) -> dict[str, str]:
    return hello_activity(payload)
