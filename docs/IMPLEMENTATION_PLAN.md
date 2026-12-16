# Implementation Plan: Tender Response Assistant (demo prototype)

> Naming: use only the roles **Manufacturer** and **Contractor**. Never write real company, contractor, project or person names in issues, code or docs.

## 0. How to use this plan
- Create one GitHub milestone per wave and one milestone for `Backlog`.
- Use workstream labels: `foundation`, `infra`, `ingestion`, `templates`, `extraction`, `writers`, `commercial`, `response`, `suggestions`, `orchestration`, `webapp`, `retention`, `eval`, `network`, `docs`, and `backlog`.
- Create one GitHub issue per issue definition below. Titles begin with the issue ID. Each body includes scope, measurable acceptance criteria, dependencies and wave; use GitHub issue links for dependencies.
- A wave is a scheduling guide, not a release gate. Start an issue once its listed dependencies are done; independent issues may proceed in parallel.
- Read `.github/copilot-instructions.md`, the matching `.github/instructions/*.instructions.md`, and `docs/architecture.md` before implementation.

## 1. Scope
**Input:** a tender package (PDF text or scanned, DOCX, XLSX, images, ZIP). ZIP preparation and classification run in the background before the user assigns source/template roles to files. XLSX and DOCX are the only fillable formats in the MVP; other marked formats are rejected clearly. The Manufacturer product catalog (PDF/Word/Excel) is ingested once. No populated Manufacturer profile is available for the MVP; the app supports `[TBD]` values and a future profile provisioned out of band in access-controlled Blob Storage (no profile-upload feature in the MVP).

**Output per package:** (1) filled XLSX and DOCX forms in their original format with provenance and colour-coded statuses; (2) tender summary and risk report (DOCX); (3) draft answers in Contractor forms, including deviations/alternatives tables; (4) chat with citations.

**Constraints:** Microsoft Foundry models, Data Zone Standard (EU), `swedencentral`; managed identity only; English only; one Entra security group; 30-day retention; no past tenders; orchestration in Durable Functions; web app decoupled from processing; one shared environment with private backend endpoints (NET-01). In-place migration of the existing `dev` environment is being prepared, not yet deployed or validated.

**Demo success criteria** (measured on labelled synthetic fixtures; real-package evaluation is optional after the Manufacturer uploads an approved package through the authenticated web app)

| Criterion | Target |
|---|---|
| End-to-end run on labelled synthetic fixtures | completes in 20 minutes or less |
| Every extracted value has a verified quote and applicable document location | 100% |
| Profile and catalog values have correct profile/catalog provenance | 100% |
| Seeded revision conflicts reported | 100% on fixtures |
| VTA/VTC items found | at least 95% on labelled fixtures |
| Suggestions without a catalog reference | 0 |
| Non-transfer web API response time | under 2 s p95 over repeated requests |
| Cost per package visible in the UI | yes |

## 2. Workstreams

| Workstream | Issues |
|---|---|
| Foundation | FND-01, FND-02, FND-03 |
| Infrastructure | INF-01 … INF-06 |
| Ingestion | ING-01 … ING-04 |
| Templates and writers | TPL-01, TPL-02, WRT-01, WRT-02, WRT-03 |
| Extraction | EXT-01, EXT-02 |
| Commercial, response, suggestions | COM-01, RSP-01, SUG-01, SUG-02 |
| Orchestration | ORC-01 … ORC-04 |
| Web app | WEB-01, WEB-02, WEB-03 |
| Retention, evaluation, network, docs | RET-01, EVL-01, NET-01, DOC-01 |

---

## Foundation

### FND-01: Repository scaffold and CI
**Scope**
- Layout from `docs/architecture.md` §6; `pyproject.toml`, `ruff`, `mypy`, `pytest`, pre-commit.
- GitHub Actions: lint, type-check, unit tests on every PR; Bicep build for public and private backend modes on PRs touching `/infra`. Do not require authenticated `what-if` or a VNet-connected runner in CI.
- PR template with the Definition of Done; issue templates; `CODEOWNERS`; ignore and untrack the current synthetic development profile while preserving its local copy.
**Acceptance criteria**
- CI passes on a placeholder test; public and private Bicep builds run without Azure credentials; PR template contains the Definition of Done.
**Depends on:** none

