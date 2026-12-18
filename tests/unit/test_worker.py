"""Offline tests of the synthetic worker boundary, not Azure acceptance."""

from __future__ import annotations

import inspect
import json
import runpy
import subprocess
import sys
import typing
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from azure.durable_functions.models.DurableOrchestrationStatus import (  # type: ignore[import-untyped]
    DurableOrchestrationStatus,
)

from src.functions.worker import hello_activity, hello_orchestration, start_hello
from src.shared.config import Settings
from src.shared.schemas import Job, JobStatus
from tools.package_worker import build_package

IDS = {"package_id": "synthetic-package", "job_id": "synthetic-hello-001"}
ROOT = Path(__file__).resolve().parents[2]


def test_worker_telemetry_uses_sync_managed_identity_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(managed_identity_client_id="synthetic-worker-client-id")
    credential_factory = Mock()
    configure_telemetry = Mock()
    monkeypatch.setattr("src.shared.config.get_settings", lambda: settings)
    monkeypatch.setattr("src.shared.safe_logging.configure_logging", Mock())
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", credential_factory)
    monkeypatch.setattr("src.shared.telemetry.configure_telemetry", configure_telemetry)

    runpy.run_path(str(ROOT / "src" / "functions" / "function_app.py"))

    credential_factory.assert_called_once_with(client_id=settings.managed_identity_client_id)
    configure_telemetry.assert_called_once_with(
        settings, credential=credential_factory.return_value
    )


async def test_registered_activities_initialize_only_required_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(managed_identity_client_id="synthetic-worker-client-id")
    monkeypatch.setattr("src.shared.config.get_settings", lambda: settings)
    monkeypatch.setattr("src.shared.safe_logging.configure_logging", Mock())
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", Mock())
    monkeypatch.setattr("src.shared.telemetry.configure_telemetry", Mock())

    import src.functions.preparation as preparation
    import src.functions.preparation_backends as preparation_backends

    class Backend:
        def __init__(self) -> None:
            self.storage_calls = 0
            self.extraction_calls = 0
            self.store, self.layout, self.vision = object(), object(), object()

        async def __aenter__(self) -> Backend:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def initialize_storage(self) -> None:
            self.storage_calls += 1

        async def initialize_extraction(self) -> None:
            self.extraction_calls += 1

    created: list[Backend] = []

    def create_backend(_: Settings) -> Backend:
        backend = Backend()
        created.append(backend)
        return backend

    monkeypatch.setattr(preparation_backends, "PreparationBackends", create_backend)
    monkeypatch.setattr(preparation, "normalise", AsyncMock(return_value=["file-1"]))
    monkeypatch.setattr(
        preparation,
        "extract",
        AsyncMock(return_value={"input_tokens": 0, "output_tokens": 0, "duration_seconds": 0.1}),
    )
    monkeypatch.setattr(preparation, "classify", AsyncMock())
    monkeypatch.setattr(preparation, "fail_preparation", AsyncMock())
    module = runpy.run_path(str(ROOT / "src" / "functions" / "function_app.py"))

    await module["normalise_activity"](IDS)
    assert (created[-1].storage_calls, created[-1].extraction_calls) == (1, 0)
    await module["extract_activity"]({**IDS, "file_id": "file-1"})
    assert (created[-1].storage_calls, created[-1].extraction_calls) == (1, 1)
    await module["classify_activity"](
        {**IDS, "input_tokens": 0, "output_tokens": 0, "extraction_seconds": 0.1}
    )
    assert (created[-1].storage_calls, created[-1].extraction_calls) == (1, 0)
    await module["preparation_failure_activity"](IDS)
    assert (created[-1].storage_calls, created[-1].extraction_calls) == (1, 0)


