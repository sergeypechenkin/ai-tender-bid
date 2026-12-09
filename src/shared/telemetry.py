"""OpenTelemetry setup. Exports to Application Insights with Entra ID auth, never keys.

The allow-list log policy applies to the export path too: the safe record factory sanitises
records before any handler (including Azure Monitor's) sees them, only the ``tra`` logger is
exported, and automatic instrumentation that records URLs, query strings or exception text is
disabled. Code must not call ``span.record_exception`` or put content in span attributes.
"""

from __future__ import annotations

from azure.core.credentials import TokenCredential
from azure.identity import DefaultAzureCredential
from azure.monitor.opentelemetry import configure_azure_monitor

from src.shared.config import Settings
from src.shared.safe_logging import ROOT_LOGGER_NAME, install_safe_record_factory

# Every auto-instrumentation supported by the distro; all are off (conservative default).
DISABLED_INSTRUMENTATIONS = (
    "azure_sdk",
    "django",
    "fastapi",
    "flask",
    "httpx",
    "psycopg2",
    "requests",
    "urllib",
    "urllib3",
)


def configure_telemetry(settings: Settings, credential: TokenCredential | None = None) -> bool:
    """Enable Azure Monitor export when a connection string is configured. Returns whether on."""
    install_safe_record_factory()
    if not settings.applicationinsights_connection_string:
        return False
    # The exporter uses a synchronous pipeline, so it needs a sync credential.
    credential = credential or DefaultAzureCredential(
        managed_identity_client_id=settings.managed_identity_client_id
    )
    configure_azure_monitor(
        connection_string=settings.applicationinsights_connection_string,
        credential=credential,
        logger_name=ROOT_LOGGER_NAME,
        enable_live_metrics=False,
        instrumentation_options={name: {"enabled": False} for name in DISABLED_INSTRUMENTATIONS},
    )
    return True
