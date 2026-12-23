"""Processing-job activity bodies (ORC-01): the Durable pipeline behind ``processing_orchestrator``.

The orchestrator (``worker.processing_orchestration``) only coordinates and passes IDs and small
usage summaries. Everything here runs in activities and follows four rules:

* **Idempotent.** Each model-calling activity stores its result under a deterministic path and
  returns that stored result when it already exists, so a replay or a duplicate delivery never
  repeats a model call. Search entries are written by ``index_file`` with deterministic chunk ids;
  output files have deterministic names and are overwritten, never added to.
* **Job transitions only in sequential activities** (``start_processing``, ``record_step``,
  ``complete_processing``, ``fail_processing``), so parallel fan-out activities never race on the
  ``Job`` document. Token usage and cost are recomputed from the per-step records each time, so
  a replayed record never double counts.
* **Content-free.** Logs carry IDs, counts, durations, tokens and cost only. Activities raise a
  fixed message and never chain the original exception, so document text cannot reach logs or the
  Durable history.
* **Stored state is package-scoped.** A retry (a new Job for the same package) finds the earlier
  attempt's step records and artifacts and skips those steps; roles are locked once processing
  starts, so the inputs cannot differ.

Models are reached only through the injectable interfaces of the called modules.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from src.commercial.model import StructuredModel
from src.commercial.summary import GROUPS, SummaryIssue, build_tender_summary
from src.extraction.fields import (
    FieldExtractor,
    FieldGroup,
    FieldKey,
    LineItemSlots,
    build_groups,
    docx_markers,
    extract_group,
    marker_value,
    schema_keys,
    xlsx_markers,
)
from src.functions.steps import SKIPPABLE, STEPS
from src.functions.valve_workbook import (
    applicable_keys,
    datasheet_context,
    load_inventory,
    source_group,
    valve_groups,
    valve_values,
)
from src.ingestion.index import ChunkIndex, Embedder, IndexOutputs, index_file
from src.response.answers import answer_form
from src.response.deviations import docx_row_headers
from src.shared.config import Settings
from src.shared.content_filter import ExcludedPassage, error_code, http_status
from src.shared.failure import record_failure
from src.shared.progress import (
    StageDef,
    ensure_stages,
    fail_running,
    finish_job,
    finish_stage,
    record_unit,
    reset_running,
    reset_stage,
    restart_stage,
    set_total,
    start_stage,
    utc_now,
)
from src.shared.safe_logging import get_logger
from src.shared.schemas import (
    DraftDeviation,
    FieldSchema,
    FieldValue,
    FileRole,
    Job,
    JobError,
    JobMessage,
    JobStatus,
    ManufacturerProfile,
    PackageFile,
    PreparationIssue,
    PreparedPackage,
    TenderSummary,
    TokenUsage,
)
from src.shared.usage import estimate_cost, merge_usage
from src.suggestions.suggest import CatalogRetriever, record_rejections, suggest_fields
from src.templates.docx_parser import DocxFormError, DocxFormParse, parse_docx_form
from src.templates.valve_workbook import ValveBindings, WorkbookInventory, bind_valves
from src.templates.xlsx_parser import ParsedXlsxTemplate, TemplateParseError, parse_xlsx_template
from src.writers.coverage import TemplateCoverage, docx_coverage, xlsx_coverage
from src.writers.docx_writer import write_docx_form
from src.writers.summary_report import summary_report_bytes
from src.writers.xlsx_writer import write_xlsx

log = get_logger("processing")

PROGRESS: Final = {
    "template_parsing": 10,
    "indexing": 25,
    "summary": 40,
    "field_extraction": 65,
    "catalog_suggestions": 75,
    "form_answering": 85,
    "writing": 95,
}
STEP_LABELS: Final = {
    "template_parsing": "template parsing",
    "indexing": "search indexing",
    "summary": "tender summary",
    "field_extraction": "field extraction",
    "catalog_suggestions": "catalog suggestions",
    "form_answering": "form answering",
    "writing": "output writing",
}
TERMINAL: Final = (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED)
# The stages the page shows, one per step (same keys as ``steps.STEPS``). Labels are fixed text;
# the page adds the counts ("3 of 6 files") and the timing.
STAGES: Final = (
    StageDef("template_parsing", "Reading the marked templates"),
    StageDef("indexing", "Indexing source files", "files"),
    StageDef("summary", "Analysing the tender summary and risks", "summary groups"),
    StageDef("field_extraction", "Extracting values for the template fields", "field groups"),
    StageDef("catalog_suggestions", "Adding catalog suggestions", "templates"),
    StageDef("form_answering", "Drafting answers in the Contractor's forms", "templates"),
    StageDef("writing", "Writing the output files", "files"),
)

# Output layout served by the web API: ``outputs/<kind>/<package_id>/<name>`` (see
# ``webapp.models.OutputKind``; a test keeps these in step). XLSX quote templates become filled
# templates, DOCX Contractor forms become draft answers.
KIND_FILLED_TEMPLATE: Final = "filled_template"
KIND_DRAFT_ANSWERS: Final = "draft_answers"
KIND_SUMMARY_REPORT: Final = "summary_report"
OUTPUT_KINDS: Final = (KIND_FILLED_TEMPLATE, KIND_DRAFT_ANSWERS, KIND_SUMMARY_REPORT)
REPORT_NAME: Final = "Tender summary and risk report.docx"
WORK_PREFIX: Final = "processing"
# Bump when a change to the evidence rules (extraction, role validation, answering) means stored
# step results could differ; a retry then recomputes them instead of reusing the old ones.
EVIDENCE_POLICY_VERSION: Final = "9"
# Step results derived from the evidence rules; indexing depends on the files alone and is kept.
_POLICY_STEPS: Final = ("summary", "field_extraction", "catalog_suggestions", "form_answering")
_SUGGEST: Final = "catalog_suggestions"

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\Z")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._() -]+")
MAX_NAMED_FILES = 3
MAX_NOTE_LOCATIONS = 5
STALE_READ_ATTEMPTS = 4
STALE_READ_WAIT_SECONDS = 2.0


class StepUsage(BaseModel):
    """What an activity reports back to the orchestrator: tokens and time, never content.

    ``issues`` are small, content-free findings (passages excluded after a content-filter
    rejection: document and location only) that end up on the Job and in the report.
    """

    model_config = ConfigDict(extra="forbid")

    usage: list[TokenUsage] = Field(default_factory=list)
    seconds: float = Field(default=0.0, ge=0)
    # Dropped model findings by reason code (counts only, never the rejected text).
    rejections: dict[str, int] = Field(default_factory=dict)
    issues: list[PreparationIssue] = Field(default_factory=list)


class StepRecord(StepUsage):
    step: str


class TemplateRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    groups: int = Field(ge=0)


class Plan(BaseModel):
    """IDs and counts the orchestrator needs; ``stop`` ends it without further work."""

    model_config = ConfigDict(extra="forbid")

    stop: bool = False
    done: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    templates: list[TemplateRef] = Field(default_factory=list)


class GroupArtifact(StepUsage):
    values: list[FieldValue]


class SuggestionArtifact(StepUsage):
    values: list[FieldValue]  # merged extraction values for the whole template
    suggestions: list[FieldValue]


class SummaryArtifact(StepUsage):
    summary: TenderSummary
    drafts: list[DraftDeviation]
    notes: list[str] = Field(default_factory=list)  # discarded or missing model results


class AnswerArtifact(StepUsage):
    values: list[FieldValue]
    notes: list[str] = Field(default_factory=list)  # fixed, content-free remarks for the report


class CoverageArtifact(BaseModel):
    """Counts only: the writer outcome behind a saved form, for the report to read back."""

    required: int = Field(ge=0)
    extracted: int = Field(ge=0)
    suggested: int = Field(ge=0)
    profile: int = Field(ge=0)
    skipped: int = Field(ge=0)


class ProcessingStore(IndexOutputs, Protocol):
    async def write(self, path: str, data: bytes) -> None: ...

    async def delete_prefix(self, prefix: str) -> None: ...


class ProcessingBackend(Protocol):
    @property
    def outputs(self) -> ProcessingStore: ...
    @property
    def index(self) -> ChunkIndex: ...
    @property
    def embedder(self) -> Embedder: ...
    @property
    def field_model(self) -> FieldExtractor: ...
    @property
    def suggestion_model(self) -> FieldExtractor: ...
    @property
    def structured_model(self) -> StructuredModel: ...
    @property
    def catalog(self) -> CatalogRetriever: ...

    async def get_package(self, package_id: str) -> PreparedPackage: ...
    async def get_job(self, message: JobMessage) -> Job: ...
    async def save_job(self, job: Job) -> None: ...
    async def update_job(self, message: JobMessage, change: Callable[[Job], None]) -> None: ...
    async def record_failure_raw(
        self, message: JobMessage, error: JobError, *, package: bool
    ) -> None: ...
    async def read_prepared(self, package_id: str, file_id: str) -> bytes: ...
    async def load_profile(self) -> ManufacturerProfile: ...


# --- paths and names ------------------------------------------------------------------------


def _check(*ids: str) -> None:
    if not all(_ID.fullmatch(value) for value in ids):
        raise ValueError("Unsafe identifier")


def step_path(package_id: str, step: str) -> str:
    _check(package_id)
    return f"{WORK_PREFIX}/{package_id}/steps/{step}.json"


def summary_path(package_id: str) -> str:
    _check(package_id)
    return f"{WORK_PREFIX}/{package_id}/summary.json"


def _template_path(package_id: str, file_id: str, name: str) -> str:
    _check(package_id, file_id)
    return f"{WORK_PREFIX}/{package_id}/templates/{file_id}/{name}"


def indexed_path(package_id: str, file_id: str) -> str:
    _check(package_id, file_id)
    return f"{WORK_PREFIX}/{package_id}/indexed/{file_id}.json"


def policy_path(package_id: str) -> str:
    _check(package_id)
    return f"{WORK_PREFIX}/{package_id}/policy.json"


def group_path(package_id: str, file_id: str, group_no: int) -> str:
    return _template_path(package_id, file_id, f"groups/{group_no}.json")


def suggestions_path(package_id: str, file_id: str) -> str:
    return _template_path(package_id, file_id, "suggestions.json")


def answers_path(package_id: str, file_id: str) -> str:
    return _template_path(package_id, file_id, "answers.json")


def coverage_path(package_id: str, file_id: str) -> str:
    return _template_path(package_id, file_id, "coverage.json")


def valve_inventory_path(package_id: str) -> str:
    _check(package_id)
    return f"{WORK_PREFIX}/{package_id}/templates/valve-inventory.json"


def template_kind(file: PackageFile) -> Literal["xlsx", "docx"] | None:
    name = file.name.lower()
    if name.endswith(".xlsx"):
        return "xlsx"
    if name.endswith(".docx"):
        return "docx"
    return None


def _safe_stem(name: str) -> str:
    base = re.split(r"[\\/]", name)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return _UNSAFE_NAME.sub("_", stem).strip(" ._")[:100] or "template"


def output_names(files: Sequence[PackageFile]) -> dict[str, tuple[str, str]]:
    """``file_id -> (kind, name)`` for every marked template; deterministic and collision-free."""
    names: dict[str, tuple[str, str]] = {}
    used: set[tuple[str, str]] = set()
    for file in sorted((f for f in files if f.role is FileRole.TEMPLATE_TO_FILL), key=_by_id):
        kind = template_kind(file)
        if kind is None:
            raise ValueError("Unsupported template format")
        folder = KIND_FILLED_TEMPLATE if kind == "xlsx" else KIND_DRAFT_ANSWERS
        suffix = "filled" if kind == "xlsx" else "draft answers"
        stem = _safe_stem(file.name)
        name = f"{stem} - {suffix}.{kind}"
        if (folder, name) in used:
            name = f"{stem} - {suffix} ({file.id}).{kind}"
        used.add((folder, name))
        names[file.id] = (folder, name)
    return names


def _by_id(file: PackageFile) -> str:
    return file.id


def output_path(package_id: str, kind: str, name: str) -> str:
    _check(package_id)
    return f"{kind}/{package_id}/{name}"


# --- helpers --------------------------------------------------------------------------------


@contextmanager
def _guard(step: str, message: JobMessage) -> Iterator[None]:
    """Fixed, content-free failure: no original text in logs or Durable history."""
    try:
        yield
    except Exception as exc:
        log.error(
            "processing.activity_failed",
            package_id=message.package_id,
            job_id=message.job_id,
            step=step,
            error_type=type(exc).__name__,
            http_status=http_status(exc),
            error_code=error_code(exc),
        )
        raise RuntimeError(f"Processing step {step} failed") from None


async def _read[M: BaseModel](store: ProcessingStore, path: str, model: type[M]) -> M | None:
    raw = await store.read(path)
    return None if raw is None else model.model_validate_json(raw)


async def _require[M: BaseModel](store: ProcessingStore, path: str, model: type[M]) -> M:
    found = await _read(store, path, model)
    if found is None:
        raise ValueError("A required processing result is missing")
    return found


async def _write(store: ProcessingStore, path: str, model: BaseModel) -> None:
    await store.write(path, model.model_dump_json().encode())


def _issue_notes(issues: Sequence[SummaryIssue]) -> list[str]:
    """Fixed wording for what the summary dropped, with totals; never document or model text."""
    notes: list[str] = []
    unverified = [i for i in issues if i.code == "item_unverified"]
    if unverified:
        total = sum(i.count for i in unverified)
        by_group = Counter[str]()
        for i in unverified:
            by_group[i.group or "unspecified"] += i.count
        detail = ", ".join(f"{g}: {n}" for g, n in sorted(by_group.items()))
        notes.append(
            f"Tender summary: {total} proposed item(s) or risk(s) could not be verified "
            f"against the source text and were discarded ({detail})."
        )
    for code, reason in (("extraction_missing", "missing"), ("extraction_invalid", "invalid")):
        n = sum(1 for i in issues if i.code == code)
        if n:
            notes.append(
                f"Tender summary: the extracted text of {n} source file(s) was {reason}, "
                "so their VTA/VTC markers were not scanned."
            )
    notes.extend(
        _issue_note(i)
        for i in issues
        if i.code not in ("item_unverified", "extraction_missing", "extraction_invalid")
    )
    return notes


def _issue_note(issue: SummaryIssue) -> str:
    """Fixed wording for one summary issue; it never repeats document or model text."""
    return f"Tender summary: {issue.count} issue(s) while analysing the package."


def _excluded_notes(issues: Sequence[PreparationIssue]) -> list[str]:
    """Report notes for the issues; excluded passages of one document and step become one note.

    The note keeps the number of rejected passages and their (content-free) locations. The
    document is told apart by its file id, not by the message head, which only holds a
    sanitised name; an issue without a file id is never merged.
    """
    entries: list[str | tuple[str, dict[str, int]]] = []  # a plain note, or a head with places
    heads: dict[tuple[str, str], dict[str, int]] = {}  # location -> rejected passages there
    for issue in issues:
        path, file_id = issue.path, issue.file_id
        marker = f" ({path}) "
        if (
            issue.code != "passage_excluded"
            or not path
            or not file_id
            or marker not in issue.message
        ):
            entries.append(issue.message)
            continue
        head, rest = issue.message.split(marker, 1)
        counted = re.match(r"\[(\d+) passages\] ", rest)
        key = (file_id, head)
        if key not in heads:
            heads[key] = {}
            entries.append((head, heads[key]))
        heads[key][path] = heads[key].get(path, 0) + (int(counted.group(1)) if counted else 1)
    result: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            result.append(entry)
            continue
        head, places = entry
        shown = "; ".join(list(places)[:MAX_NOTE_LOCATIONS])
        more = len(places) - MAX_NOTE_LOCATIONS
        where = shown + (f" and {more} more" if more > 0 else "")
        passages = sum(places.values())
        result.append(
            f"{head}: {passages} passage(s) ({where}) were rejected by "
            "the content filter. No value was taken from them in this step; anything that "
            "depended on them is reported as not specified."
        )
    return result


def _labelled(usage: Sequence[TokenUsage], prompt: str) -> list[TokenUsage]:
    """Name the prompt in each entry so prompts sharing a deployment stay separate in the Job."""
    return [
        u.model_copy(update={"prompt_version": f"{prompt}:{u.prompt_version}"})
        if u.prompt_version
        else u
        for u in usage
    ]


def _usage_of(artifact: StepUsage) -> StepUsage:
    return StepUsage(
        usage=artifact.usage,
        seconds=artifact.seconds,
        rejections=artifact.rejections,
        issues=artifact.issues,
    )


def _merge_rejections(results: Iterable[StepUsage]) -> dict[str, int]:
    total: Counter[str] = Counter()
    for result in results:
        total.update(result.rejections)
    return dict(sorted(total.items()))


def _rejection_issues(step: str, counts: dict[str, int]) -> list[PreparationIssue]:
    """One content-free issue for the step: how many findings were dropped, per reason code."""
    if not counts:
        return []
    detail = ", ".join(f"{code}: {n}" for code, n in counts.items())
    return [
        PreparationIssue(
            code="findings_rejected",
            message=(
                f"{STEP_LABELS[step].capitalize()}: {sum(counts.values())} proposed finding(s) "
                f"were not used ({detail}). "
                "The reason codes are listed per field on the Sources & Issues sheet."
            ),
        )
    ]


def _excluded_issues(step: str, excluded: Sequence[ExcludedPassage]) -> list[PreparationIssue]:
    """One issue per place with excluded passages: where it is and how many, never what it says.

    Passages on the same page share a location; the count rides in the message so merging
    identical issues cannot make several rejected passages look like one.
    """
    counts = Counter((p.catalog, p.document, p.file_id, p.location) for p in excluded)
    return [
        PreparationIssue(
            code="passage_excluded",
            message=(
                f"Excluded from the {STEP_LABELS[step]}: "
                f"{'catalog document ' if catalog else ''}'{_safe_stem(document)}' "
                f"({location}) {f'[{n} passages] ' if n > 1 else ''}was rejected by the content "
                "filter. No value was taken from it in this step; anything that depended on it "
                "is reported as not specified."
            ),
            path=location,
            file_id=file_id,
        )
        for (catalog, document, file_id, location), n in counts.items()
    ]


def _grid_issues(file: PackageFile, template: LoadedTemplate) -> list[PreparationIssue]:
    """Report XLSX grid and tag-note issues without including cell or note text."""
    if template.xlsx is None:
        return []
    return [
        PreparationIssue(
            code=w.code,
            message=f"'{_safe_stem(file.name)}' ({w.location}): {w.message}",
            path=w.location,
            file_id=file.id,
        )
        for w in template.xlsx.warnings
    ]


def _merge_issues(groups: Iterable[Sequence[PreparationIssue]]) -> list[PreparationIssue]:
    merged: list[PreparationIssue] = []
    for issues in groups:
        merged.extend(i for i in issues if i not in merged)
    return merged


async def _require_current(backend: ProcessingBackend, message: JobMessage) -> PreparedPackage:
    """The package for this Job, refusing to work once its deletion has been requested.

    The pointer may be read from a lagging replica (Cosmos Session consistency): re-read for a
    short, bounded time, then fail visibly so the Job is marked failed rather than left queued.
    """
    for attempt in range(STALE_READ_ATTEMPTS):
        package = await backend.get_package(message.package_id)
        if package.deletion_requested_at is not None:
            raise ValueError("Package deletion has been requested")
        if package.processing_job_id == message.job_id:
            return package
        if attempt + 1 < STALE_READ_ATTEMPTS:
            await asyncio.sleep(STALE_READ_WAIT_SECONDS)
    raise ValueError("Processing job is not the package's current job")


def _sources(package: PreparedPackage) -> dict[str, PackageFile]:
    """Files whose content counts as source material, decided by role assignment.

    A duplicate shares the extraction and index entries of its first copy, so a source copy is
    represented by its first copy. A file with the same bytes as a template to fill is never
    evidence, whichever copy the user marked as the template: the form's own prompts would
    otherwise be quoted back as its answers. Only identical bytes count; similar names or
    distinct revisions stay usable.
    """
    by_id = {f.id: f for f in package.files}
    templates = [f for f in package.files if f.role is FileRole.TEMPLATE_TO_FILL]
    template_hashes = {f.sha256 for f in templates}
    template_ids = {f.duplicate_of or f.id for f in templates}
    found: dict[str, PackageFile] = {}
    for file in package.files:
        if file.role is not FileRole.SOURCE:
            continue
        canonical = by_id.get(file.duplicate_of) if file.duplicate_of else file
        if canonical is None:
            continue
        if canonical.id in template_ids or {file.sha256, canonical.sha256} & template_hashes:
            continue
        if canonical.role is FileRole.SOURCE:
            found[canonical.id] = canonical
        else:
            found[canonical.id] = canonical.model_copy(
                update={"role": FileRole.SOURCE, "duplicate_of": None}
            )
    return found


def _template_file(package: PreparedPackage, file_id: str) -> PackageFile:
    file = next(
        (f for f in package.files if f.id == file_id and f.role is FileRole.TEMPLATE_TO_FILL),
        None,
    )
    if file is None:
        raise ValueError("Template file not found")
    return file


# --- templates ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ValveWork:
    inventory: WorkbookInventory
    bindings: ValveBindings


@dataclass(frozen=True)
class LoadedTemplate:
    kind: Literal["xlsx", "docx"]
    data: bytes
    schema: FieldSchema
    markers: dict[FieldKey, str]
    xlsx: ParsedXlsxTemplate | None = None
    docx: DocxFormParse | None = None
    valves: ValveWork | None = None

    @property
    def line_item_slots(self) -> LineItemSlots | None:
        return self.xlsx.slots if self.xlsx is not None else None


def parse_template(file: PackageFile, data: bytes) -> LoadedTemplate:
    """Deterministic: the same bytes always give the same schema, markers and slots."""
    kind = template_kind(file)
    if kind == "xlsx":
        parsed = parse_xlsx_template(data, file.id)
        return LoadedTemplate(kind, data, parsed.schema, xlsx_markers(parsed, data), xlsx=parsed)
    if kind == "docx":
        form = parse_docx_form(data, file.id)
        return LoadedTemplate(kind, data, form.schema, docx_markers(form), docx=form)
    raise ValueError("Unsupported template format")


async def _load_template(
    backend: ProcessingBackend, package: PreparedPackage, file_id: str
) -> LoadedTemplate:
    file = _template_file(package, file_id)
    template = parse_template(file, await backend.read_prepared(package.id, file.id))
    if template.xlsx and template.xlsx.valve_slots:
        inventory = await _require(
            backend.outputs, valve_inventory_path(package.id), WorkbookInventory
        )
        template = _with_valves(template, inventory)
    return template


def _with_valves(template: LoadedTemplate, inventory: WorkbookInventory) -> LoadedTemplate:
    if template.xlsx is None:
        raise ValueError("Expected an XLSX valve worksheet")
    return replace(template, valves=ValveWork(inventory, bind_valves(template.xlsx, inventory)))


def template_groups(template: LoadedTemplate) -> list[FieldGroup]:
    """Field groups to extract; slots already holding a template VTA/VTC marker are not asked."""
    if template.valves and template.xlsx:
        return valve_groups(template.xlsx, template.valves.bindings, template.markers)
    return build_groups(
        template.schema,
        template.markers,
        line_item_slots=template.line_item_slots,
        item_tags=template.xlsx.item_tags if template.xlsx is not None else None,
    )


def merge_extraction(
    template: LoadedTemplate, artifacts: Sequence[GroupArtifact]
) -> list[FieldValue]:
    """Group results plus kept template markers, one value per slot in schema order."""
    wanted: list[FieldKey]
    if template.valves and template.xlsx:
        applicable = applicable_keys(template.xlsx, template.valves.bindings)
        wanted = [
            (field.field_id, key)
            for field in template.schema.fields
            for key in template.xlsx.slots.get(field.field_id, {})
            if (field.field_id, key) in applicable
        ]
    else:
        wanted = schema_keys(template.schema, template.line_item_slots)
    produced = {(v.field_id, v.line_item_key): v for a in artifacts for v in a.values}
    for key, text in template.markers.items():
        if key in wanted:
            produced[key] = marker_value(key, text)
    return [produced[key] for key in wanted if key in produced]


# --- job helpers ----------------------------------------------------------------------------


async def _records(store: ProcessingStore, package_id: str) -> dict[str, StepRecord]:
    found: dict[str, StepRecord] = {}
    for step in STEPS:
        record = await _read(store, step_path(package_id, step), StepRecord)
        if record is not None:
            found[step] = record
    return found


def _sync(
    job: Job,
    records: dict[str, StepRecord],
    settings: Settings,
    issues: list[PreparationIssue] | None = None,
) -> None:
    """Recompute completed steps, timings, tokens and cost from the stored records.

    ``writing`` is completed only by its own record activity: its outputs are deleted when a run
    is cancelled or fails, so a stored record alone does not mean the files exist. ``issues``
    (from ``_job_issues``) replace the Job's issues when given.
    """
    for step in STEPS:
        record = records.get(step)
        if record is not None:
            if step not in job.completed_steps and step != "writing":
                job.completed_steps.append(step)
            job.timings[step] = record.seconds
    job.token_usage = merge_usage(u for r in records.values() for u in r.usage)
    job.cost_estimate = estimate_cost(job.token_usage, settings.model_prices)
    if issues is not None:
        job.issues = issues


def _job_issues(package: PreparedPackage, records: dict[str, StepRecord]) -> list[PreparationIssue]:
    """Pages excluded while preparing the package, then what each processing step excluded."""
    pages = [i for i in package.preparation_issues if i.code == "page_excluded"]
    return _merge_issues([pages, *(records[s].issues for s in STEPS if s in records)])


def _advance(job: Job, step: str) -> None:
    if step not in job.completed_steps:
        job.completed_steps.append(step)
    job.status = JobStatus.RUNNING
    job.progress_percent = max(job.progress_percent, PROGRESS[step])
    job.current_step = next((s for s in STEPS if s not in job.completed_steps), None)


def _move_stages(job: Job, finished: str) -> None:
    """End the finished step's stage and start the next one (both are safe to repeat)."""
    now = utc_now()
    finish_stage(job, finished, now)
    if job.current_step is not None:
        start_stage(job, job.current_step, now)