async def test_preparation_failure_activity_needs_only_cosmos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.shared.failure import FailureNotRecorded

    settings = Settings(managed_identity_client_id="synthetic-worker-client-id")
    monkeypatch.setattr("src.shared.config.get_settings", lambda: settings)
    monkeypatch.setattr("src.shared.safe_logging.configure_logging", Mock())
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", Mock())
    monkeypatch.setattr("src.shared.telemetry.configure_telemetry", Mock())

    import src.functions.preparation as preparation
    import src.functions.preparation_backends as preparation_backends

    class Backend:
        opens = True

        async def __aenter__(self) -> Backend:
            if not self.opens:
                raise ConnectionError("synthetic cosmos outage")
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def initialize_storage(self) -> None:
            raise RuntimeError("TRA_STORAGE_BLOB_ENDPOINT is missing")

    backend = Backend()
    monkeypatch.setattr(preparation_backends, "PreparationBackends", lambda _: backend)
    fail = AsyncMock()
    monkeypatch.setattr(preparation, "fail_preparation", fail)
    module = runpy.run_path(str(ROOT / "src" / "functions" / "function_app.py"))

    await module["preparation_failure_activity"](IDS)
    assert fail.await_args is not None and fail.await_args.args[2] is None  # no diagnostics store

    backend.opens = False  # even Cosmos cannot be opened: the distinct, retryable error
    with pytest.raises(FailureNotRecorded):
        await module["preparation_failure_activity"](IDS)


@pytest.mark.parametrize("status", ["Running", "Pending", "Completed", "Failed", "Terminated"])
async def test_redelivery_does_not_restart_even_terminal_instances(status: str) -> None:
    client = Mock(
        get_status=AsyncMock(
            return_value=DurableOrchestrationStatus.from_json({"runtimeStatus": status})
        ),
        start_new=AsyncMock(),
    )
    await start_hello(json.dumps(IDS).encode(), client)
    client.get_status.assert_awaited_once_with(IDS["job_id"])
    client.start_new.assert_not_awaited()


async def test_sdk_missing_instance_object_starts_with_only_ids() -> None:
    client = Mock(
        get_status=AsyncMock(return_value=DurableOrchestrationStatus.from_json({})),
        start_new=AsyncMock(return_value=IDS["job_id"]),
    )
    await start_hello(json.dumps({**IDS, "schema_version": 1}).encode(), client)
    client.start_new.assert_awaited_once_with("infra_hello_orchestrator", IDS["job_id"], IDS)


async def test_job_start_is_skipped_for_a_deleted_package_and_routed_by_job_kind() -> None:
    from src.functions.worker import start_job

    client = Mock(
        get_status=AsyncMock(return_value=DurableOrchestrationStatus.from_json({})),
        start_new=AsyncMock(),
    )
    seen: list[tuple[str, str]] = []

    async def gone(package_id: str, job_id: str) -> None:
        seen.append((package_id, job_id))

    await start_job(json.dumps(IDS).encode(), client, gone)
    assert seen == [(IDS["package_id"], IDS["job_id"])]
    client.get_status.assert_not_awaited()
    client.start_new.assert_not_awaited()

    for route, orchestrator in (
        ("preparation", "preparation_orchestrator"),
        ("processing", "processing_orchestrator"),
    ):
        client.start_new.reset_mock()

        async def present(package_id: str, job_id: str, route: Any = route) -> Any:
            return route

        await start_job(json.dumps(IDS).encode(), client, present)
        client.start_new.assert_awaited_once_with(orchestrator, IDS["job_id"], IDS)


