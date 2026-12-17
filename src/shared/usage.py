"""Token and cost accounting for the Job record (deterministic, unit-tested)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from src.shared.schemas import TokenUsage


def merge_usage(usages: Iterable[TokenUsage]) -> list[TokenUsage]:
    """Sum usage per (deployment, prompt version), in a stable order."""
    totals: dict[tuple[str, str | None], tuple[int, int]] = {}
    for usage in usages:
        key = (usage.deployment, usage.prompt_version)
        previous = totals.get(key, (0, 0))
        totals[key] = (previous[0] + usage.input_tokens, previous[1] + usage.output_tokens)
    return [
        TokenUsage(
            deployment=deployment,
            prompt_version=version,
            input_tokens=tokens[0],
            output_tokens=tokens[1],
        )
        for (deployment, version), tokens in sorted(
            totals.items(), key=lambda item: (item[0][0], item[0][1] or "")
        )
    ]


def estimate_cost(
    usages: Iterable[TokenUsage], prices: Mapping[str, tuple[float, float]]
) -> float | None:
    """USD estimate from per-1M-token prices; None when any used deployment has no price."""
    total = 0.0
    for usage in usages:
        price = prices.get(usage.deployment)
        if price is None:
            return None
        total += usage.input_tokens * price[0] / 1_000_000
        total += usage.output_tokens * price[1] / 1_000_000
    return round(total, 6)
