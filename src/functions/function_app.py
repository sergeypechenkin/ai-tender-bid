"""Synthetic INF-04 host acceptance only; not a tender-processing pipeline."""

from collections.abc import Generator

import azure.durable_functions as df  # type: ignore[import-untyped]
import azure.functions as func
from azure.identity import ManagedIdentityCredential

from src.functions.worker import (
    DurableClient,
    OrchestrationContext,
    hello_activity,
    hello_orchestration,
    start_hello,
)
from src.shared.config import get_settings
from src.shared.safe_logging import configure_logging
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
    await start_hello(message.get_body(), client)


@app.orchestration_trigger(context_name="context")
def infra_hello_orchestrator(
    context: OrchestrationContext,
) -> Generator[object, object, dict[str, str]]:
    return (yield from hello_orchestration(context))


@app.activity_trigger(input_name="payload")
def infra_hello_activity(payload: dict[str, str]) -> dict[str, str]:
    return hello_activity(payload)
