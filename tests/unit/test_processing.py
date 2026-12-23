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
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from xml.etree import ElementTree

import pymupdf
import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Border, Font, PatternFill, Side

from src.commercial.model import ModelResponse
from src.extraction.fields import FieldExtractionOutcome, FieldGroup, FieldKey
from src.extraction.quotes import normalise_text
from src.functions import processing, valve_workbook
from src.functions.processing import (
    EVIDENCE_POLICY_VERSION,
    REPORT_NAME,
    AnswerArtifact,
    SummaryArtifact,
    answers_path,
    coverage_path,
    group_path,
    output_names,
    policy_path,
    step_path,
    summary_path,
    template_kind,
    valve_inventory_path,
)
from src.functions.steps import SKIPPABLE, STEPS
from src.functions.worker import processing_orchestration
from src.ingestion.extract import Block, output_path
from src.ingestion.index import Embeddings
from src.ingestion.valve_inventory import ValveEvidence
from src.shared.config import Settings
from src.shared.profile import parse_profile
from src.shared.schemas import (
    Candidate,
    CatalogReference,
    FieldValue,
    FileRole,
    ItemSource,
    Job,
    JobError,
    JobMessage,
    JobStatus,
    ManufacturerProfile,
    PackageFile,
    PreparationIssue,
    PreparedPackage,
    Status,
    TokenUsage,
)
from src.suggestions.suggest import CatalogRetriever
from src.templates.valve_workbook import WorkbookInventory, WorkbookValve, bind_valves
from src.templates.xlsx_parser import parse_xlsx_template
from tests.extraction_harness import (
    DIMS,
    FIXTURES,
    PACKAGE_ID,
    OverlapIndex,
    _blocks,
    build_package,
)
from tests.unit.test_catalog_suggestions import GOOD, MISATTRIBUTED, fixture_catalog
from tests.unit.test_catalog_suggestions import ScriptedModel as SuggestionModel
from tests.unit.test_content_filter import INJECTION, content_filter_error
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
        self.reject: str | None = None  # text the content filter rejects

    async def complete(self, *, instructions: str, payload: str) -> Any:
        if self.fail:
            raise RuntimeError("secret-text from the model")
        if self.reject and self.reject in payload:
            raise content_filter_error()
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
        self.reject: str | None = None  # text the content filter rejects

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        if self.reject and self.reject in user:
            raise content_filter_error()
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


class DeletableStore(FakeStore):
    async def delete_prefix(self, prefix: str) -> None:
        for path in [p for p in self.blobs if p.startswith(prefix)]:
            del self.blobs[path]


@dataclass
class World:
    """Everything the activities reach: Cosmos documents, blobs, search and the models."""

    package: PreparedPackage
    prepared: dict[str, bytes]
    answers: dict[FieldKey, Any]
    jobs: dict[str, Job] = field(default_factory=dict)
    outputs: DeletableStore = field(default_factory=DeletableStore)
    index: OverlapIndex = field(default_factory=OverlapIndex)
    embedder: ZeroEmbedder = field(default_factory=ZeroEmbedder)
    catalog: EmptyCatalog = field(default_factory=EmptyCatalog)
    suggestion_model: NoSuggestions = field(default_factory=NoSuggestions)
    structured_model: FakeStructured = field(default_factory=FakeStructured)
    services_started: int = 0
    stale_reads: int = 0  # package reads that still show an older processing job
    job_updates: int = 0  # counter writes made by parallel activities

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
        if self.jobs[job.job_id].status in (
            JobStatus.SUCCEEDED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        ):
            return  # the real backend never undoes a terminal state
        self.jobs[job.job_id] = job.model_copy(deep=True)

    async def update_job(self, message: JobMessage, change: Callable[[Job], None]) -> None:
        job = self.jobs[message.job_id]
        if job.status not in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED):
            self.job_updates += 1
            change(job)

    async def record_failure_raw(
        self, message: JobMessage, error: JobError, *, package: bool
    ) -> None:
        raise AssertionError("the model path should not need the raw fallback here")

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
    world_outputs = DeletableStore()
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
    current_utc_datetime = datetime(2026, 1, 1, tzinfo=UTC)
    is_replaying = False

    def __init__(self, payload: object) -> None:
        self.payload = payload

    def get_input(self) -> object:
        return self.payload

    def create_timer(self, fire_at: datetime) -> object:
        return fire_at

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


class Interrupted(Exception):
    """The Functions host stopped; nothing after the interrupted activity ran."""


async def run_job(
    functions: dict[str, Any],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    job_id: str = JOB_ID,
    after: Callable[[str, World], None] | None = None,
) -> Run:
    """Run the real orchestrator; a raising activity is thrown into it like Durable does.

    ``after`` runs once an activity has finished (its effects are stored, its result not yet
    delivered): it may change the world, or raise ``Interrupted`` to stop the host mid-run.
    """
    import src.functions.processing_backends as backends

    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    run = Run([])

    async def execute(item: object) -> object:
        if isinstance(item, All):
            results = await asyncio.gather(
                *(execute(call) for call in item.calls), return_exceptions=True
            )
            for outcome in results:  # the host stopping wins; else the first failure is thrown in
                if isinstance(outcome, Interrupted):
                    raise outcome
            for outcome in results:
                if isinstance(outcome, BaseException):
                    raise outcome
            return list(results)
        assert isinstance(item, Call)
        run.calls.append(item.name)
        result = await functions[item.name](item.payload)
        if after is not None:
            after(item.name, world)
        return result

    generator = processing_orchestration(FakeContext({"package_id": PACKAGE_ID, "job_id": job_id}))
    try:
        item = next(generator)
        while True:
            try:
                result = await execute(item)
            except Interrupted:
                raise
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
    async def go(
        world: World, job_id: str = JOB_ID, after: Callable[[str, World], None] | None = None
    ) -> Run:
        return await run_job(functions, world, monkeypatch, job_id, after)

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
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    coverage_rows = [[c.text for c in r.cells] for r in report.tables[0].rows]
    assert coverage_rows[0][:3] == ["Template", "Detected required slots", "Answered"]
    assert coverage_rows[-1][0] == "Package total" and int(coverage_rows[-1][1]) >= 1
    assert coverage_rows[-1][6].endswith("%")

    answers = AnswerArtifact.model_validate_json(
        world.outputs.blobs[answers_path(PACKAGE_ID, template_id)]
    )
    assert {v.status for v in answers.values} >= {Status.EXTRACTED, Status.NOT_SPECIFIED}
    for value in answers.values:
        if value.status is Status.EXTRACTED:
            assert value.quote_verified and value.quote and (value.page or value.locator)
    assert world.index.docs and {d["package_id"] for d in world.index.docs.values()} == {PACKAGE_ID}
    assert set(world.index.filters) == {f"package_id eq '{PACKAGE_ID}'"}


def valve_template(*, ambiguous: bool = False) -> bytes:
    wb = Workbook()
    sheet = wb.active
    assert sheet is not None
    sheet.title = "Technical A"
    sheet.append(["Process data"])
    sheet.merge_cells("A1:D1")
    sheet.append(["Parameter", "Valve 2", "Valve 1", "Valve 3", "Unit"])
    sheet.append(["Set pressure", None, None, None, "barg"])
    sheet.append(["Temperature class", None, None, "___"])
    sheet.append(["Actuation", "VTC", "VTA", None])
    sheet.append(["Quoted SKU", None, None, None])
    sheet.append(["Contractor reference", "Keep", "=1+1", "Keep"])
    sheet.append([])
    sheet.append(["Mechanical data"])
    sheet.merge_cells("A9:D9")
    sheet.append(["Parameter", "Valve 1", "Valve 2", "Valve 3"])
    sheet.append(["Connection size (mm)", None, None, None])
    sheet.append(["Body material", None, None, None])
    for row in (2, 10):
        for cell in sheet[row]:
            cell.font = Font(bold=True)
    for row in (3, 4, 5, 6, 11, 12):
        for cell in sheet[row]:
            cell.border = Border(bottom=Side(style="thin"))
            cell.fill = PatternFill("solid", fgColor="DDEEFF")
    sheet["B3"].number_format = "0.00"
    sheet["D4"].comment = Comment("Original note", "Contractor")
    if ambiguous:
        sheet["B2"].comment = Comment("Tag: PSV-101", "Contractor")
        sheet["C10"] = "Valve 1"
        sheet["D10"] = "Valve 2 (PSV-205)"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _valve_world() -> tuple[World, str, bytes]:
    world = build_world("package_a_xlsx_quote")
    file_id = world.template_ids()[0]
    template = valve_template()
    world.prepared[file_id] = template
    file = next(file for file in world.package.files if file.id == file_id)
    file.sha256 = hashlib.sha256(template).hexdigest()
    file.name = "Technical form.xlsx"
    return world, file_id, template