async def _reject(backend: ProcessingBackend, job: Job, step: str, text: str) -> Plan:
    job.status = JobStatus.FAILED
    job.current_step = step
    error = JobError(step=step, message=text)
    if error not in job.errors:
        job.errors.append(error)
    now = utc_now()
    fail_running(job, now)
    finish_job(job, now)
    await backend.save_job(job)
    log.info("processing.rejected", job_id=job.job_id, package_id=job.package_id, step=step)
    return Plan(stop=True)


def _cancel_requested(package: PreparedPackage, job_id: str) -> bool:
    """A cancel request is recorded on the package; a retry moves the pointer and clears it."""
    return (
        package.processing_job_id == job_id and package.processing_cancel_requested_at is not None
    )


async def _remove_outputs(backend: ProcessingBackend, package_id: str) -> None:
    """Delete the downloadable files of a run that did not finish; stored step results stay.

    Deterministic names mean a later run would overwrite them anyway, and the API serves outputs
    only for a succeeded Job; removing them keeps a cancelled or failed run from leaving
    half-written deliverables in storage. Step results are kept so a retry resumes from them.
    """
    for kind in OUTPUT_KINDS:
        await backend.outputs.delete_prefix(output_path(package_id, kind, ""))


async def _cancel(backend: ProcessingBackend, job: Job) -> None:
    """End the Job as cancelled at a step boundary; repeatable (cleanup first, then the state)."""
    await _remove_outputs(backend, job.package_id)
    if "writing" in job.completed_steps:  # its files are gone; the timing and usage stay
        job.completed_steps.remove("writing")
        reset_stage(job, "writing")
    reset_running(job)  # a stage started at this boundary never ran
    job.status, job.cancel_requested, job.current_step = JobStatus.CANCELLED, True, None
    finish_job(job, utc_now())
    await backend.save_job(job)
    log.info("processing.cancelled", package_id=job.package_id, job_id=job.job_id)


