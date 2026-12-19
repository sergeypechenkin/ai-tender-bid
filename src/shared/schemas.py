"""Core data contracts (docs/architecture.md section 7). Implement once, reuse everywhere.

Every model carries ``schema_version`` and is JSON-serialisable. JSON Schemas are generated
from these models into ``src/shared/json_schemas/`` (see ``schema_export``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

SCHEMA_VERSION: Final = 1
SchemaVersion = Literal[1]

TBD: Final = "[TBD]"


class ContractModel(BaseModel):
    """Base for all contracts: strict fields (no silent extras) and an explicit version."""

    model_config = ConfigDict(extra="forbid")

    schema_version: SchemaVersion = SCHEMA_VERSION


class Status(StrEnum):
    EXTRACTED = "extracted"
    SUGGESTED = "suggested"
    PROFILE = "profile"
    VTA = "vta"
    VTC = "vtc"
    NOT_SPECIFIED = "not_specified"
    CONFLICT = "conflict"
    MANUFACTURER_DECISION = "manufacturer_decision"


# Single status-to-colour mapping (RRGGBB). Writers and UI legends must use this.
STATUS_COLOURS: Final[dict[Status, str]] = {
    Status.EXTRACTED: "C6EFCE",  # green
    Status.SUGGESTED: "BDD7EE",  # blue
    Status.PROFILE: "D9D9D9",  # grey
    Status.VTA: "FFC000",  # amber
    Status.VTC: "FFC000",  # amber
    Status.NOT_SPECIFIED: "FFFF99",  # yellow
    Status.CONFLICT: "FF9999",  # red
    Status.MANUFACTURER_DECISION: "F4B183",  # orange
}


class RejectionReason(StrEnum):
    """Why a proposed finding was dropped. Codes only: the rejected text is never kept."""

    SOURCE_UNKNOWN = "source_unknown"  # cited excerpt does not exist or has no location
    QUOTE_NOT_IN_SOURCE = "quote_not_in_source"
    ITEM_NOT_NAMED = "item_not_named"  # evidence does not name (or is not scoped to) the line item
    VALUE_NOT_IN_QUOTE = "value_not_in_quote"
    UNIT_MISMATCH = "unit_mismatch"  # the number is quoted but not with the expected unit
    TYPE_MISMATCH = "type_mismatch"  # for example a Yes/No answer that contradicts its quote
    MARKER_NOT_IN_QUOTE = "marker_not_in_quote"  # vta/vtc without marker wording
    PROMPT_AS_ANSWER = "prompt_as_answer"  # the value repeats the field's own prompt or instruction
    WRONG_PARTY = "wrong_party"  # evidence is not about the party the field asks for
    # Catalog suggestions (SUG-05)
    QUOTE_NOT_IN_CATALOG = "quote_not_in_catalog"
    QUOTE_SPANS_ENTRIES = "quote_spans_entries"  # not inside one catalog sentence or table row
    NO_IDENTIFYING_CLAIM = "no_identifying_claim"  # no designation claimed for a line item value
    DESIGNATION_NOT_ESTABLISHED = "designation_not_established"  # claim is not an extracted value
    DESIGNATION_NOT_BOUND = "designation_not_bound"  # claim is not that attribute of the entry
    ENTRY_NAMES_OPEN_DESIGNATION = "entry_names_open_designation"
    CATALOG_CONFLICT = "catalog_conflict"  # verified catalog passages disagree
    # Not a dropped finding: the line item has no established designation to look the catalog up by.
    NO_BASIS_TO_LOOK_UP = "no_basis_to_look_up"


# Fixed, content-free wording per catalog reason code, used for a `not_specified` slot.
_NO_SUGGESTION_TEXT: Final[dict[RejectionReason, str]] = {
    RejectionReason.NO_BASIS_TO_LOOK_UP: (
        "the line item's identifying attribute (such as orifice, model or series) is not "
        "established in the tender or is awaiting Manufacturer advice"
    ),
    RejectionReason.QUOTE_NOT_IN_CATALOG: "a proposed value was not found verbatim in the catalog",
    RejectionReason.QUOTE_SPANS_ENTRIES: "a proposed value did not come from one catalog entry",
    RejectionReason.NO_IDENTIFYING_CLAIM: (
        "a catalog entry could not be tied to the line item's established attributes"
    ),
    RejectionReason.DESIGNATION_NOT_ESTABLISHED: (
        "a catalog entry could not be tied to the line item's established attributes"
    ),
    RejectionReason.DESIGNATION_NOT_BOUND: (
        "a catalog entry could not be tied to the line item's established attributes"
    ),
    RejectionReason.ENTRY_NAMES_OPEN_DESIGNATION: (
        "the matching catalog entry depends on an attribute that is not established for the "
        "line item"
    ),
    RejectionReason.CATALOG_CONFLICT: "catalog passages disagree",
}


class FileRole(StrEnum):
    SOURCE = "source"
    TEMPLATE_TO_FILL = "template_to_fill"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExpectedType(StrEnum):
    TEXT = "text"
    NUMBER = "number"
    BOOLEAN = "boolean"
    DATE = "date"
    CHOICE = "choice"


def _has_location(page: int | None, locator: str | None) -> bool:
    return page is not None or bool(locator)


# --- Package -----------------------------------------------------------------------------


class PackageFile(ContractModel):
    id: str
    name: str
    sha256: str
    mime_type: str
    role: FileRole = FileRole.SOURCE
    doc_type: str | None = None
    document_number: str | None = None
    revision: str | None = None
    revision_status: str | None = None
    revision_flags: list[Literal["superseded", "conflicting"]] = Field(default_factory=list)
    duplicate_of: str | None = None


class Package(ContractModel):
    id: str
    name: str
    uploaded_by: str
    created_at: datetime
    retention_until: datetime
    files: list[PackageFile] = Field(default_factory=list)


class UploadRecord(ContractModel):
    upload_id: str
    filename: str
    size_bytes: int = Field(ge=0)
    content_type: str | None = None
    blob_name: str
    uploaded_at: datetime


class PreparationIssue(ContractModel):
    code: str
    message: str
    path: str | None = None
    file_id: str | None = None


class PreparedPackage(Package):
    uploads: list[UploadRecord] = Field(default_factory=list)
    preparation_status: Literal["none", "requested", "prepared", "failed"] = "none"
    preparation_job_id: str | None = None
    preparation_issues: list[PreparationIssue] = Field(default_factory=list)
    # Manual deletion request: the web app only records it; the retention cleanup removes the data.
    deletion_requested_at: datetime | None = None
    # Latest processing Job (web app sets it when it hands a run off). The web identity cannot
    # update Job items, so a user's cancel request is recorded here for the pipeline to honour.
    processing_job_id: str | None = None
    processing_cancel_requested_at: datetime | None = None


# --- Template field schema -----------------------------------------------------------------


class Section(ContractModel):
    section_id: str
    title: str


class LineItem(ContractModel):
    key: str
    label: str


class FieldDef(ContractModel):
    field_id: str
    label: str
    # Stable structural locator inside the template (e.g. sheet/cell or table/row/column).
    location: str
    expected_type: ExpectedType = ExpectedType.TEXT
    unit_hint: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    per_line_item: bool = False
    section_id: str | None = None


class FieldSchema(ContractModel):
    template_file_id: str
    template_hash: str
    sections: list[Section] = Field(default_factory=list)
    line_items: list[LineItem] = Field(default_factory=list)
    fields: list[FieldDef] = Field(default_factory=list)


# --- Field values with status-specific provenance ----------------------------------------------


class CatalogReference(ContractModel):
    document: str
    page: int | None = None
    locator: str | None = None

    @model_validator(mode="after")
    def _require_location(self) -> CatalogReference:
        if not _has_location(self.page, self.locator):
            raise ValueError("catalog reference needs a page or a structural locator")
        return self

    def display(self) -> str:
        """Plain file name and location for people; ``document`` keeps the full blob path."""
        name = PurePosixPath(self.document).name or self.document
        where = ", ".join(
            p for p in (f"page {self.page}" if self.page is not None else "", self.locator) if p
        )
        return f"{name}, {where}"


class Candidate(ContractModel):
    """One competing value for a `conflict`, with its own source."""

    value: str
    unit: str | None = None
    source_document: str
    page: int | None = None
    locator: str | None = None
    quote: str | None = None
    revision: str | None = None

    @model_validator(mode="after")
    def _require_location(self) -> Candidate:
        if not _has_location(self.page, self.locator):
            raise ValueError("candidate needs a page or a structural locator")
        return self


class FieldValue(ContractModel):
    """A value for one template field.

    Provenance by status:
    - ``extracted``: ``source_document``, ``quote`` verified verbatim (``quote_verified``), and
      ``page`` or ``locator`` (structural location where pages do not apply).
    - ``suggested``: ``catalog_reference`` (document and page/locator).
    - ``profile``: ``profile_reference`` and a real (non-``[TBD]``) value.
    - ``conflict``: at least two ``candidates``, each with its own source.
    - ``vta``/``vtc``/``not_specified``/``manufacturer_decision``: no source required; never
      invented.

    ``rejected_reasons`` lists a reason code for every proposed finding dropped by verification,
    whatever the final status.
    """

    field_id: str
    line_item_key: str | None = None
    value: str | None = None
    unit: str | None = None
    status: Status
    source_document: str | None = None
    page: int | None = None
    locator: str | None = None
    quote: str | None = None
    quote_verified: bool = False
    confidence: float | None = Field(default=None, ge=0, le=1)
    catalog_reference: CatalogReference | None = None
    profile_reference: str | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    notes: str | None = None
    rejected_reasons: list[RejectionReason] = Field(default_factory=list)  # one per dropped finding

    @model_validator(mode="after")
    def _check_provenance(self) -> FieldValue:
        status = self.status
        if status is Status.EXTRACTED:
            if not self.source_document or not _has_location(self.page, self.locator):
                raise ValueError("extracted requires source_document and a page or locator")
            if not self.quote or not self.quote_verified:
                raise ValueError("extracted requires a verified verbatim quote")
        elif status is Status.SUGGESTED:
            if self.catalog_reference is None:
                raise ValueError("suggested requires catalog_reference")
        elif status is Status.PROFILE:
            if not self.profile_reference:
                raise ValueError("profile requires profile_reference")
            if self.value is None or self.value == TBD:
                raise ValueError(
                    "profile requires a populated value; [TBD] is manufacturer_decision"
                )
        elif status is Status.CONFLICT:
            if len(self.candidates) < 2:
                raise ValueError("conflict requires at least two candidates")
        if status is not Status.CONFLICT and self.candidates:
            raise ValueError("candidates are only valid for conflict")
        return self

    def rejection_issue(self) -> str | None:
        """Reason codes (never text) of the findings dropped for this value."""
        dropped = [r for r in self.rejected_reasons if r is not RejectionReason.NO_BASIS_TO_LOOK_UP]
        if not dropped:
            return None
        return "Dropped finding(s): " + ", ".join(dropped)

    def no_suggestion_note(self) -> str | None:
        """Why a ``not_specified`` slot has no catalog suggestion; fixed wording per code."""
        if self.status is not Status.NOT_SPECIFIED:
            return None
        texts = list(
            dict.fromkeys(
                text for r in self.rejected_reasons if (text := _NO_SUGGESTION_TEXT.get(r))
            )
        )
        return "No catalog suggestion: " + "; ".join(texts) + "." if texts else None

    def display_notes(self) -> str | None:
        """``notes`` plus the no-suggestion explanation, for sheets, comments and reports."""
        return " ".join(p for p in (self.notes, self.no_suggestion_note()) if p) or None


# --- Tender summary --------------------------------------------------------------------------


# How a quote relates to the file: "verbatim" is text read from the file itself (whitespace
# collapsed); "layout_normalized" is the page as read by layout analysis (tables flattened to
# rows, reading order possibly different from the printed page), so locate it by page and row.
QuoteBasis = Literal["verbatim", "layout_normalized"]


class ItemSource(ContractModel):
    """Another place that states the same item (same label and text) as its parent."""

    source_document: str
    page: int | None = None
    locator: str | None = None
    quote: str | None = None
    quote_basis: QuoteBasis | None = None
    revision: str | None = None

    @model_validator(mode="after")
    def _require_location(self) -> ItemSource:
        if not _has_location(self.page, self.locator):
            raise ValueError("item source needs a page or a structural locator")
        return self


class SummaryItem(ContractModel):
    label: str
    text: str
    source_document: str
    page: int | None = None
    locator: str | None = None
    quote: str | None = None
    quote_basis: QuoteBasis | None = None
    revision: str | None = None
    # The same item stated elsewhere (e.g. in another revision): every place stays traceable.
    also_at: list[ItemSource] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_location(self) -> SummaryItem:
        if not _has_location(self.page, self.locator):
            raise ValueError("summary item needs a page or a structural locator")
        return self


class Risk(ContractModel):
    title: str
    description: str
    severity: Literal["low", "medium", "high"]
    source_document: str | None = None
    page: int | None = None
    locator: str | None = None
    quote: str | None = None
    quote_basis: QuoteBasis | None = None
    revision: str | None = None


class Conflict(ContractModel):
    label: str
    candidates: list[Candidate] = Field(min_length=2)
    # A latest-revision pick is only ever a labelled recommendation, never a resolution.
    recommendation: str | None = None


class DraftDeviation(ContractModel):
    """A candidate deviation or clarification drafted for Manufacturer review (COM-01).

    Always a draft and always a ``manufacturer_decision``: it cites the clause it responds to
    and is never submitted or accepted on the Manufacturer's behalf.
    """

    kind: Literal["deviation", "clarification"]
    title: str
    draft_text: str
    clause_reference: str | None = None
    source_document: str
    page: int | None = None
    locator: str | None = None
    quote: str
    status: Literal[Status.MANUFACTURER_DECISION] = Status.MANUFACTURER_DECISION
    draft: Literal[True] = True

    @model_validator(mode="after")
    def _require_location(self) -> DraftDeviation:
        if not _has_location(self.page, self.locator):
            raise ValueError("draft deviation needs a page or a structural locator")
        return self


class TenderSummary(ContractModel):
    key_dates: list[SummaryItem] = Field(default_factory=list)
    validity: SummaryItem | None = None
    guarantees: list[SummaryItem] = Field(default_factory=list)
    tc_highlights: list[SummaryItem] = Field(default_factory=list)
    liquidated_damages: list[SummaryItem] = Field(default_factory=list)
    incoterms: SummaryItem | None = None
    delivery: SummaryItem | None = None
    sdrl_items: list[SummaryItem] = Field(default_factory=list)
    vta_vtc: list[SummaryItem] = Field(default_factory=list)
    risks: list[Risk] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    manufacturer_decisions: list[SummaryItem] = Field(default_factory=list)


# --- Jobs ------------------------------------------------------------------------------------


class TokenUsage(ContractModel):
    deployment: str
    prompt_version: str | None = None
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class JobError(ContractModel):
    step: str
    message: str  # user-readable; never document content


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"  # nothing to do in this stage (for example no templates are marked)


class StageProgress(BaseModel):
    """One visible stage of a preparation or processing run: fixed label, counts and timing.

    Content-free by construction: ``label`` and ``unit`` are fixed worker strings, ``done_units``
    holds opaque IDs (file ids, ``<file id>:<group number>``) so a replayed activity cannot count
    a unit twice, and ``done`` never exceeds ``total``. Unknown fields are kept (not rejected), so
    a reader or writer that is older than the other side still loads and rewrites the Job intact.
    """

    model_config = ConfigDict(extra="allow")

    key: str
    label: str
    status: StageStatus = StageStatus.PENDING
    unit: str | None = None  # what ``done``/``total`` count, for example "files"
    done: int = Field(default=0, ge=0)
    total: int | None = Field(default=None, ge=0)
    done_units: list[str] = Field(default_factory=list)
    started_at: datetime | None = None
    duration_seconds: float | None = Field(default=None, ge=0)  # set once the stage has ended

    @model_validator(mode="after")
    def _within_total(self) -> StageProgress:
        if self.total is not None and self.done > self.total:
            raise ValueError("done must not exceed total")
        return self


class Job(ContractModel):
    job_id: str
    package_id: str
    status: JobStatus = JobStatus.QUEUED
    current_step: str | None = None
    completed_steps: list[str] = Field(default_factory=list)
    progress_percent: int = Field(default=0, ge=0, le=100)
    attempt: int = Field(default=1, ge=1)
    cancel_requested: bool = False
    timings: dict[str, float] = Field(default_factory=dict)  # step -> seconds
    token_usage: list[TokenUsage] = Field(default_factory=list)
    cost_estimate: float | None = Field(default=None, ge=0)
    errors: list[JobError] = Field(default_factory=list)
    # Findings that do not fail the Job, for example passages excluded after a content-filter
    # rejection (code `passage_excluded`). Never document text.
    issues: list[PreparationIssue] = Field(default_factory=list)
    # Live, content-free progress (UX-01). All optional so older documents and writers still load.
    stages: list[StageProgress] = Field(default_factory=list)
    started_at: datetime | None = None  # when this attempt started work
    finished_at: datetime | None = None  # when this attempt reached a final state
    # The stages as loaded, so a save can tell what the caller changed from what others wrote.
    _stages_read: list[StageProgress] | None = PrivateAttr(default=None)
    # When the stored item was last written (Cosmos `_ts`); never stored or serialised.
    _modified_at: datetime | None = PrivateAttr(default=None)

    @property
    def stages_read(self) -> list[StageProgress] | None:
        return self._stages_read

    @property
    def modified_at(self) -> datetime | None:
        return self._modified_at

    @classmethod
    def from_document(cls, item: Mapping[str, Any], *, lenient: bool = False) -> Job:
        """Load a stored Job, tolerating fields this version does not know yet.

        The web app and the worker share this schema but are published separately: a document
        written by a newer side must not make the older side reject the whole Job. Unknown
        top-level fields are dropped (the worker's writes keep them), and stage data this version
        cannot read, for example an unknown stage status, is dropped too: only the stage display
        resets, and the page shows the plain step list.

        ``lenient`` is for read-only callers (the web app's status page): a field that still does
        not validate, for example a newer ``schema_version``, is skipped (its default is shown) so
        a Job the failure handler recorded as failed can be displayed and retried. Never write a
        lenient Job back; the worker's model path stays strict so it falls back to the raw update.
        """
        data = {k: v for k, v in item.items() if k in cls.model_fields}
        try:
            job = cls.model_validate(data)
        except ValueError:
            data.pop("stages", None)
            try:
                job = cls.model_validate(data)
            except ValueError:
                if not lenient:
                    raise
                keep: dict[str, Any] = {k: data[k] for k in ("job_id", "package_id") if k in data}
                for key, value in data.items():
                    try:
                        cls.model_validate({**keep, key: value})
                    except ValueError:
                        continue
                    keep[key] = value
                job = cls.model_validate(keep)
        job._stages_read = [s.model_copy(deep=True) for s in job.stages]
        stamp = item.get("_ts")
        if isinstance(stamp, int | float) and not isinstance(stamp, bool):
            job._modified_at = datetime.fromtimestamp(stamp, UTC)
        return job


class JobMessage(ContractModel):
    """Queue message: IDs only, never content."""

    job_id: str
    package_id: str


# --- Manufacturer profile (architecture section 8) -------------------------------------------


class ManufacturerProfile(ContractModel):
    """Static company data. All fields are required so a malformed profile never defaults."""

    legal_name: str
    trading_name: str
    registered_address: str
    contact_name: str
    contact_email: str
    contact_phone: str
    company_registration_no: str
    vat_no: str
    bank_details: str
    quality_certifications: list[str]
    country_of_origin: str
    standard_payment_terms: str
    standard_incoterms: str
    standard_warranty: str
    standard_quote_validity_days: Annotated[int, Field(strict=True, gt=0)] | Literal["[TBD]"]

    @classmethod
    def tbd(cls) -> ManufacturerProfile:
        """Explicit placeholder profile used when no profile blob is configured."""
        return cls(
            legal_name=TBD,
            trading_name=TBD,
            registered_address=TBD,
            contact_name=TBD,
            contact_email=TBD,
            contact_phone=TBD,
            company_registration_no=TBD,
            vat_no=TBD,
            bank_details=TBD,
            quality_certifications=[TBD],
            country_of_origin=TBD,
            standard_payment_terms=TBD,
            standard_incoterms=TBD,
            standard_warranty=TBD,
            standard_quote_validity_days=TBD,
        )

    @model_validator(mode="after")
    def _check_values(self) -> ManufacturerProfile:
        for name, value in self:
            if name == "schema_version":
                continue
            items = value if isinstance(value, list) else [value]
            if any(isinstance(i, str) and not i.strip() for i in items):
                raise ValueError(f"{name} must not be blank; use {TBD} for unknown values")
        return self


ALL_CONTRACTS: Final[tuple[type[ContractModel], ...]] = (
    Package,
    PackageFile,
    UploadRecord,
    PreparationIssue,
    PreparedPackage,
    FieldSchema,
    FieldValue,
    TenderSummary,
    DraftDeviation,
    Job,
    JobMessage,
    ManufacturerProfile,
)