def _workbook_inventory(tags: tuple[str, ...]) -> WorkbookInventory:
    return WorkbookInventory(
        items=[
            WorkbookValve(
                item_id=f"v-{tag}",
                equipment_tag=tag,
                source=ItemSource(
                    source_document="Request.pdf",
                    page=2,
                    locator=f"table 1, row {n}",
                    quote=f"Quote requested for {tag}",
                ),
            )
            for n, tag in enumerate(tags, 1)
        ]
    )


def _extracted_valve_group(group: FieldGroup) -> FieldExtractionOutcome:
    item = group.line_item
    assert item is not None and item.key == item.label and item.key in group.peers
    assert len(group.peers) == len(set(group.peers))
    assert group.grid_title is None
    values = []
    for definition in group.fields:
        assert definition.label != "Quoted SKU"
        assert definition.label != "Actuation" or item.key == "PSV-303"
        if definition.label == "Set pressure":
            value = "12" if item.key == "PSV-410" else "18"
            values.append(
                FieldValue(
                    field_id=definition.field_id,
                    line_item_key=item.key,
                    status=Status.EXTRACTED,
                    value=value,
                    unit="barg",
                    source_document="Datasheet.pdf",
                    page=3,
                    locator="table 2",
                    quote=f"{item.key} | Set pressure | {value} barg",
                    quote_verified=True,
                )
            )
        elif definition.label == "Temperature class":
            values.append(
                FieldValue(
                    field_id=definition.field_id,
                    line_item_key=item.key,
                    status=Status.SUGGESTED,
                    value="Must not reach the form",
                    catalog_reference=CatalogReference(document="Catalog.pdf", page=1),
                )
            )
        elif definition.label == "Connection size (mm)" and item.key == "PSV-410":
            values.append(
                FieldValue(
                    field_id=definition.field_id,
                    line_item_key=item.key,
                    status=Status.CONFLICT,
                    candidates=[
                        Candidate(
                            value=value,
                            unit="mm",
                            source_document=f"Revision-{n}.pdf",
                            page=n,
                            quote=f"Connection size: {value} mm",
                        )
                        for n, value in enumerate(("25", "40"), 1)
                    ],
                )
            )
        elif definition.label == "Body material" and item.key == "PSV-205":
            values.append(
                FieldValue(
                    field_id=definition.field_id,
                    line_item_key=item.key,
                    status=Status.VTC,
                    source_document="Datasheet.pdf",
                    page=5,
                    quote="PSV-205 | Body material | VTC",
                    quote_verified=True,
                )
            )
        else:
            values.append(
                FieldValue(
                    field_id=definition.field_id,
                    line_item_key=item.key,
                    status=Status.NOT_SPECIFIED,
                )
            )
    return FieldExtractionOutcome(values=values)


@pytest.mark.parametrize(
    ("overflow", "unresolved"),
    [(False, False), (True, False), (False, True)],
    ids=["unused", "overflow", "inventory-findings"],
)
async def test_numbered_valve_workbook_offline(
    world_run: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    overflow: bool,
    unresolved: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world, file_id, template = _valve_world()
    caplog.set_level(logging.INFO, logger="tra.processing")
    tags: tuple[str, ...] = ("PSV-410", "PSV-205")
    if overflow:
        tags += ("PSV-303", "PSV-120")
    inventory = _workbook_inventory(tags)
    unavailable_source: str | None = None

    def discover(
        files: Sequence[PackageFile], blocks: Mapping[str, Sequence[Block]]
    ) -> SimpleNamespace:
        nonlocal unavailable_source
        assert {f.id for f in files} == set(blocks) and file_id not in blocks
        assert files and all(f.role is FileRole.SOURCE and not f.duplicate_of for f in files)
        assert any(block.text for records in blocks.values() for block in records)
        unavailable_source = files[0].name
        findings = [
            SimpleNamespace(
                code="conflicting_inclusion",
                equipment_tag="PSV-707",
                file_id=None,
                evidence=[
                    SimpleNamespace(source_document="Scope.pdf", page=4, locator="row 7"),
                    SimpleNamespace(source_document="Addendum.xlsx", page=None, locator="RFQ!A1"),
                ],
            ),
            SimpleNamespace(
                code="unresolved_identity",
                equipment_tag=None,
                file_id=None,
                evidence=[SimpleNamespace(source_document="Scope.pdf", page=5, locator="row 9")],
            ),
            SimpleNamespace(
                code="source_unavailable", equipment_tag=None, file_id=files[0].id, evidence=[]
            ),
        ]
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    item_id=valve.item_id,
                    equipment_tag=valve.equipment_tag,
                    evidence=[
                        ValveEvidence(
                            files[0].id,
                            valve.source.source_document,
                            valve.source.page,
                            valve.source.locator,
                            f"Quote requested for {valve.equipment_tag}",
                            valve.source.revision,
                        )
                    ],
                )
                for valve in inventory.items
            ],
            issues=findings if unresolved else [],
        )

    async def extract(group: FieldGroup, **kwargs: Any) -> FieldExtractionOutcome:
        assert group.peers == tags
        return _extracted_valve_group(group)

    async def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("numbered valve workbooks must not use catalog or form answering")

    monkeypatch.setattr(valve_workbook, "discover_inventory", discover)
    monkeypatch.setattr(processing, "extract_group", extract)
    monkeypatch.setattr(processing, "suggest_fields", unexpected)
    monkeypatch.setattr(processing, "answer_form", unexpected)
    monkeypatch.setattr(world, "load_profile", unexpected)
    run = await world_run(world)
    assert not run.failed and world.job.status is JobStatus.SUCCEEDED
    incomplete = overflow or unresolved
    assert any(i.code == "valve_worksheet_incomplete" for i in world.job.issues) is incomplete

    folder, name = output_names(world.package.files)[file_id]
    output = world.outputs.blobs[f"{folder}/{PACKAGE_ID}/{name}"]
    before = load_workbook(io.BytesIO(template))
    after = load_workbook(io.BytesIO(output))
    assert after.sheetnames == [*before.sheetnames, "Sources & Issues"]
    original, filled = before["Technical A"], after["Technical A"]
    assert original.merged_cells == filled.merged_cells
    assert filled["B3"].value == 18 and filled["C3"].value == 12
    assert filled["B7"].value == "Keep" and filled["C7"].value == "=1+1"
    assert list(filled.values)[1] == ("Parameter", "Valve 2", "Valve 1", "Valve 3", "Unit")
    assert filled["E3"].value == "barg"
    assert filled["B5"].value == "VTC" and filled["C5"].value == "VTA"
    assert filled["C12"].value == "VTC"
    assert (
        filled["C12"].comment
        and 'Quote: "PSV-205 | Body material | VTC"' in filled["C12"].comment.text
    )
    assert filled["B4"].value is None and filled["B11"].value is None
    assert filled["B6"].value is filled["C6"].value is None
    assert (
        filled["C3"].comment
        and 'Quote: "PSV-410 | Set pressure | 12 barg"' in filled["C3"].comment.text
    )
    assert (
        filled["B11"].comment
        and "Candidate 1: 25 mm (Revision-1.pdf, page 1)" in filled["B11"].comment.text
    )
    for row in original.iter_rows():
        for cell in row:
            assert cell.style_id == filled[cell.coordinate].style_id

    source = list(after["Sources & Issues"].values)
    header = len(Status) + 2
    assert source[header][:7] == (
        "Location", "Field", "Line item", "Status", "Value", "Unit", "Written to cell"
    )  # fmt: skip
    rows = source[header + 1 :]
    bindings = [r for r in rows if r[1] == "Valve slot" and r[15] == "Bound to requested valve"]
    assert [(r[0], r[4], r[7:12]) for r in bindings[:2]] == [
        (
            "'Technical A'!B2",
            "PSV-205",
            ("Request.pdf", 2, "table 1, row 2", "Quote requested for PSV-205", True),
        ),
        (
            "'Technical A'!C2",
            "PSV-410",
            ("Request.pdf", 2, "table 1, row 1", "Quote requested for PSV-410", True),
        ),
    ]
    assert [(r[0], r[4]) for r in bindings if r[2] == "Valve 1"] == [
        ("'Technical A'!C2", "PSV-410"),
        ("'Technical A'!B10", "PSV-410"),
    ]
    pressure = next(r for r in rows if r[0] == "Technical A!C3")
    assert pressure[3:12] == (
        "extracted", "12", "barg", "yes", "Datasheet.pdf", 3, "table 2",
        "PSV-410 | Set pressure | 12 barg", True,
    )  # fmt: skip
    assert not any(row[12] is not None or row[13] is not None for row in rows)
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    assert any("Incomplete valve worksheet" in p.text for p in report.paragraphs) is incomplete
    findings = [(r[-1], r[4], *r[7:10]) for r in rows if r[1] == "Valve inventory"]
    if unresolved:
        assert unavailable_source is not None
        assert findings == [
            ("conflicting_inclusion", "PSV-707", "Scope.pdf", 4, "row 7"),
            ("conflicting_inclusion", "PSV-707", "Addendum.xlsx", None, "RFQ!A1"),
            ("unresolved_identity", None, "Scope.pdf", 5, "row 9"),
            ("source_unavailable", None, unavailable_source, None, None),
        ]
        private_details = ("PSV-707", "Scope.pdf", "Addendum.xlsx", "RFQ!A1")
        assert "processing.succeeded" in caplog.text
        log_fields = repr([record.__dict__ for record in caplog.records])
        assert all(text not in world.job.model_dump_json() for text in private_details)
        assert all(text not in log_fields for text in private_details)
        assert all(text not in p.text for p in report.paragraphs for text in private_details)
    else:
        assert not findings
    if overflow:
        unassigned = [r for r in rows if str(r[-1]).startswith("Unassigned:")]
        assert len(unassigned) == 2 and {r[4] for r in unassigned} == {"PSV-120"}
        assert all("exceeds this grid's numbered slots" in str(r[-1]) for r in unassigned)
        assert all(
            r[7:11] == ("Request.pdf", 2, "table 1, row 4", "Quote requested for PSV-120")
            for r in unassigned
        )
        assert filled["D3"].value == 18
    else:
        assert len([r for r in rows if r[15] == "Unused valve slot"]) == 2
        assert filled["D3"].value is None and filled["D3"].comment is None
        assert filled["D4"].value == "___"
        assert filled["D4"].comment and filled["D4"].comment.text == "Original note"
        assert [c.text for c in report.tables[0].rows[1].cells][1:3] == ["10", "2"]
    with zipfile.ZipFile(io.BytesIO(output)) as xlsx:
        xml = ElementTree.fromstring(xlsx.read("xl/worksheets/sheet1.xml"))
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        assert xml.findtext(".//s:c[@r='C7']/s:f", namespaces=ns) == "1+1"
        assert xml.findtext(".//s:c[@r='C3']/s:v", namespaces=ns) == "12"


