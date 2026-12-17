"""Processing pipeline (ORC-01): the orchestrator and every activity against in-memory fakes.

No Azure: models are the scripted fakes of the module tests, the index and store are in-memory,
and the Durable runtime is replaced by a small driver that runs the real orchestrator generator
and dispatches each requested activity to the registered ``function_app`` activity function.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import runpy
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from docx import Document
from openpyxl import load_workbook

from src.commercial.model import ModelResponse
from src.extraction.fields import FieldKey
from src.functions.processing import (
    REPORT_NAME,
    AnswerArtifact,
    SummaryArtifact,
    answers_path,
    group_path,
    output_names,
    step_path,
    summary_path,
    template_kind,
)
from src.functions.steps import SKIPPABLE, STEPS
from src.functions.worker import processing_orchestration
from src.ingestion.extract import output_path
from src.ingestion.index import Embeddings
from src.shared.config import Settings
from src.shared.profile import parse_profile
from src.shared.schemas import (
    FileRole,
    Job,
    JobMessage,
    JobStatus,
    ManufacturerProfile,
    PackageFile,
    PreparedPackage,
    Status,
    TokenUsage,
)
from src.suggestions.suggest import CatalogRetriever
from tests.extraction_harness import (
    DIMS,
    FIXTURES,
    PACKAGE_ID,
    OverlapIndex,
    _blocks,
    build_package,
)
from tests.unit.test_extraction_fields import ScriptedModel, scripted_answers
from tests.unit.test_ingestion_index import FakeStore

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = Settings(embedding_dimensions=DIMS)
JOB_ID = "proc-1"
CONTENT_MARKERS = ("Hydrocarbon", "barg", "RFQ-A-0001", "Fixture Manufacturer Ltd", "secret-text")


# --- fakes ----------------------------------------------------------------------------------


class ZeroEmbedder:
    calls = 0

    async def embed(self, texts: Any) -> Embeddings:
        self.calls += 1
        return Embeddings([[0.0] * DIMS for _ in texts], input_tokens=len(texts))


class CountingFieldModel(ScriptedModel):
    deployment = "reasoning"

    def __init__(self, answers: dict[FieldKey, Any], fail: bool = False) -> None:
        super().__init__(answers)
        self.fail = fail

    async def complete(self, *, instructions: str, payload: str) -> Any:
        if self.fail:
            raise RuntimeError("secret-text from the model")
        return await super().complete(instructions=instructions, payload=payload)


class NoSuggestions:
    deployment = "reasoning"

    async def complete(self, *, instructions: str, payload: str) -> Any:
        raise AssertionError("an empty catalog must not reach the model")


class EmptyCatalog(CatalogRetriever):
    async def search(self, *, text: str, vector: list[float], top: int) -> list[dict[str, Any]]:
        return []


class FakeStructured:
    """Finds nothing in the tender; points ``company_name`` at the profile like a faithful model."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.bad_risk = False

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        self.calls.append(schema_name)
        if schema_name == "GroupExtraction":
            return ModelResponse('{"items": []}', 5, 2)
        if schema_name == "RiskExtraction":
            risks = []
            if self.bad_risk:  # quote is in no passage, so code must discard it
                risks = [
                    {
                        "title": "Invented risk",
                        "description": "x",
                        "severity": "high",
                        "clause_reference": None,
                        "commitment": False,
                        "passage_id": "P1",
                        "quote": "this sentence is not in the tender",
                        "draft": None,
                    }
                ]
            return ModelResponse(json.dumps({"risks": risks}), 5, 2)
        assert schema_name == "Proposals"
        fields = json.loads(user)["fields"]
        proposals = [
            {
                "field_id": f["field_id"],
                "line_item_key": None,
                "summary_id": None,
                "value": None,
                "unit": None,
                "profile_attribute": "legal_name" if f["field_id"] == "company_name" else None,
            }
            for f in fields
        ]
        return ModelResponse(json.dumps({"proposals": proposals}), 7, 3)


