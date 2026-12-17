"""Managed-identity service adapters for the processing activities (ORC-01)."""

from __future__ import annotations

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob.aio import ContainerClient

from src.commercial.model import FoundryStructuredModel
from src.extraction.fields import FoundryFieldExtractor
from src.functions.preparation_backends import PreparationBackends
from src.ingestion.index import AzureIndexOutputs, AzureSearchChunkIndex, FoundryEmbedder
from src.shared import clients
from src.shared.profile import load_profile
from src.shared.schemas import ManufacturerProfile
from src.suggestions.suggest import AzureCatalogRetriever, SuggestionResult


class ProcessingOutputs(AzureIndexOutputs):
    """The outputs container, plus removal of a run's partial deliverables."""

    def __init__(self, container: ContainerClient) -> None:
        super().__init__(container)
        self._blobs = container

    async def delete_prefix(self, prefix: str) -> None:
        async for blob in self._blobs.list_blobs(name_starts_with=prefix):
            try:
                await self._blobs.delete_blob(blob.name, delete_snapshots="include")
            except ResourceNotFoundError:
                continue


class ProcessingBackends(PreparationBackends):
    """Preparation's Cosmos/Blob access plus Search, the Foundry models and the profile."""

    async def initialize_outputs(self) -> None:
        """Blob/Cosmos only (after ``initialize_storage``): enough to record or fail a Job."""
        self.outputs = ProcessingOutputs(
            self.blobs.get_container_client(self.settings.outputs_container)
        )

    async def initialize_services(self) -> None:
        """Search and Foundry clients, for activities that retrieve or call models."""
        s = self.settings
        search = await self.stack.enter_async_context(clients.search_client(s, self.credential))
        catalog = await self.stack.enter_async_context(
            clients.search_client(s, self.credential, s.catalog_search_index)
        )
        project = await self.stack.enter_async_context(
            clients.foundry_project_client(s, self.credential)
        )
        assert s.foundry_project_endpoint is not None  # the client factory has required it
        self.index = AzureSearchChunkIndex(search)
        self.catalog = AzureCatalogRetriever(catalog)
        self.embedder = FoundryEmbedder(
            project, s.embeddings_deployment, s.foundry_project_endpoint
        )
        self.field_model = FoundryFieldExtractor(project, s.reasoning_deployment)
        self.suggestion_model = FoundryFieldExtractor(
            project, s.reasoning_deployment, SuggestionResult
        )
        self.structured_model = FoundryStructuredModel(project, s.reasoning_deployment)

    async def load_profile(self) -> ManufacturerProfile:
        return await load_profile(self.settings, self.blobs)