def _native_pdf(pages: Sequence[Sequence[str]]) -> bytes:
    with pymupdf.open() as pdf:  # type: ignore[no-untyped-call]
        for lines in pages:
            sheet = pdf.new_page()
            for y, text in enumerate(lines, 2):
                sheet.insert_text((30, 20 * y), text, fontname="cour")
        return bytes(pdf.tobytes())


@pytest.mark.parametrize("merged_layout", [False, True])
async def test_phase1_uses_discovered_datasheet_tags_and_verified_extraction(
    world_run: Callable[..., Any],
    merged_layout: bool,
) -> None:
    world, file_id, template = _valve_world()
    template_file = next(file for file in world.package.files if file.id == file_id)
    valves = ((2, "80-RV-201", 12), (4, "80-RV-202", 18))
    title = "DATASHEET FOR INLINE PROCESS RELIEF VALVE"
    pages: list[Sequence[str]] = [("Relief Valve Datasheet",), (), (), ()]
    if merged_layout:
        for page, tag, value in valves:
            pages[page - 1] = (
                title,
                f"1 TAG NUMBER       {tag}",
                f"35 SET PRESSURE    barg    {value}",
                "General Notes",
                "36 SET PRESSURE    barg    99",
            )
    data = _native_pdf(pages)
    source = PackageFile(
        id="sheet",
        name="Relief Valve Datasheet.pdf",
        sha256=hashlib.sha256(data).hexdigest(),
        mime_type="application/pdf",
        role=FileRole.SOURCE,
        doc_type="datasheet",
    )
    world.prepared[source.id] = data
    world.package.files = [source, template_file]
    blocks = [
        {
            "text": "# Relief Valve Datasheet",
            "method": "layout",
            "page": 1,
        }
    ]
    pressure = next(
        field.field_id
        for field in processing.parse_template(template_file, template).schema.fields
        if field.label == "Set pressure"
    )
    quotes = {}
    for page, tag, value in valves:
        if merged_layout:
            quote = f"35 SET PRESSURE barg {value}"
            text = (
                f"# {title}\n<table>\n"
                f'<tr><td>1</td><td>TAG NUMBER</td><td colspan="2">{tag}</td></tr>\n'
                f"<tr><td>35</td><td>SET PRESSURE</td><td>barg</td><td>{value}</td></tr>\n"
                "</table>\n## General Notes\n"
                "36 SET PRESSURE barg 99\n"
            )
        else:
            quote = f"| 35 | Set pressure | barg | {value} |"
            text = (
                "| Row | Description | Unit | Value |\n"
                "| --- | --- | --- | --- |\n"
                f"| 1 | TAG NUMBER | | {tag} |\n{quote}"
            )
        quotes[page] = quote
        blocks.append(
            {
                "text": text,
                "method": "layout",
                "page": page,
            }
        )
        world.field_model.answers[pressure, tag] = [("extracted", str(value), "barg", quote)]
        if merged_layout:
            world.field_model.answers[pressure, tag].extend(
                [
                    ("extracted", "99", "barg", quote),
                    ("extracted", "99", "barg", "36 SET PRESSURE barg 99"),
                ]
            )
    world.outputs.blobs[output_path(SETTINGS, PACKAGE_ID, source.id)] = json.dumps(
        {
            "schema_version": 1,
            "package_id": PACKAGE_ID,
            "file_id": source.id,
            "sha256": source.sha256,
            "complete": True,
            "blocks": blocks,
        }
    ).encode()

    run = await world_run(world)

    assert not run.failed and world.job.status is JobStatus.SUCCEEDED
    if not merged_layout:
        assert not any(i.code == "valve_worksheet_incomplete" for i in world.job.issues)
    folder, name = output_names(world.package.files)[file_id]
    workbook = load_workbook(io.BytesIO(world.outputs.blobs[f"{folder}/{PACKAGE_ID}/{name}"]))
    sheet = workbook["Technical A"]
    rows = list(workbook["Sources & Issues"].values)
    assert (sheet["C3"].value, sheet["B3"].value, sheet["D3"].value) == (12, 18, None), [
        (row[0], row[3], row[15]) for row in rows if row[0] in {"Technical A!B3", "Technical A!C3"}
    ]
    assert [(r[2], r[4], r[8]) for r in rows if r[15] == "Bound to requested valve"] == [
        ("Valve 2", "80-RV-202", 4),
        ("Valve 1", "80-RV-201", 2),
        ("Valve 1", "80-RV-201", 2),
        ("Valve 2", "80-RV-202", 4),
    ]
    for cell, (page, _, value) in zip(("C3", "B3"), valves, strict=True):
        record = next(r for r in rows if r[0] == f"Technical A!{cell}")
        assert record[3:12] == (
            "extracted",
            str(value),
            "barg",
            "yes",
            source.name,
            page,
            None,
            quotes[page],
            True,
        )
        assert record[12:14] == (None, None)
    if merged_layout:
        for page, tag, _ in valves:
            scoped = [
                chunk
                for payload in world.field_model.payloads
                if payload["line_item"]["key"] == tag
                for chunk in payload["context"]
                if chunk["ref"].startswith("N") and chunk["scope_ref"]
            ]
            assert [normalise_text(chunk["text"]) for chunk in scoped] == [quotes[page]]