async def test_concurrent_deliveries_start_one_orchestration_and_real_failures_still_retry() -> (
    None
):
    from src.functions.worker import start_job

    async def processing(package_id: str, job_id: str) -> Any:
        return "processing"

    instances: dict[str, str] = {}

    async def start_new(name: str, instance_id: str, client_input: object) -> str:
        if instance_id in instances:
            raise RuntimeError("An orchestration with this instance id already exists")
        instances[instance_id] = name
        return instance_id

    # Both deliveries pass the status check before either has started the instance.
    seen = DurableOrchestrationStatus.from_json({})
    running = DurableOrchestrationStatus.from_json({"runtimeStatus": "Running"})
    first = Mock(start_new=start_new, get_status=AsyncMock(return_value=seen))
    second = Mock(start_new=start_new, get_status=AsyncMock(side_effect=[seen, running]))
    body = json.dumps(IDS).encode()
    await start_job(body, first, processing)
    await start_job(body, second, processing)
    assert instances == {IDS["job_id"]: "processing_orchestrator"}

    # A start that fails while the instance still does not exist is a real failure: retry.
    broken = Mock(
        get_status=AsyncMock(return_value=seen),
        start_new=AsyncMock(side_effect=RuntimeError("synthetic-service-failure")),
    )
    with pytest.raises(RuntimeError, match="synthetic-service-failure"):
        await start_job(body, broken, processing)


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"\xff",
        b"{}",
        json.dumps({**IDS, "document_text": "synthetic-sensitive-content"}).encode(),
        json.dumps({**IDS, "job_id": "https://synthetic.invalid/?sig=content"}).encode(),
        json.dumps({**IDS, "package_id": ""}).encode(),
        json.dumps({**IDS, "job_id": "x" * 101}).encode(),
    ],
)
async def test_invalid_messages_fail_before_durable_io_with_content_free_errors(
    body: bytes,
) -> None:
    client = Mock(get_status=AsyncMock(), start_new=AsyncMock())
    with pytest.raises(ValueError) as error:
        await start_hello(body, client)
    assert str(error.value) == "Invalid ID-only worker message"
    client.get_status.assert_not_awaited()
    client.start_new.assert_not_awaited()


@pytest.mark.parametrize("method", ["get_status", "start_new"])
async def test_durable_failures_propagate_for_queue_retry(method: str) -> None:
    client = Mock(
        get_status=AsyncMock(return_value=DurableOrchestrationStatus.from_json({})),
        start_new=AsyncMock(),
    )
    getattr(client, method).side_effect = RuntimeError("synthetic-service-failure")
    with pytest.raises(RuntimeError, match="synthetic-service-failure"):
        await start_hello(json.dumps(IDS).encode(), client)


def test_hello_is_deterministic_id_only_and_does_not_claim_processing_success() -> None:
    task = object()
    for _ in range(2):
        context = Mock(get_input=Mock(return_value=IDS), call_activity=Mock(return_value=task))
        orchestration = hello_orchestration(context)
        assert next(orchestration) is task
        context.call_activity.assert_called_once_with("infra_hello_activity", IDS)
        with pytest.raises(StopIteration) as complete:
            orchestration.send(hello_activity(IDS))
        assert complete.value.value == {**IDS, "status": "synthetic_hello"}
    assert hello_activity(IDS) == hello_activity(IDS)


def test_activity_rejects_non_id_payload_without_persisting_content() -> None:
    with pytest.raises(ValueError, match="^Invalid ID-only worker message$"):
        hello_activity({**IDS, "document_text": "synthetic-sensitive-content"})


def test_packaged_app_indexes_actual_bindings_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("TRA_JOB_QUEUE", raising=False)
    archive_path = tmp_path / "worker.zip"
    build_package(archive_path)
    with ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        assert {"host.json", "function_app.py", "requirements.txt", "pyproject.toml"} <= names
        assert "src/shared/schemas.py" in names
        assert "src/prompts/form_answering.md" in names
        assert "src/prompts/chat_answer.md" not in names
        assert "THIRD_PARTY_NOTICES.txt" in names
        assert not any(
            name.startswith((".azure/", "config/", "tests/", "infra/", "src/webapp/"))
            for name in names
        )
        archive.extractall(tmp_path / "unpacked")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from pathlib import Path; "
            "import function_app; import src.functions.worker; "
            "import src.functions.processing, src.functions.processing_backends; "
            "import src.functions.catalog_refresh; "
            "from src.suggestions.catalog import run_catalog_ingestion; "
            "from src.ingestion.extract import DocumentIntelligenceLayout; "
            "from src.commercial.model import load_prompt; "
            "from src.extraction.fields import load_prompt as field_prompt; "
            "[load_prompt(n) for n in ('tender_extraction', 'tender_risks', 'form_answering')]; "
            "field_prompt(); "
            "from src.suggestions.suggest import PROMPT_PATH; field_prompt(PROMPT_PATH); "
            "assert Path(src.functions.worker.__file__).is_relative_to(Path.cwd()); "
            "print(json.dumps({f.get_function_name(): json.loads(f.get_function_json()) "
            "for f in function_app.app.get_functions()}))",
        ],
        cwd=tmp_path / "unpacked",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    indexed: dict[str, Any] = json.loads(result.stdout)
    assert set(indexed) == {
        "package_job_starter",
        "infra_hello_orchestrator",
        "infra_hello_activity",
        "preparation_orchestrator",
        "normalise_activity",
        "extract_activity",
        "classify_activity",
        "preparation_failure_activity",
        "processing_orchestrator",
        "processing_start_activity",
        "index_activity",
        "summary_activity",
        "extract_group_activity",
        "suggest_activity",
        "answer_activity",
        "write_template_activity",
        "write_report_activity",
        "processing_record_activity",
        "processing_complete_activity",
        "processing_failure_activity",
        "package_cleanup",
        "catalog_refresh",
    }
    refresh_bindings = indexed["catalog_refresh"]["bindings"]
    refresh_timer = next(b for b in refresh_bindings if b["type"] == "timerTrigger")
    assert refresh_timer["schedule"] == "0 */30 * * * *"
    assert refresh_timer["runOnStartup"] is False
    cleanup_bindings = indexed["package_cleanup"]["bindings"]
    timer = next(binding for binding in cleanup_bindings if binding["type"] == "timerTrigger")
    assert timer["schedule"] == "0 */15 * * * *"
    assert any(binding["type"] == "durableClient" for binding in cleanup_bindings)
    starter_bindings = indexed["package_job_starter"]["bindings"]
    queue = next(binding for binding in starter_bindings if binding["type"] == "queueTrigger")
    assert queue["queueName"] == "package-jobs"
    assert queue["connection"] == "PackageJobs"


