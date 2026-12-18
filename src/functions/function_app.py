"""Disabled-by-default preparation worker; deployment acceptance remains outstanding."""

from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager
from math import isfinite
from typing import TYPE_CHECKING

import azure.durable_functions as df  # type: ignore[import-untyped]
import azure.functions as func
from azure.identity import ManagedIdentityCredential

from src.functions.retention import OrchestrationHistory
from src.functions.worker import (
    DurableClient,
    OrchestrationContext,
    Route,
    delivery_route,
    hello_activity,
    hello_orchestration,
    preparation_orchestration,
    processing_orchestration,
    start_job,
)
from src.shared.config import get_settings
from src.shared.safe_logging import configure_logging
from src.shared.schemas import JobMessage
from src.shared.telemetry import configure_telemetry

if TYPE_CHECKING:
    from src.functions.processing_backends import ProcessingBackends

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

        async def route(package_id: str, job_id: str) -> Route | None:
            try:
                package = await backend.get_pointers(package_id)
            except CosmosResourceNotFoundError:
                return None
            status = None
            if job_id not in (package.preparation_job_id, package.processing_job_id):
                # A finished Job that a retry replaced is dropped; else it may be a lagging read.
                try:
                    job = await backend.get_job(JobMessage(package_id=package_id, job_id=job_id))
                    status = job.status
                except CosmosResourceNotFoundError:
                    pass
            return delivery_route(package, job_id, status)

        await start_job(message.get_body(), client, route)


@app.orchestration_trigger(context_name="context")
def preparation_orchestrator(context: OrchestrationContext) -> Generator[object, object, None]:
    return (yield from preparation_orchestration(context))


@app.orchestration_trigger(context_name="context")
def processing_orchestrator(context: OrchestrationContext) -> Generator[object, object, None]:
    return (yield from processing_orchestration(context))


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
    from src.shared.failure import failure_surfaced

    message = _message(payload)
    async with failure_surfaced(message):
        async with PreparationBackends(settings) as backend:
            store = None
            try:
                await backend.initialize_storage()
                store = backend.store
            except Exception:  # blobs only add diagnostics: the Cosmos update must not need them
                pass
            await fail_preparation(message, backend, store)


@asynccontextmanager
async def _processing_backend(
    services: bool = False, blobs_required: bool = True
) -> AsyncIterator["ProcessingBackends"]:
    """Cosmos/Blob only unless `services`: failing a Job must not need Search or Foundry.

    With `blobs_required=False` a Blob client that cannot be opened is skipped: the failure
    handler needs only Cosmos, and its Blob reads and cleanup are best effort.
    """
    from src.functions.processing_backends import ProcessingBackends

    async with ProcessingBackends(settings) as backend:
        try:
            await backend.initialize_storage()
            await backend.initialize_outputs()
        except Exception:
            if blobs_required:
                raise
        if services:
            await backend.initialize_services()
        yield backend


def _fields(payload: object, *extra: str) -> tuple[JobMessage, dict[str, object]]:
    """Validate an ID-only activity payload with exactly the named extra fields.

    Runs before any service client is opened, so a malformed payload costs no service call.
    """
    from src.functions.worker import _ID, _message

    if not isinstance(payload, dict) or set(payload) != {"package_id", "job_id", *extra}:
        raise ValueError("Invalid ID-only worker message")
    file_id, group = payload.get("file_id"), payload.get("group")
    if "file_id" in extra and (not isinstance(file_id, str) or not _ID.fullmatch(file_id)):
        raise ValueError("Invalid ID-only worker message")
    if "group" in extra and (type(group) is not int or group < 0):
        raise ValueError("Invalid ID-only worker message")
    return _message({key: payload[key] for key in ("package_id", "job_id")}), payload


def _file_id(fields: dict[str, object]) -> str:
    return str(fields["file_id"])


@app.activity_trigger(input_name="payload")
async def processing_start_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import start_processing

    message, _ = _fields(payload)
    async with _processing_backend() as backend:
        plan = await start_processing(message, backend, settings)
    return plan.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def index_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import index_source

    message, fields = _fields(payload, "file_id")
    async with _processing_backend(services=True) as backend:
        result = await index_source(message, _file_id(fields), backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def summary_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import summarise

    message, _ = _fields(payload)
    async with _processing_backend(services=True) as backend:
        result = await summarise(message, backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def extract_group_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import extract_template_group

    message, fields = _fields(payload, "file_id", "group")
    group = int(str(fields["group"]))
    async with _processing_backend(services=True) as backend:
        result = await extract_template_group(message, _file_id(fields), group, backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def suggest_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import suggest_template

    message, fields = _fields(payload, "file_id")
    async with _processing_backend(services=True) as backend:
        result = await suggest_template(message, _file_id(fields), backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def answer_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import answer_template

    message, fields = _fields(payload, "file_id")
    async with _processing_backend(services=True) as backend:
        result = await answer_template(message, _file_id(fields), backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def write_template_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import write_template

    message, fields = _fields(payload, "file_id")
    async with _processing_backend() as backend:
        result = await write_template(message, _file_id(fields), backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def write_report_activity(payload: object) -> dict[str, object]:
    from src.functions.processing import write_report

    message, _ = _fields(payload)
    async with _processing_backend() as backend:
        result = await write_report(message, backend, settings)
    return result.model_dump(mode="json")


@app.activity_trigger(input_name="payload")
async def processing_record_activity(payload: object) -> bool:
    from src.functions.processing import StepUsage, record_step

    message, fields = _fields(payload, "step", "results")
    step, results = fields["step"], fields["results"]
    if not isinstance(step, str) or not isinstance(results, list):
        raise ValueError("Invalid processing step summary")
    async with _processing_backend() as backend:
        return await record_step(
            message, step, [StepUsage.model_validate(r) for r in results], backend, settings
        )


@app.activity_trigger(input_name="payload")
async def processing_complete_activity(payload: object) -> None:
    from src.functions.processing import complete_processing

    message, _ = _fields(payload)
    async with _processing_backend() as backend:
        await complete_processing(message, backend, settings)


@app.activity_trigger(input_name="payload")
async def processing_failure_activity(payload: object) -> None:
    from src.functions.processing import fail_processing
    from src.shared.failure import failure_surfaced

    message, fields = _fields(payload, "step")
    step = fields["step"]
    if not isinstance(step, str):
        raise ValueError("Invalid processing step summary")
    async with failure_surfaced(message):
        async with _processing_backend(blobs_required=False) as backend:
            await fail_processing(message, step, backend, settings)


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


@app.timer_trigger(
    arg_name="timer", schedule=settings.catalog_refresh_schedule, run_on_startup=False
)
async def catalog_refresh(timer: func.TimerRequest) -> None:
    from src.functions.catalog_refresh import refresh_catalog

    await refresh_catalog(settings)


@app.orchestration_trigger(context_name="context")
def infra_hello_orchestrator(
    context: OrchestrationContext,
) -> Generator[object, object, dict[str, str]]:
    return (yield from hello_orchestration(context))


@app.activity_trigger(input_name="payload")
def infra_hello_activity(payload: object) -> dict[str, str]:
    return hello_activity(payload)
