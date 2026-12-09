"""Idempotent Azure AI Search index bootstrap for the package and catalog indexes.

Standalone on purpose: shared client factories (src/shared) can wrap this later.
Uses Entra ID tokens only (no keys). In private mode run it from a VNet-integrated host.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

API_VERSION = "2024-07-01"
SEARCH_SCOPE = "https://search.azure.com/.default"
INDEX_DIR = Path(__file__).parent / "indexes"
INDEX_NAMES = ("package-chunks", "catalog-chunks")
DEFAULT_VECTOR_DIMENSIONS = 1536

# (method, url, headers, body) -> (status, response text)
Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, str]]


def load_index(name: str, vector_dimensions: int = DEFAULT_VECTOR_DIMENSIONS) -> dict[str, Any]:
    index: dict[str, Any] = json.loads((INDEX_DIR / f"{name}.json").read_text(encoding="utf-8"))
    index = copy.deepcopy(index)
    for field in index["fields"]:
        if "dimensions" in field:
            field["dimensions"] = vector_dimensions
    return index


def _http_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8")


def default_token(client_id: str | None = None) -> str:
    """Entra token for the user-assigned managed identity; no CLI fallback."""
    client_id = client_id or os.environ.get("AZURE_CLIENT_ID")
    if not client_id:
        raise RuntimeError(
            "Managed identity client ID required: use "
            "--managed-identity-client-id or AZURE_CLIENT_ID."
        )
    try:
        from azure.identity import (
            ManagedIdentityCredential,  # type: ignore[import-not-found,unused-ignore]
        )
    except ImportError as error:
        raise RuntimeError(
            "azure-identity is required for index bootstrap but is not installed."
        ) from error
    return str(ManagedIdentityCredential(client_id=client_id).get_token(SEARCH_SCOPE).token)


def ensure_indexes(
    endpoint: str,
    token: str,
    vector_dimensions: int = DEFAULT_VECTOR_DIMENSIONS,
    transport: Transport = _http_transport,
) -> list[str]:
    """Create or update every index with PUT; repeated runs converge to the same state."""
    done: list[str] = []
    for name in INDEX_NAMES:
        index = load_index(name, vector_dimensions)
        url = f"{endpoint.rstrip('/')}/indexes/{name}?api-version={API_VERSION}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }
        status, text = transport("PUT", url, headers, json.dumps(index).encode("utf-8"))
        if status not in (200, 201, 204):
            raise RuntimeError(f"Index '{name}' failed with HTTP {status}: {text[:500]}")
        done.append(name)
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint", required=True, help="https://<search-service>.search.windows.net"
    )
    parser.add_argument(
        "--vector-dimensions",
        type=int,
        default=DEFAULT_VECTOR_DIMENSIONS,
        help="Must match the embedding deployment (text-embedding-3-small = 1536).",
    )
    parser.add_argument(
        "--managed-identity-client-id",
        help="User-assigned managed identity client ID (or AZURE_CLIENT_ID).",
    )
    args = parser.parse_args(argv)
    token = default_token(args.managed_identity_client_id)
    for name in ensure_indexes(args.endpoint, token, args.vector_dimensions):
        print(f"ensured index {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
