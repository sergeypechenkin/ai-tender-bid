# Implementation Plan: Tender Response Assistant (demo prototype)

> Naming: use only the roles **Manufacturer** and **Contractor**. Never write real company, contractor, project or person names in issues, code or docs.

## 0. How to use this plan (for GitHub Copilot)
- Create one **milestone per wave** (section 3) and one **label per workstream**: `foundation`, `infra`, `ingestion`, `templates`, `extraction`, `writers`, `commercial`, `response`, `suggestions`, `orchestration`, `webapp`, `retention`, `eval`, `network`, `docs`, plus `backlog`.
- Create one GitHub issue per heading below (title = ID + name; body = Scope, Acceptance criteria, Depends on). Link dependencies in the body.
- Read `.github/copilot-instructions.md` and `docs/architecture.md` before any issue.

## 1. Scope
**Input:** a tender package (PDF text or scanned, DOCX, XLSX, images, ZIP). The user marks which files are templates/forms to fill; the rest are sources. The Manufacturer product catalog (PDF/Word/Excel) is ingested once. The Manufacturer profile supplies static company data.

**Output per package:** (1) filled templates in their original format with provenance and colour-coded statuses; (2) tender summary and risk report (DOCX); (3) draft answers in Contractor forms, including deviations/alternatives tables; (4) chat with citations.

**Constraints:** Microsoft Foundry models, Data Zone Standard (EU), `swedencentral`; managed identity only; English only; one Entra security group; 30-day retention; no past tenders; orchestration in Durable Functions; web app decoupled from processing; `dev` public, `demo` private (NET-01).

**Demo success criteria** (measured on the synthetic fixtures and on one real sample package supplied by the Manufacturer)

| Criterion | Target |
|---|---|
| End-to-end run on a sample package | completes in 20 minutes or less |
| Every filled value has a source, page and verified quote | 100% |
| Seeded revision conflicts reported | 100% on fixtures |
| VTA/VTC items found | 95% or more on fixtures |
| Suggestions without a catalog reference | 0 |
| Web app response during processing | under 2 s (p95) |
| Cost per package visible in the UI | yes |

## 2. Workstreams

| Workstream | Issues |
|---|---|
| Foundation | FND-01, FND-02, FND-03 |
| Infrastructure | INF-01 … INF-05 |
| Ingestion | ING-01, ING-02 |
| Templates and writers | TPL-01, TPL-02, WRT-01, WRT-02, WRT-03 |
| Extraction | EXT-01, EXT-02 |
| Commercial, response, suggestions | COM-01, RSP-01, SUG-01 |
| Orchestration | ORC-01, ORC-02 |
| Web app | WEB-01, WEB-02 |
| Retention, evaluation, network, docs | RET-01, EVL-01, NET-01, DOC-01 |

---

## Foundation

### FND-01: Repository scaffold and CI
**Scope**
- Layout from `docs/architecture.md` §6; `pyproject.toml`, `ruff`, `mypy`, `pytest`, pre-commit.
- GitHub Actions: lint, type-check, unit tests on every PR; Bicep build and `what-if` (public and private modes) on PRs touching `/infra`.
- PR template with the Definition of Done; issue templates; `CODEOWNERS`; `.gitignore` including `config/manufacturer_profile.yaml`.
**Acceptance criteria**
- CI passes on a placeholder test; PR template contains the Definition of Done.
**Depends on:** none

### FND-02: Shared contracts, configuration and logging
**Scope**
- Pydantic models from `docs/architecture.md` §7 and §8, the `Status` enum (`extracted`, `suggested`, `profile`, `vta`, `vtc`, `not_specified`, `conflict`, `manufacturer_decision`) and the status-to-colour map; JSON Schema export to `src/shared/json_schemas/`.
- Settings via environment variables (pydantic-settings): region, deployment names, container/index names, retention days (default 30), profile path.
- Client factory for Blob, Queue, Cosmos DB, AI Search, Document Intelligence and Foundry, all with `DefaultAzureCredential`.
- Structured logger with an allow-list of keys that drops content fields; OpenTelemetry setup.
- Manufacturer profile loader and validation; helper that maps a template field to a profile attribute and returns `profile` or `manufacturer_decision` (when `[TBD]`).
**Acceptance criteria**
- Round-trip tests for every model; schemas generated and checked in CI.
- Test proves content fields never reach log output.
- Profile tests: valid file loads; missing file gives a clear error; `[TBD]` maps to `manufacturer_decision`; profile never overrides `extracted`.
**Depends on:** FND-01