def _named(files: Sequence[PackageFile]) -> str:
    shown = ", ".join(f"'{_safe_stem(f.name)}'" for f in files[:MAX_NAMED_FILES])
    return shown + (
        f" and {len(files) - MAX_NAMED_FILES} more" if len(files) > MAX_NAMED_FILES else ""
    )


# --- activities -----------------------------------------------------------------------------


async def _apply_evidence_policy(backend: ProcessingBackend, package_id: str, job: Job) -> None:
    """Discard stored step results made under another evidence-policy version.

    A retry reuses a package's stored results, so results from before a rule change (for example
    a value later rejected as the wrong party's) would otherwise reach the writer unchecked.
    Repeatable: the marker is written last, so an interrupted cleanup runs again.
    """
    marker = policy_path(package_id)
    if await backend.outputs.read(marker) == EVIDENCE_POLICY_VERSION.encode():
        return
    store = backend.outputs
    await store.delete_prefix(summary_path(package_id))
    await store.delete_prefix(f"{WORK_PREFIX}/{package_id}/templates/")
    for step in (*_POLICY_STEPS, "writing"):
        await store.delete_prefix(step_path(package_id, step))
        if step in job.completed_steps:
            job.completed_steps.remove(step)
        reset_stage(job, step)
    await _remove_outputs(backend, package_id)
    # The reset list is saved before the marker: once the marker is current the cleanup is not
    # repeated, so a Job still listing these steps as done would skip work whose results are gone.
    await backend.save_job(job)
    await store.write(marker, EVIDENCE_POLICY_VERSION.encode())
    log.info("processing.policy_cutover", package_id=package_id, job_id=job.job_id)