@dataclass
class World:
    """Everything the activities reach: Cosmos documents, blobs, search and the models."""

    package: PreparedPackage
    prepared: dict[str, bytes]
    answers: dict[FieldKey, Any]
    jobs: dict[str, Job] = field(default_factory=dict)
    outputs: FakeStore = field(default_factory=FakeStore)
    index: OverlapIndex = field(default_factory=OverlapIndex)
    embedder: ZeroEmbedder = field(default_factory=ZeroEmbedder)
    catalog: EmptyCatalog = field(default_factory=EmptyCatalog)
    suggestion_model: NoSuggestions = field(default_factory=NoSuggestions)
    structured_model: FakeStructured = field(default_factory=FakeStructured)
    services_started: int = 0
    stale_reads: int = 0  # package reads that still show an older processing job

    def __post_init__(self) -> None:
        self.field_model = CountingFieldModel(self.answers)

    async def __aenter__(self) -> World:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def initialize_storage(self) -> None:
        return None

    async def initialize_outputs(self) -> None:
        return None

    async def initialize_services(self) -> None:
        self.services_started += 1

    async def get_package(self, package_id: str) -> PreparedPackage:
        assert package_id == self.package.id
        return self.package.model_copy(deep=True)

    async def get_job(self, message: JobMessage) -> Job:
        return self.jobs[message.job_id].model_copy(deep=True)

    async def save_job(self, job: Job) -> None:
        if self.jobs[job.job_id].status in (JobStatus.SUCCEEDED, JobStatus.FAILED):
            return  # the real backend never undoes a terminal state
        self.jobs[job.job_id] = job.model_copy(deep=True)

    async def read_prepared(self, package_id: str, file_id: str) -> bytes:
        return self.prepared[file_id]

    async def load_profile(self) -> ManufacturerProfile:
        return parse_profile((FIXTURES / "manufacturer_profile.yaml").read_text(encoding="utf-8"))

    @property
    def job(self) -> Job:
        return self.jobs[JOB_ID]

    def template_ids(self) -> list[str]:
        return [f.id for f in self.package.files if f.role is FileRole.TEMPLATE_TO_FILL]

    def output_paths(self) -> set[str]:
        return {p for p in self.outputs.blobs if p.split("/")[0] in OUTPUT_KINDS}


OUTPUT_KINDS = {"filled_template", "draft_answers", "summary_report"}


def build_world(name: str, *, templates: bool = True) -> World:
    fixture = build_package(name)
    root = FIXTURES / name
    entries = [e for e in fixture.expected["files"] if templates or e["role"] == "source"]
    scanned = {
        Path(s["file"]).name: f"Datasheet addendum for PSV-103\n{s['ocr_expected_text']}"
        for s in fixture.expected.get("adversarial", {}).get("scanned_pages", [])
    }
    ids = {e["path"]: f"{'t' if e['role'] != 'source' else 's'}{n}" for n, e in enumerate(entries)}
    files: list[PackageFile] = []
    prepared: dict[str, bytes] = {}
    world_outputs = FakeStore()
    for entry in entries:
        path = root / entry["path"]
        data = path.read_bytes()
        file = PackageFile(
            id=ids[entry["path"]],
            name=path.name,
            sha256=hashlib.sha256(data).hexdigest(),
            mime_type="application/octet-stream",
            role=FileRole(entry["role"]),
            doc_type=entry.get("doc_type"),
            document_number=entry.get("document_number"),
            revision=entry.get("revision"),
            duplicate_of=ids.get(entry.get("duplicate_of", "")),
        )
        files.append(file)
        prepared[file.id] = data
        if file.role is FileRole.SOURCE and not file.duplicate_of:
            document = {
                "schema_version": 1,
                "package_id": PACKAGE_ID,
                "file_id": file.id,
                "sha256": file.sha256,
                "complete": True,
                "blocks": [
                    {
                        "text": b.text,
                        "method": b.method,
                        "page": b.page,
                        "locator": b.locator,
                        "section": b.section,
                    }
                    for b in _blocks(path, scanned)
                ],
            }
            world_outputs.blobs[output_path(SETTINGS, PACKAGE_ID, file.id)] = json.dumps(
                document
            ).encode()
    package = PreparedPackage(
        id=PACKAGE_ID,
        name="Synthetic package",
        uploaded_by="tester",
        created_at="2026-01-01T00:00:00Z",  # type: ignore[arg-type]
        retention_until="2026-02-01T00:00:00Z",  # type: ignore[arg-type]
        files=files,
        preparation_status="prepared",
        preparation_job_id="prep-1",
        processing_job_id=JOB_ID,
    )
    world = World(package, prepared, scripted_answers(fixture))
    world.outputs = world_outputs
    world.jobs[JOB_ID] = Job(job_id=JOB_ID, package_id=PACKAGE_ID)
    return world