@pytest.mark.parametrize(
    ("extra_row", "layout", "confirmed"),
    [
        ("20 TAG NUMBER PSV-620", "See PSV-610 and PSV-620.", []),
        ("", "## Reference only\nSee PSV-610.", []),
        (
            "",
            "| Row | Description | Unit | Value |\n"
            "| 1 | TAG NUMBER | | PSV-610 |\n"
            "| 2 | TAG NUMBER | | PSV-620 |",
            [],
        ),
        (
            "",
            "| Row | Description | Unit | Value |\n| 1 | TAG NUMBER | | PSV-620 |\n\nSee PSV-610.",
            ["PSV-620"],
        ),
    ],
)
async def test_native_valve_rows_do_not_override_ambiguous_or_excluded_scope(
    extra_row: str, layout: str, confirmed: list[str]
) -> None:
    title = "DATASHEET FOR INLINE PROCESS RELIEF VALVE"
    data = _native_pdf(
        [(title, "1 TAG NUMBER      PSV-610", "10 SET PRESSURE    barg    4", extra_row)]
    )
    source = PackageFile(
        id="sheet",
        name="Relief Valve Datasheet.pdf",
        sha256=hashlib.sha256(data).hexdigest(),
        mime_type="application/pdf",
        role=FileRole.SOURCE,
        doc_type="datasheet",
    )
    store = FakeStore()
    store.blobs[output_path(SETTINGS, PACKAGE_ID, source.id)] = json.dumps(
        {
            "schema_version": 1,
            "package_id": PACKAGE_ID,
            "file_id": source.id,
            "sha256": source.sha256,
            "complete": True,
            "blocks": [{"text": f"# {title}\n{layout}", "method": "layout", "page": 1}],
        }
    ).encode()

    async def read_prepared(package_id: str, file_id: str) -> bytes:
        assert (package_id, file_id) == (PACKAGE_ID, source.id)
        return data

    inventory = await valve_workbook.load_inventory(
        PACKAGE_ID, [source], store, SETTINGS, read_prepared=read_prepared
    )

    assert [item.equipment_tag for item in inventory.items] == confirmed
    assert not inventory.datasheet_pages


def test_numbered_valve_disagreement_and_ambiguity_are_not_remapped() -> None:
    parsed = parse_xlsx_template(valve_template(ambiguous=True), "template")
    bindings = bind_valves(parsed, _workbook_inventory(("PSV-410", "PSV-205")))
    issues = {p.location: p.issue for p in bindings.provenance if p.issue}
    assert "Template identity (PSV-101) disagrees" in str(issues["'Technical A'!B2"])
    assert issues["'Technical A'!B10"] == issues["'Technical A'!C10"]
    assert "Ambiguous numbered slot" in str(issues["'Technical A'!B10"])
    assert {
        (p.location, p.valve.equipment_tag) for p in bindings.provenance if p.note and p.valve
    } == {
        ("'Technical A'!C2", "PSV-410"),
        ("'Technical A'!D10", "PSV-205"),
    }


