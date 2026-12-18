"""Web-app-owned records and request/response bodies.

``PackageDocument`` is the Cosmos ``packages`` item: the shared ``Package`` contract plus the
upload and preparation state the web app and workers coordinate on. Workers own ``files`` and
the transition to ``prepared``/``failed``; the web app owns ``uploads`` and role assignment.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.shared.schemas import FileRole, Job, JobStatus, PreparedPackage
from src.shared.schemas import UploadRecord as UploadRecord

PackageDocument = PreparedPackage


class OutputKind(StrEnum):
    FILLED_TEMPLATE = "filled_template"
    SUMMARY_REPORT = "summary_report"
    DRAFT_ANSWERS = "draft_answers"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreatePackageRequest(_Body):
    name: str = Field(min_length=1, max_length=200)


class SetRoleRequest(_Body):
    role: FileRole


class ChatRequest(_Body):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


class JobView(Job):
    """A Job as the page reads it: the stored Job plus a read-time stuck signal (never stored).

    ``no_progress_minutes`` is set only for a queued or running Job that has not been written
    for at least the configured threshold; the page then offers Retry.
    """

    no_progress_minutes: int | None = None


class PrepareResponse(_Body):
    package_id: str
    job_id: str
    status: Literal["queued"] = "queued"


class ProcessingResponse(_Body):
    package_id: str
    job_id: str
    status: JobStatus


class OutputFile(_Body):
    id: str  # "<kind>/<name>", as used in the download route
    name: str
    kind: OutputKind
    size_bytes: int


class CatalogFile(_Body):
    blob_name: str
    filename: str
    size_bytes: int


class DeleteResponse(_Body):
    package_id: str
    requested_at: datetime
    # Deletion is asynchronous: the background cleanup removes the data after this response.
    status: Literal["deletion_requested"] = "deletion_requested"


class UploadResponse(_Body):
    upload_id: str
    filename: str
    size_bytes: int
    content_type: str | None = None


class CatalogUploadResponse(_Body):
    blob_name: str
    filename: str
    size_bytes: int
