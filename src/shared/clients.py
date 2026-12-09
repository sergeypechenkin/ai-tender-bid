"""Async Azure client factories. Entra ID / managed identity only: no keys, SAS or secrets.

Callers own the returned clients and credential and must close them (``async with``).
"""

from __future__ import annotations

from azure.ai.documentintelligence.aio import DocumentIntelligenceClient
from azure.ai.projects.aio import AIProjectClient
from azure.cosmos.aio import CosmosClient
from azure.identity.aio import DefaultAzureCredential
from azure.search.documents.aio import SearchClient
from azure.storage.blob.aio import BlobServiceClient
from azure.storage.queue.aio import QueueServiceClient

from src.shared.config import Settings


class ConfigurationError(RuntimeError):
    """A required setting is missing."""


def _require(value: str | None, name: str) -> str:
    if not value:
        raise ConfigurationError(f"Missing required setting: {name}")
    return value


def get_credential(settings: Settings) -> DefaultAzureCredential:
    return DefaultAzureCredential(managed_identity_client_id=settings.managed_identity_client_id)


def blob_service_client(
    settings: Settings, credential: DefaultAzureCredential
) -> BlobServiceClient:
    url = _require(settings.storage_blob_endpoint, "TRA_STORAGE_BLOB_ENDPOINT")
    return BlobServiceClient(account_url=url, credential=credential)


def queue_service_client(
    settings: Settings, credential: DefaultAzureCredential
) -> QueueServiceClient:
    url = _require(settings.storage_queue_endpoint, "TRA_STORAGE_QUEUE_ENDPOINT")
    return QueueServiceClient(account_url=url, credential=credential)


def cosmos_client(settings: Settings, credential: DefaultAzureCredential) -> CosmosClient:
    url = _require(settings.cosmos_endpoint, "TRA_COSMOS_ENDPOINT")
    return CosmosClient(url=url, credential=credential)


def search_client(
    settings: Settings, credential: DefaultAzureCredential, index_name: str | None = None
) -> SearchClient:
    endpoint = _require(settings.search_endpoint, "TRA_SEARCH_ENDPOINT")
    return SearchClient(
        endpoint=endpoint, index_name=index_name or settings.search_index, credential=credential
    )


def document_intelligence_client(
    settings: Settings, credential: DefaultAzureCredential
) -> DocumentIntelligenceClient:
    endpoint = _require(
        settings.document_intelligence_endpoint, "TRA_DOCUMENT_INTELLIGENCE_ENDPOINT"
    )
    return DocumentIntelligenceClient(endpoint=endpoint, credential=credential)


def foundry_project_client(
    settings: Settings, credential: DefaultAzureCredential
) -> AIProjectClient:
    endpoint = _require(settings.foundry_project_endpoint, "TRA_FOUNDRY_PROJECT_ENDPOINT")
    return AIProjectClient(endpoint=endpoint, credential=credential)
