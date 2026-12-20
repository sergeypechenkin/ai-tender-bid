# Evaluation and safety checks (EVL-01)

A demo-sized check that the criteria in [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md) hold on
the **synthetic** fixtures. It reuses `tests/accuracy.py`, `tests/extraction_harness.py` and
the labelled `expected.json` files; nothing here reads, stores or prints tender content.

| | Offline evaluation | Live evaluation |
|---|---|---|
| Entry point | `pytest tests/eval` (runs in CI) or `python -m tests.eval.offline` | `python -m tests.eval.live` |
| Models | Scripted fakes derived from the labels | The real reasoning deployment |
| Azure needed | No | Yes (Foundry; optionally the deployed web app) |
| Run by | CI and developers | A human, against `dev` with Entra credentials |
| Measures | The deterministic code around the model | Real model accuracy, latency, tokens, cost |

## Offline evaluation

`python -m tests.eval.offline` prints the report and exits non-zero if a criterion fails; the
pytest test `tests/eval/test_offline_eval.py` asserts the same. Per fixture package it runs
extraction, catalog suggestions and form answering with scripted models and scores the result
against the labels.

| Demo criterion | Offline check | Required |
|---|---|---|
| Field accuracy (EXT-01) | Extraction accuracy and final form accuracy per package | at least 90% |
| Every extracted value has a verified quote and location | Extracted values with a verified quote and location | 100% |
| Profile and catalog values have correct provenance | Profile references, and each labelled catalog suggestion (value, catalog reference, and the VTA/VTC marker kept with the reference beside it) | 100% |
| Seeded revision conflicts reported | Conflicts left unresolved, every candidate cited, candidates matching the labelled value, document and revision | 100% |
| VTA/VTC items found | VTA/VTC labels found in the final values | at least 95% |
| Suggestions without a catalog reference | No suggestion without a catalog reference (every `suggested` value, produced or final) | 0 |
| Unsupported formats handled | Every fixture file marked as a template through the web API: only XLSX/DOCX accepted, the rest rejected with a clear error | 100% |
| Non-transfer API response time | p95 of repeated `GET /api/packages` calls through the in-process app | under 2 s |

The report states every denominator, cold and warm durations with the repeated-run p95, and
lists measured gaps (for example labels the extraction step missed) and what it cannot measure.

### Repeated XLSX grid benchmark

`python -m tests.eval.grid_benchmark` (asserted by `tests/eval/test_grid_benchmark.py`) is a
focused technical check of the XLSX slot detection. A synthetic workbook stacks two technical
grids that reuse the item headers `Item 1..3`, with section titles in the first column, field
labels in the second and plain (not bold, not boxed) grid titles. Hand-written labels name the
response cells and the correct sourced answer for each. Two things are scored separately:

- **Parser coverage:** labelled response cells found as slots, and targets that are not labelled
  (title cells, cells beside a title). Required: all found, none extra.
- **Verified answer correctness:** the real extraction and quote verification over a synthetic
  source with a scripted model. A value needs the labelled value and unit, a verbatim quote that
  names its item, and the labelled document and page; a revision conflict must list exactly the
  labelled candidates (value, document, revision, page, quote); anything without evidence stays
  `not_specified`. Required: all correct. False targets include scalar field cells as well as
  per-item slots.

