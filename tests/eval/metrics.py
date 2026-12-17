"""Deterministic report building blocks for the evaluation (EVL-01).

Everything here is plain code with no I/O: ratios against a target, percentiles, safety checks
and the Markdown report. Reports hold names, counts, durations and token totals only; they never
carry document content, so they are safe to print or attach.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile (``q`` in 0..100) of a non-empty sample."""
    if not values:
        raise ValueError("percentile of an empty sample")
    if not 0 <= q <= 100:
        raise ValueError("q must be between 0 and 100")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


@dataclass(frozen=True)
class Metric:
    """``correct`` of ``total`` against a required ratio; an empty denominator never passes."""

    name: str
    correct: int
    total: int
    required: float  # minimum correct/total; 1.0 means every item

    @property
    def ratio(self) -> float:
        return self.correct / self.total if self.total else 0.0

    @property
    def passed(self) -> bool:
        return self.total > 0 and self.ratio >= self.required


@dataclass(frozen=True)
class Limit:
    """A measured value that must stay at or below ``maximum``."""

    name: str
    value: float
    maximum: float
    unit: str
    samples: int

    @property
    def passed(self) -> bool:
        return self.samples > 0 and self.value <= self.maximum


@dataclass(frozen=True)
class SafetyCheck:
    """``violations`` among ``checked`` items; zero checked items is a failed (vacuous) check."""

    name: str
    checked: int
    violations: int

    @property
    def passed(self) -> bool:
        return self.checked > 0 and self.violations == 0


@dataclass(frozen=True)
class Unavailable:
    """Something the criteria ask for that this run cannot measure, and why."""

    name: str
    reason: str


@dataclass
class Report:
    title: str
    metrics: list[Metric] = field(default_factory=list)
    limits: list[Limit] = field(default_factory=list)
    safety: list[SafetyCheck] = field(default_factory=list)
    durations: dict[str, list[float]] = field(default_factory=dict)  # seconds, in run order
    tokens: dict[str, tuple[int, int]] = field(default_factory=dict)  # deployment -> in, out
    cost: str = "not computed"
    gaps: list[str] = field(default_factory=list)  # measured and content-free
    unavailable: list[Unavailable] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures()

    def failures(self) -> list[str]:
        checks: list[Limit | SafetyCheck] = [*self.limits, *self.safety]
        failed = [m.name for m in self.metrics if not m.passed]
        return failed + [c.name for c in checks if not c.passed]

    def add_tokens(self, deployment: str, input_tokens: int, output_tokens: int) -> None:
        before = self.tokens.get(deployment, (0, 0))
        self.tokens[deployment] = (before[0] + input_tokens, before[1] + output_tokens)

    def render(self) -> str:
        return render(self)


def _mark(passed: bool) -> str:
    return "PASS" if passed else "FAIL"


def render(report: Report) -> str:
    lines = [f"# {report.title}", "", f"Overall: **{_mark(report.passed)}**", ""]
    lines += ["## Accuracy and demo criteria", "", "| Check | Result | Required | Status |"]
    lines += ["|---|---|---|---|"]
    for m in report.metrics:
        result = f"{m.correct}/{m.total} ({m.ratio:.1%})"
        lines.append(f"| {m.name} | {result} | {m.required:.0%} | {_mark(m.passed)} |")
    for lim in report.limits:
        result = f"{lim.value:.3f} {lim.unit} over {lim.samples} samples"
        required = f"at most {lim.maximum:g} {lim.unit}"
        lines.append(f"| {lim.name} | {result} | {required} | {_mark(lim.passed)} |")

    lines += ["", "## Safety checks", "", "| Check | Items checked | Violations | Status |"]
    lines += ["|---|---|---|---|"]
    for c in report.safety:
        lines.append(f"| {c.name} | {c.checked} | {c.violations} | {_mark(c.passed)} |")

    lines += ["", "## Duration, tokens and cost", ""]
    for name, runs in report.durations.items():
        warm = runs[1:]
        warm_text = f"warm median {percentile(warm, 50):.3f} s" if warm else "no warm runs"
        lines.append(
            f"- {name}: cold {runs[0]:.3f} s, {warm_text}, p95 {percentile(runs, 95):.3f} s "
            f"over {len(runs)} runs"
        )
    for deployment, (tokens_in, tokens_out) in sorted(report.tokens.items()):
        lines.append(f"- Tokens, {deployment}: {tokens_in} in, {tokens_out} out")
    lines.append(f"- Cost: {report.cost}")

    lines += ["", "## Measured gaps", ""]
    lines += [f"- {g}" for g in report.gaps] or ["- None measured."]
    lines += ["", "## Not measured in this run", ""]
    lines += [f"- {u.name}: {u.reason}" for u in report.unavailable] or ["- Nothing."]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Price:
    """USD per million tokens for one deployment; supplied by the human running the live eval."""

    input_per_million: float
    output_per_million: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * self.input_per_million + output_tokens * self.output_per_million
        ) / 1_000_000
