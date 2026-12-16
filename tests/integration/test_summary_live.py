"""Live COM-01 check: the reasoning deployment returns schema-valid, quote-verified summary items.

Human-run only; skipped unless SUMMARY_LIVE=1. Uses one synthetic passage held in memory (no
Search, no Storage) and the Foundry project of the identity under test, so it needs Entra
credentials with access to the reasoning deployment and ``TRA_FOUNDRY_PROJECT_ENDPOINT`` /
``TRA_REASONING_DEPLOYMENT``. Private mode: run from a VNet-connected host. Never run in CI.
See docs/runbook.md.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

import pytest

from src.commercial.model import FoundryStructuredModel
from src.commercial.summary import build_tender_summary, verify_quote
from src.ingestion.index import Embeddings
from src.shared.clients import foundry_project_client, get_credential
from src.shared.config import Settings
from src.shared.schemas import PackageFile

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("SUMMARY_LIVE") != "1", reason="live Azure checks"),
]

PASSAGE = (
    "1. Commercial conditions\n"
    "Delivery shall be completed within 26 weeks after purchase order.\n"
    "Incoterms: DAP Project Site.\n"
    "Liquidated damages of 0.5% of order value per week of delay, capped at 5%.\n"
)


class OnePassageIndex:
    async def upsert(self, documents: Sequence[dict[str, Any]]) -> None:
        raise AssertionError("not used")

    async def delete(self, ids: Sequence[str]) -> None:
        raise AssertionError("not used")

    async def search(
        self, *, text: str, vector: list[float], filter: str, top: int
    ) -> list[dict[str, Any]]:
        return [
            {
                "id": "1",
                "package_id": "live-com01",
                "file_id": "f1",
                "content": PASSAGE,
                "page": 1,
                "locator": None,
            }
        ]


class ConstantEmbedder:
    def __init__(self, dimensions: int) -> None:
        self._dimensions = dimensions

    async def embed(self, texts: Sequence[str]) -> Embeddings:
        return Embeddings([[1.0] * self._dimensions for _ in texts])


class NoOutputs:
    async def read(self, path: str) -> bytes | None:
        return None


async def test_reasoning_model_returns_sourced_items() -> None:
    settings = Settings()
    file = PackageFile(id="f1", name="rfq.pdf", sha256="a" * 64, mime_type="application/pdf")
    async with (
        get_credential(settings) as credential,
        foundry_project_client(settings, credential) as project,
    ):
        result = await build_tender_summary(
            package_id="live-com01",
            files=[file],
            index=OnePassageIndex(),
            embedder=ConstantEmbedder(settings.embedding_dimensions),
            outputs=NoOutputs(),
            model=FoundryStructuredModel(project, settings.reasoning_deployment),
            settings=settings,
        )
    summary = result.summary
    assert summary.delivery and "26" in summary.delivery.text
    assert summary.liquidated_damages
    for item in (summary.delivery, *summary.liquidated_damages):
        assert item.page == 1 and item.quote and verify_quote(item.quote, PASSAGE)
    assert all(d.status.value == "manufacturer_decision" for d in result.drafts)
    assert any(u.input_tokens > 0 for u in result.token_usage)
