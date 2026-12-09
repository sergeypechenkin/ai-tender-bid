"""OpenTelemetry setup. Exports to Application Insights with Entra ID auth, never keys.

Only the content-safe ``tra`` logger namespace is forwarded as logs; other libraries' log
messages are not exported.
"""

from __future__ import annotations

from azure.core.credentials import TokenCredential
from azure.identity import DefaultAzureCredential
from azure.monitor.opentelemetry import configure_azure_monitor

from src.shared.config import Settings
from src.shared.safe_logging import ROOT_LOGGER_NAME


def configure_telemetry(settings: Settings, credential: TokenCredential | None = None) -> bool:
    """Enable Azure Monitor export when a connection string is configured. Returns whether on."""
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
    )
    return True