### FND-02: Shared contracts, configuration and logging
**Scope**
- Pydantic models from `docs/architecture.md` §7 and §8, the `Status` enum (`extracted`, `suggested`, `profile`, `vta`, `vtc`, `not_specified`, `conflict`, `manufacturer_decision`) and the status-to-colour map; JSON Schema export to `src/shared/json_schemas/`.
- Settings via environment variables (pydantic-settings): region, deployment names, container/index names, retention days (default 30), profile path.
- Client factory for Blob, Queue, Cosmos DB, AI Search, Document Intelligence and Foundry, all with `DefaultAzureCredential`.
- Structured logger with an allow-list of keys that drops content fields; OpenTelemetry setup.
- Manufacturer profile loader and validation from access-controlled Blob Storage using managed identity; helper that maps a template field to a profile attribute and returns `profile` or `manufacturer_decision` (when `[TBD]`). If no profile blob is configured, use explicit `[TBD]` values.
**Acceptance criteria**
- Round-trip tests for every model; schemas generated and checked in CI.
- Test proves content fields never reach log output.
- Profile tests: valid synthetic file loads; missing profile uses the documented `[TBD]` behavior; invalid profile gives a clear error; `[TBD]` maps to `manufacturer_decision`; profile never overrides `extracted`; populated profile contents are not stored in app settings or source control.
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
- Resource group, Log Analytics, Application Insights, Key Vault (RBAC), user-assigned managed identities per workload, backend `networkMode` parameter wired into `main.bicep` (private backend endpoints/DNS and app egress integration only in `private` mode; web ingress remains public).
**Acceptance criteria**
- Public-mode deployment is documented; both modes compile. Authenticated `what-if` is not a CI requirement.
**Depends on:** none

### INF-02: Microsoft Foundry
**Scope**
- Vendor and adapt sample modules per `.github/instructions/infra.instructions.md`: Foundry account and project, model deployments as **Data Zone Standard (EU)** in `swedencentral` (reasoning model, small model, embeddings; names and versions are parameters). Ensure identity-based access, private connectivity and content-free telemetry; don't assume agent tracing or guardrails apply to every deployment type.
- Upstream sample source: `https://github.com/microsoft-foundry/foundry-samples`, commit `dc0acb9218fa6ccd5beeb54413f4d4a29fee0cf3`; vendor only needed modules from `40-basic-agent-setup` and `11-private-network-basic-vnet`.
- Validate model availability, structured outputs, vision input, quota and deployable capacity in the target subscription.
**Acceptance criteria**
- Human-run smoke tests verify structured output, image input where required and embeddings using managed identity; applicable guardrails are active, and no document content is traced.
**Depends on:** INF-01

### INF-03: Data and AI services
**Scope**
- Storage account (containers `packages`, `outputs`, `catalog`; queue `package-jobs`; lifecycle rule deleting `packages` and `outputs` after `retentionDays`), Cosmos DB (database with containers `packages`, `jobs`, `results`, TTL), AI Search (semantic ranker), Document Intelligence in an EU region. Key auth off. Select the lowest-cost SKUs that support required features and private endpoints; record estimated costs before provisioning.
- Search indexes as code: `package-chunks` (`package_id` filterable, file id, doc_type, document_number, revision, page, locator, section, line_item_keys, content, vector) and `catalog-chunks` (product line, model, materials, sizes, ratings, certifications, page, content, vector).
- Data-plane RBAC for worker and web app identities (web app: create/read package metadata, upload through Blob SDK and enqueue jobs only; workers own processing and job-state updates).
**Acceptance criteria**
- Idempotent index creation script; a query filtered by `package_id` returns only that package.
- Web app identity cannot read `results` internals or write search indexes.
**Depends on:** INF-01

### INF-04: Compute and hosting
**Scope**
- Function App (Flex Consumption, Python, managed identity) with the Durable Task Scheduler (Consumption SKU) as state backend; storage queue trigger permission for the starter.
- App Service web hosting with public ingress, Entra ID authentication restricted to one security group, an admin app role and VNet-integrated private egress in the private environment.
**Acceptance criteria**
- A human-run hello-world orchestration completes; unauthenticated users and users outside the group are rejected; private egress reaches required private services.
**Depends on:** INF-01, INF-03