def test_handler_parameter_annotations_pass_azure_functions_worker_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # azure_functions_worker.functions.Registry.add_function rejects a bound parameter whose
    # annotation is not a plain class (for example dict[str, str]) with FunctionLoadError.
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    module = runpy.run_path(str(ROOT / "src" / "functions" / "function_app.py"))
    functions = module["app"].get_functions()
    assert functions
    for function in functions:
        hints = typing.get_type_hints(function.get_user_function())
        for name, annotation in hints.items():
            if name != "return":
                assert isinstance(annotation, type), (function.get_function_name(), name)


def test_host_has_dts_without_content_tracing_or_legacy_provider() -> None:
    host = json.loads((ROOT / "src" / "functions" / "host.json").read_text())
    durable = host["extensions"]["durableTask"]
    assert durable["storageProvider"] == {
        "type": "azureManaged",
        "connectionStringName": "DURABLE_TASK_SCHEDULER_CONNECTION_STRING",
    }
    assert durable["tracing"]["traceInputsAndOutputs"] is False
    assert durable["tracing"]["distributedTracingEnabled"] is False
    assert host["extensionBundle"]["version"] == "[4.32.0, 5.0.0)"
    assert host["logging"]["logLevel"]["Function"] == "None"
    assert host["logging"]["logLevel"]["DurableTask"] == "None"


def _package(**over: Any) -> Any:
    from datetime import UTC, datetime

    from src.shared.schemas import PreparedPackage

    return PreparedPackage(
        **{"id": IDS["package_id"], **over},
        name="Synthetic",
        uploaded_by="u",
        created_at=datetime.now(UTC),
        retention_until=datetime.now(UTC),
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"preparation_job_id": "job-1"}, "preparation"),
        ({"preparation_job_id": "job-1", "deletion_requested_at": "2026-01-01T00:00:00Z"}, None),
        ({"preparation_job_id": "job-0", "processing_job_id": "job-1"}, "processing"),
        ({"processing_job_id": "job-1"}, "processing"),
        ({"processing_job_id": "job-1", "deletion_requested_at": "2026-01-01T00:00:00Z"}, None),
    ],
)
def test_delivery_route_names_the_orchestration_for_known_jobs(
    fields: dict[str, Any], expected: str | None
) -> None:
    from src.functions.worker import delivery_route

    assert delivery_route(_package(**fields), "job-1") == expected


@pytest.mark.parametrize("fields", [{}, {"preparation_job_id": "job-0"}])
def test_delivery_route_retries_when_the_pointer_is_not_visible(
    fields: dict[str, Any],
) -> None:
    from src.functions.worker import JobNotVisible, delivery_route

    with pytest.raises(JobNotVisible):
        delivery_route(_package(**fields), "job-1")