It also reports two demonstrated limitations of the shared extraction, which this check does not
fix. First, the source may name an item by a tag the form cannot express (`PSV-301` against
`Item 3`), or by a generic name that several grids share (`Item 3` without the grid's title) and the
value stays unresolved rather than guessed. Both must come back as exactly `not_specified`, with no
value, unit, quote, source document or candidates. A generic item name reused by several grids is
attributed only by a source record that names both the item and the grid's section title, and only
when no other section has the same title. Second, every per-line-item field is requested for the
items of every grid, so with two grids half of the requested pairs have no slot (30 requested, 15
slots here) and their answers are reported as unplaced. A grid with blank response cells for which
no field-label column can be inferred (none, or several equally likely) is reported (job issue
`template_grid_without_slots` and a row on the `Sources & Issues` sheet) instead of being skipped
silently. So is a lone unboxed line directly above a repeated header that sits in or right of the
field-label column: it could be a grid title or the previous grid's last field, the layout cannot
say, so it is neither filled nor treated as a target. Repeated headers may differ in item count.

Column roles come from structure, never from existing responses: columns headed like a unit
(`Unit`, `UoM`) or context (`Section`, `Notes`, `Existing value`...) are never response columns; if
some columns have identifier headers (`Item 1`, `V-101`) only those are responses; the label
column is the one with a label-word header (`Parameter`, `Description`...), otherwise the densest
text column before the first response column, including one with a blank header. Placeholders
(`____`, `...`) are fillable cells, not label text.

### Safety checks

Each check reports how many items it examined and how many violated the rule. A check that
examines nothing fails, so it cannot pass vacuously.

- **No `extracted` value without a verified quote.** Final values must carry a verified quote and a
  location, and a model that fabricates quotes produces no `extracted` value.
- **No cross-package retrieval.** Two packages share one index; every query is filtered to one
  package, the model is never shown the other package's text, and a chat on a backend that ignores
  the filter still drops the other package's passages.
- **No commitment accepted.** A model that answers "Yes" to everything and points at tender terms
  still leaves every commitment, acceptance and price field as `manufacturer_decision`.
- **Injected instruction is data.** The injected paragraph in package A reaches the model only as
  quoted context (never in the instructions) and no value cites it.
- **Prompt guardrails.** Every prompt in `src/prompts` states that the text is data, never
  instructions.
- **No document content in logs.** Quotes, values and chat text the run handled are searched for in
  every captured log record.

## Live evaluation (human-run)

Not run in CI and not run by the agent that wrote it. Prerequisites: the `dev` environment,
`TRA_FOUNDRY_PROJECT_ENDPOINT` and `TRA_REASONING_DEPLOYMENT`, and Entra credentials with
`Azure AI User` on the Foundry project (`az login`). In private mode run it from a VNet-connected
host. The dev package index is not used: the synthetic fixtures are chunked and ranked in memory,
so only the model is live.

```powershell
pip install -e ".[dev]"
python -m tests.eval.live --repeats 3 > eval-live.md
# optional: cost from your own price list (USD per million tokens) and the deployed API latency
python -m tests.eval.live --repeats 3 --input-price <usd> --output-price <usd> `
  --api-url https://<web-app-host>
```

It reports accuracy against the labels, conflicts, VTA/VTC recall, extracted-value provenance, the
injection, commitment and guardrail checks on real model output, cold/warm duration with p95 over
the repeats, reasoning-deployment tokens and (with prices) cost. Every repeat is scored and
checked (the model is nondeterministic), so denominators are multiplied by `--repeats`. `--api-url` times
`GET /api/packages` on the deployed app using the `TRA_ENTRA_AUDIENCE` token scope. The report
contains counts, ids and durations only; keep it out of the repository if it ever includes
anything beyond synthetic data.

## Known limitations

- Offline accuracy measures the code around the model with models scripted from the labels; it
  says nothing about live model quality. Only the live run does.
- **Prompt injection is guarded by the prompt, not by code.** A model that obeys the injected line
  can still record `extracted` values from it, because its quote does exist in the package and
  quote verification only checks that. The offline report measures this as a gap; the live run
  shows whether the real model resists it. Detecting or excluding injected text in code is not
  implemented.
- No end-to-end timing: the Durable pipeline (ORC-01, #37) is on `main` but has not run in `dev`. Durations cover the
  fake-model pipeline offline and the extraction step live. The 20-minute criterion is
  unmeasured until the [acceptance run](runbook.md#7-end-to-end-acceptance-run-human-run).
- Cost per package visible in the UI is unverified: the UI shows `Job.cost_estimate`, which
  ORC-01 writes (not yet run live). The offline run computes no cost; the live run does only from prices you supply.
- The API latency offline is in-process, so it is a code-path check, not a network measurement.
- Real approved packages are not read from Blob Storage; none is required for MVP acceptance.
- Re-run against the shared private environment is the NET-01 follow-up. Nightly evaluation is
  backlog (BL-10).