### INF-05: Deployment pipelines
**Scope**
- GitHub Actions deploy workflows with OIDC federated credentials for the single shared environment; deploy functions and web app without stored secrets.
**Acceptance criteria**
- Merge to `main` deploys infra and apps to `dev` without stored secrets.
**Depends on:** INF-01, INF-04

### INF-06: Model validation
**Scope**
- Validate candidate Foundry model versions for Data Zone Standard EU and `swedencentral`: region/deployment availability, structured outputs, image input for vision fallback, quota, capacity and applicable guardrails.
- Prefer lower-cost deployment options that satisfy those requirements; do not attach text content filters to embeddings.
- Initial candidates: GPT-5.4 (2026-03-05) for reasoning, GPT-5.4-mini (2026-03-17) for classification/vision fallback, and text-embedding-3-small (version 1) for embeddings; change them only if tests, availability or cost favor an alternative.
**Acceptance criteria**
- Human-run validation records supported model/version/deployment combinations, quota and tested capacity; text structured-output, image and embedding smoke tests pass where applicable.
**Depends on:** INF-02

---

## Ingestion

### ING-01: Package normalisation and deduplication
**Scope**
- Background activities: ZIP extraction preserving safe relative paths, SHA-256 deduplication (`duplicate_of`), page-image rendering for PDFs, legacy Office conversion where needed.
**Acceptance criteria**
- ZIP path traversal and unsupported archive entries fail visibly; duplicate files in different folders are detected on fixtures.
**Depends on:** FND-02, FND-03

### ING-02: Content extraction
**Scope**
- Document Intelligence layout/OCR to markdown with tables and page numbers; vision-model fallback for pages OCR cannot read; preserve stable structural locations for non-paginated files.
**Acceptance criteria**
- Tables, notes and page numbers preserved on fixtures; content is not logged; re-running does not duplicate extracted outputs.
**Depends on:** ING-01, INF-03, INF-06

### ING-03: Search indexing
**Scope**
- Chunk extracted content with page, section and structural-location metadata; generate embeddings and index into package-specific `package-chunks`.
- Enforce `package_id` filtering and make indexing idempotent.
**Acceptance criteria**
- Reindexing fixtures produces no duplicate entries; retrieval for one package never returns another package's content.
**Depends on:** ING-02, INF-03, INF-06

### ING-04: Classification and revisions
**Scope**
- Classify prepared files (commercial instructions, form, datasheet, drawing, standard, SDRL, other); detect document number, revision and revision status; flag superseded or conflicting revisions.
**Acceptance criteria**
- Fixture classifications, document numbers, revisions and revision flags are visible before role selection; identical input yields deterministic results.
**Depends on:** ING-01, ING-02

---

## Templates and writers

### TPL-01: XLSX template parser
**Scope**
- Convert a marked XLSX into a `FieldSchema`: sections, header fields, line-item slots (detect N columns or rows), field labels, locations, types, unit hints, synonyms.
**Acceptance criteria**
- Works on the XLSX fixture and on a differently shaped second sheet; no hard-coded field names.
**Depends on:** FND-02, FND-03

### TPL-02: DOCX form parser
**Scope**
- Convert a marked DOCX form into a `FieldSchema`: questionnaire items, schedule tables, deviations/alternatives tables, free-text blocks; locate fill positions.
**Acceptance criteria**
- Works on the DOCX fixture; every question and table row is addressable.
**Depends on:** FND-02, FND-03

### WRT-01: XLSX writer
**Scope**
- Write `FieldValue`s into original cells without changing structure, formulas or styles; comments with status-appropriate provenance and stable location; fill colour by status with a legend; `Sources & Issues` sheet.
**Acceptance criteria**
- Round-trip test proves structure unchanged; opens cleanly in Excel.
**Depends on:** FND-02, FND-03

### WRT-02: DOCX writer
**Scope**
- Fill questionnaire answers, table rows and fields in place; highlight by status; provenance as comments and an appendix using status-appropriate references and structural locations.
**Acceptance criteria**
- Original layout and styles unchanged on the fixture; opens cleanly in Word.
**Depends on:** FND-02, FND-03

### WRT-03: Summary and risk report
**Scope**
- Generate the tender summary and risk report (DOCX) from `TenderSummary` and `FieldValue`s: key dates, VTA/VTC list, conflicts, `manufacturer_decision` items, SDRL list, risks.
**Acceptance criteria**
- Each item shows its applicable source document/page or profile/catalog reference; no source is fabricated.
**Depends on:** FND-02, FND-03