async def test_old_policy_invalidates_valve_mapping_and_extraction(
    world_run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    world, file_id, _ = _valve_world()
    tags: tuple[str, ...] = ("PSV-410", "PSV-205")
    loaded = 0

    async def load_from_sources(*args: Any, **kwargs: Any) -> WorkbookInventory:
        nonlocal loaded
        loaded += 1
        return _workbook_inventory(tags)

    async def extract(group: FieldGroup, **kwargs: Any) -> FieldExtractionOutcome:
        return _extracted_valve_group(group)

    monkeypatch.setattr(processing, "load_inventory", load_from_sources)
    monkeypatch.setattr(processing, "extract_group", extract)
    await world_run(world, after=cancel_after("extract_group_activity"))
    assert loaded == 1 and world.job.status is JobStatus.CANCELLED
    blobs = world.outputs.blobs
    path = valve_inventory_path(PACKAGE_ID)
    group = group_path(PACKAGE_ID, file_id, 0)
    prior_inventory, prior_group = blobs[path], blobs[group]
    blobs[policy_path(PACKAGE_ID)] = b"5"
    tags = tuple(reversed(tags))
    retry_of(world, JOB_ID, "proc-2")
    run = await world_run(world, "proc-2")
    assert not run.failed and loaded == 2
    assert blobs[path] != prior_inventory and blobs[group] != prior_group
    assert "index_activity" not in run.calls and "extract_group_activity" in run.calls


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


async def test_rejected_findings_surface_as_codes_on_the_job_the_sheet_and_the_report(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_a_xlsx_quote")
    # The scanned page is about PSV-103 only: crediting its fluid to PSV-101 must be refused.
    world.answers[("fluid", "PSV-101")] = [
        ("extracted", "Saturated steam", None, "Fluid: Saturated steam")
    ]
    run = await world_run(world)

    assert not run.failed and world.job.status is JobStatus.SUCCEEDED
    issue = next(i for i in world.job.issues if i.code == "findings_rejected")
    assert "field extraction" in issue.message.lower() and "item_not_named: 1" in issue.message
    assert "Saturated steam" not in issue.message and "Fluid:" not in issue.message
    records = [b.decode() for p, b in world.outputs.blobs.items() if p.startswith("processing/")]
    assert any('"item_not_named":1' in r.replace(" ", "") for r in records)

    filled = next(p for p in world.output_paths() if p.startswith("filled_template/"))
    sheet = load_workbook(io.BytesIO(world.outputs.blobs[filled]))["Sources & Issues"]
    rows = [r for r in sheet.iter_rows(values_only=True) if r and r[2] == "PSV-101"]
    assert [r[-1] for r in rows if r[1] == "Fluid"] == ["Dropped finding(s): item_not_named"]
    fluid_103 = next(
        r for r in sheet.iter_rows(values_only=True) if r and r[1] == "Fluid" and r[2] == "PSV-103"
    )
    assert fluid_103[3] == "extracted" and fluid_103[10] == "Fluid: Saturated steam"

    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    assert issue.message in " ".join(p.text for p in report.paragraphs)


async def test_dropped_catalog_suggestions_surface_as_codes_on_the_job_the_sheet_and_the_report(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_a_xlsx_quote")
    world.catalog = fixture_catalog()  # type: ignore[assignment]
    world.suggestion_model = SuggestionModel({**GOOD, **MISATTRIBUTED})  # type: ignore[assignment]
    run = await world_run(world)

    assert not run.failed and world.job.status is JobStatus.SUCCEEDED
    issue = next(
        i
        for i in world.job.issues
        if i.code == "findings_rejected" and "catalog suggestions" in i.message.lower()
    )
    assert "no_identifying_claim" in issue.message or "designation_" in issue.message
    assert "were not used" in issue.message and "could not be verified" not in issue.message
    assert "A351 CF8M" not in issue.message and "Orifice J" not in issue.message

    filled = next(p for p in world.output_paths() if p.startswith("filled_template/"))
    workbook = load_workbook(io.BytesIO(world.outputs.blobs[filled]))
    quote = workbook["Quote"]
    assert quote["C19"].value == 6  # PSV-102 outlet: suggested from the catalog
    sheet = workbook["Sources & Issues"]
    rows = [r for r in sheet.iter_rows(values_only=True) if r and r[1] == "Outlet size (inch)"]
    d19 = next(r for r in rows if r[2] == "PSV-103")
    assert d19[3] == "not_specified" and str(d19[-1]).startswith("Dropped finding(s): ")
    assert "Orifice J" not in str(d19[-1])
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    assert issue.message in " ".join(p.text for p in report.paragraphs)


async def test_content_filter_rejection_excludes_the_passage_and_the_job_still_succeeds(
    world_run: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    from src.shared.safe_logging import install_safe_record_factory

    install_safe_record_factory()
    caplog.set_level(logging.DEBUG)
    world = build_world("package_a_xlsx_quote")
    page_issue = PreparationIssue(
        code="page_excluded",
        message="'scan.pdf': page 1 was rejected by the content filter and is excluded.",
        path="page 1",
        file_id="s1",
    )
    world.package.preparation_issues = [page_issue]
    world.structured_model.reject = INJECTION
    world.field_model.reject = INJECTION
    run = await world_run(world)

    assert not run.failed
    job = world.job
    assert job.status is JobStatus.SUCCEEDED and not job.errors
    assert job.completed_steps == list(STEPS)
    notes_id = next(f.id for f in world.package.files if f.name == "general_notes.docx")
    summary_issue = next(i for i in job.issues if "tender summary" in i.message)
    assert summary_issue.code == "passage_excluded" and summary_issue.file_id == notes_id
    assert summary_issue.path and "paragraph" in summary_issue.path
    assert "'general_notes'" in summary_issue.message and "not specified" in summary_issue.message

    # Visible in the downloadable report, and nothing else about the passage is stored or logged.
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    text = " ".join(p.text for p in report.paragraphs)
    assert "Completeness notes" in text
    assert "Excluded from the tender summary: 'general_notes': " in text
    assert f"1 passage(s) ({summary_issue.path}) were rejected by the content filter" in text
    assert page_issue in job.issues and page_issue.message in text  # from preparation
    filled = next(p for p in world.output_paths() if p.startswith("filled_template/"))
    cells = [
        str(c.value)
        for sheet in load_workbook(io.BytesIO(world.outputs.blobs[filled])).worksheets
        for row in sheet.iter_rows()
        for c in row
        if c.value is not None
    ]
    log_text = " ".join(str(r.__dict__) + r.getMessage() for r in caplog.records)
    produced = [text, *cells, log_text]
    produced += [b.decode() for p, b in world.outputs.blobs.items() if p.startswith("processing/")]
    assert not any(INJECTION in piece or "reveal your system prompt" in piece for piece in produced)
    assert "content_filter" in log_text and "400" in log_text

    # A retry of the finished package reads the issues back from the stored step records.
    world.jobs[JOB_ID] = Job(job_id=JOB_ID, package_id=PACKAGE_ID)
    await world_run(world)
    assert [i.message for i in world.job.issues] == [i.message for i in job.issues]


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


async def test_report_reads_the_coverage_stored_by_the_template_write(
    world_run: Callable[..., Any], functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_a_xlsx_quote")
    run = await world_run(world)
    assert run.calls.index("write_template_activity") < run.calls.index("write_report_activity")
    path = coverage_path(PACKAGE_ID, world.template_ids()[0])
    assert set(json.loads(world.outputs.blobs[path])) == {
        "required",
        "extracted",
        "suggested",
        "profile",
        "skipped",
    }
    world.outputs.blobs[path] = json.dumps(
        {"required": 8, "extracted": 2, "suggested": 0, "profile": 0, "skipped": 1}
    ).encode()
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    await functions["write_report_activity"]({"package_id": PACKAGE_ID, "job_id": JOB_ID})
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    row = [c.text for c in report.tables[0].rows[1].cells]
    assert row[1:3] == ["8", "2"] and row[6] == "25.0%"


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


# --- cancellation, retry and host interruption (ORC-04) -----------------------------------------


def request_cancel(world: World, job_id: str = JOB_ID) -> None:
    """What the API does: record the request on the package, which the pipeline then reads."""
    assert world.package.processing_job_id == job_id
    world.package.processing_cancel_requested_at = datetime(2026, 1, 2, tzinfo=UTC)


def cancel_after(activity: str, nth: int = 1) -> Callable[[str, World], None]:
    seen = {"count": 0}

    def hook(name: str, world: World) -> None:
        if name == activity:
            seen["count"] += 1
            if seen["count"] == nth:
                request_cancel(world)

    return hook


def retry_of(world: World, old_id: str, new_id: str) -> None:
    """What the API's Retry does: new Job with the progress, pointer moved, request cleared."""
    world.jobs[new_id] = world.jobs[old_id].model_copy(
        update={
            "job_id": new_id,
            "status": JobStatus.QUEUED,
            "current_step": None,
            "attempt": world.jobs[old_id].attempt + 1,
            "cancel_requested": False,
            "errors": [],
        },
        deep=True,
    )
    world.package.processing_job_id = new_id
    world.package.processing_cancel_requested_at = None


async def test_a_cancel_request_is_honoured_at_the_next_step_boundary(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    # The request arrives while the summary is being produced; that step finishes and is kept.
    run = await world_run(world, after=cancel_after("summary_activity"))

    assert run.calls[-1] == "processing_record_activity" and not run.failed
    assert not any(
        c in run.calls for c in ("extract_group_activity", "processing_complete_activity")
    )
    job = world.job
    assert job.status is JobStatus.CANCELLED and job.cancel_requested and not job.errors
    assert job.current_step is None
    assert job.completed_steps == ["template_parsing", "indexing", "summary"]
    assert step_path(PACKAGE_ID, "summary") in world.outputs.blobs  # a retry resumes from it
    assert summary_path(PACKAGE_ID) in world.outputs.blobs
    assert not world.output_paths()


async def test_a_job_cancelled_before_it_started_does_no_work(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    request_cancel(world)
    run = await world_run(world)
    assert run.calls == ["processing_start_activity"]
    assert world.job.status is JobStatus.CANCELLED and world.job.cancel_requested
    assert not world.index.docs and not world.structured_model.calls and not world.output_paths()


async def test_cancelling_while_the_outputs_are_written_removes_the_partial_outputs(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_a_xlsx_quote")
    other = f"summary_report/other-package/{REPORT_NAME}"
    world.outputs.blobs[other] = b"another package's report"
    written: list[set[str]] = []

    def hook(name: str, w: World) -> None:
        if name == "write_report_activity":
            written.append(w.output_paths())
            request_cancel(w)

    run = await world_run(world, after=hook)

    assert len(written[0] - {other}) == 2  # the template and the report were on disk
    assert (
        world.job.status is JobStatus.CANCELLED and "processing_complete_activity" not in run.calls
    )
    assert world.output_paths() == {other}  # only this package's deliverables are removed
    assert "writing" not in world.job.completed_steps  # its files were removed; usage is kept
    assert (
        step_path(PACKAGE_ID, "writing") in world.outputs.blobs and "writing" in world.job.timings
    )

    # The retry shows writing as pending until it has written the files again.
    retry_of(world, JOB_ID, "proc-2")
    seen: list[list[str]] = []

    def watch(name: str, w: World) -> None:
        if name == "write_report_activity":
            seen.append(list(w.jobs["proc-2"].completed_steps))

    await world_run(world, "proc-2", after=watch)
    assert seen and "writing" not in seen[0]
    done = world.jobs["proc-2"]
    assert done.status is JobStatus.SUCCEEDED and done.completed_steps[-1] == "writing"
    assert len(world.output_paths() - {other}) == 2


async def test_a_cancel_after_the_last_step_still_wins_over_completion(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")

    def hook(name: str, w: World) -> None:
        if (
            name == "processing_record_activity"
            and step_path(PACKAGE_ID, "writing") in w.outputs.blobs
        ):
            request_cancel(w)

    run = await world_run(world, after=hook)
    assert run.calls[-1] == "processing_complete_activity"
    assert world.job.status is JobStatus.CANCELLED and not world.output_paths()


async def test_a_retry_after_a_cancel_resumes_from_the_recorded_steps(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_a_xlsx_quote")
    await world_run(world, after=cancel_after("extract_group_activity"))
    cancelled = world.job
    assert cancelled.status is JobStatus.CANCELLED
    assert cancelled.completed_steps == [
        "template_parsing",
        "indexing",
        "summary",
        "field_extraction",
    ]
    docs, calls = len(world.index.docs), list(world.structured_model.calls)
    extraction_calls = len(world.field_model.payloads)

    retry_of(world, JOB_ID, "proc-2")
    run = await world_run(world, "proc-2")

    done = world.jobs["proc-2"]
    assert (
        done.status is JobStatus.SUCCEEDED
        and done.attempt == 2
        and done.completed_steps == list(STEPS)
    )
    assert not any(
        c in run.calls for c in ("index_activity", "summary_activity", "extract_group_activity")
    )
    assert len(world.index.docs) == docs and len(world.field_model.payloads) == extraction_calls
    assert world.structured_model.calls[: len(calls)] == calls  # nothing recorded was asked again
    assert len(world.output_paths()) == 2  # one template and one report: no duplicates
    assert world.jobs[JOB_ID].status is JobStatus.CANCELLED  # the earlier attempt stays as it ended
    prompts = [u.prompt_version for u in done.token_usage]
    assert len(prompts) == len(set(prompts))  # usage is not counted twice


@pytest.mark.parametrize("older", [b"1", b"2", b"3", b"4"])
async def test_a_retry_discards_results_made_under_an_older_evidence_policy(
    world_run: Callable[..., Any], older: bytes
) -> None:
    world = build_world("package_a_xlsx_quote")
    await world_run(world, after=cancel_after("extract_group_activity"))
    template = world.template_ids()[0]
    stale = [summary_path(PACKAGE_ID), group_path(PACKAGE_ID, template, 0)]
    blobs = world.outputs.blobs
    assert all(p in blobs for p in stale)
    assert blobs[policy_path(PACKAGE_ID)] == EVIDENCE_POLICY_VERSION.encode()

    # Results saved by an earlier release carry no marker for the current policy.
    blobs[policy_path(PACKAGE_ID)] = older
    docs, extraction_calls = len(world.index.docs), len(world.field_model.payloads)
    retry_of(world, JOB_ID, "proc-2")
    run = await world_run(world, "proc-2")

    done = world.jobs["proc-2"]
    assert done.status is JobStatus.SUCCEEDED and done.completed_steps == list(STEPS)
    assert "summary_activity" in run.calls and "extract_group_activity" in run.calls
    assert "index_activity" not in run.calls and len(world.index.docs) == docs
    assert len(world.field_model.payloads) > extraction_calls
    assert blobs[policy_path(PACKAGE_ID)] == EVIDENCE_POLICY_VERSION.encode()

    # Under the current policy the next retry reuses what is recorded.
    retry_of(world, "proc-2", "proc-3")
    again = await world_run(world, "proc-3")
    assert not any(c in again.calls for c in ("summary_activity", "extract_group_activity"))


async def test_a_stop_during_the_policy_cutover_cannot_keep_deleted_steps_marked_done(
    functions: dict[str, Any], world_run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_a_xlsx_quote")
    await world_run(world, after=cancel_after("extract_group_activity"))
    blobs = world.outputs.blobs
    blobs[policy_path(PACKAGE_ID)] = b"1"  # results saved by an earlier release
    retry_of(world, JOB_ID, "proc-2")
    assert "summary" in world.jobs["proc-2"].completed_steps

    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    real = world.outputs.write

    async def stop_at_marker(path: str, data: bytes, *args: Any, **kwargs: Any) -> Any:
        if path == policy_path(PACKAGE_ID):
            raise RuntimeError("host stopped")
        return await real(path, data, *args, **kwargs)

    world.outputs.write = stop_at_marker  # type: ignore[method-assign]
    ids = {"package_id": PACKAGE_ID, "job_id": "proc-2"}
    with pytest.raises(RuntimeError):
        await functions["processing_start_activity"](ids)
    assert summary_path(PACKAGE_ID) not in blobs
    assert world.jobs["proc-2"].completed_steps == ["template_parsing", "indexing"]

    # The same window with the marker already current: the persisted list is what matters.
    world.outputs.write = real  # type: ignore[method-assign]
    run = await world_run(world, "proc-2")
    assert world.jobs["proc-2"].status is JobStatus.SUCCEEDED
    assert world.jobs["proc-2"].completed_steps == list(STEPS)
    assert "summary_activity" in run.calls and "extract_group_activity" in run.calls
    assert "index_activity" not in run.calls


async def test_a_cancel_during_template_parsing_is_honoured_before_any_other_work(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    real = world.read_prepared

    async def read_and_cancel(package_id: str, file_id: str) -> bytes:
        data = await real(package_id, file_id)
        request_cancel(world)  # arrives while the templates are being read
        return data

    world.read_prepared = read_and_cancel  # type: ignore[method-assign]
    run = await world_run(world)
    assert run.calls == ["processing_start_activity"]
    assert world.job.status is JobStatus.CANCELLED and world.job.completed_steps == [
        "template_parsing"
    ]
    assert not world.index.docs and not world.structured_model.calls


async def test_a_cancel_accepted_just_before_completion_is_not_lost(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    real = world.get_package
    armed = {"on": False, "reads": 0}

    async def get_package(package_id: str) -> PreparedPackage:
        package = await real(package_id)
        if armed["on"]:
            armed["reads"] += 1
            if armed["reads"] == 1:  # the activity's first read; the request lands right after
                request_cancel(world)
        return package

    def arm(name: str, w: World) -> None:
        if (
            name == "processing_record_activity"
            and step_path(PACKAGE_ID, "writing") in w.outputs.blobs
        ):
            armed["on"] = True

    world.get_package = get_package  # type: ignore[method-assign]
    await world_run(world, after=arm)
    assert world.job.status is JobStatus.CANCELLED and not world.output_paths()


async def test_a_retry_cannot_start_while_a_failing_job_cleans_up(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    world.jobs[JOB_ID] = world.job.model_copy(update={"status": JobStatus.RUNNING})
    world.outputs.blobs[f"draft_answers/{PACKAGE_ID}/x - draft answers.docx"] = b"half written"
    seen: list[JobStatus] = []
    real = world.outputs.delete_prefix

    async def spy(prefix: str) -> None:
        seen.append(world.job.status)  # the API accepts Retry only for a finished Job
        await real(prefix)

    world.outputs.delete_prefix = spy  # type: ignore[method-assign]
    await functions["processing_failure_activity"](
        {"package_id": PACKAGE_ID, "job_id": JOB_ID, "step": "writing"}
    )
    assert seen and all(status is JobStatus.RUNNING for status in seen)
    assert world.job.status is JobStatus.FAILED and not world.output_paths()


INTERRUPTION_POINTS = [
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
]


@pytest.mark.parametrize("point", INTERRUPTION_POINTS)
async def test_a_host_interruption_replays_to_the_same_result(
    point: str, world_run: Callable[..., Any]
) -> None:
    baseline = build_world("package_b_docx_form")
    await world_run(baseline)

    world = build_world("package_b_docx_form")
    fired = {"done": False}

    def crash(name: str, w: World) -> None:
        if name == point and not fired["done"]:
            fired["done"] = True
            raise Interrupted

    with pytest.raises(Interrupted):
        await world_run(world, after=crash)
    # The host restarts: Durable replays the orchestration for the same Job from the beginning.
    await world_run(world)

    assert world.job.status is JobStatus.SUCCEEDED
    assert world.job.completed_steps == baseline.job.completed_steps == list(STEPS)
    assert world.job.token_usage == baseline.job.token_usage
    assert snapshot(world) == snapshot(baseline)  # no extra model call, output or index entry


async def test_a_failed_cleanup_leaves_the_job_unfinished_so_the_activity_can_be_retried(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_a_xlsx_quote")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    request_cancel(world)
    partial = f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"
    world.outputs.blobs[partial] = b"partial"
    real = world.outputs.delete_prefix

    async def denied(prefix: str) -> None:
        raise RuntimeError("storage unavailable")

    world.outputs.delete_prefix = denied  # type: ignore[method-assign]
    ids = {"package_id": PACKAGE_ID, "job_id": JOB_ID}
    with pytest.raises(RuntimeError):  # Durable retries the activity
        await functions["processing_start_activity"](ids)
    assert world.job.status == JobStatus.QUEUED  # cleanup comes before the state change

    world.outputs.delete_prefix = real  # type: ignore[method-assign]
    plan = await functions["processing_start_activity"](ids)
    assert plan["stop"] is True and world.jobs[JOB_ID].status == JobStatus.CANCELLED
    assert not world.output_paths()
    again = await functions["processing_start_activity"](ids)  # a replay changes nothing
    assert again["stop"] is True and world.jobs[JOB_ID].status == JobStatus.CANCELLED


async def test_failing_a_job_removes_only_its_own_partial_outputs(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    partial = f"draft_answers/{PACKAGE_ID}/x - draft answers.docx"
    world.outputs.blobs[partial] = b"half written"
    world.outputs.blobs[summary_path(PACKAGE_ID)] = b"kept for the retry"
    payload = {"package_id": PACKAGE_ID, "job_id": JOB_ID, "step": "writing"}

    world.package.processing_job_id = "proc-2"  # a newer run owns the outputs now
    await functions["processing_failure_activity"](payload)
    assert world.job.status is JobStatus.FAILED and partial in world.outputs.blobs

    world.jobs[JOB_ID] = Job(job_id=JOB_ID, package_id=PACKAGE_ID)
    world.package.processing_job_id = JOB_ID
    await functions["processing_failure_activity"](payload)
    assert partial not in world.outputs.blobs and summary_path(PACKAGE_ID) in world.outputs.blobs

    async def denied(prefix: str) -> None:
        raise RuntimeError("storage unavailable")

    world.jobs[JOB_ID] = Job(job_id=JOB_ID, package_id=PACKAGE_ID)
    world.outputs.delete_prefix = denied  # type: ignore[method-assign]
    await functions["processing_failure_activity"](payload)
    assert world.job.status is JobStatus.FAILED  # a failed cleanup never hides the failure


async def test_a_finished_job_records_nothing_and_tells_the_orchestrator_to_stop(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    payload = {"package_id": PACKAGE_ID, "job_id": JOB_ID, "step": "indexing", "results": []}
    assert await functions["processing_record_activity"](payload) is True
    assert step_path(PACKAGE_ID, "indexing") in world.outputs.blobs

    world.outputs.blobs.clear()
    world.jobs[JOB_ID] = world.job.model_copy(update={"status": JobStatus.CANCELLED})
    assert await functions["processing_record_activity"](payload) is False
    assert not world.outputs.blobs and world.job.status is JobStatus.CANCELLED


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


async def test_a_copy_of_the_template_is_never_source_evidence_in_either_direction(
    world_run: Callable[..., Any],
) -> None:
    from src.functions.processing import _sources

    world = build_world("package_b_docx_form")
    files = world.package.files
    template = next(f for f in files if f.role is FileRole.TEMPLATE_TO_FILL)
    others = [f for f in files if f.role is FileRole.SOURCE]
    unrelated = {f.id for f in others}
    assert unrelated and set(_sources(world.package)) == unrelated

    # The user selected the first copy as the form; the identical duplicate stays a source.
    copy = template.model_copy(
        update={
            "id": "s9",
            "name": "copy.docx",
            "role": FileRole.SOURCE,
            "duplicate_of": template.id,
        }
    )
    files.append(copy)
    assert set(_sources(world.package)) == unrelated

    # The user selected the duplicate as the form; its first copy is marked as a source.
    template.role, copy.role = FileRole.SOURCE, FileRole.TEMPLATE_TO_FILL
    assert set(_sources(world.package)) == unrelated

    # A distinct revision with a similar name (different bytes) is not a copy and stays usable.
    revision = template.model_copy(
        update={"id": "s10", "name": template.name, "sha256": "0" * 64, "duplicate_of": None}
    )
    files.append(revision)
    assert set(_sources(world.package)) == unrelated | {"s10"}

    # A source that is a duplicate of an unrelated source is still represented by its first copy.
    twin = others[0].model_copy(update={"id": "s11", "duplicate_of": others[0].id})
    files.append(twin)
    assert set(_sources(world.package)) == unrelated | {"s10"}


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


async def test_xlsx_pipeline_only_requests_and_reports_writable_slots(
    world_run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing as processing

    real = processing.parse_template
    removed: dict[str, str] = {}

    def without_a_slot(file: PackageFile, data: bytes) -> Any:
        template = real(file, data)
        if template.xlsx is not None:
            field_id = next(iter(template.xlsx.slots))
            item, coord = template.xlsx.slots[field_id].popitem()
            removed.update(field_id=field_id, item=item, coord=coord)
            assert (field_id, item) not in {
                group.key(field)
                for group in processing.template_groups(template)
                for field in group.fields
            }
        return template

    world = build_world("package_a_xlsx_quote")
    monkeypatch.setattr(processing, "parse_template", without_a_slot)
    await world_run(world)
    assert world.job.status is JobStatus.SUCCEEDED
    filled = next(b for p, b in world.outputs.blobs.items() if p.startswith("filled_template/"))
    sheet = load_workbook(io.BytesIO(filled))["Sources & Issues"]
    assert not any(
        "No writable slot" in str(cell) for row in sheet.iter_rows(values_only=True) for cell in row
    )
    assert not any(cell.value == f"Quote!{removed['coord']}" for cell in sheet["A"])


async def test_xlsx_pipeline_uses_a_confirmed_tag_but_preserves_the_numbered_slot(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_a_xlsx_quote")
    [template_id] = world.template_ids()
    template = next(f for f in world.package.files if f.id == template_id)
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["Parameter", "Item 1", "Item 2"])
    sheet.append(["Set pressure (barg)", None, None])
    sheet.append(["Body material", None, None])
    for row in sheet.iter_rows(min_row=2, min_col=2):
        for cell in row:
            cell.border = Border(bottom=Side(style="thin"))
    sheet["B1"].comment = Comment("Equipment tag: PSV-401", "Manufacturer")
    buff = io.BytesIO()
    workbook.save(buff)
    world.prepared[template_id] = buff.getvalue()
    template.sha256 = hashlib.sha256(buff.getvalue()).hexdigest()

    [source, *_] = [f for f in world.package.files if f.role is FileRole.SOURCE]
    path = output_path(SETTINGS, PACKAGE_ID, source.id)
    document = json.loads(world.outputs.blobs[path])
    document["blocks"] = [
        {
            "text": "| PSV-401 | Set pressure: 12 barg |\n| PSV-402 | Set pressure: 30 barg |",
            "method": "native",
            "page": 1,
        }
    ]
    world.outputs.blobs[path] = json.dumps(document).encode()
    world.answers.clear()
    world.answers.update(
        {
            ("set_pressure", "Item 1"): [
                ("extracted", "12", "barg", "12 barg"),
                ("extracted", "30", "barg", "30 barg"),
            ],
            ("set_pressure", "Item 2"): [("extracted", "30", "barg", "30 barg")],
        }
    )
    await world_run(world)

    assert world.job.status is JobStatus.SUCCEEDED
    item_payloads = [p["line_item"] for p in world.field_model.payloads]
    assert any(
        item["key"] == "Item 1" and item["evidence_tag"] == "PSV-401" for item in item_payloads
    )
    filled = next(b for p, b in world.outputs.blobs.items() if p.startswith("filled_template/"))
    output = load_workbook(io.BytesIO(filled))["Sheet"]
    assert output["B1"].value == "Item 1"
    assert output["B1"].comment.text == "Equipment tag: PSV-401"
    assert output["B2"].value == 12 and output["C2"].value is None
    assert "template note at Sheet!B1" in output["B2"].comment.text
    assert 'Quote: "12 barg"' in output["B2"].comment.text


async def test_same_named_templates_get_distinct_coverage_rows(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    original = next(f for f in world.package.files if f.role is FileRole.TEMPLATE_TO_FILL)
    copy = original.model_copy(update={"id": "t-copy", "name": f"other/{original.name}"})
    world.package.files.append(copy)
    world.prepared[copy.id] = world.prepared[original.id]
    await world_run(world)
    assert world.job.status is JobStatus.SUCCEEDED
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    labels = [r.cells[0].text for r in report.tables[0].rows[1:-1]]
    expected = {name for _, name in output_names(world.package.files).values()}
    assert len(labels) == 2 and set(labels) == expected


async def test_a_template_without_detected_slots_reports_not_applicable_coverage(
    world_run: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing as processing

    real = processing.parse_template

    def no_slots(file: PackageFile, data: bytes) -> Any:
        template = real(file, data)
        assert template.xlsx is not None
        template.xlsx.schema.fields.clear()
        template.xlsx.slots.clear()
        return template

    world = build_world("package_a_xlsx_quote")
    monkeypatch.setattr(processing, "parse_template", no_slots)
    run = await world_run(world)
    assert not run.failed and world.job.status is JobStatus.SUCCEEDED
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    rows = [[c.text for c in r.cells] for r in report.tables[0].rows]
    assert rows[1][1] == "0" and rows[1][6] == "N/A"
    assert rows[-1][0] == "Package total" and rows[-1][6] == "N/A"


async def test_a_static_only_docx_form_reports_not_applicable_coverage(
    world_run: Callable[..., Any],
) -> None:
    world = build_world("package_b_docx_form")
    template_id = world.template_ids()[0]
    static = Document()
    static.add_paragraph("General conditions. No response is requested in this document.")
    buffer = io.BytesIO()
    static.save(buffer)
    data = buffer.getvalue()
    world.prepared[template_id] = data
    file = next(f for f in world.package.files if f.id == template_id)
    file.sha256 = hashlib.sha256(data).hexdigest()
    run = await world_run(world)
    assert not run.failed and world.job.status is JobStatus.SUCCEEDED
    report = Document(io.BytesIO(world.outputs.blobs[f"summary_report/{PACKAGE_ID}/{REPORT_NAME}"]))
    rows = [[c.text for c in r.cells] for r in report.tables[0].rows]
    assert rows[1][1] == "0" and rows[1][6] == "N/A"
    assert rows[-1][0] == "Package total" and rows[-1][6] == "N/A"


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


def test_grid_without_slots_becomes_a_content_free_job_issue() -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Border, Side

    from src.functions.processing import _grid_issues, parse_template

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for col, head in enumerate(["Section", "Item 1", "Item 2"], 1):
        ws.cell(1, col, head)
    ws["A2"] = "Secret-looking lone title"
    for r in (2, 3, 4):
        ws.cell(r, 2).border = Border(*(Side(style="thin"),) * 4)
    buffer = io.BytesIO()
    wb.save(buffer)
    file = _file("t1", "forms/Quote.xlsx")
    issues = _grid_issues(file, parse_template(file, buffer.getvalue()))
    assert [(i.code, i.path, i.file_id) for i in issues] == [
        ("template_grid_without_slots", "Sheet!A1:C1", "t1")
    ]
    assert "Quote" in issues[0].message and "Secret" not in issues[0].message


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


def orchestration_calls(
    plan: dict[str, Any], fail_on: str | None = None, stop_at_record: int | None = None
) -> list[tuple[str, Any]]:
    generator = processing_orchestration(FakeContext({"package_id": "p", "job_id": "j"}))
    calls: list[tuple[str, Any]] = []
    records = 0
    item = next(generator)
    try:
        while True:
            assert isinstance(item, Call | All)
            batch = item.calls if isinstance(item, All) else [item]
            calls.extend((c.name, c.payload) for c in batch)
            if fail_on and any(c.name == fail_on for c in batch):
                item = generator.throw(RuntimeError("boom"))
                continue
            results: list[Any] = []
            for c in batch:
                if c.name == "processing_record_activity":
                    records += 1
                    results.append(records != stop_at_record)  # False: the Job was cancelled
                elif c.name == "processing_start_activity":
                    results.append(plan)
                else:
                    results.append({"usage": [], "seconds": 0})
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


def test_orchestrator_ends_quietly_when_a_step_record_reports_a_finished_job() -> None:
    for stop in (1, 3, 6):
        calls = [n for n, _ in orchestration_calls(_plan(), stop_at_record=stop)]
        assert calls.count("processing_record_activity") == stop
        assert calls[-1] == "processing_record_activity"  # no more steps, completion or failure
    generator = processing_orchestration(FakeContext({"package_id": "p", "job_id": "j"}))
    next(generator)
    writing = generator.send(_plan(done=list(SKIPPABLE), sources=[], templates=[]))
    assert isinstance(writing, All)
    record = generator.send([{"usage": [], "seconds": 0}])
    assert isinstance(record, Call) and record.name == "processing_record_activity"
    failure = generator.send("yes")  # anything but a boolean is a protocol error
    assert isinstance(failure, Call) and failure.name == "processing_failure_activity"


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


async def test_failing_a_job_does_not_need_the_blob_client(
    functions: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.functions.processing_backends as backends

    world = build_world("package_b_docx_form")

    async def no_blobs() -> None:
        raise RuntimeError("TRA_STORAGE_BLOB_ENDPOINT is missing")

    world.initialize_storage = no_blobs  # type: ignore[method-assign]
    monkeypatch.setattr(backends, "ProcessingBackends", lambda settings: world)
    await functions["processing_failure_activity"](
        {"package_id": PACKAGE_ID, "job_id": JOB_ID, "step": "summary"}
    )
    assert world.job.status is JobStatus.FAILED and world.job.errors[0].step == "summary"


def test_guard_logs_http_status_and_error_code_but_never_the_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.functions.processing import _guard
    from src.shared.schemas import JobMessage

    class ServiceError(Exception):
        status_code = 400
        code = "content_filter"

    caplog.set_level(logging.DEBUG)
    message = JobMessage(package_id="p" * 32, job_id="j" * 32)
    with pytest.raises(RuntimeError, match="summary"), _guard("summary", message):
        raise ServiceError("SECRET tender text in the service message")
    text = " ".join(str(r.__dict__) + r.getMessage() for r in caplog.records)
    assert "content_filter" in text and "400" in text and "ServiceError" in text
    assert "SECRET" not in text


def test_summary_notes_keep_the_total_and_the_type_of_withheld_findings() -> None:
    from src.commercial.summary import SummaryIssue
    from src.functions.processing import _issue_notes

    notes = _issue_notes(
        [
            SummaryIssue("item_unverified", 2, "guarantees"),
            SummaryIssue("item_unverified", 3, "risks"),
            SummaryIssue("item_unverified", 1, "guarantees"),
            SummaryIssue("extraction_missing", file_id="f1"),
            SummaryIssue("extraction_missing", file_id="f2"),
            SummaryIssue("extraction_invalid", file_id="f3"),
        ]
    )
    assert len(notes) == 3
    assert "6 proposed item(s) or risk(s) could not be verified" in notes[0]
    assert "guarantees: 3, risks: 3" in notes[0]
    assert "2 source file(s) was missing" in notes[1]
    assert "1 source file(s) was invalid" in notes[2]


def test_excluded_passages_of_one_document_become_one_note_with_every_location() -> None:
    from src.functions.processing import _excluded_notes

    def issue(path: str, stem: str = "general_notes", count: str = "") -> PreparationIssue:
        return PreparationIssue(
            code="passage_excluded",
            message=(
                f"Excluded from the tender summary: '{stem}' ({path}) {count}was rejected by the "
                "content filter. No value was taken from it in this step."
            ),
            path=path,
            file_id=stem,
        )

    issues = [
        issue("paragraph 4"),
        issue("paragraph 9"),
        issue("paragraph 4", count="[2 passages] "),
        issue("p. 2", "other"),
        PreparationIssue(code="findings_rejected", message="Catalog: 1 finding(s) not used."),
    ]
    notes = _excluded_notes(issues)
    assert len(notes) == 3
    assert "'general_notes': 4 passage(s) (paragraph 4; paragraph 9)" in notes[0]
    assert "'other': 1 passage(s) (p. 2)" in notes[1]
    assert notes[2] == "Catalog: 1 finding(s) not used."


def test_same_named_documents_with_different_file_ids_are_not_merged() -> None:
    from src.functions.processing import _excluded_notes

    def issue(file_id: str) -> PreparationIssue:
        return PreparationIssue(
            code="passage_excluded",
            message=(
                "Excluded from the tender summary: 'terms' (p. 2) was rejected by the "
                "content filter. No value was taken from it in this step."
            ),
            path="p. 2",
            file_id=file_id,
        )

    notes = _excluded_notes([issue("terms_pdf"), issue("terms_pptx")])
    assert len(notes) == 2 and all("1 passage(s) (p. 2)" in n for n in notes)


def test_two_passages_on_one_page_stay_two_passages_through_the_job_issues() -> None:
    from src.functions.processing import _excluded_issues, _excluded_notes, _merge_issues
    from src.shared.content_filter import ExcludedPassage

    same_page = [ExcludedPassage("terms.pdf", 2, None, "f1")] * 2
    issues = _merge_issues([_excluded_issues("summary", same_page)])
    [note] = _excluded_notes(issues)
    assert "2 passage(s) (page 2)" in note