### FND-03: Synthetic test fixtures
**Scope**
- Two structurally different synthetic packages as described in `.github/instructions/tests.instructions.md`, plus `tests/fixtures/manufacturer_profile.yaml` and a small synthetic product catalog (one PDF, one XLSX).
- Hand-labelled `expected.json` per package: field values, statuses, sources, conflicts, VTA/VTC list, summary items.
**Acceptance criteria**
- Fixtures and expected outputs in `tests/fixtures/` with a README describing each scenario.
**Depends on:** FND-02

---

## Infrastructure (Bicep, azd)

### INF-01: Core platform
**Scope**
- Resource group, Log Analytics, Application Insights, Key Vault (RBAC), user-assigned managed identities per workload, `networkMode` parameter wired into `main.bicep` (VNet and private endpoint modules only when `private`).
**Acceptance criteria**
- `azd provision` succeeds in an empty subscription in `public` mode; `what-if` is clean on re-run; `private` mode compiles.
**Depends on:** none (may start in parallel with FND-01)

### INF-02: Microsoft Foundry
**Scope**
- Vendored sample modules per `.github/instructions/infra.instructions.md`: Foundry account and project, model deployments as **Data Zone Standard (EU)** in `swedencentral` (reasoning model, small model, embeddings; names are parameters), guardrail/content-filter policy with prompt shields on all deployments, tracing to Application Insights.
- Confirm deployment names and quotas in `swedencentral`.
**Acceptance criteria**
- Smoke test: each deployment answers a structured-output call using managed identity; guardrails attached.
**Depends on:** INF-01

### INF-03: Data and AI services
**Scope**
- Storage account (containers `packages`, `outputs`, `catalog`; queue `package-jobs`; lifecycle rule deleting `packages` and `outputs` after `retentionDays`), Cosmos DB (database with containers `packages`, `jobs`, `results`, TTL), AI Search (semantic ranker), Document Intelligence in an EU region. Key auth off.
- Search indexes as code: `package-chunks` (`package_id` filterable, file id, doc_type, document_number, revision, page, line_item_keys, content, vector) and `catalog-chunks` (product line, model, materials, sizes, ratings, certifications, page, content, vector).
- Data-plane RBAC for the worker and web app identities (web app: read `jobs`/`packages`, write uploads and queue messages only).
**Acceptance criteria**
- Idempotent index creation script; a query filtered by `package_id` returns only that package.
- Web app identity cannot read `results` internals or write search indexes.
**Depends on:** INF-02

### INF-04: Compute and hosting
**Scope**
- Function App (Flex Consumption, Python, managed identity) with the Durable Task Scheduler (Consumption SKU) as state backend; storage queue trigger permission for the starter.
- Web hosting (App Service or Container Apps) with Entra ID authentication restricted to one security group and an admin app role.
**Acceptance criteria**
- A hello-world orchestration runs end to end; unauthenticated users and users outside the group are rejected by the web app.
**Depends on:** INF-01

### INF-05: Deployment pipelines
**Scope**
- GitHub Actions deploy workflows with OIDC federated credentials; environments `dev` and `demo`; `azd deploy` for functions and web app.
**Acceptance criteria**
- Merge to `main` deploys infra and apps to `dev` without stored secrets.
**Depends on:** INF-01, INF-04

---

## Ingestion

### ING-01: Normalisation, deduplication and classification
**Scope**
- Activities: ZIP extraction preserving folder paths, SHA-256 deduplication (`duplicate_of`), page-image rendering for PDFs, legacy Office conversion where needed.
- Classify each document (commercial instructions, form, datasheet, drawing, standard, SDRL, other) and detect document number, revision and revision status; flag superseded or conflicting revisions.
**Acceptance criteria**
- Duplicate files in different folders are detected on fixtures; revisions and document numbers detected on fixtures.
**Depends on:** FND-02

### ING-02: Content extraction, chunking and indexing
**Scope**
- Document Intelligence layout/OCR to markdown with tables and page numbers; vision-model fallback for pages OCR cannot read; chunking with page and section metadata; embeddings; indexing into `package-chunks`.
**Acceptance criteria**
- Tables, notes and page numbers preserved on fixtures; re-running does not duplicate index entries.
**Depends on:** ING-01, INF-03

---

## Templates and writers

### TPL-01: XLSX template parser
**Scope**
- Convert a marked XLSX into a `FieldSchema`: sections, header fields, line-item slots (detect N columns or rows), field labels, locations, types, unit hints, synonyms.
**Acceptance criteria**
- Works on the XLSX fixture and on a differently shaped second sheet; no hard-coded field names.
**Depends on:** FND-02

### TPL-02: DOCX form parser
**Scope**
- Convert a marked DOCX form into a `FieldSchema`: questionnaire items, schedule tables, deviations/alternatives tables, free-text blocks; locate fill positions.
**Acceptance criteria**
- Works on the DOCX fixture; every question and table row is addressable.
**Depends on:** FND-02