---

## Extraction

### EXT-01: Field extraction with quote verification
**Scope**
- For each XLSX/DOCX field group and line item, retrieve relevant chunks, extract values with structured outputs, **verify the quote exists in the source text** (code), set `extracted`/`vta`/`vtc`/`not_specified`; resolve notes referenced from table rows; map parameters to line items. Preserve status-specific profile/catalog provenance and structural locations.
**Acceptance criteria**
- Field accuracy of 90% or more on fixtures; no `extracted` value with an unverified quote.
**Depends on:** ING-03, TPL-01, TPL-02, INF-06

### EXT-02: Units, range checks and conflicts
**Scope**
- Unit normalisation and plausibility/range checks (code); compare the same parameter across documents and revisions and report `conflict` with all candidates and sources; label a latest-approved-revision recommendation.
**Acceptance criteria**
- 100% of seeded conflicts on fixtures are reported; unit tests for every conversion.
**Depends on:** FND-02, FND-03

---

## Commercial, response and suggestions

### COM-01: Tender summary, risks and deviations
**Scope**
- Extract tender number, Contractor, end client (as a role), deadlines and time zone, validity, procurement contact, guarantees, Incoterms, delivery, LDs, payment terms, spares, SDRL requirements.
- Flag clauses needing the Manufacturer's attention with severity, clause reference and quote; aggregate VTA/VTC; mark `manufacturer_decision`; draft candidate deviations and clarifications.
**Acceptance criteria**
- `TenderSummary` populated on fixtures with a source for every item; nothing is accepted on the Manufacturer's behalf.
**Depends on:** ING-03, INF-06

### RSP-01: Contractor form answering
**Scope**
- Answer questionnaire items from extracted values, the summary and catalog suggestions; fill identity/commercial fields from an available Manufacturer profile or retain `[TBD]`; missing package facts remain explicit; commitment items get a draft with `manufacturer_decision`; populate deviations/alternatives tables from COM-01 drafts.
**Acceptance criteria**
- Every questionnaire item has a sourced answer, `not_specified` or `manufacturer_decision`; each deviation row cites its clause and document and is marked as draft.
**Depends on:** TPL-02, COM-01, EXT-01, SUG-02, WRT-02

### SUG-01: Catalog ingestion
**Scope**
- Ingest the Manufacturer product catalog (PDF/Word/Excel) into `catalog-chunks` (re-ingestion is idempotent; unaffected by retention cleanup). Admin uploads stream through the web app to access-controlled Blob Storage.
**Acceptance criteria**
- Catalog re-ingestion is idempotent; an empty catalog is supported without errors.
**Depends on:** FND-02, FND-03, INF-03, INF-06

### SUG-02: Catalog suggestions
**Scope**
- For Manufacturer-side fields left `vta`, `vtc` or `not_specified`, propose values strictly from retrieved catalog passages: status `suggested` with `catalog_reference` (document and page). Preserve original VTA/VTC markers; no match leaves the original field unchanged.
**Acceptance criteria**
- Every suggestion has a catalog reference; no-match and empty-catalog cases produce no suggestion and do not erase the original marker.
**Depends on:** SUG-01, EXT-01

---

## Orchestration

### ORC-01: Durable pipeline
**Scope**
- Integrate activities in `src/functions` per `.github/instructions/pipeline.instructions.md`: consume the prepared package and assigned roles, parse templates, extract values, suggest, summarise, answer forms and write outputs.
- Functions own Job transitions after the API creates the queued Job and enqueues the ID-only message; include per-step retries, token and cost accounting, content-free tracing and idempotent outputs.
**Acceptance criteria**
- Human-run end-to-end run on a synthetic package in `dev` produces all outputs and a complete Job record.
- Every activity is safe to replay; rerunning does not duplicate outputs or index entries.
**Depends on:** ING-03, TPL-01, TPL-02, EXT-01, EXT-02, COM-01, RSP-01, SUG-02, WRT-01, WRT-02, WRT-03, INF-04

