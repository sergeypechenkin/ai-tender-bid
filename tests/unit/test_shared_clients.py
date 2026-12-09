"""Offline factory lifecycle: real async transport, no HTTP and no token acquisition."""

from __future__ import annotations

from src.shared.clients import blob_service_client, get_credential
from src.shared.config import Settings


async def test_blob_client_and_credential_open_close_with_default_async_transport() -> None:
    settings = Settings(storage_blob_endpoint="https://example.blob.core.windows.net")
    credential = get_credential(settings)
    client = blob_service_client(settings, credential)
    # Entering the client builds the default aiohttp-based pipeline; a missing transport fails here.
    async with credential, client:
        assert client.url.startswith("https://example.blob.core.windows.net")
