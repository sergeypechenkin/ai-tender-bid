"""Azure implementations of the storage ports. Managed identity only; no keys, SAS or secrets."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import httpx
from azure.ai.projects.aio import AIProjectClient
from azure.core import MatchConditions
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.cosmos.aio import CosmosClient
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob import ContentSettings
from azure.storage.blob.aio import BlobServiceClient
from azure.storage.queue.aio import QueueClient

from src.shared.config import Settings
from src.shared.schemas import Job, JobMessage
from src.webapp.chat import ChatService
from src.webapp.chat_backends import (
    CATALOG_SELECT,
    PACKAGE_SELECT,
    SEARCH_TIMEOUT_SECONDS,
    FoundryChatModel,
    FoundryEmbedder,
    RestChunkSearch,
)
from src.webapp.models import PackageDocument
from src.webapp.ports import (
    AlreadyExists,
    BlobContent,
    BlobInfo,
    EtagConflict,
    NotFound,
    PackageGone,
)


def _require(value: str | None, name: str) -> str:
    if not value:
        raise RuntimeError(f"Missing required setting: {name}")
    return value


class CosmosPackages:
    def __init__(self, container: Any) -> None:
        self._c = container

    async def create(self, package: PackageDocument) -> None:
        try:
            await self._c.create_item(package.model_dump(mode="json"))
        except CosmosResourceExistsError:
            raise AlreadyExists from None

    async def get(self, package_id: str) -> tuple[PackageDocument, str] | None:
        try:
            item = await self._c.read_item(item=package_id, partition_key=package_id)
        except CosmosResourceNotFoundError:
            return None
        return self._parse(item), item["_etag"]

    async def list(self, limit: int) -> list[PackageDocument]:
        query = "SELECT * FROM c ORDER BY c.created_at DESC OFFSET 0 LIMIT @n"
        items = self._c.query_items(query=query, parameters=[{"name": "@n", "value": limit}])
        return [self._parse(item) async for item in items]

    async def replace(self, package: PackageDocument, etag: str) -> None:
        try:
            await self._c.replace_item(
                item=package.id,
                body=package.model_dump(mode="json"),
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except CosmosAccessConditionFailedError:
            raise EtagConflict from None
        except CosmosResourceNotFoundError:
            raise PackageGone from None

    @staticmethod
    def _parse(item: dict[str, Any]) -> PackageDocument:
        return PackageDocument.model_validate({k: v for k, v in item.items() if k[0] != "_"})


class CosmosJobs:
    def __init__(self, container: Any) -> None:
        self._c = container

    async def create(self, job: Job) -> None:
        try:
            await self._c.create_item({**job.model_dump(mode="json"), "id": job.job_id})
        except CosmosResourceExistsError:
            raise AlreadyExists from None

    async def get(self, package_id: str, job_id: str) -> Job | None:
        try:
            item = await self._c.read_item(item=job_id, partition_key=package_id)
        except CosmosResourceNotFoundError:
            return None
        return Job.model_validate({k: v for k, v in item.items() if k != "id" and k[0] != "_"})


class AzureBlobStorage:
    def __init__(self, service: BlobServiceClient) -> None:
        self._service = service

    async def upload(
        self,
        container: str,
        blob_name: str,
        chunks: AsyncIterator[bytes],
        content_type: str | None,
    ) -> None:
        blob = self._service.get_blob_client(container, blob_name)
        settings = ContentSettings(content_type=content_type) if content_type else None
        try:
            await blob.upload_blob(chunks, overwrite=False, content_settings=settings)
        except (ResourceExistsError, ResourceModifiedError):
            raise AlreadyExists from None

    async def delete(self, container: str, blob_name: str) -> None:
        try:
            await self._service.get_blob_client(container, blob_name).delete_blob()
        except ResourceNotFoundError:
            pass

    async def list(self, container: str, prefix: str, limit: int) -> list[BlobInfo]:
        found: list[BlobInfo] = []
        blobs = self._service.get_container_client(container).list_blobs(name_starts_with=prefix)
        async for blob in blobs:
            found.append(BlobInfo(blob.name, blob.size or 0))
            if len(found) >= limit:
                break
        return found

    async def download(self, container: str, blob_name: str) -> BlobContent:
        try:
            stream = await self._service.get_blob_client(container, blob_name).download_blob()
        except ResourceNotFoundError:
            raise NotFound from None
        return BlobContent(stream.size, stream.chunks())


class AzureJobQueue:
    def __init__(self, queue: QueueClient) -> None:
        self._queue = queue

    async def send(self, message: JobMessage) -> None:
        await self._queue.send_message(message.model_dump_json())


class Backends:
    """Owns the credential and Azure clients for the process lifetime."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._stack = AsyncExitStack()
        self.packages: CosmosPackages
        self.jobs: CosmosJobs
        self.blobs: AzureBlobStorage
        self.queue: AzureJobQueue
        self.chat: ChatService | None = None

    async def __aenter__(self) -> Backends:
        s = self._settings
        credential = await self._stack.enter_async_context(
            DefaultAzureCredential(managed_identity_client_id=s.managed_identity_client_id)
        )
        cosmos = await self._stack.enter_async_context(
            CosmosClient(
                url=_require(s.cosmos_endpoint, "TRA_COSMOS_ENDPOINT"), credential=credential
            )
        )
        database = cosmos.get_database_client(s.cosmos_database)
        blob_service = await self._stack.enter_async_context(
            BlobServiceClient(
                account_url=_require(s.storage_blob_endpoint, "TRA_STORAGE_BLOB_ENDPOINT"),
                credential=credential,
            )
        )
        queue = await self._stack.enter_async_context(
            QueueClient(
                account_url=_require(s.storage_queue_endpoint, "TRA_STORAGE_QUEUE_ENDPOINT"),
                queue_name=s.job_queue,
                credential=credential,
            )
        )
        self.packages = CosmosPackages(database.get_container_client(s.cosmos_packages_container))
        self.jobs = CosmosJobs(database.get_container_client(s.cosmos_jobs_container))
        self.blobs = AzureBlobStorage(blob_service)
        self.queue = AzureJobQueue(queue)
        if s.search_endpoint and s.foundry_project_endpoint:
            http = await self._stack.enter_async_context(
                httpx.AsyncClient(timeout=SEARCH_TIMEOUT_SECONDS)
            )
            project = await self._stack.enter_async_context(
                AIProjectClient(endpoint=s.foundry_project_endpoint, credential=credential)
            )
            self.chat = ChatService(
                embedder=FoundryEmbedder(
                    project, s.embeddings_deployment, s.foundry_project_endpoint
                ),
                package_index=RestChunkSearch(
                    http, credential, s.search_endpoint, s.search_index, PACKAGE_SELECT
                ),
                catalog_index=RestChunkSearch(
                    http, credential, s.search_endpoint, s.catalog_search_index, CATALOG_SELECT
                ),
                model=FoundryChatModel(project, s.reasoning_deployment),
                deployment=s.reasoning_deployment,
            )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._stack.aclose()