### WRT-01: XLSX writer
**Scope**
- Write `FieldValue`s into original cells without changing structure, formulas or styles; comments with source, page, quote, status; fill colour by status with a legend; `Sources & Issues` sheet.
**Acceptance criteria**
- Round-trip test proves structure unchanged; opens cleanly in Excel.
**Depends on:** FND-02

### WRT-02: DOCX writer
**Scope**
- Fill questionnaire answers, table rows and fields in place; highlight by status; provenance as comments and an appendix.
**Acceptance criteria**
- Original layout and styles unchanged on the fixture; opens cleanly in Word.
**Depends on:** FND-02

### WRT-03: Summary and risk report
**Scope**
- Generate the tender summary and risk report (DOCX) from `TenderSummary` and `FieldValue`s: key dates, VTA/VTC list, conflicts, `manufacturer_decision` items, SDRL list, risks.
**Acceptance criteria**
- Every item in the report shows its source document and page.
**Depends on:** FND-02

---

## Extraction

### EXT-01: Field extraction with quote verification
**Scope**
- For each field group and line item, retrieve relevant chunks, extract values with structured outputs, **verify the quote exists in the source text** (code), set `extracted`/`vta`/`vtc`/`not_specified`; resolve notes referenced from table rows; map parameters to line items.
**Acceptance criteria**
- Field accuracy of 90% or more on fixtures; no `extracted` value with an unverified quote.
**Depends on:** ING-02, TPL-01

### EXT-02: Units, range checks and conflicts
**Scope**
- Unit normalisation and plausibility/range checks (code); compare the same parameter across documents and revisions and report `conflict` with all candidates and sources; label a latest-approved-revision recommendation.
**Acceptance criteria**
- 100% of seeded conflicts on fixtures are reported; unit tests for every conversion.
**Depends on:** FND-02

---

## Commercial, response and suggestions

### COM-01: Tender summary, risks and deviations
**Scope**
- Extract tender number, Contractor, end client (as a role), deadlines and time zone, validity, procurement contact, guarantees, Incoterms, delivery, LDs, payment terms, spares, SDRL requirements.
- Flag clauses needing the Manufacturer's attention with severity, clause reference and quote; aggregate VTA/VTC; mark `manufacturer_decision`; draft candidate deviations and clarifications.
**Acceptance criteria**
- `TenderSummary` populated on fixtures with a source for every item; nothing is accepted on the Manufacturer's behalf.
**Depends on:** ING-02

### RSP-01: Contractor form answering
**Scope**
- Answer questionnaire items from extracted values, the summary and catalog suggestions; fill bidder identity and standard commercial fields from the Manufacturer profile; commitment items get a draft with `manufacturer_decision`; populate deviations/alternatives tables from COM-01 drafts.
**Acceptance criteria**
- Every questionnaire item has an answer or `manufacturer_decision`; each deviation row cites its clause and document and is marked as draft.
**Depends on:** TPL-02, COM-01, EXT-01, WRT-02

### SUG-01: Catalog ingestion and suggestions
**Scope**
- Ingest the Manufacturer product catalog (PDF/Word/Excel) into `catalog-chunks` (re-ingestion is idempotent; unaffected by retention cleanup).
- For Manufacturer-side fields left `vta`, `vtc` or `not_specified`, propose values strictly from retrieved catalog passages: status `suggested` with `catalog_reference` (document and page). No match means the field stays unchanged.
**Acceptance criteria**
- 0 suggestions without a catalog reference on the synthetic catalog; works with an empty catalog (no suggestions, no errors).
**Depends on:** FND-02, INF-03

---

## Orchestration

### ORC-01: Durable pipeline
**Scope**
- Starter (queue trigger), orchestrator and activities in `src/functions` per `.github/instructions/pipeline.instructions.md`: normalise and classify, extract content and index, parse templates, extract values, suggest, summarise, answer forms, write outputs.
- `Job` state in Cosmos (written only by functions), per-step retries, Retry (skip completed steps) and Cancel, token and cost accounting per package, tracing.
**Acceptance criteria**
- End-to-end run on a synthetic package in `dev` produces all outputs.
- Re-delivered start message does not start a second run; killing the host mid-step resumes and completes.
- A failed step can be retried without redoing completed steps.
**Depends on:** ING-01, ING-02, TPL-01, TPL-02, EXT-01, EXT-02, COM-01, RSP-01, SUG-01, WRT-01, WRT-02, WRT-03, INF-04