# --- Durable driver ---------------------------------------------------------------------------


@dataclass
class Call:
    name: str
    payload: object


@dataclass
class All:
    calls: list[Call]


class FakeContext:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def get_input(self) -> object:
        return self.payload

    def call_activity(self, name: str, input_: object) -> object:
        return Call(name, input_)

    def call_activity_with_retry(self, name: str, retry_options: object, input_: object) -> object:
        return Call(name, input_)

    def task_all(self, tasks: list[object]) -> object:
        return All([t for t in tasks if isinstance(t, Call)])


@pytest.fixture
def functions(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The registered function app with its service backends replaced by the shared world."""
    monkeypatch.setattr("src.shared.config.get_settings", lambda: SETTINGS)
    monkeypatch.setattr("src.shared.safe_logging.configure_logging", Mock())
    monkeypatch.setattr("azure.identity.ManagedIdentityCredential", Mock())
    monkeypatch.setattr("src.shared.telemetry.configure_telemetry", Mock())
    return runpy.run_path(str(ROOT / "src" / "functions" / "function_app.py"))


@dataclass
class Run:
    calls: list[str]
    failed: bool = False


async def run_job(
    functions: dict[str, Any],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    job_id: str = JOB_ID,
) -> Run:
    """Run the real orchestrator; a raising activity is thrown into it like Durable does."""
    import src.functions.processing_backends as backends

    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    run = Run([])

    async def execute(item: object) -> object:
        if isinstance(item, All):
            return list(await asyncio.gather(*(execute(call) for call in item.calls)))
        assert isinstance(item, Call)
        run.calls.append(item.name)
        return await functions[item.name](item.payload)

    generator = processing_orchestration(FakeContext({"package_id": PACKAGE_ID, "job_id": job_id}))
    try:
        item = next(generator)
        while True:
            try:
                result = await execute(item)
            except Exception as exc:
                item = generator.throw(exc)
            else:
                item = generator.send(result)
    except StopIteration:
        pass
    run.failed = "processing_failure_activity" in run.calls
    return run


@pytest.fixture
def world_run(functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    async def go(world: World, job_id: str = JOB_ID) -> Run:
        return await run_job(functions, world, monkeypatch, job_id)

    return go


# --- acceptance: a package produces every output and a complete Job -----------------------------


@pytest.mark.parametrize(
    ("name", "kind", "folder"),
    [
        ("package_a_xlsx_quote", "xlsx", "filled_template"),
        ("package_b_docx_form", "docx", "draft_answers"),
    ],
)
async def test_pipeline_produces_all_outputs_and_a_complete_job(
    name: str, kind: str, folder: str, world_run: Callable[..., Any]
) -> None:
    world = build_world(name)
    run = await world_run(world)
    assert not run.failed

    job = world.job
    assert job.status is JobStatus.SUCCEEDED and job.progress_percent == 100
    assert job.current_step is None and not job.errors
    assert job.completed_steps == list(STEPS) and set(job.timings) == set(STEPS)
    assert {(u.deployment, (u.prompt_version or "").split(":")[0]) for u in job.token_usage} >= {
        ("embeddings", ""),
        ("reasoning", "field_extraction"),
        ("reasoning", "tender_summary"),
        ("reasoning", "form_answering"),
    }
    assert job.cost_estimate is not None and job.cost_estimate > 0

    names = output_names(world.package.files)
    template_id = world.template_ids()[0]
    assert names[template_id][0] == folder
    assert world.output_paths() == {
        f"{folder}/{PACKAGE_ID}/{names[template_id][1]}",
        f"summary_report/{PACKAGE_ID}/{REPORT_NAME}",
    }
    filled = world.outputs.blobs[f"{folder}/{PACKAGE_ID}/{names[template_id][1]}"]
    if kind == "xlsx":
        from tests.integration.test_pipeline_live import _check_filled_workbook

        # The same check the human-run acceptance applies to the deployed workbook.
        assert _check_filled_workbook(filled) >= 1
    else:
        assert Document(io.BytesIO(filled)).tables
    assert Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))

    answers = AnswerArtifact.model_validate_json(
        world.outputs.blobs[answers_path(PACKAGE_ID, template_id)]
    )
    assert {v.status for v in answers.values} >= {Status.EXTRACTED, Status.NOT_SPECIFIED}
    for value in answers.values:
        if value.status is Status.EXTRACTED:
            assert value.quote_verified and value.quote and (value.page or value.locator)
    assert world.index.docs and {d["package_id"] for d in world.index.docs.values()} == {PACKAGE_ID}
    assert set(world.index.filters) == {f"package_id eq '{PACKAGE_ID}'"}


async def test_profile_answers_come_from_the_profile_only_when_the_model_points_to_it(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    await world_run(world)
    answers = AnswerArtifact.model_validate_json(
        world.outputs.blobs[answers_path(PACKAGE_ID, world.template_ids()[0])]
    )
    company = next(v for v in answers.values if v.field_id == "company_name")
    assert company.status is Status.PROFILE and company.value == "Fixture Manufacturer Ltd"
    assert company.profile_reference == "manufacturer_profile.legal_name"
    contact = next(v for v in answers.values if v.field_id == "contact_name")
    assert contact.status is Status.NOT_SPECIFIED  # never filled without a pointer


# --- replay safety ----------------------------------------------------------------------------


def snapshot(world: World) -> tuple[Any, ...]:
    return (
        sorted(world.outputs.blobs),
        sorted(world.index.docs),
        len(world.field_model.payloads),
        list(world.structured_model.calls),
    )


async def test_rerunning_the_whole_orchestration_repeats_no_work(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    await world_run(world)
    first = snapshot(world)
    usage = world.job.token_usage
    assert first[2] > 0 and first[3]

    # A restarted orchestration for the same Job (for example after losing the final save).
    world.jobs[JOB_ID] = Job(job_id=JOB_ID, package_id=PACKAGE_ID)
    run = await world_run(world)

    assert snapshot(world) == first  # no model call, output or index entry was added
    assert world.job.status is JobStatus.SUCCEEDED and world.job.token_usage == usage
    assert not any(c in run.calls for c in ("index_activity", "summary_activity"))


async def test_every_activity_is_safe_to_replay(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    ids = {"package_id": PACKAGE_ID, "job_id": JOB_ID}
    template = world.template_ids()[0]
    plan = await functions["processing_start_activity"](ids)
    steps: list[tuple[str, dict[str, object]]] = [
        *[("index_activity", {**ids, "file_id": f}) for f in plan["sources"]],
        ("summary_activity", dict(ids)),
        *[
            ("extract_group_activity", {**ids, "file_id": template, "group": n})
            for n in range(plan["templates"][0]["groups"])
        ],
        ("suggest_activity", {**ids, "file_id": template}),
        ("answer_activity", {**ids, "file_id": template}),
        ("write_template_activity", {**ids, "file_id": template}),
        ("write_report_activity", dict(ids)),
    ]
    for name, payload in steps:
        first = await functions[name](payload)
        state = snapshot(world)
        again = await functions[name](payload)
        assert snapshot(world) == state, name
        assert again["usage"] == first["usage"], name
    # Every stored result has a deterministic path, so replays overwrite rather than add.
    paths = set(world.outputs.blobs)
    assert summary_path(PACKAGE_ID) in paths and group_path(PACKAGE_ID, template, 0) in paths


async def test_a_retry_attempt_skips_recorded_steps_and_never_double_counts(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_a_xlsx_quote")
    # Attempt 1 fails while extracting fields; indexing and the summary are already recorded.
    world.field_model.fail = True
    failed = await world_run(world)
    assert failed.failed
    first = world.job
    assert first.status is JobStatus.FAILED
    assert first.completed_steps == ["template_parsing", "indexing", "summary"]
    (error,) = first.errors
    assert error.step == "field_extraction" and "field extraction" in error.message
    assert not any(marker in error.message for marker in CONTENT_MARKERS)

    # The user's Retry: a new Job for the same package that carries the recorded progress.
    world.field_model.fail = False
    world.jobs["proc-2"] = first.model_copy(
        update={
            "job_id": "proc-2",
            "status": JobStatus.QUEUED,
            "attempt": 2,
            "errors": [],
            "token_usage": first.token_usage * 2,  # carried-over values are recomputed
        },
        deep=True,
    )
    world.package.processing_job_id = "proc-2"
    index_calls, summary_calls = len(world.index.docs), list(world.structured_model.calls)
    run = await world_run(world, "proc-2")

    done = world.jobs["proc-2"]
    assert done.status is JobStatus.SUCCEEDED and done.completed_steps[-1] == "writing"
    assert "index_activity" not in run.calls and "summary_activity" not in run.calls
    assert len(world.index.docs) == index_calls
    assert world.structured_model.calls[: len(summary_calls)] == summary_calls
    summary_usage = [u for u in done.token_usage if u.prompt_version == "tender_summary:1"]
    assert len(summary_usage) == 1
    assert summary_usage[0] == next(
        u for u in first.token_usage if u.prompt_version == "tender_summary:1"
    )


# --- rejection and stale jobs -----------------------------------------------------------------


async def test_an_unsupported_marked_template_is_rejected_clearly_before_any_work(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    template = next(f for f in world.package.files if f.role is FileRole.TEMPLATE_TO_FILL)
    template.name = "bid_form.pdf"
    run = await world_run(world)

    assert run.calls == ["processing_start_activity"]  # no retries, no model call, no failure step
    assert world.job.status is JobStatus.FAILED
    (error,) = world.job.errors
    assert "XLSX and DOCX" in error.message and "bid_form" in error.message
    assert not world.structured_model.calls and not world.field_model.payloads
    assert not world.index.docs and not world.output_paths()


async def test_an_unreadable_template_is_rejected_clearly(world_run: Callable[..., Any]) -> None:
    world = build_world("package_a_xlsx_quote")
    world.prepared[world.template_ids()[0]] = b"not a workbook"
    run = await world_run(world)
    assert run.calls == ["processing_start_activity"]
    assert world.job.status is JobStatus.FAILED
    assert "could not be read" in world.job.errors[0].message


async def test_a_package_without_templates_still_gets_the_summary_report(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form", templates=False)
    await world_run(world)
    assert world.job.status is JobStatus.SUCCEEDED and world.job.completed_steps == list(STEPS)
    assert world.output_paths() == {f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"}


async def test_a_finished_job_or_a_deleting_package_does_nothing(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    world.jobs[JOB_ID] = world.job.model_copy(update={"status": JobStatus.CANCELLED})
    run = await world_run(world)
    assert run.calls == ["processing_start_activity"]
    assert world.jobs[JOB_ID].status == JobStatus.CANCELLED and not world.index.docs

    deleting = build_world("package_b_docx_form")
    deleting.package.deletion_requested_at = "2026-01-02T00:00:00Z"  # type: ignore[assignment]
    run = await world_run(deleting)
    assert run.calls == ["processing_start_activity"]
    assert not deleting.index.docs and not deleting.output_paths()


async def test_activities_refuse_to_work_once_deletion_is_requested(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    ids = {"package_id": PACKAGE_ID, "job_id": JOB_ID}
    before = set(world.outputs.blobs)
    world.package.deletion_requested_at = "2026-01-02T00:00:00Z"  # type: ignore[assignment]
    for name, payload in (
        ("index_activity", {**ids, "file_id": "s0"}),
        ("summary_activity", ids),
        ("write_report_activity", ids),
    ):
        with pytest.raises(RuntimeError):
            await functions[name](payload)
    assert not world.index.docs and set(world.outputs.blobs) == before


async def test_a_stale_pointer_read_is_retried_briefly_then_fails_visibly(
    world_run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing as processing

    monkeypatch.setattr(processing, "STALE_READ_WAIT_SECONDS", 0)
    world = build_world("package_b_docx_form")
    real = world.get_package
    lagging = {"reads": 2}

    async def get_package(package_id: str) -> PreparedPackage:
        package = await real(package_id)
        if lagging["reads"] > 0:
            lagging["reads"] -= 1
            package.processing_job_id = "older-job"
        return package

    world.get_package = get_package  # type: ignore[method-assign]
    await world_run(world)
    assert world.job.status is JobStatus.SUCCEEDED  # the pointer became visible within the bound

    stuck = build_world("package_b_docx_form")
    stuck.package.processing_job_id = "proc-9"
    run = await world_run(stuck)
    assert run.calls == ["processing_start_activity", "processing_failure_activity"]
    assert stuck.job.status is JobStatus.FAILED and stuck.job.errors
    assert not stuck.index.docs


async def test_failing_a_job_needs_no_search_or_foundry_client(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")

    async def broken() -> None:
        raise RuntimeError("endpoint is not configured")

    world.initialize_services = broken  # type: ignore[method-assign]
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    ids = {"package_id": PACKAGE_ID, "job_id": JOB_ID}
    for name, payload in (
        ("processing_start_activity", ids),
        ("processing_failure_activity", {**ids, "step": "indexing"}),
    ):
        await functions[name](payload)
    assert world.job.status is JobStatus.FAILED and world.job.errors
    assert world.services_started == 0


async def test_a_duplicate_keeps_the_only_source_when_its_first_copy_is_a_template(
    world_run: Callable[..., Any],
) -> None:
    from src.functions.processing import _sources

    world = build_world("package_b_docx_form")
    sources = [f for f in world.package.files if f.role is FileRole.SOURCE]
    first = sources[0]
    copy = first.model_copy(update={"id": "s9", "name": "copy.docx", "duplicate_of": first.id})
    world.package.files.append(copy)
    assert set(_sources(world.package)) == {f.id for f in sources}  # first copy is a source

    # The user marks the first copy as a form and keeps the duplicate as the source.
    first.role = FileRole.TEMPLATE_TO_FILL
    promoted = _sources(world.package)
    assert first.id in promoted and promoted[first.id].role is FileRole.SOURCE
    assert promoted[first.id].duplicate_of is None and "s9" not in promoted
    assert {f.id for f in sources[1:]} <= set(promoted)

    # Only duplicates of templates are promoted: a duplicate of a missing file is ignored.
    copy.duplicate_of = "missing"
    assert first.id not in _sources(world.package)


async def test_index_replay_does_not_embed_again(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    payload = {"package_id": PACKAGE_ID, "job_id": JOB_ID, "file_id": "s0"}
    first = await functions["index_activity"](payload)
    embedded = world.embedder.calls
    assert embedded > 0 and first["usage"]
    assert await functions["index_activity"](payload) == first
    assert world.embedder.calls == embedded


async def test_xlsx_answers_without_a_writable_slot_are_reported_not_fatal(
    world_run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing as processing

    real = processing.parse_template

    def without_a_slot(file: PackageFile, data: bytes) -> Any:
        template = real(file, data)
        if template.xlsx is not None:
            field_id = next(iter(template.xlsx.slots))
            template.xlsx.slots[field_id].popitem()
        return template

    world = build_world("package_a_xlsx_quote")
    monkeypatch.setattr(processing, "parse_template", without_a_slot)
    await world_run(world)
    assert world.job.status is JobStatus.SUCCEEDED
    filled = next(b for p, b in world.outputs.blobs.items() if p.startswith("filled_template/"))
    sheet = load_workbook(io.BytesIO(filled))["Sources & Issues"]
    assert any(
        "No writable slot" in str(cell) for row in sheet.iter_rows(values_only=True) for cell in row
    )


async def test_unplaced_drafts_and_form_notes_reach_the_downloadable_report(
    world_run: Callable[..., Any],
) -> None:
    from src.shared.schemas import DraftDeviation

    world = build_world("package_b_docx_form")
    await world_run(world)
    path = summary_path(PACKAGE_ID)
    artifact = SummaryArtifact.model_validate_json(world.outputs.blobs[path])
    draft = DraftDeviation(
        kind="deviation",
        title="Alternative delivery",
        draft_text="Propose 34 weeks",
        source_document="tender.docx",
        locator="paragraph 4",
        quote="Delivery 30 weeks",
    )
    artifact.drafts = [draft]
    world.outputs.blobs[path] = artifact.model_dump_json().encode()
    answers_key = answers_path(PACKAGE_ID, world.template_ids()[0])
    answers = AnswerArtifact.model_validate_json(world.outputs.blobs[answers_key])
    answers.notes = ["bid_form: 1 draft deviation(s) have no suitable place in this form"]
    world.outputs.blobs[answers_key] = answers.model_dump_json().encode()

    world.jobs[JOB_ID] = Job(job_id=JOB_ID, package_id=PACKAGE_ID)
    await world_run(world)
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    text = " ".join(p.text for p in report.paragraphs) + " ".join(
        c.text for t in report.tables for r in t.rows for c in r.cells
    )
    assert "Draft deviations and clarifications" in text
    assert "DRAFT - Propose 34 weeks" in text and "manufacturer_decision" in text
    assert "no suitable place in this form" in text


async def test_an_unprepared_package_fails_the_job_clearly(world_run: Callable[..., Any]) -> None:
    world = build_world("package_b_docx_form")
    world.package.preparation_status = "requested"
    await world_run(world)
    assert world.job.status is JobStatus.FAILED and "Prepare" in world.job.errors[0].message


# --- confidentiality --------------------------------------------------------------------------


@pytest.mark.parametrize("fail", [False, True])
async def test_logs_and_job_errors_never_hold_content(
    fail: bool, world_run: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    world = build_world("package_a_xlsx_quote")
    world.field_model.fail = fail
    caplog.set_level(logging.DEBUG)
    await world_run(world)
    text = " ".join(str(r.__dict__) + r.getMessage() for r in caplog.records)
    assert text and not any(marker in text for marker in CONTENT_MARKERS)
    assert not any(marker in repr(world.job) for marker in CONTENT_MARKERS)
    assert (world.job.status is JobStatus.FAILED) is fail


# --- naming, orchestration shape and registration ---------------------------------------------


def _file(file_id: str, name: str, role: FileRole = FileRole.TEMPLATE_TO_FILL) -> PackageFile:
    return PackageFile(id=file_id, name=name, sha256="0" * 64, mime_type="x", role=role)


def test_output_names_are_safe_unique_and_stable() -> None:
    files = [
        _file("b", "forms/Quote.xlsx"),
        _file("a", "other/Quote.xlsx"),
        _file("c", "Bid ?form.docx"),
        _file("d", "source.pdf", FileRole.SOURCE),
    ]
    names = output_names(files)
    assert names == {
        "a": ("filled_template", "Quote - filled.xlsx"),
        "b": ("filled_template", "Quote - filled (b).xlsx"),
        "c": ("draft_answers", "Bid _form - draft answers.docx"),
    }
    assert output_names(list(reversed(files))) == names
    with pytest.raises(ValueError):
        output_names([_file("e", "form.pdf")])
    assert template_kind(_file("f", "X.XLSX")) == "xlsx"


def test_output_kinds_match_the_download_api() -> None:
    from src.webapp.models import OutputKind

    assert OUTPUT_KINDS == {kind.value for kind in OutputKind}


def _plan(**over: Any) -> dict[str, Any]:
    return {
        "stop": False,
        "done": [],
        "sources": ["s1", "s2"],
        "templates": [{"id": "t1", "groups": 2}],
        **over,
    }


def orchestration_calls(plan: dict[str, Any], fail_on: str | None = None) -> list[tuple[str, Any]]:
    generator = processing_orchestration(FakeContext({"package_id": "p", "job_id": "j"}))
    calls: list[tuple[str, Any]] = []
    item = next(generator)
    try:
        while True:
            assert isinstance(item, Call | All)
            batch = item.calls if isinstance(item, All) else [item]
            calls.extend((c.name, c.payload) for c in batch)
            if fail_on and any(c.name == fail_on for c in batch):
                item = generator.throw(RuntimeError("boom"))
                continue
            results: list[Any] = [
                plan if c.name == "processing_start_activity" else {"usage": [], "seconds": 0}
                for c in batch
            ]
            item = generator.send(results if isinstance(item, All) else results[0])
    except StopIteration:
        return calls


def test_orchestrator_fans_out_per_file_and_per_field_group() -> None:
    calls = orchestration_calls(_plan())
    names = [name for name, _ in calls]
    assert names == [
        "processing_start_activity",
        "index_activity",
        "index_activity",
        "processing_record_activity",
        "summary_activity",
        "processing_record_activity",
        "extract_group_activity",
        "extract_group_activity",
        "processing_record_activity",
        "suggest_activity",
        "processing_record_activity",
        "answer_activity",
        "processing_record_activity",
        "write_template_activity",
        "write_report_activity",
        "processing_record_activity",
        "processing_complete_activity",
    ]
    assert [p["group"] for n, p in calls if n == "extract_group_activity"] == [0, 1]
    assert all(
        set(p) <= {"package_id", "job_id", "file_id", "group", "step", "results"} for _, p in calls
    )


def test_orchestrator_skips_recorded_steps_and_survives_no_templates() -> None:
    calls = orchestration_calls(_plan(done=list(SKIPPABLE), sources=[], templates=[]))
    assert [n for n, _ in calls] == [
        "processing_start_activity",
        "write_report_activity",
        "processing_record_activity",
        "processing_complete_activity",
    ]
    empty = orchestration_calls(_plan(sources=[], templates=[]))
    assert "index_activity" not in [n for n, _ in empty]


def test_orchestrator_stops_on_a_stop_plan_and_reports_the_failing_step() -> None:
    assert [n for n, _ in orchestration_calls(_plan(stop=True))] == ["processing_start_activity"]
    calls = orchestration_calls(_plan(), fail_on="summary_activity")
    name, payload = calls[-1]
    assert name == "processing_failure_activity" and payload["step"] == "summary"


@pytest.mark.parametrize(
    "bad",
    [
        {"stop": 1},
        {"done": ["writing"]},
        {"sources": ["../x"]},
        {"templates": [{"id": "t1", "groups": -1}]},
        {"templates": [{"id": "t1"}]},
    ],
)
def test_orchestrator_rejects_a_malformed_plan(bad: dict[str, Any]) -> None:
    generator = processing_orchestration(FakeContext({"package_id": "p", "job_id": "j"}))
    next(generator)
    failure = generator.send(_plan(**bad))
    assert isinstance(failure, Call) and failure.name == "processing_failure_activity"


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("processing_start_activity", {"package_id": "p", "job_id": "j", "document_text": "x"}),
        ("index_activity", {"package_id": "p", "job_id": "j"}),
        ("index_activity", {"package_id": "p", "job_id": "j", "file_id": "../x"}),
        ("extract_group_activity", {"package_id": "p", "job_id": "j", "file_id": "f", "group": -1}),
        (
            "extract_group_activity",
            {"package_id": "p", "job_id": "j", "file_id": "f", "group": True},
        ),
        (
            "processing_record_activity",
            {"package_id": "p", "job_id": "j", "step": 1, "results": []},
        ),
    ],
)
async def test_activities_reject_malformed_payloads_before_any_service_call(
    functions: dict[str, Any], name: str, payload: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        await functions[name](payload)


async def test_cost_and_token_usage_match_the_recorded_calls(world_run: Callable[..., Any]) -> None:
    world = build_world("package_b_docx_form")
    await world_run(world)
    structured = world.structured_model.calls
    expected_input = (
        5 * sum(c != "Proposals" for c in structured)
        + 7 * structured.count("Proposals")
        + 100 * len(world.field_model.payloads)
    )
    reasoning = sum(u.input_tokens for u in world.job.token_usage if u.deployment == "reasoning")
    assert reasoning == expected_input
    prices = SETTINGS.model_prices
    expected_cost = sum(
        u.input_tokens * prices[u.deployment][0] / 1e6
        + u.output_tokens * prices[u.deployment][1] / 1e6
        for u in world.job.token_usage
    )
    assert world.job.cost_estimate == pytest.approx(expected_cost, abs=1e-5)
    assert step_path(PACKAGE_ID, "writing") in world.outputs.blobs


async def test_discarded_risks_are_reported_so_the_report_never_implies_none_were_proposed(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    world.structured_model.bad_risk = True
    await world_run(world)
    artifact = SummaryArtifact.model_validate_json(world.outputs.blobs[summary_path(PACKAGE_ID)])
    assert artifact.summary.risks == []
    assert any("could not be verified" in note for note in artifact.notes)
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    text = " ".join(p.text for p in report.paragraphs)
    assert "Completeness notes" in text and "were discarded" in text
    assert "Invented risk" not in text


async def test_failing_a_job_does_not_depend_on_reading_outputs(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    known = TokenUsage(deployment="reasoning", input_tokens=7, output_tokens=1)
    world.jobs[JOB_ID].token_usage = [known]

    async def unreadable(path: str) -> bytes | None:
        raise RuntimeError("outputs container denies reads")

    world.outputs.read = unreadable  # type: ignore[method-assign]
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    await functions["processing_failure_activity"](
        {"package_id": PACKAGE_ID, "job_id": JOB_ID, "step": "summary"}
    )
    assert world.job.status is JobStatus.FAILED and world.job.errors[0].step == "summary"
    assert world.job.token_usage == [known]  # unknown usage is kept, not reset to zero