### ORC-02: Chat service
**Scope**
- Chat endpoint in the web app per `.github/instructions/webapp.instructions.md`: retrieval filtered by `package_id` plus the catalog index, streaming model answer, file and page citations, refusal outside package and catalog.
**Acceptance criteria**
- Every answer has citations; out-of-scope questions are declined; a query never returns another package's content (test).
**Depends on:** ING-03, INF-06, WEB-01

### ORC-03: Background preparation
**Scope**
- Run ZIP preparation, classification and revision detection before the user assigns roles to individual prepared files.
- Persist prepared files and progress without processing document contents in the web app.
**Acceptance criteria**
- A user can upload a ZIP, return after preparation, and assign roles to its expanded files; preparation is resumable and idempotent.
**Depends on:** ING-01, ING-02, ING-04, INF-04

### ORC-04: Retry and cancellation
**Scope**
- Handle at-least-once queue delivery, duplicate starts, failed handoffs, retry from recorded completed steps, cancellation races and host interruption.
**Acceptance criteria**
- Tests cover queue redelivery, concurrent starts, host interruption, safe retry, partial output cleanup and cancellation; no duplicate run or output is produced.
**Depends on:** ORC-01

---

## Web app

### WEB-01: Backend API
**Scope**
- FastAPI: create/list/get package, streamed upload (files or ZIP), request background preparation, assign roles to prepared files, and upload catalog files through an authenticated admin path; Entra ID auth.
**Acceptance criteria**
- Every non-transfer endpoint answers in under 2 s; uploads of 100 MB or more succeed with flat memory; a test asserts no parsing, indexing or extraction modules are imported by the web app.
**Depends on:** FND-02, INF-03, INF-04

### WEB-03: Job and output API
**Scope**
- Implement start processing, status, retry, cancel, asynchronous delete, download and admin catalog operations.
- Start creates `Job(queued)`, enqueues `{package_id, job_id}`, and returns `202 Accepted`; surface enqueue failures and reconcile partial handoffs.
**Acceptance criteria**
- Non-transfer routes meet the under-2-second p95 target over repeated requests; queue failures are visible and retry-safe; web-app import-boundary test passes.
**Depends on:** WEB-01, ORC-03, ORC-04, RET-01, SUG-01

### WEB-02: Frontend
**Scope**
- Drag-and-drop upload, preparation status, file list with type, revision and duplicates, per-file "template to fill" toggle for supported formats, start processing.
- Progress per step, errors, Retry/Cancel, cost estimate, status colour legend, downloads, retention date; chat panel with clickable citations; catalog upload page for admins.
**Acceptance criteria**
- A user can upload a package, return after preparation, mark supported templates, start a run, close the browser, return, chat and download all outputs without help.
**Depends on:** WEB-03, ORC-02

---

## Retention, evaluation, network and docs

### RET-01: Package deletion
**Scope**
- Blob lifecycle and Cosmos TTL do the bulk of the work. A cleanup activity removes expired package index entries and orchestration history; manual delete is queued and reported as asynchronous.
**Acceptance criteria**
- Active package data and search entries are removed after automatic or manual deletion; service backup/soft-delete windows and asynchronous completion are documented accurately.
**Depends on:** INF-03, INF-04

### EVL-01: Evaluation and safety checks
**Scope**
- `tests/eval` reports labelled field-level accuracy, provenance, conflicts, VTA/VTC recall, unsupported-format handling, duration and cost on synthetic fixtures.
- If an approved package is uploaded through the web app, evaluation may include it from Blob Storage; do not require one to complete MVP acceptance.
- Safety checks: the injected-instruction fixture is ignored; applicable guardrails are active; no document content is logged.
**Acceptance criteria**
- Report includes denominators, repeated-run p95 latency, cold/warm duration and cost; it meets demo criteria or lists measured gaps and unavailable optional real-package results.
**Depends on:** ORC-01, WEB-02, RET-01

### NET-01: Private network hardening for the shared environment
**Scope**
- Migrate the existing shared environment using a reviewed in-place plan, with public Entra-protected web ingress and VNet-integrated web-app/Functions egress. Storage, Cosmos DB, AI Search, Key Vault, Document Intelligence, Foundry and Durable Task Scheduler use private endpoints and DNS; disable their public access where supported.
- Foundry layer: review the vendored private sample and the existing deployment for in-place compatibility, retaining managed identities and content-free telemetry.
- Bootstrap and smoke tests run through the VNet-integrated app/workers; do not require a separate VNet-connected CI runner.
- Re-run EVL-01 against the shared private environment.
**Acceptance criteria**
- The app remains reachable through public ingress with Entra authorization; private backend services are accessible only over private networking. Synthetic end-to-end run and evaluation pass in the shared environment.
**Depends on:** EVL-01

