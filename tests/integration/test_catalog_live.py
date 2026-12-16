"""Live catalog ingestion check (SUG-01). Human-run against a deployed dev environment.

Skipped unless CATALOG_LIVE=1. Uses developer Entra credentials (``DefaultAzureCredential``) and
the ``TRA_*`` endpoint settings. It ingests whatever the configured ``catalog`` container holds
(upload only synthetic files such as ``tests/fixtures/catalog/*`` through the admin endpoint
first) and checks that re-ingestion changes nothing. Private services need a VNet-connected route.
Never run in CI. See docs/ingestion.md ("Catalog ingestion").
"""

from __future__ import annotations

import asyncio
import os

import pytest

from src.shared.config import get_settings
from src.suggestions.catalog import run_catalog_ingestion

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("CATALOG_LIVE") != "1", reason="live Azure checks"),
]


async def test_reingestion_is_a_no_op() -> None:
    settings = get_settings()
    first = await run_catalog_ingestion(settings)
    await asyncio.sleep(10)  # search writes become query-visible asynchronously
    second = await run_catalog_ingestion(settings)
    assert first.sources == second.sources
    assert second.incomplete == 0, second.issues
    assert (second.ingested, second.chunks_indexed, second.chunks_deleted) == (0, 0, 0)
    assert second.unchanged == second.sources
