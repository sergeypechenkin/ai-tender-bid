"""Managed-identity storage adapters for preparation activities."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Self

from azure.core import MatchConditions
from azure.cosmos.exceptions import CosmosAccessConditionFailedError, CosmosResourceNotFoundError

from src.ingestion.extract import (
    BlobExtractionStore,
    DocumentIntelligenceLayout,
    FoundryPageTranscriber,
)
from src.shared import clients
from src.shared.config import Settings
from src.shared.failure import ended_job_document, failed_package_document
from src.shared.progress import merge_stages, utc_now
from src.shared.schemas import (
    Job,
    JobError,
    JobMessage,
    JobStatus,
    PackageFile,
    PreparationIssue,
    PreparedPackage,
)

UPDATE_ATTEMPTS = 8


@dataclass(frozen=True)
class PackagePointers:
    preparation_job_id: str | None
    processing_job_id: str | None
    deletion_requested_at: object | None


def _job_body(job: Job, stored: dict[str, Any]) -> dict[str, Any]:
    """The Job to write, keeping top-level fields a newer writer added that this version drops."""
    unknown = {
        k: v
        for k, v in stored.items()
        if k not in Job.model_fields and k != "id" and not k.startswith("_")
    }
    return {**unknown, **job.model_dump(mode="json"), "id": job.job_id}


class PreparationBackends:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stack = AsyncExitStack()

    async def __aenter__(self) -> Self:
        s = self.settings
        try:
            self.credential = await self.stack.enter_async_context(clients.get_credential(s))
            cosmos = await self.stack.enter_async_context(clients.cosmos_client(s, self.credential))
        except Exception:
            await self.stack.aclose()
            raise
        database = cosmos.get_database_client(s.cosmos_database)
        self.packages = database.get_container_client(s.cosmos_packages_container)
        self.jobs = database.get_container_client(s.cosmos_jobs_container)
        return self

    async def initialize_storage(self) -> None:
        s = self.settings
        blobs = await self.stack.enter_async_context(
            clients.blob_service_client(s, self.credential)
        )
        self.blobs = blobs
        self.package_blobs = blobs.get_container_client(s.packages_container)
        self.store = BlobExtractionStore(blobs.get_container_client(s.outputs_container))

    async def initialize_extraction(self) -> None:
        s = self.settings
        di = await self.stack.enter_async_context(
            clients.document_intelligence_client(s, self.credential)
        )
        project = await self.stack.enter_async_context(
            clients.foundry_project_client(s, self.credential)
        )
        self.layout = DocumentIntelligenceLayout(di)
        self.vision = FoundryPageTranscriber(project, s.classifier_deployment)

    async def __aexit__(self, *exc: object) -> None:
        await self.stack.aclose()

    async def _read_package(self, package_id: str) -> tuple[PreparedPackage, str]:
        item: dict[str, Any] = await self.packages.read_item(
            item=package_id, partition_key=package_id
        )
        return (
            PreparedPackage.model_validate(
                {k: v for k, v in item.items() if not k.startswith("_")}
            ),
            str(item["_etag"]),
        )

    async def get_package(self, package_id: str) -> PreparedPackage:
        return (await self._read_package(package_id))[0]

    async def get_pointers(self, package_id: str) -> PackagePointers:
        """The job pointers the queue starter routes by, read without validating the package.

        A package a newer web app wrote must still reach its orchestration (and, if that fails,
        the failure handler) instead of the message being retried until it is poisoned.
        """
        item: dict[str, Any] = await self.packages.read_item(
            item=package_id, partition_key=package_id
        )

        def pointer(name: str) -> str | None:
            value = item.get(name)
            return value if isinstance(value, str) else None

        return PackagePointers(
            preparation_job_id=pointer("preparation_job_id"),
            processing_job_id=pointer("processing_job_id"),
            deletion_requested_at=item.get("deletion_requested_at"),
        )

    async def _change_package(
        self,
        message: JobMessage,
        files: list[PackageFile] | None,
        issues: list[PreparationIssue] | None = None,
    ) -> None:
        for _ in range(5):
            package, etag = await self._read_package(message.package_id)
            if package.preparation_job_id != message.job_id:
                raise ValueError("Preparation job is no longer current")
            if package.preparation_status == "prepared":
                return
            if files is None:
                package.preparation_status = "failed"
                package.preparation_issues = issues or []
            else:
                package.files = files
                package.preparation_issues = issues or []
                package.preparation_status = "prepared"
            try:
                await self.packages.replace_item(
                    item=message.package_id,
                    body=package.model_dump(mode="json"),
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
                return
            except CosmosAccessConditionFailedError:
                continue
        raise RuntimeError("Package update conflicted; retry preparation")

    async def publish(
        self, message: JobMessage, files: list[PackageFile], issues: list[PreparationIssue]
    ) -> None:
        await self._change_package(message, files, issues)

    async def fail_package(self, message: JobMessage, issues: list[PreparationIssue]) -> None:
        await self._change_package(message, None, issues)

    async def _replace_raw(
        self,
        container: Any,
        item_id: str,
        partition_key: str,
        change: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> None:
        """Read the stored dict, let ``change`` return the new body (None: nothing to write) and
        replace it under its ETag. No model validation, so schema drift cannot block it."""
        for attempt in range(UPDATE_ATTEMPTS):
            try:
                item: dict[str, Any] = await container.read_item(
                    item=item_id, partition_key=partition_key
                )
            except CosmosResourceNotFoundError:
                return  # deleted meanwhile (retention): nothing is left to mark
            body = change(item)
            if body is None:
                return
            try:
                await container.replace_item(
                    item=item_id,
                    body=body,
                    etag=str(item["_etag"]),
                    match_condition=MatchConditions.IfNotModified,
                )
                return
            except CosmosAccessConditionFailedError:
                await asyncio.sleep(random.uniform(0.05, 0.05 * (attempt + 2)))
            except CosmosResourceNotFoundError:
                return
        raise RuntimeError("Item update conflicted")

    async def record_failure_raw(
        self, message: JobMessage, error: JobError, *, package: bool
    ) -> None:
        """Tolerant failure path (ORC-06): end the Job as failed, and for a preparation run the
        package too, by changing only the fields the failure handler owns (see ``failure``).

        A run whose package was already published as prepared ends as succeeded instead, as in
        the model path. Safe to repeat: a final Job or package is left as it is.
        """
        prepared = False
        if package:
            try:
                stored: dict[str, Any] = await self.packages.read_item(
                    item=message.package_id, partition_key=message.package_id
                )
            except CosmosResourceNotFoundError:
                return
            prepared = (
                stored.get("preparation_job_id") == message.job_id
                and stored.get("preparation_status") == "prepared"
            )
        now = utc_now()
        await self._replace_raw(
            self.jobs,
            message.job_id,
            message.package_id,
            lambda stored: ended_job_document(stored, None if prepared else error, now),
        )
        if package and not prepared:
            await self._replace_raw(
                self.packages,
                message.package_id,
                message.package_id,
                lambda stored: failed_package_document(stored, message.job_id),
            )

    async def get_job(self, message: JobMessage) -> Job:
        item = await self.jobs.read_item(item=message.job_id, partition_key=message.package_id)
        return Job.from_document({k: v for k, v in item.items() if k != "id"})

    async def update_job(self, message: JobMessage, change: Callable[[Job], None]) -> None:
        """Read-modify-write one Job under its ETag, for the parallel activities' counters.

        ``change`` must be idempotent and touch only what the caller owns. A finished Job is never
        changed, and a change that alters nothing is not written.
        """
        for attempt in range(UPDATE_ATTEMPTS):
            item: dict[str, Any] = await self.jobs.read_item(
                item=message.job_id, partition_key=message.package_id
            )
            job = Job.from_document({k: v for k, v in item.items() if k != "id"})
            if job.status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED):
                return
            before = job.model_dump(mode="json")
            change(job)
            if job.model_dump(mode="json") == before:
                return
            try:
                await self.jobs.replace_item(
                    item=job.job_id,
                    body=_job_body(job, item),
                    etag=str(item["_etag"]),
                    match_condition=MatchConditions.IfNotModified,
                )
                return
            except CosmosAccessConditionFailedError:
                await asyncio.sleep(random.uniform(0.05, 0.05 * (attempt + 2)))
        raise RuntimeError("Job update conflicted")

    async def save_job(self, job: Job) -> None:
        for _ in range(5):
            item: dict[str, Any] = await self.jobs.read_item(
                item=job.job_id, partition_key=job.package_id
            )
            stored = Job.from_document({k: v for k, v in item.items() if k != "id"})
            # Overlapping deliveries must never undo a terminal state or regress progress.
            if stored.status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED):
                return
            if job.status == JobStatus.RUNNING and job.progress_percent < stored.progress_percent:
                return
            # Apply only this caller's stage changes to what is stored now (see merge_stages).
            write = job
            if job.stages_read is not None:
                write = job.model_copy(
                    update={"stages": merge_stages(job.stages_read, job.stages, stored.stages)}
                )
            try:
                await self.jobs.replace_item(
                    item=job.job_id,
                    body=_job_body(write, item),
                    etag=str(item["_etag"]),
                    match_condition=MatchConditions.IfNotModified,
                )
                return
            except CosmosAccessConditionFailedError:
                continue
        raise RuntimeError("Job update conflicted; retry preparation")

    async def read_upload(self, name: str) -> bytes:
        data: bytes = await (await self.package_blobs.download_blob(name)).readall()
        return data

    async def read_prepared(self, package_id: str, file_id: str) -> bytes:
        return await self.read_upload(f"{package_id}/prepared/{file_id}")

    async def write_prepared(self, package_id: str, file_id: str, data: bytes) -> None:
        await self.package_blobs.upload_blob(
            f"{package_id}/prepared/{file_id}", data, overwrite=True
        )
