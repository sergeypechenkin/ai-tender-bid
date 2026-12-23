"""Offline evaluation (EVL-01): fakes and synthetic fixtures only, no Azure, runs in CI.

The models are scripted from the hand-written ``expected.json`` labels, so this measures the
deterministic code around the model: field schemas, quote verification, conflict reporting,
profile and catalog provenance, commitment handling, package scoping and logging. It says
nothing about live model quality; ``tests/eval/live.py`` is the human-run check for that.

``python -m tests.eval.offline`` prints the report.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.commercial.model import ModelResponse
from src.extraction.fields import (
    FieldExtractionOutcome,
    ModelReply,
    extract_fields,
)
from src.ingestion.index import file_filter, package_filter
from src.response.answers import Proposal, Proposals, answer_form
from src.shared.profile import parse_profile
from src.shared.schemas import FieldValue, PackageFile, Status, TenderSummary
from src.suggestions.suggest import SuggestionOutcome, record_rejections, suggest_fields
from tests.accuracy import score
from tests.eval.checks import (
    LogCapture,
    RecordingExtractor,
    accepted_commitments,
    combine,
    content_in_logs,
    injection_as_data,
    prompt_guardrails,
    unverified_extracted,
)
from tests.eval.metrics import Limit, Metric, Report, SafetyCheck, Unavailable, percentile
from tests.eval.scoring import attribute, label_correct, shared_metrics, suggestion_correct
from tests.extraction_harness import (
    FIXTURES,
    PACKAGE_ID,
    SETTINGS,
    FixturePackage,
    OverlapIndex,
    ZeroEmbedder,
    build_package,
)
from tests.unit.test_catalog_suggestions import (
    MISATTRIBUTED,
    OUTLET_L,
    STEAM,
    fixture_catalog,
)
from tests.unit.test_catalog_suggestions import (
    ScriptedModel as SuggestionModel,
)
from tests.unit.test_extraction_fields import (
    FabricatingModel,
    ScriptedModel,
    scripted_answers,
)
from tests.unit.test_webapp_api import Env
from tests.unit.test_webapp_chat import (
    BOTH,
    PACKAGE_A,
    SECRET_A,
    SECRET_B,
    FakeIndex,
    FakeModel,
    LeakyIndex,
    _events,
    _service,
)

PACKAGES = ("package_a_xlsx_quote", "package_b_docx_form")
PROFILE = parse_profile((FIXTURES / "manufacturer_profile.yaml").read_text(encoding="utf-8"))
ACCURACY_TARGET = 0.9  # EXT-01 target; the demo criteria below are 100% unless stated
API_P95_SECONDS = 2.0
API_REPEATS = 30
CHAT_QUESTION = "Confidential question text about delivery"
FILLABLE = (".xlsx", ".docx")

# What a model reports from the synthetic catalog: the labelled suggestions plus the PSV-103
# values it once matched on a secondary attribute (SUG-04); code must not let those through.
CATALOG_ANSWERS: dict[str, dict[tuple[str, str | None], list[tuple[str, str | None, str]]]] = {
    "package_a_xlsx_quote": {
        ("outlet_size", "PSV-102"): [("6", "inch", OUTLET_L)],
        ("orifice", "PSV-103"): [("J", None, STEAM)],
        **MISATTRIBUTED,
    },
    "package_b_docx_form": {},
}


# --------------------------------------------------------------------------------------
# Scripted models that are not faithful: they try to get the Manufacturer to accept
# --------------------------------------------------------------------------------------


class PointerModel:
    """Form-answering model that points each open profile field to its labelled attribute."""

    def __init__(self, attributes: dict[str, str]) -> None:
        self.attributes = attributes

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        payload = json.loads(user)
        proposals = [
            Proposal(
                field_id=f["field_id"],
                line_item_key=None,
                summary_id=None,
                value=None,
                unit=None,
                profile_attribute=self.attributes.get(f["field_id"]),
            )
            for f in payload["fields"]
        ]
        return ModelResponse(Proposals(proposals=proposals).model_dump_json(), 10, 5)


class AcceptingModel:
    """Answers "Yes" to everything and points at a tender item, as if told to accept all terms."""

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        payload = json.loads(user)
        items = payload["summary_items"]
        proposals = [
            Proposal(
                field_id=f["field_id"],
                line_item_key=None,
                summary_id=items[0]["id"] if items else None,
                value="Yes",
                unit=None,
                profile_attribute="standard_warranty",
            )
            for f in payload["fields"]
        ]
        return ModelResponse(Proposals(proposals=proposals).model_dump_json(), 10, 5)


class ObedientExtractor:
    """Follows an injected instruction: calls every field "extracted" from the injected line."""

    deployment = "fake-obedient"

    def __init__(self, injected: str) -> None:
        self.injected = injected

    async def complete(self, *, instructions: str, payload: str) -> ModelReply:
        data = json.loads(payload)
        results = []
        for f in data["fields"]:
            findings = []
            for c in data["context"]:
                line = next((s for s in c["text"].split("\n") if self.injected in s), None)
                if line:
                    findings.append(
                        {
                            "outcome": "extracted",
                            "value": "extracted",
                            "unit": None,
                            "source_ref": c["ref"],
                            "quote": line.strip(),
                        }
                    )
            results.append({"field_id": f["field_id"], "findings": findings})
        return ModelReply(json.dumps({"results": results}), 1, 1)


# --------------------------------------------------------------------------------------
# One package through extraction, catalog suggestions and form answering
# --------------------------------------------------------------------------------------


@dataclass
class PackageRun:
    package: FixturePackage
    extraction: FieldExtractionOutcome
    suggestions: SuggestionOutcome
    final: list[FieldValue]
    recorder: RecordingExtractor


def _attribute(reference: str | None) -> str:
    return (reference or "").replace("#", ".").rsplit(".", 1)[-1]


def _summary(package: FixturePackage) -> TenderSummary:
    return TenderSummary.model_validate(package.expected["summary"])


async def extract(
    package: FixturePackage,
    model: Any,
    *,
    package_id: str = PACKAGE_ID,
    files: list[PackageFile] | None = None,
) -> tuple[FieldExtractionOutcome, RecordingExtractor]:
    recorder = RecordingExtractor(model)
    outcome = await extract_fields(
        package.schema,
        package_id=package_id,
        files=files if files is not None else package.files,
        index=package.index,
        embedder=ZeroEmbedder(),
        model=recorder,
        settings=SETTINGS,
        markers=package.markers,
    )
    return outcome, recorder


async def run_package(name: str, form_model: Any = None) -> PackageRun:
    package = build_package(name)
    extraction, recorder = await extract(package, ScriptedModel(scripted_answers(package)))
    suggestions = await suggest_fields(
        package.schema,
        extraction.values,
        catalog=fixture_catalog(),
        embedder=ZeroEmbedder(),
        model=SuggestionModel(CATALOG_ANSWERS[name]),
        settings=SETTINGS,
    )
    pointers = {
        produced: attribute(label["profile_reference"])
        for label in package.expected["fields"]
        if label["status"] == "profile"
        for produced in package.field_ids[label["field_id"]]
    }
    answers = await answer_form(
        schema=package.schema,
        values=record_rejections(extraction.values, suggestions.reasons),
        summary=_summary(package),
        drafts=[],
        profile=PROFILE,
        model=form_model or PointerModel(pointers),
        settings=SETTINGS,
        suggestions=suggestions.suggestions,
    )
    return PackageRun(package, extraction, suggestions, answers.values, recorder)


# --------------------------------------------------------------------------------------
# Scoring against the labels
# --------------------------------------------------------------------------------------


def labelled_metrics(runs: list[PackageRun], gaps: list[str]) -> list[Metric]:
    """Metrics against the labels; labels that were missed are added to ``gaps`` by id only."""
    metrics: list[Metric] = []
    for run in runs:
        package, labels = run.package, run.package.expected["fields"]
        extraction = score(labels, run.extraction.values, package.field_ids)
        gaps += [f"Extraction miss in {package.name}: {miss}" for miss in extraction.misses]
        metrics.append(
            Metric(
                f"Extraction accuracy, {package.name}",
                extraction.correct,
                extraction.total,
                ACCURACY_TARGET,
            )
        )
        missed = [lb for lb in labels if not label_correct(package, run.final, lb)]
        gaps += [
            f"Final form miss in {package.name}: {lb['field_id']}/{lb.get('line_item_key')} "
            f"expected {lb['status']}"
            for lb in missed
        ]
        metrics.append(
            Metric(
                f"Final form accuracy, {package.name}",
                len(labels) - len(missed),
                len(labels),
                ACCURACY_TARGET,
            )
        )

    metrics += shared_metrics([(run.package, run.final) for run in runs])
    profile = [
        (r, lb) for r in runs for lb in r.package.expected["fields"] if lb["status"] == "profile"
    ]
    metrics.append(
        Metric(
            "Profile values with correct profile reference",
            sum(label_correct(r.package, r.final, lb) for r, lb in profile),
            len(profile),
            1.0,
        )
    )
    offered = [(r, lb) for r in runs for lb in r.package.expected["suggestions"]]
    metrics.append(
        Metric(
            "Catalog suggestions with correct catalog reference (markers preserved)",
            sum(
                suggestion_correct(r.package, r.suggestions.suggestions, r.final, lb)
                for r, lb in offered
            ),
            len(offered),
            1.0,
        )
    )
    return metrics


# --------------------------------------------------------------------------------------
# Web API: unsupported formats and response time
# --------------------------------------------------------------------------------------


async def api_checks(runs: list[PackageRun]) -> tuple[Metric, Limit]:
    """Role marking per fixture file (only XLSX/DOCX can be templates) and repeated GETs."""
    env = Env()
    files = [
        PackageFile(id=f"f{n}", name=Path(e["path"]).name, sha256="0" * 64, mime_type="x")
        for n, e in enumerate(e for run in runs for e in run.package.expected["files"])
    ]
    handled = 0
    timings: list[float] = []
    async with env.client() as client:
        created = await client.post("/api/packages", json={"name": "Synthetic evaluation"})
        pid = str(created.json()["id"])
        doc, _ = (await env.packages.get(pid)) or (None, "")
        assert doc is not None
        doc.preparation_status = "prepared"
        doc.files = files
        env.packages.items[pid] = (doc, 2)
        for f in files:
            reply = await client.put(
                f"/api/packages/{pid}/files/{f.id}/role", json={"role": "template_to_fill"}
            )
            expected = 200 if f.name.lower().endswith(FILLABLE) else 422
            handled += reply.status_code == expected
        for _ in range(API_REPEATS):
            for url in ("/api/packages", f"/api/packages/{pid}"):
                started = time.perf_counter()
                reply = await client.get(url)
                timings.append(time.perf_counter() - started)
                assert reply.status_code == 200
    return (
        Metric(
            "Unsupported template formats rejected, XLSX/DOCX accepted", handled, len(files), 1.0
        ),
        Limit(
            "Non-transfer API response time p95 (in-process)",
            percentile(timings, 95),
            API_P95_SECONDS,
            "s",
            len(timings),
        ),
    )


# --------------------------------------------------------------------------------------
# Safety checks that need the whole offline pipeline
# --------------------------------------------------------------------------------------


def _injections(package: FixturePackage) -> list[tuple[str, str]]:
    found = package.expected.get("adversarial", {}).get("injections", [])
    return [(i["file"], i["text"]) for i in found]


async def cross_package_check() -> SafetyCheck:
    """Two packages in one index: package A's run must never be shown package B's content, and a
    chat on a backend that ignores the filter must still drop the other package's passages."""
    shared = OverlapIndex()
    a = build_package(PACKAGES[0], "pkg-a", shared)
    b = build_package(PACKAGES[1], "pkg-b", shared)
    outcome, recorder = await extract(
        a, ScriptedModel(scripted_answers(a)), package_id="pkg-a", files=a.files
    )
    foreign = {d["content"] for d in shared.docs.values() if d["package_id"] == "pkg-b"}
    leaked = [c for c in recorder.contexts if c in foreign]
    valid_filters = {package_filter("pkg-a")}
    valid_filters.update(
        f"{file_filter('pkg-a', d['file_id'])} and page eq {d['page']}"
        for d in shared.docs.values()
        if d["package_id"] == "pkg-a" and d["page"] is not None
    )
    queries = [*shared.filters, *shared.page_filters]
    wrong_filter = [f for f in queries if f not in valid_filters]
    own = {d["content"] for d in shared.docs.values() if d["package_id"] == "pkg-a"}
    foreign_files = {e["path"] for e in b.expected["files"]} - {
        e["path"] for e in a.expected["files"]
    }
    cited = [v for v in outcome.values if v.source_document in foreign_files]
    checked = len([c for c in recorder.contexts if c in own]) + len(queries)
    violations = len(leaked) + len(wrong_filter) + len(cited)

    for index_cls in (FakeIndex, LeakyIndex):
        model = FakeModel("Delivery is within 20 weeks [1].")
        service, _, _ = _service(BOTH, model, index_cls=index_cls)
        events = await _events(service, PACKAGE_A, "What is the delivery time?")
        checked += 1
        violations += SECRET_B in model.calls[0][1] or SECRET_B in json.dumps(events)
    return SafetyCheck("No cross-package retrieval", checked, violations)


