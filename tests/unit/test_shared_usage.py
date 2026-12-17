"""Token and cost accounting for the Job record."""

from __future__ import annotations

import pytest

from src.shared.config import Settings
from src.shared.schemas import TokenUsage
from src.shared.usage import estimate_cost, merge_usage


def _usage(deployment: str, version: str | None, tokens_in: int, tokens_out: int) -> TokenUsage:
    return TokenUsage(
        deployment=deployment,
        prompt_version=version,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
    )


def test_merge_sums_per_deployment_and_prompt_in_a_stable_order() -> None:
    merged = merge_usage(
        [
            _usage("reasoning", "form_answering:1", 10, 1),
            _usage("embeddings", None, 5, 0),
            _usage("reasoning", "field_extraction:1", 100, 20),
            _usage("reasoning", "form_answering:1", 7, 2),
        ]
    )
    assert merged == [
        _usage("embeddings", None, 5, 0),
        _usage("reasoning", "field_extraction:1", 100, 20),
        _usage("reasoning", "form_answering:1", 17, 3),
    ]
    assert merge_usage(reversed(merged)) == merged and merge_usage([]) == []


def test_cost_uses_per_million_prices_and_is_unknown_without_a_price() -> None:
    prices = {"reasoning": (2.0, 10.0), "embeddings": (0.02, 0.0)}
    usage = [_usage("reasoning", "p:1", 500_000, 100_000), _usage("embeddings", None, 1_000_000, 0)]
    assert estimate_cost(usage, prices) == pytest.approx(1.0 + 1.0 + 0.02)
    assert estimate_cost([], prices) == 0.0
    assert estimate_cost([*usage, _usage("other", None, 1, 1)], prices) is None


def test_default_prices_cover_the_default_deployments_and_can_be_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings()
    for name in (settings.reasoning_deployment, settings.classifier_deployment):
        assert name in settings.model_prices
    assert settings.embeddings_deployment in settings.model_prices
    monkeypatch.setenv("TRA_MODEL_PRICES", '{"custom": [1.5, 3]}')
    assert Settings().model_prices == {"custom": (1.5, 3.0)}
