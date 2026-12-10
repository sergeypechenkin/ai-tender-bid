"""Web-app-owned records and request/response bodies.

``PackageDocument`` is the Cosmos ``packages`` item: the shared ``Package`` contract plus the
upload and preparation state the web app and workers coordinate on. Workers own ``files`` and
the transition to ``prepared``/``failed``; the web app owns ``uploads`` and role assignment.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.shared.schemas import ContractModel, FileRole, Package

PreparationStatus = Literal["none", "requested", "prepared", "failed"]


class UploadRecord(ContractModel):
    upload_id: str
    filename: str
    size_bytes: int = Field(ge=0)
    content_type: str | None = None
    blob_name: str
    uploaded_at: datetime


class PackageDocument(Package):
    uploads: list[UploadRecord] = Field(default_factory=list)
    preparation_status: PreparationStatus = "none"
    preparation_job_id: str | None = None


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreatePackageRequest(_Body):
    name: str = Field(min_length=1, max_length=200)


class SetRoleRequest(_Body):
    role: FileRole


class PrepareResponse(_Body):
    package_id: str
    job_id: str
    status: Literal["queued"] = "queued"


class UploadResponse(_Body):
    upload_id: str
    filename: str
    size_bytes: int
    content_type: str | None = None


class CatalogUploadResponse(_Body):
    blob_name: str
    filename: str
    size_bytes: int
