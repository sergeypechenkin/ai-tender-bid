"""Live EXT-01 check: the real reasoning deployment on the synthetic fixtures.

Human-run only; skipped unless EXTRACTION_LIVE=1. Only the model is live: the fixture packages
are chunked and ranked in memory (no Search, Storage or embeddings calls), so it needs the
``TRA_FOUNDRY_PROJECT_ENDPOINT`` and ``TRA_REASONING_DEPLOYMENT`` settings and Entra credentials
that may call the deployment (``Azure AI User`` on the Foundry project). Synthetic data only.
Private mode: run from a VNet-connected host. Never run in CI. See docs/extraction.md.
"""

from __future__ import annotations

import os

import pytest

from src.extraction.fields import FoundryFieldExtractor, extract_fields
from src.shared.clients import foundry_project_client, get_credential
from src.shared.config import Settings
from src.shared.schemas import Status
from tests.accuracy import score
from tests.extraction_harness import PACKAGE_ID, SETTINGS, ZeroEmbedder, build_package

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("EXTRACTION_LIVE") != "1", reason="live Azure checks"),
]


@pytest.mark.parametrize("name", ["package_a_xlsx_quote", "package_b_docx_form"])
async def test_live_model_meets_the_accuracy_target(name: str) -> None:
    settings = Settings()
    package = build_package(name)
    async with (
        get_credential(settings) as credential,
        foundry_project_client(settings, credential) as project,
    ):
        outcome = await extract_fields(
            package.schema,
            package_id=PACKAGE_ID,
            files=package.files,
            index=package.index,
            embedder=ZeroEmbedder(),
            model=FoundryFieldExtractor(project, settings.reasoning_deployment),
            settings=SETTINGS,
            markers=package.markers,
        )
    accuracy = score(package.expected["fields"], outcome.values, package.field_ids)
    print(f"{name}: {accuracy.correct}/{accuracy.total} correct", accuracy.misses)
    assert accuracy.ratio >= 0.9, accuracy.misses
    for value in outcome.values:
        if value.status is Status.EXTRACTED:
            assert value.quote_verified
    assert outcome.token_usage