async def start_processing(
    message: JobMessage, backend: ProcessingBackend, settings: Settings
) -> Plan:
    """Check the handoff, reject unusable templates, parse the others and mark the Job running."""
    started = time.monotonic()
    with _guard("template_parsing", message):
        package = await backend.get_package(message.package_id)
        job = await backend.get_job(message)
        if job.status in TERMINAL or package.deletion_requested_at is not None:
            log.info(
                "processing.start_skipped", package_id=message.package_id, job_id=message.job_id
            )
            return Plan(stop=True)
        if package.processing_job_id != message.job_id:
            package = await _require_current(backend, message)
        if _cancel_requested(package, message.job_id):
            await _cancel(backend, job)
            return Plan(stop=True)
        await _apply_evidence_policy(backend, package.id, job)
        records = await _records(backend.outputs, package.id)
        _sync(job, records, settings, _job_issues(package, records))
        # A retry carries the earlier attempt's list; its writing is done only once written again.
        if "writing" in job.completed_steps:
            job.completed_steps.remove("writing")
        now = utc_now()
        # A re-delivered start for a Job that is already running keeps its clock, stages and counts.
        if job.status is JobStatus.QUEUED or not job.stages:
            job.started_at, job.finished_at = now, None
            ensure_stages(job, STAGES, now)
            restart_stage(job, "template_parsing", now)
        set_total(job, "indexing", len(_sources(package)))
        set_total(job, "summary", len(GROUPS))
        if package.preparation_status != "prepared":
            return await _reject(
                backend, job, "template_parsing", "Prepare the package before processing it."
            )
        templates = [f for f in package.files if f.role is FileRole.TEMPLATE_TO_FILL]
        unsupported = [f for f in templates if template_kind(f) is None]
        if unsupported:
            return await _reject(
                backend,
                job,
                "template_parsing",
                f"Template {_named(unsupported)} cannot be filled: only XLSX and DOCX forms are "
                "supported (PDF form filling is not available). Use it as a source document or "
                "remove its template role, then retry.",
            )
        job.status, job.current_step = JobStatus.RUNNING, "template_parsing"
        await backend.save_job(job)

        refs: list[TemplateRef] = []
        inventory: WorkbookInventory | None = None
        for file in sorted(templates, key=_by_id):
            try:
                template = parse_template(file, await backend.read_prepared(package.id, file.id))
            except (TemplateParseError, DocxFormError):
                return await _reject(
                    backend,
                    job,
                    "template_parsing",
                    f"Template {_named([file])} could not be read as a valid XLSX or DOCX form.",
                )
            if template.xlsx and template.xlsx.valve_slots:
                if inventory is None:
                    path = valve_inventory_path(package.id)
                    inventory = await _read(backend.outputs, path, WorkbookInventory)
                    if inventory is None:
                        inventory = await load_inventory(
                            package.id,
                            list(_sources(package).values()),
                            backend.outputs,
                            settings,
                            read_prepared=backend.read_prepared,
                        )
                        await _write(backend.outputs, path, inventory)
                template = _with_valves(template, inventory)
            refs.append(TemplateRef(id=file.id, groups=len(template_groups(template))))

        set_total(job, "field_extraction", sum(ref.groups for ref in refs))
        set_total(job, "catalog_suggestions", len(refs))
        set_total(job, "form_answering", len(refs))
        set_total(job, "writing", len(refs) + 1)  # each template plus the summary report
        job.timings["template_parsing"] = time.monotonic() - started
        _advance(job, "template_parsing")
        _move_stages(job, "template_parsing")
        # A cancel that arrived while the templates were read is honoured at this boundary.
        if _cancel_requested(await backend.get_package(message.package_id), message.job_id):
            await _cancel(backend, job)
            return Plan(stop=True)
        await backend.save_job(job)
        log.info(
            "processing.started",
            package_id=package.id,
            job_id=message.job_id,
            count=len(templates),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return Plan(
            done=[step for step in SKIPPABLE if step in records],
            sources=sorted(_sources(package)),
            templates=refs,
        )


async def index_source(
    message: JobMessage, file_id: str, backend: ProcessingBackend, settings: Settings
) -> StepUsage:
    """Index one source file into ``package-chunks``; idempotent by deterministic chunk ids."""
    with _guard("indexing", message):
        package = await _require_current(backend, message)
        file = _sources(package).get(file_id)
        if file is None:
            raise ValueError("Source file not found")
        path = indexed_path(package.id, file_id)
        cached = await _read(backend.outputs, path, StepUsage)
        if cached is not None:
            await record_unit(backend, message, "indexing", file_id, step="indexing")
            return cached
        outcome = await index_file(
            package_id=package.id,
            file=file,
            outputs=backend.outputs,
            embedder=backend.embedder,
            index=backend.index,
            settings=settings,
        )
        usage = (
            [
                TokenUsage(
                    deployment=settings.embeddings_deployment,
                    input_tokens=outcome.input_tokens,
                    output_tokens=0,
                )
            ]
            if outcome.input_tokens
            else []
        )
        result = StepUsage(usage=usage, seconds=outcome.duration_seconds)
        await _write(backend.outputs, path, result)
        await record_unit(backend, message, "indexing", file_id, step="indexing")
        return result


async def summarise(
    message: JobMessage, backend: ProcessingBackend, settings: Settings
) -> StepUsage:
    """Tender summary, risks and draft deviations for the whole package (one stored result)."""
    with _guard("summary", message):
        package = await _require_current(backend, message)
        path = summary_path(package.id)
        cached = await _read(backend.outputs, path, SummaryArtifact)
        if cached is not None:
            return _usage_of(cached)
        started = time.monotonic()

        async def group_done(key: str) -> None:
            await record_unit(backend, message, "summary", key, step="summary")

        analysis = await build_tender_summary(
            package_id=package.id,
            files=list(_sources(package).values()),
            index=backend.index,
            embedder=backend.embedder,
            outputs=backend.outputs,
            model=backend.structured_model,
            settings=settings,
            on_group_done=group_done,
        )
        artifact = SummaryArtifact(
            summary=analysis.summary,
            drafts=analysis.drafts,
            notes=_issue_notes(analysis.issues),
            usage=_labelled(analysis.token_usage, "tender_summary"),
            seconds=time.monotonic() - started,
            issues=_excluded_issues("summary", analysis.excluded),
        )
        await _write(backend.outputs, path, artifact)
        return _usage_of(artifact)


async def extract_template_group(
    message: JobMessage,
    file_id: str,
    group_no: int,
    backend: ProcessingBackend,
    settings: Settings,
) -> StepUsage:
    """Extract one field group of one template; the result is stored per group."""
    with _guard("field_extraction", message):
        package = await _require_current(backend, message)
        path = group_path(package.id, file_id, group_no)
        unit = f"{file_id}:{group_no}"
        cached = await _read(backend.outputs, path, GroupArtifact)
        if cached is not None:
            await record_unit(backend, message, "field_extraction", unit, step="field_extraction")
            return _usage_of(cached)
        template = await _load_template(backend, package, file_id)
        groups = template_groups(template)
        if not 0 <= group_no < len(groups):
            raise ValueError("Unknown field group")
        target = groups[group_no]
        group = (
            source_group(target, template.valves.bindings, template.valves.inventory)
            if template.valves
            else target
        )
        files = _sources(package)
        outcome = await extract_group(
            group,
            package_id=package.id,
            files=files,
            index=backend.index,
            embedder=backend.embedder,
            model=backend.field_model,
            settings=settings,
            datasheet_chunks=datasheet_context(group, template.valves.inventory, files)
            if template.valves
            else (),
        )
        artifact = GroupArtifact(
            values=valve_values(outcome.values, group, target)
            if template.valves
            else outcome.values,
            usage=_labelled(outcome.token_usage, "field_extraction"),
            seconds=outcome.duration_seconds,
            rejections=outcome.rejection_counts(),
            issues=_excluded_issues("field_extraction", outcome.excluded),
        )
        await _write(backend.outputs, path, artifact)
        await record_unit(backend, message, "field_extraction", unit, step="field_extraction")
        return _usage_of(artifact)


async def suggest_template(
    message: JobMessage, file_id: str, backend: ProcessingBackend, settings: Settings
) -> StepUsage:
    """Merge a template's extraction results and add catalog suggestions for its open fields."""
    with _guard("catalog_suggestions", message):
        package = await _require_current(backend, message)
        path = suggestions_path(package.id, file_id)
        cached = await _read(backend.outputs, path, SuggestionArtifact)
        if cached is not None:
            await record_unit(backend, message, _SUGGEST, file_id, step=_SUGGEST)
            return _usage_of(cached)
        template = await _load_template(backend, package, file_id)
        groups = [
            await _require(backend.outputs, group_path(package.id, file_id, n), GroupArtifact)
            for n in range(len(template_groups(template)))
        ]
        values = merge_extraction(template, groups)
        if template.valves:
            artifact = SuggestionArtifact(values=values, suggestions=[])
            await _write(backend.outputs, path, artifact)
            await record_unit(backend, message, _SUGGEST, file_id, step=_SUGGEST)
            return _usage_of(artifact)
        outcome = await suggest_fields(
            template.schema,
            values,
            catalog=backend.catalog,
            embedder=backend.embedder,
            model=backend.suggestion_model,
            settings=settings,
            line_item_slots=template.line_item_slots,
        )
        artifact = SuggestionArtifact(
            values=record_rejections(values, outcome.reasons, outcome.no_basis),
            suggestions=outcome.suggestions,
            usage=_labelled(outcome.token_usage, "catalog_suggestion"),
            seconds=outcome.duration_seconds,
            rejections=outcome.rejection_counts(),
            issues=_excluded_issues("catalog_suggestions", outcome.excluded),
        )
        await _write(backend.outputs, path, artifact)
        await record_unit(backend, message, _SUGGEST, file_id, step=_SUGGEST)
        return _usage_of(artifact)


async def answer_template(
    message: JobMessage, file_id: str, backend: ProcessingBackend, settings: Settings
) -> StepUsage:
    """One sourced answer per slot of the Contractor's form (RSP-01)."""
    with _guard("form_answering", message):
        package = await _require_current(backend, message)
        path = answers_path(package.id, file_id)
        cached = await _read(backend.outputs, path, AnswerArtifact)
        if cached is not None:
            await record_unit(backend, message, "form_answering", file_id, step="form_answering")
            return _usage_of(cached)
        started = time.monotonic()
        template = await _load_template(backend, package, file_id)
        extracted = await _require(
            backend.outputs, suggestions_path(package.id, file_id), SuggestionArtifact
        )
        if template.valves:
            file = _template_file(package, file_id)
            issues = _grid_issues(file, template)
            notes: list[str] = []
            if (
                template.valves.inventory.issues
                or any(entry.issue for entry in template.valves.bindings.provenance)
                or issues
            ):
                note = (
                    f"'{_safe_stem(file.name)}': Incomplete valve worksheet; see Sources & Issues "
                    "for unassigned valves, ambiguous slots or inventory findings."
                )
                notes.append(note)
                issues.append(
                    PreparationIssue(
                        code="valve_worksheet_incomplete", message=note, file_id=file.id
                    )
                )
            artifact = AnswerArtifact(
                values=extracted.values,
                notes=notes,
                issues=issues,
                seconds=time.monotonic() - started,
            )
            await _write(backend.outputs, path, artifact)
            await record_unit(backend, message, "form_answering", file_id, step="form_answering")
            return _usage_of(artifact)
        summary = await _require(backend.outputs, summary_path(package.id), SummaryArtifact)
        result = await answer_form(
            schema=template.schema,
            values=extracted.values,
            summary=summary.summary,
            drafts=summary.drafts,
            profile=await backend.load_profile(),
            model=backend.structured_model,
            settings=settings,
            suggestions=extracted.suggestions,
            line_item_slots=template.line_item_slots,
            row_headers=(
                docx_row_headers(template.data, template.schema)
                if template.kind == "docx"
                else None
            ),
        )
        artifact = AnswerArtifact(
            values=result.values,
            usage=_labelled(result.token_usage, "form_answering"),
            seconds=time.monotonic() - started,
            issues=[
                *_excluded_issues("form_answering", result.excluded),
                *_grid_issues(_template_file(package, file_id), template),
            ],
            notes=[
                f"{_safe_stem(_template_file(package, file_id).name)}: {i.message}"
                for i in result.issues
            ],
        )
        await _write(backend.outputs, path, artifact)
        await record_unit(backend, message, "form_answering", file_id, step="form_answering")
        log.info(
            "processing.form_answered",
            package_id=package.id,
            file_id=file_id,
            count=len(result.values),
        )
        return _usage_of(artifact)


def _fill_template(
    template: LoadedTemplate, values: Sequence[FieldValue]
) -> tuple[bytes, TemplateCoverage]:
    """Run the deterministic writer; its outcome, not the proposal, decides answer coverage."""
    if template.kind == "xlsx" and template.xlsx is not None:
        if template.valves:
            bindings = template.valves.bindings
            result = write_xlsx(
                template.data,
                template.xlsx,
                list(values),
                valve_provenance=bindings.provenance,
                valve_inventory_issues=template.valves.inventory.issues,
            )
            return result.content, xlsx_coverage(
                template.xlsx,
                values,
                result.written,
                applicable=applicable_keys(template.xlsx, bindings),
            )
        slots = template.xlsx.slots
        exposed: list[FieldValue] = []
        unplaced: list[FieldValue] = []
        for v in values:
            has_slot = v.line_item_key is None or v.line_item_key in slots.get(v.field_id, {})
            (exposed if has_slot else unplaced).append(v)
        result = write_xlsx(template.data, template.xlsx, exposed, unplaced)
        return result.content, xlsx_coverage(template.xlsx, values, result.written)
    if template.docx is not None:
        docx_result = write_docx_form(template.data, template.docx, values)
        return docx_result.content, docx_coverage(
            template.data, template.docx, values, docx_result.written
        )
    raise ValueError("Unsupported template format")


async def write_template(
    message: JobMessage, file_id: str, backend: ProcessingBackend, settings: Settings
) -> StepUsage:
    """Write the filled template in its original format; the output name is deterministic."""
    with _guard("writing", message):
        started = time.monotonic()
        package = await _require_current(backend, message)
        template = await _load_template(backend, package, file_id)
        answers = await _require(backend.outputs, answers_path(package.id, file_id), AnswerArtifact)
        content, coverage = _fill_template(template, answers.values)
        kind, name = output_names(package.files)[file_id]
        await backend.outputs.write(output_path(package.id, kind, name), content)
        # The report reads the outcome of this very write; a retry rewrites identical counts.
        await _write(
            backend.outputs,
            coverage_path(package.id, file_id),
            CoverageArtifact(
                required=coverage.required,
                extracted=coverage.extracted,
                suggested=coverage.suggested,
                profile=coverage.profile,
                skipped=coverage.skipped,
            ),
        )
        await record_unit(backend, message, "writing", file_id, step="writing")
        return StepUsage(seconds=time.monotonic() - started)


async def write_report(
    message: JobMessage, backend: ProcessingBackend, settings: Settings
) -> StepUsage:
    """Tender summary and risk report, including every template's open and conflicting fields."""
    with _guard("writing", message):
        started = time.monotonic()
        package = await _require_current(backend, message)
        summary = await _require(backend.outputs, summary_path(package.id), SummaryArtifact)
        values: list[FieldValue] = []
        labels: dict[str, str] = {}
        coverage: list[tuple[str, TemplateCoverage]] = []
        names = output_names(package.files)
        notes: list[str] = list(summary.notes)
        notes.extend(
            _excluded_notes(_job_issues(package, await _records(backend.outputs, package.id)))
        )
        for number, file in enumerate(
            sorted((f for f in package.files if f.role is FileRole.TEMPLATE_TO_FILL), key=_by_id), 1
        ):
            template = await _load_template(backend, package, file.id)
            answers = await _require(
                backend.outputs, answers_path(package.id, file.id), AnswerArtifact
            )
            # Field ids are only unique within one template, so qualify them for the shared report.
            for field in template.schema.fields:
                labels[f"t{number}:{field.field_id}"] = f"{_safe_stem(file.name)}: {field.label}"
            values.extend(
                v.model_copy(update={"field_id": f"t{number}:{v.field_id}"}) for v in answers.values
            )
            notes.extend(answers.notes)
            saved = await _require(
                backend.outputs, coverage_path(package.id, file.id), CoverageArtifact
            )
            coverage.append((names[file.id][1], TemplateCoverage(**saved.model_dump())))
        content = summary_report_bytes(
            summary.summary, values, labels, drafts=summary.drafts, notes=notes, coverage=coverage
        )
        await backend.outputs.write(
            output_path(package.id, KIND_SUMMARY_REPORT, REPORT_NAME), content
        )
        await record_unit(backend, message, "writing", "report", step="writing")
        return StepUsage(seconds=time.monotonic() - started)


async def record_step(
    message: JobMessage,
    step: str,
    results: Sequence[StepUsage],
    backend: ProcessingBackend,
    settings: Settings,
) -> bool:
    """Fan-in: store the step's usage, then update the Job from all stored records.

    Every step ends here, so this is the boundary where a recorded cancel request is honoured.
    Returns whether the orchestration should continue (False once the Job is finished).
    """
    with _guard("record", message):
        if step not in STEPS:
            raise ValueError("Unknown processing step")
        package = await _require_current(backend, message)
        job = await backend.get_job(message)
        if job.status in TERMINAL:
            return False
        rejections = _merge_rejections(results)
        record = StepRecord(
            step=step,
            usage=merge_usage(u for r in results for u in r.usage),
            seconds=sum(r.seconds for r in results),
            rejections=rejections,
            issues=_merge_issues(
                [*(r.issues for r in results), _rejection_issues(step, rejections)]
            ),
        )
        await _write(backend.outputs, step_path(package.id, step), record)
        records = await _records(backend.outputs, package.id)
        _sync(job, records, settings, _job_issues(package, records))
        _advance(job, step)
        _move_stages(job, step)
        if _cancel_requested(package, message.job_id):
            await _cancel(backend, job)
            return False
        await backend.save_job(job)
        log.info(
            "processing.step_done",
            package_id=package.id,
            job_id=message.job_id,
            step=step,
            count=len(results),
            duration_ms=int(record.seconds * 1000),
            input_tokens=sum(u.input_tokens for u in record.usage),
            output_tokens=sum(u.output_tokens for u in record.usage),
        )
        return True


async def complete_processing(
    message: JobMessage, backend: ProcessingBackend, settings: Settings
) -> None:
    """Mark the Job succeeded once every step is recorded; safe to repeat.

    A cancel request that arrived after the last step boundary still wins: the Job has not
    succeeded yet, so it ends cancelled and its outputs are removed.
    """
    with _guard("complete", message):
        package = await _require_current(backend, message)
        job = await backend.get_job(message)
        if job.status in TERMINAL:
            return
        records = await _records(backend.outputs, package.id)
        _sync(job, records, settings, _job_issues(package, records))
        if any(step not in job.completed_steps for step in STEPS):
            raise ValueError("Processing steps are incomplete")
        # Read the request as late as possible: it narrows (not closes) the window in which a
        # Cancel accepted by the API could be missed by the success save.
        if _cancel_requested(await backend.get_package(message.package_id), message.job_id):
            await _cancel(backend, job)
            return
        job.status, job.progress_percent, job.current_step = JobStatus.SUCCEEDED, 100, None
        now = utc_now()
        for stage in STAGES:  # every step is recorded (checked above): close any stage left open
            finish_stage(job, stage.key, now)
        finish_job(job, now)
        await backend.save_job(job)
        log.info(
            "processing.succeeded",
            package_id=package.id,
            job_id=message.job_id,
            cost_estimate=job.cost_estimate,
            input_tokens=sum(u.input_tokens for u in job.token_usage),
            output_tokens=sum(u.output_tokens for u in job.token_usage),
        )


async def fail_processing(
    message: JobMessage, step: str, backend: ProcessingBackend, settings: Settings
) -> None:
    """Mark the Job failed with a readable reason; a finished Job is left as it is.

    If the model path fails (for example the stored Job no longer validates against this
    version), a raw update of the fields this handler owns is made instead; if that fails too,
    ``FailureNotRecorded`` is raised so the orchestration retries the activity.
    """
    known = step if step in STEPS else "processing"
    error = JobError(
        step=known,
        message=(
            f"Processing could not complete at the {STEP_LABELS.get(step, 'processing')} step. "
            "Check the uploaded files and retry."
        ),
    )
    await record_failure(
        message,
        lambda: _fail_processing(message, known, error, backend, settings),
        lambda: backend.record_failure_raw(message, error, package=False),
    )


async def _fail_processing(
    message: JobMessage,
    known: str,
    error: JobError,
    backend: ProcessingBackend,
    settings: Settings,
) -> None:
    job = await backend.get_job(message)
    if job.status in TERMINAL:
        return
    if error not in job.errors:
        job.errors.append(error)
    job.status = JobStatus.FAILED
    now = utc_now()
    fail_running(job, now)
    finish_job(job, now)
    try:
        _sync(job, await _records(backend.outputs, message.package_id), settings)
    except Exception as exc:
        # Usage so far is unknown, not zero: recording the failure must not depend on Blob reads.
        log.warning(
            "processing.records_unreadable", job_id=message.job_id, error_type=type(exc).__name__
        )
    # Clean up while the Job is still active: a Retry of this run (accepted once it has finished
    # or is shown as stuck) moves the package to a new Job, so it cannot have started writing
    # outputs that this cleanup would then delete.
    try:
        # Only the package's current run owns the outputs; a superseded Job must not delete them.
        if (await backend.get_package(message.package_id)).processing_job_id == message.job_id:
            await _remove_outputs(backend, message.package_id)
    except Exception as exc:
        # The API serves no outputs for a failed Job and a retry overwrites them.
        log.warning(
            "processing.cleanup_failed", job_id=message.job_id, error_type=type(exc).__name__
        )
    await backend.save_job(job)
    log.error("processing.failed", package_id=message.package_id, job_id=message.job_id, step=known)