### ORC-02: Chat service
**Scope**
- Chat endpoint in the web app per `.github/instructions/webapp.instructions.md`: retrieval filtered by `package_id` plus the catalog index, streaming model answer, file and page citations, refusal outside package and catalog.
**Acceptance criteria**
- Every answer has citations; out-of-scope questions are declined; a query never returns another package's content (test).
**Depends on:** ING-02, INF-02, WEB-01

---

## Web app

### WEB-01: Backend API
**Scope**
- FastAPI: create/list/get/delete package, streamed upload (files or ZIP), set file roles, start processing (`202` with job id), job status, retry, cancel, download outputs; Entra ID auth; admin role for catalog upload (stored to `catalog`, ingested by SUG-01 via the queue).
**Acceptance criteria**
- Every non-transfer endpoint answers in under 2 s; uploads of 100 MB or more succeed with flat memory; a test asserts no parsing, indexing or extraction modules are imported by the web app.
**Depends on:** FND-02, INF-04

### WEB-02: Frontend
**Scope**
- Drag-and-drop upload, file list with type, revision and duplicates, per-file "template to fill" toggle, start processing.
- Progress per step, errors, Retry/Cancel, cost estimate, status colour legend, downloads, retention date; chat panel with clickable citations; catalog upload page for admins.
**Acceptance criteria**
- A user can upload, mark templates, start a run, close the browser, return, and download all outputs without help.
**Depends on:** WEB-01, ORC-02

---

## Retention, evaluation, network and docs

### RET-01: Package deletion
**Scope**
- Blob lifecycle and Cosmos TTL do the bulk of the work. A daily timer function removes the expired package's index entries; a manual "Delete package" action (queued, run by a function) does the same immediately.
**Acceptance criteria**
- After automatic or manual deletion no trace of the package remains in storage, search or database.
**Depends on:** INF-03, INF-04

### EVL-01: Evaluation and safety checks
**Scope**
- `tests/eval` runs the pipeline on the fixtures and on one real sample package (read from a configured storage location, never committed) and reports the demo success criteria, duration and cost.
- Safety checks: the injected-instruction fixture is ignored; guardrails active.
**Acceptance criteria**
- Report meets the demo success criteria or lists the gaps.
**Depends on:** ORC-01, WEB-02, RET-01

### NET-01: Private network hardening for the demo environment
**Scope**
- Deploy the `demo` environment with `networkMode=private`: VNet and subnets, private endpoints and private DNS for Storage, Cosmos DB, AI Search, Key Vault, Document Intelligence, Foundry and the Durable Task Scheduler (confirm support for the chosen scheduler SKU); Functions and web app VNet-integrated; public network access disabled.
- Foundry layer: use the vendored private sample as a fresh deployment.
- Bootstrap steps (index creation, smoke tests) run from a VNet-connected host; document how.
- Re-run EVL-01 against `demo`.
**Acceptance criteria**
- All services reachable only through private endpoints; the end-to-end run and the evaluation report pass in `demo`.
**Depends on:** EVL-01

### DOC-01: Documentation and demo runbook
**Scope**
- Keep `docs/architecture.md` current; short runbook (deploy, update the Manufacturer profile, refresh the catalog, change model deployments, cost view); user guide (upload, mark templates, read colours and statuses, chat, handle `conflict` and `manufacturer_decision` items).
**Acceptance criteria**
- A new engineer can deploy `dev` from the README.
**Depends on:** none (kept current throughout)

---

## 3. Suggested parallel waves

| Wave | Issues |
|---|---|
| 1 | FND-01, INF-01, DOC-01 |
| 2 | FND-02, INF-02, INF-04 |
| 3 | FND-03, INF-03, INF-05, ING-01, TPL-01, TPL-02, WRT-01, WRT-02, WRT-03, EXT-02, WEB-01 |
| 4 | ING-02, SUG-01, RET-01 |
| 5 | EXT-01, COM-01, ORC-02 |
| 6 | RSP-01, WEB-02 |
| 7 | ORC-01 |
| 8 | EVL-01 |
| 9 | NET-01 |

## 4. Backlog (create as issues labelled `backlog`; do not implement)
- Suggestions and evaluation based on past quotations and past tenders; accumulated knowledge base.
- Persistent library of Contractor standards (licensing to be checked).
- Field-by-field review UI; per-tender access control; multi-language packages.
- PDF form parser and writer; native DWG parsing; compliance matrix (XLSX).
- Alerts, dead-letter dashboards, nightly evaluation, separate `pilot` environment.
- Foundry Agent Service agents or workflows and Microsoft Agent Framework (only if an ADR approves).
- Pricing, sizing calculations, ERP/CRM integration, automatic submission.

## 5. Open items
- None blocking. Model deployment names in `swedencentral` are confirmed in INF-02.
