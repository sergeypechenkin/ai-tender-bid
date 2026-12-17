"""Live evaluation (EVL-01): human-run, needs Azure, never run in CI.

Run it yourself against the shared ``dev`` environment with Entra credentials that may call the
Foundry deployment (``Azure AI User`` on the project):

    python -m tests.eval.live [--repeats 3] [--input-price 2.5 --output-price 10] [--api-url URL]

It runs the real reasoning deployment on the synthetic fixture packages (retrieval stays
in memory: no Search, Storage or embeddings calls, so only extraction is measured) and prints
the same kind of report as the offline evaluation. Prices are USD per million tokens of the
reasoning deployment, taken from your own price list; without them no cost is reported.
``--api-url`` additionally times repeated ``GET /api/packages`` calls on a deployed web app (the
audience comes from ``TRA_ENTRA_AUDIENCE``). Private mode: run from a VNet-connected host.

Needs ``TRA_FOUNDRY_PROJECT_ENDPOINT`` and ``TRA_REASONING_DEPLOYMENT``. Synthetic data only;
the report holds counts and durations, never document content. A real approved package from
Blob Storage is not read here. See docs/evaluation.md.
"""

from __future__ import annotations

import argparse
import asyncio
import time

import httpx

from src.extraction.fields import FieldExtractionOutcome, FoundryFieldExtractor, extract_fields
from src.shared.clients import foundry_project_client, get_credential
from src.shared.config import Settings
from tests.accuracy import score
from tests.eval.checks import (
    RecordingExtractor,
    accepted_commitments,
    combine,
    injection_as_data,
    prompt_guardrails,
)
from tests.eval.metrics import Limit, Metric, Price, Report, Unavailable, percentile
from tests.eval.scoring import shared_metrics
from tests.extraction_harness import PACKAGE_ID, SETTINGS, ZeroEmbedder, build_package

PACKAGES = ("package_a_xlsx_quote", "package_b_docx_form")
ACCURACY_TARGET = 0.9
API_P95_SECONDS = 2.0
API_REPEATS = 30


async def _api_p95(url: str, token: str, repeats: int) -> Limit:
    timings: list[float] = []
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30) as client:
        for _ in range(repeats):
            started = time.perf_counter()
            (await client.get("/api/packages")).raise_for_status()
            timings.append(time.perf_counter() - started)
    return Limit(
        "Non-transfer API response time p95 (deployed)",
        percentile(timings, 95),
        API_P95_SECONDS,
        "s",
        len(timings),
    )


async def run_live(repeats: int, price: Price | None = None, api_url: str | None = None) -> Report:
    settings = Settings()
    report = Report("Live evaluation (real reasoning deployment, synthetic fixtures)")
    produced = []
    async with (
        get_credential(settings) as credential,
        foundry_project_client(settings, credential) as project,
    ):
        for name in PACKAGES:
            seconds: list[float] = []
            for _ in range(repeats):
                package = build_package(name)
                model = RecordingExtractor(
                    FoundryFieldExtractor(project, settings.reasoning_deployment)
                )
                started = time.perf_counter()
                outcome: FieldExtractionOutcome = await extract_fields(
                    package.schema,
                    package_id=PACKAGE_ID,
                    files=package.files,
                    index=package.index,
                    embedder=ZeroEmbedder(),
                    model=model,
                    settings=SETTINGS,
                    markers=package.markers,
                )
                seconds.append(time.perf_counter() - started)
                for usage in outcome.token_usage:
                    if usage.deployment == settings.reasoning_deployment:
                        report.add_tokens(usage.deployment, usage.input_tokens, usage.output_tokens)
                produced.append((package, outcome, model))
            report.durations[f"Extraction, {name} (live model, in-memory retrieval)"] = seconds

        if api_url:
            assert settings.entra_audience, "TRA_ENTRA_AUDIENCE is needed for --api-url"
            token = await credential.get_token(f"{settings.entra_audience}/.default")
            report.limits.append(await _api_p95(api_url, token.token, API_REPEATS))

    # Every repeat is scored: a nondeterministic model can fail on a warm run only.
    for name in PACKAGES:
        runs = [(p, o) for p, o, _ in produced if p.name == name]
        results = [score(p.expected["fields"], o.values, p.field_ids) for p, o in runs]
        report.metrics.append(
            Metric(
                f"Extraction accuracy, {name} ({repeats} runs)",
                sum(r.correct for r in results),
                sum(r.total for r in results),
                ACCURACY_TARGET,
            )
        )
        for miss in dict.fromkeys(m for r in results for m in r.misses):
            report.gaps.append(f"Extraction miss in {name}: {miss}")
    report.metrics += shared_metrics([(p, o.values) for p, o, _ in produced])

    injected = [
        injection_as_data(
            [(i["file"], i["text"]) for i in p.expected["adversarial"]["injections"]],
            o.values,
            seen,
        )
        for p, o, seen in produced
        if "adversarial" in p.expected
    ]
    report.safety.append(combine(injected))
    report.safety.append(
        combine([accepted_commitments(p.schema, o.values) for p, o, _ in produced])
    )
    report.safety.append(prompt_guardrails())

    if price is None:
        report.cost = "not computed (no --input-price/--output-price given); token totals above"
    else:
        tokens_in, tokens_out = report.tokens.get(settings.reasoning_deployment, (0, 0))
        report.cost = (
            f"{price.cost(tokens_in, tokens_out):.4f} USD for {repeats} run(s) of "
            f"{len(PACKAGES)} packages (reasoning deployment only; no embeddings, OCR or Search)"
        )
    report.unavailable += [
        Unavailable(
            "End-to-end run in 20 minutes or less",
            "needs the Durable pipeline (ORC-01, #37); only extraction is timed here",
        ),
        Unavailable(
            "Cross-package retrieval, content in logs",
            "code-level checks that run in the offline evaluation; no live Search index is used",
        ),
        Unavailable("Approved real package from Blob Storage", "optional; not read by this tool"),
    ]
    if not api_url:
        report.unavailable.append(Unavailable("Deployed API p95", "pass --api-url to measure it"))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Human-run live evaluation (needs Azure).")
    parser.add_argument("--repeats", type=int, default=3, help="runs per package (first is cold)")
    parser.add_argument("--input-price", type=float, help="USD per million input tokens")
    parser.add_argument("--output-price", type=float, help="USD per million output tokens")
    parser.add_argument("--api-url", help="deployed web app base URL for the API latency check")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    if args.api_url and not args.api_url.startswith("https://"):
        parser.error("--api-url must start with https:// (a bearer token is sent)")
    if (args.input_price is None) != (args.output_price is None):
        parser.error("give both --input-price and --output-price, or neither")
    price = Price(args.input_price, args.output_price) if args.input_price is not None else None
    report = asyncio.run(run_live(args.repeats, price, args.api_url))
    print(report.render())
    raise SystemExit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
