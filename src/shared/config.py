"""Settings from environment variables. Defaults live here; no secrets, no profile contents."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_REGION = "swedencentral"
DEFAULT_RETENTION_DAYS = 30
# Pause (seconds) before each further attempt to record a failed run (ORC-06). The orchestration
# waits this long after each failure, so a short Cosmos outage is ridden out for about 7 minutes.
FAILURE_RETRY_DELAYS_SECONDS = (10, 30, 90, 270)


class Settings(BaseSettings):
    """Environment variables use the ``TRA_`` prefix (for example ``TRA_REGION``).

    Only endpoints, names and identifiers are configuration. Authentication is always Entra ID
    / managed identity; there is deliberately no setting for keys, SAS tokens or connection
    strings with secrets.
    """

    model_config = SettingsConfigDict(env_prefix="TRA_", extra="ignore")

    environment: str = "dev"
    region: str = DEFAULT_REGION
    retention_days: int = Field(default=DEFAULT_RETENTION_DAYS, gt=0)
    # Must equal the Bicep `retentionDays` (Blob lifecycle, Cosmos TTL): the web app stamps
    # `retention_until` with this value, and a larger one lets Cosmos TTL expire packages first.
    # NCRONTAB (six fields). The cleanup also processes manual deletion requests, so it runs often.
    cleanup_schedule: str = "0 */15 * * * *"
    # NCRONTAB. A catalog upload becomes searchable at the next refresh, so this is also the
    # longest wait for an admin; lower it (and restart the app) to force a refresh sooner.
    catalog_refresh_schedule: str = "0 */30 * * * *"

    # User-assigned managed identity client id; None lets DefaultAzureCredential choose.
    managed_identity_client_id: str | None = None

    # Service endpoints.
    storage_blob_endpoint: str | None = None
    storage_queue_endpoint: str | None = None
    cosmos_endpoint: str | None = None
    search_endpoint: str | None = None
    document_intelligence_endpoint: str | None = None
    foundry_project_endpoint: str | None = None
    # Application Insights connection string (no secret when Entra auth is enforced).
    applicationinsights_connection_string: str | None = Field(
        default=None, validation_alias="APPLICATIONINSIGHTS_CONNECTION_STRING"
    )

    # Model deployment names.
    reasoning_deployment: str = "reasoning"
    classifier_deployment: str = "classifier"
    embeddings_deployment: str = "embeddings"

    # Estimated Data Zone Standard list prices in USD per 1M tokens (input, output), by deployment
    # name. They only feed the Job's `cost_estimate`; a deployment without a price makes the
    # estimate unknown (None) instead of guessing. Override with TRA_MODEL_PRICES (JSON).
    model_prices: dict[str, tuple[float, float]] = Field(
        default_factory=lambda: {
            "reasoning": (2.75, 16.5),
            "classifier": (0.825, 4.95),
            "embeddings": (0.022, 0.0),
        }
    )

    # Blob containers, queue, Cosmos and search names.
    packages_container: str = "packages"
    outputs_container: str = "outputs"
    catalog_container: str = "catalog"
    job_queue: str = "package-jobs"
    cosmos_database: str = "tender"
    cosmos_packages_container: str = "packages"
    cosmos_jobs_container: str = "jobs"
    cosmos_results_container: str = "results"
    search_index: str = "package-chunks"
    catalog_search_index: str = "catalog-chunks"

    # Content extraction (ING-02): a page is sent to the vision fallback when OCR returns fewer
    # characters than the minimum or a lower mean word confidence than the threshold.
    # The vision fallback uses the small `classifier_deployment` model.
    extract_min_page_chars: int = Field(default=20, ge=0)
    extract_min_confidence: float = Field(default=0.5, ge=0, le=1)
    extract_vision_max_pages: int = Field(default=20, ge=0)
    extract_output_prefix: str = "extracted"

    # Catalog ingestion (SUG-01) reads each blob fully into worker memory (2048 MiB), so larger
    # catalog files are reported as `file_too_large` instead of being read.
    catalog_max_file_bytes: int = Field(default=64 * 1024**2, gt=0)

    # Content-filter rejections (ORC-05): most requests one model call may be split into while
    # looking for the passage the filter rejected. Beyond it the step fails.
    content_filter_max_calls: int = Field(default=40, gt=0)

    # Search indexing (ING-03). `embedding_dimensions` must match the index vector field
    # (tools/search_bootstrap, text-embedding-3-small = 1536).
    index_chunk_max_chars: int = Field(default=2000, gt=0)
    index_embedding_batch_size: int = Field(default=16, gt=0)
    embedding_dimensions: int = Field(default=1536, gt=0)

    # Preparation holds uploads and expanded ZIP entries in worker memory (2048 MiB), so the
    # aggregate declared upload size and total expanded size are capped well below that.
    prepare_max_input_bytes: int = Field(default=256 * 1024**2, gt=0)
    prepare_max_expanded_bytes: int = Field(default=512 * 1024**2, gt=0)

    # Stuck-run detection (ORC-06), computed by the web app when it reads a Job: a queued or
    # running Job (or the Job of a requested preparation) not written for this many minutes is
    # shown as possibly stuck, with Retry enabled. The worker does not read it.
    stuck_job_minutes: int = Field(default=15, gt=0)

    # Web app: Entra ID token validation (identifiers only), one allowed group, one admin role.
    entra_tenant_id: str | None = None
    entra_audience: str | None = None
    allowed_group_id: str | None = None
    admin_role: str = "Catalog.Admin"
    max_upload_bytes: int = Field(default=2 * 1024**3, gt=0)

    # Manufacturer profile location only (never its contents). Unset blob = no profile.
    profile_container: str = "config"
    profile_blob: str | None = None

    @model_validator(mode="after")
    def _normalise(self) -> Settings:
        if self.profile_blob is not None and not self.profile_blob.strip():
            self.profile_blob = None
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