### DOC-01: Documentation and demo runbook
**Scope**
- Keep `docs/architecture.md` current; short runbook (deploy, configure the future Manufacturer profile blob out of band, refresh the catalog, change model deployments, cost view); user guide (upload, mark templates, read colours and statuses, chat, handle `conflict` and `manufacturer_decision` items).
**Acceptance criteria**
- A new engineer can use Entra authentication and the documented mocked-local/Azure integration workflow; public ingress and the shared private backend topology are clear.
**Depends on:** none (kept current throughout)

---

## 3. Suggested parallel waves

| Wave | Issues |
|---|---|
| 1 | FND-01, INF-01, DOC-01 |
| 2 | FND-02, INF-02, INF-03 |
| 3 | FND-03, INF-04, INF-06 |
| 4 | INF-05, ING-01, TPL-01, TPL-02, WRT-01, WRT-02, WRT-03, EXT-02, WEB-01 |
| 5 | ING-02, RET-01 |
| 6 | ING-03, ING-04, SUG-01 |
| 7 | EXT-01, COM-01, ORC-02, ORC-03 |
| 8 | SUG-02 |
| 9 | RSP-01 |
| 10 | ORC-01 |
| 11 | ORC-04 |
| 12 | WEB-03 |
| 13 | WEB-02 |
| 14 | EVL-01 |
| 15 | NET-01 |

## 4. Backlog (create as issues labelled `backlog`; do not implement)
| ID and title | Scope and acceptance criteria | Dependencies |
|---|---|---|
| BL-01: Historical knowledge | Use past tenders and quotations for suggestions and evaluation; source and access controls are verified. | SUG-02, EVL-01 |
| BL-02: Standards library | Add a persistent Contractor standards library after licensing is confirmed; retrieval cites the licensed source. | ING-03 |
| BL-03: Field review | Add field-by-field review and approval; edits retain provenance and decision history. | WEB-02 |
| BL-04: Per-tender access | Restrict package access by tender; cross-user isolation is tested. | WEB-01 |
| BL-05: Multilingual packages | Support non-English package processing; language-specific extraction and citations are evaluated. | EVL-01 |
| BL-06: PDF forms | Parse and fill PDF forms in place; round-trip and provenance tests pass. | FND-02 |
| BL-07: Native DWG parsing | Extract supported drawing data from DWG; test with synthetic drawings. | ING-02 |
| BL-08: Compliance matrix | Produce an XLSX compliance matrix with cited requirements and unresolved decisions. | COM-01 |
| BL-09: Alerts and dead letters | Add operational alerts and dead-letter visibility without logging tender content. | ORC-01 |
| BL-10: Nightly evaluation | Schedule synthetic evaluation and report regressions without exposing content. | EVL-01 |
| BL-11: Pilot environment | Define and deploy a separate pilot environment with documented access and costs. | NET-01 |
| BL-12: Agent frameworks | Evaluate agents or workflows only after an ADR; demonstrate a justified benefit without replacing deterministic controls. | ORC-01 |
| BL-13: Pricing and sizing | Add explicitly approved pricing or sizing calculations; verify formulas and require Manufacturer approval. | EXT-02 |
| BL-14: ERP/CRM integration | Integrate approved systems using managed identity where supported; test access and failure handling. | WEB-01 |
| BL-15: Automatic submission | Submit only after explicit Manufacturer authorization; test approval and delivery safeguards. | RSP-01 |

## 5. Open items
- Validate candidate model versions, quota and deployable capacity in the target Azure subscription in INF-06. Initial candidates: GPT-5.4 for reasoning, GPT-5.4-mini for classification/vision fallback, and text-embedding-3-small for embeddings. These are candidates, not a deployment guarantee.
- The Manufacturer may later upload an approved sample package through the authenticated app, and a populated profile may be provisioned out of band in access-controlled Blob Storage (no profile-upload feature); neither is required for MVP completion.
- No authenticated private-network CI runner or expensive always-on hosting tier is assumed.