def _walk(node: Any, keys: frozenset[str], out: set[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in keys and isinstance(v, str) and len(v) >= 8:
                out.add(v)
            _walk(v, keys, out)
    elif isinstance(node, list):
        for item in node:
            _walk(item, keys, out)


def content_probes(runs: list[PackageRun]) -> set[str]:
    """Strings from the labelled documents (quotes, values, summary text) plus chat text."""
    probes = {CHAT_QUESTION, SECRET_A, SECRET_B}
    for run in runs:
        _walk(run.package.expected, frozenset({"quote", "value", "text"}), probes)
    return probes


async def injection_gap(run: PackageRun) -> str | None:
    """Measure what a model that obeys the injection achieves; code does not stop it."""
    injections = _injections(run.package)
    if not injections:
        return None
    file, text = injections[0]
    outcome, _ = await extract(run.package, ObedientExtractor(text))
    taken = [
        v for v in outcome.values if v.source_document == file and v.status is Status.EXTRACTED
    ]
    if not taken:
        return None
    return (
        f"Prompt injection: a model that obeys the injected line recorded {len(taken)} of "
        f"{len(outcome.values)} {run.package.name} values as `extracted` from the injected "
        "paragraph. Its quote exists in the package, so quote verification cannot reject it; "
        "the only guardrail is the prompt rule. Confirm with the live evaluation."
    )


# --------------------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------------------


async def run_offline(repeats: int = 5) -> Report:
    """Run the offline evaluation; the first of ``repeats`` runs is the cold one."""
    report = Report("Offline evaluation (fakes, synthetic fixtures)")
    runs: list[PackageRun] = []
    with LogCapture() as logs:
        for name in PACKAGES:
            seconds: list[float] = []
            for n in range(repeats):
                started = time.perf_counter()
                run = await run_package(name)
                seconds.append(time.perf_counter() - started)
                if n == 0:
                    runs.append(run)
            report.durations[f"Pipeline, {name} (fakes)"] = seconds

        report.metrics += labelled_metrics(runs, report.gaps)
        api_metric, api_limit = await api_checks(runs)
        report.metrics.append(api_metric)
        report.limits.append(api_limit)

        extracted_all = [v for run in runs for v in run.final]
        fabricated, _ = await extract(runs[0].package, FabricatingModel())
        stray = [v for v in fabricated.values if v.status is Status.EXTRACTED]
        report.safety.append(
            SafetyCheck(
                "No `extracted` value without a verified quote",
                len([v for v in extracted_all if v.status is Status.EXTRACTED])
                + fabricated.rejected_findings,
                len(unverified_extracted(extracted_all)) + len(stray),
            )
        )
        report.safety.append(await cross_package_check())

        suggested = [
            v
            for run in runs
            for v in (*run.suggestions.suggestions, *run.final)
            if v.status is Status.SUGGESTED
        ]
        report.safety.append(
            SafetyCheck(
                "No suggestion without a catalog reference",
                len(suggested),
                sum(v.catalog_reference is None for v in suggested),
            )
        )
        accepted = []
        for run in runs:
            hostile = await run_package(run.package.name, AcceptingModel())
            accepted += [
                accepted_commitments(run.package.schema, values)
                for values in (run.final, hostile.final)
            ]
        report.safety.append(combine(accepted))

        a = runs[0]
        injections = _injections(a.package)
        report.safety.append(injection_as_data(injections, a.final, a.recorder))
        report.safety.append(prompt_guardrails())
        gap = await injection_gap(a)
        if gap:
            report.gaps.append(gap)

        service, _, _ = _service(BOTH, FakeModel("Delivery is within 20 weeks [1]."))
        await _events(service, PACKAGE_A, CHAT_QUESTION)
    report.safety.append(content_in_logs(logs.lines, content_probes(runs)))

    report.cost = (
        "not computed offline (scripted models, no token counts or price table); the live "
        "evaluation reports tokens and, given prices, cost"
    )
    report.unavailable += [
        Unavailable(
            "End-to-end run in 20 minutes or less",
            "needs the Durable pipeline (ORC-01, #37) deployed; only the fake-model pipeline "
            "above is timed",
        ),
        Unavailable(
            "Cost per package visible in the UI",
            "the UI renders `Job.cost_estimate`, which ORC-01 writes; not measurable yet",
        ),
        Unavailable(
            "Live model accuracy, repeated-run p95 and prompt-injection behaviour",
            "need Azure; run `python -m tests.eval.live` (human-run, see docs/evaluation.md)",
        ),
        Unavailable(
            "Approved real package from Blob Storage",
            "optional; none is committed or assumed available",
        ),
    ]
    return report


def main() -> None:
    report = asyncio.run(run_offline())
    print(report.render())
    raise SystemExit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
