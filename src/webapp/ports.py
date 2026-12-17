"""Narrow storage ports used by the API. Azure implementations live in ``azure_backends``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

from src.shared.schemas import Job, JobMessage
from src.webapp.models import PackageDocument


class EtagConflict(Exception):
    """The package changed since it was read."""


class PackageGone(Exception):
    """The package was deleted (for example by the retention cleanup) since it was read."""


class AlreadyExists(Exception):
    """An item with this id already exists."""


class NotFound(Exception):
    """The requested blob does not exist."""


@dataclass(frozen=True)
class BlobInfo:
    name: str
    size_bytes: int


@dataclass(frozen=True)
class BlobContent:
    size_bytes: int
    chunks: AsyncIterator[bytes]


class PackageRepository(Protocol):
    async def create(self, package: PackageDocument) -> None: ...

    async def get(self, package_id: str) -> tuple[PackageDocument, str] | None:
        """Return the package and its etag, or None."""
        ...

    async def list(self, limit: int) -> list[PackageDocument]: ...

    async def replace(self, package: PackageDocument, etag: str) -> None:
        """Replace if the etag still matches; raise ``EtagConflict`` otherwise."""
        ...


class JobRepository(Protocol):
    async def create(self, job: Job) -> None:
        """Create the item; raise ``AlreadyExists`` if the job id exists."""
        ...

    async def get(self, package_id: str, job_id: str) -> Job | None: ...


class BlobStorage(Protocol):
    async def upload(
        self,
        container: str,
        blob_name: str,
        chunks: AsyncIterator[bytes],
        content_type: str | None,
    ) -> None:
        """Stream chunks to a new blob (never overwrites)."""
        ...

    async def delete(self, container: str, blob_name: str) -> None: ...

    async def list(self, container: str, prefix: str, limit: int) -> list[BlobInfo]: ...

    async def download(self, container: str, blob_name: str) -> BlobContent:
        """Open a blob for streaming; raise ``NotFound`` if it does not exist."""
        ...


class JobQueue(Protocol):
    async def send(self, message: JobMessage) -> None: ...