async def test_registered_starter_routes_queue_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    from azure.cosmos.exceptions import CosmosResourceNotFoundError

    from src.functions.worker import JobNotVisible

    settings = Settings(managed_identity_client_id="synthetic-worker-client-id")
    monkeypatch.setattr("src.shared.config.get_settings", lambda: settings)
    monkeypatch.setattr("src.shared.safe_logging.configure_logging", Mock())
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", Mock())
    monkeypatch.setattr("src.shared.telemetry.configure_telemetry", Mock())
    import src.functions.preparation_backends as preparation_backends

    stored: dict[str, Any] = {}
    jobs: dict[str, JobStatus] = {}

    class Backend:
        def __init__(self, _: Settings) -> None:
            pass

        async def __aenter__(self) -> Backend:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def get_pointers(self, package_id: str) -> Any:
            if package_id not in stored:
                raise CosmosResourceNotFoundError(message="missing")  # type: ignore[no-untyped-call]
            return stored[package_id]

        async def get_job(self, message: Any) -> Any:
            if message.job_id not in jobs:
                raise CosmosResourceNotFoundError(message="missing")  # type: ignore[no-untyped-call]
            return Job(
                job_id=message.job_id, package_id=message.package_id, status=jobs[message.job_id]
            )

    monkeypatch.setattr(preparation_backends, "PreparationBackends", Backend)
    # Unwrap the Durable client middleware, which would build a real client from a JSON string.
    registered = runpy.run_path(str(ROOT / "src" / "functions" / "function_app.py"))
    function = next(
        f
        for f in registered["app"].get_functions()
        if f.get_function_name() == "package_job_starter"
    )
    starter = inspect.unwrap(function.get_user_function())

    def message(job_id: str, package_id: str = IDS["package_id"]) -> Mock:
        body = json.dumps({"package_id": package_id, "job_id": job_id}).encode()
        return Mock(get_body=Mock(return_value=body))

    def client() -> Mock:
        return Mock(
            get_status=AsyncMock(return_value=DurableOrchestrationStatus.from_json({})),
            start_new=AsyncMock(),
        )

    stored[IDS["package_id"]] = _package(preparation_job_id="prep-1", processing_job_id="proc-1")

    started = client()
    await starter(message("prep-1"), started)
    started.start_new.assert_awaited_once_with(
        "preparation_orchestrator", "prep-1", {**IDS, "job_id": "prep-1"}
    )

    processing = client()
    await starter(message("proc-1"), processing)
    processing.start_new.assert_awaited_once_with(
        "processing_orchestrator", "proc-1", {**IDS, "job_id": "proc-1"}
    )

    ignored = client()
    await starter(message("prep-1", "gone-package"), ignored)
    ignored.start_new.assert_not_awaited()

    stored["deleting"] = _package(
        id="deleting", preparation_job_id="prep-1", deletion_requested_at="2026-01-01T00:00:00Z"
    )
    deleting = client()
    await starter(message("prep-1", "deleting"), deleting)
    deleting.start_new.assert_not_awaited()

    stored["lagging"] = _package(id="lagging")  # pointer update not visible to this read yet
    lagging = client()
    with pytest.raises(JobNotVisible):
        await starter(message("prep-2", "lagging"), lagging)
    lagging.start_new.assert_not_awaited()

    # A finished Job that a retry has replaced is dropped; a not-yet-finished one is retried.
    stored["retried"] = _package(id="retried", processing_job_id="proc-2")
    jobs["old-failed"] = JobStatus.FAILED
    jobs["old-queued"] = JobStatus.QUEUED
    superseded = client()
    await starter(message("old-failed", "retried"), superseded)
    superseded.start_new.assert_not_awaited()
    with pytest.raises(JobNotVisible):
        await starter(message("old-queued", "retried"), client())
    malformed = client()
    with pytest.raises(ValueError):
        await starter(Mock(get_body=Mock(return_value=b"not-json")), malformed)
    malformed.start_new.assert_not_awaited()
