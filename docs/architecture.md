# Architecture: Tender Response Assistant (demo prototype)

> **Implementation status:** the shared `dev` environment is deployed with the full-private backend topology (section 5): private endpoints and disabled public access on all backends and the worker, and a worker whose queue starter is disabled by default. The worker runs the ORC-03 preparation pipeline and the ORC-01 processing pipeline (`processing_orchestrator`: parse templates, index, summarise, extract, suggest, answer, write; replay-safe, per-step retries, token and cost accounting). Retry, cancellation at step boundaries, partial-output cleanup and duplicate-delivery handling (ORC-04) are implemented and tested offline only. The code on `main` has not been republished or live-accepted since ORC-01. The web app (App Service plan B1 plus one web app, INF-07) is deployed in the same environment with public ingress, Entra enforced in the app and VNet-integrated egress; it is published by a human with Entra because SCM basic authentication is off ([web runbook](../infra/modules/web/README.md)). See the [runbook](runbook.md) for operations, the [worker runbook](../infra/modules/worker/README.md) and the [user guide](user-guide.md).

## 1. Overview
A user uploads a tender package and marks which files are templates/forms. Background functions analyse the package, fill the templates and Contractor forms, produce a summary and risk report, and keep the package searchable for a chat with citations. The web app only uploads, shows status, serves downloads and hosts the chat.

## 2. Technology stack

| Concern | Choice |
|---|---|
| Language | Python 3.12 (functions, tooling, web backend); React + Vite frontend |
| Orchestration | **Azure Durable Functions** (Python v2) on Flex Consumption; state backend: Azure Durable Task Scheduler (Consumption SKU), no Azure Storage durable-provider fallback |
| AI platform | Microsoft Foundry: model deployments **Data Zone Standard (EU)** in `swedencentral`; model-specific guardrails and content-free tracing |
| Document processing | Azure Document Intelligence (layout, tables, OCR); vision-capable model as page-level fallback |
| Search | Azure AI Search (hybrid vector + keyword + semantic ranker): `package-chunks` (temporary, filtered by `package_id`) and `catalog-chunks` (persistent) |
| Storage | Azure Blob Storage (`packages`, `outputs`, `catalog`); Azure Queue Storage (`package-jobs`); Azure Cosmos DB for NoSQL (`packages`, `jobs`, `results`, with TTL) |
| Web app | FastAPI + React, App Service with public ingress, Entra ID auth (one security group, one admin role), VNet-integrated private egress to private demo services |
| File writing | `openpyxl` (XLSX), `python-docx` (DOCX), `pypdf` (backlog) |
| IaC / CI | Standalone Bicep; manual main-only GitHub Actions with OIDC (no stored secrets) for infrastructure; worker code published from a peered machine; web app published by a human with Entra; deployment-on-merge remains INF-05 |
| Observability | Application Insights (OpenTelemetry), Foundry tracing, cost per package in the `Job` record |

## 3. Decoupling: web app vs processing (mandatory)

```
Browser -> Web app (FastAPI)                 Background (Azure Functions, separate app)
           - auth, upload (stream to Blob)   +---------------------------------------------+
           - create Job(queued) in Cosmos    | Starter (queue trigger on package-jobs)     |
           - message {package_id, job_id} -->|   -> start orchestration, instance = job_id |
           - read Job status from Cosmos     | Orchestrator (deterministic)                |
           - downloads from Blob             |   -> activities: normalise, classify,       |
           - chat: search + model (streaming)|      extract, index, parse templates,       |
                                             |      extract values, suggest, summarise,    |
                                             |      answer forms, write outputs            |
                                             |   -> each activity updates Job in Cosmos    |
                                             +---------------------------------------------+
```

- The web app returns `202 Accepted` for processing requests and never runs long work.
- ZIP preparation and classification run as background work before the user assigns source/template roles to the expanded files.
- The web app creates the initial queued Job and enqueues the ID-only message. If either operation fails, the API reports failure and a retry-safe handoff prevents orphaned jobs or duplicate processing. Workers own all subsequent Job updates.
- Workers never call the web app. Status flows through Cosmos DB.
- Live progress (UX-01): the `Job` carries `stages[]` (fixed label, status `pending`/`running`/`done`/`failed`/`skipped`, counter `done`/`total` with a fixed `unit`, `started_at`, `duration_seconds`) plus `started_at`/`finished_at`, for preparation (unpacking, reading files and OCR, classification) and for processing (one stage per step). Stage transitions are written only by the sequential activities; parallel activities only add a finished unit ID to the running stage under the Job's ETag (`done_units` is a set, so a replay never counts twice, and the stage is reconciled to its total when its step is recorded). The records hold counts, durations and fixed labels only. The page ticks the running stage's elapsed time in the browser from `started_at` and does not poll more often. Every new field is optional, and both sides load a Job with `Job.from_document` (unknown fields are ignored), so a web app and worker that are briefly out of step still work; they are still published together ([runbook](runbook.md#4-publish-worker-code)). A failure is recorded even when a stored Job or package does not validate (ORC-06): the failure activities fall back to a raw ETag update of only the fields they own, the orchestration retries them with growing waits, and the web app marks a queued or running Job (or a `requested` preparation) with no write for `stuck_job_minutes` (default 15) as possibly stuck at read time, with Retry enabled.
- Retry and cancel: see `.github/instructions/pipeline.instructions.md`. The web identity cannot update `Job` items, so Retry creates the next attempt as a new queued Job (carrying the recorded progress) and Cancel is recorded as `processing_cancel_requested_at` on the package; the pipeline (ORC-04) honours it at the next step boundary, deletes the run's partial outputs and sets `cancel_requested`/`cancelled` on the Job.
- Web app and functions scale independently; functions scale to zero.
- The worker's queue starter is disabled by default (a human enables it for acceptance runs). Its separate keyless host/deployment storage is not tender storage. The existing
  `package-jobs` and standard `package-jobs-poison` queues have separate worker
  grants; no source-account-wide permission is required. The worker runs the preparation (ORC-03) and processing (ORC-01) orchestrations; processing steps, replay safety, retry, cancellation and their limits are described in the [worker runbook](../infra/modules/worker/README.md#processing-pipeline-orc-01) and its [ORC-04 section](../infra/modules/worker/README.md#retry-cancellation-and-interruption-orc-04).

## 4. Why code orchestration (Microsoft guidance)
Microsoft's guidance on Foundry agent types: prompt (declarative) agents fit straightforward tool-use loops that behaviour instructions can express, and a prompt that starts to look like application code (branching, retry logic, state-machine behaviour) is a sign that logic belongs in code. Flows with branching, fan-out/fan-in, deterministic state machines and document validation steps point to code-owned orchestration. This pipeline is exactly that, so orchestration is Durable Functions and models are called directly with structured outputs. Foundry agents, Foundry workflows and Microsoft Agent Framework stay in the backlog; the durable agent extension for Agent Framework is not used because its hosting packages are still pre-release.

## 5. Environments and networking
- **One shared environment** (`dev`, resource group `rg-tender-dev`) serves development and demonstrations. Do not create a second environment without separate approval.
- **Topology:** the web app has public ingress protected by Entra ID and one allowed security group. The App Service and the worker Function App use VNet integration for private egress. Storage, Cosmos DB, AI Search, Key Vault, Document Intelligence, Foundry, Durable Task Scheduler and the worker Function App use private endpoints and private DNS; public network access is disabled. Access is Entra ID and RBAC only; no keys. `deploy-dev.yml` deploys this with `networkMode=private`.
- **Human and tooling access:** from machines on a peered network whose DNS forwards the `privatelink` zones to Azure; The peering and the DNS-zone links to the DNS server's VNet are a human step, not managed by the pipeline. The remote peering side and DNS forwarding are managed outside this repository. GitHub-hosted runners have no private path, so infrastructure is deployed through the workflow (ARM) and worker code is published from a peered machine ([runbook](runbook.md)).
- Bootstrap, publishing and smoke tests are run by a human from a peered machine or by the VNet-integrated app/workers. CI performs Bicep builds only.
- The Bicep templates still support `networkMode=public` and an earlier `devPrivateBackends` mixed option for compatibility; neither is used by `dev`.

## 6. Repository layout
```
/.github               copilot-instructions.md, instructions/*.instructions.md, workflows, templates
/infra                 Bicep modules, main.bicep, platform.bicep, parameters (no azure.yaml; azd is not used)
/src/shared            pydantic schemas, status enum, colour map, config, logging, clients
/src/ingestion         normalisation, dedup, classification, content extraction, indexing
/src/templates         template/form parsing -> dynamic field schema
/src/extraction        field extraction, quote verification, unit normalisation, conflicts
/src/suggestions       catalog ingestion, retrieval and suggestions
/src/commercial        tender summary, risks, VTA/VTC, deviations
/src/response          Contractor form answering
/src/writers           XLSX / DOCX writers, colour-coding, Sources & Issues, report
/src/prompts           prompt files (.md)
/src/functions         Durable Functions app: starter, orchestrator, activities, cleanup timer
/src/webapp            FastAPI backend and frontend (including chat)
/config                manufacturer_profile.example.yaml
/tests                 unit, integration, fixtures, eval
/docs                  architecture, ADRs, runbook, user guide, implementation plan
```
Modules are independent behind the contracts in `src/shared`, so issues can be built in parallel after their explicit dependencies are met.

## 7. Core data contracts (`src/shared/schemas.py`)
Implement once, reuse everywhere, never create parallel variants. Every model has `schema_version` and is JSON-serialisable; JSON Schemas are generated from them for structured outputs.
- `Package`: id, name, uploaded_by, created_at, retention_until, files[]
- `PackageFile`: id, name, sha256, mime_type, role (`source` | `template_to_fill`), doc_type, document_number, revision, revision_status, revision_flags (`superseded` | `conflicting`), duplicate_of
- `FieldSchema`: template_file_id, template_hash, sections[], line_items[], fields[] (`field_id`, `label`, `location`, `expected_type`, `unit_hint`, `synonyms`, `per_line_item`)
- `FieldValue`: field_id, line_item_key, value, unit, status, source_document, page, quote, confidence, catalog_reference, candidates[], notes; provenance is status-specific and includes a stable structural locator where page numbers do not apply
- `TenderSummary`: key dates, validity, guarantees, T&C highlights, LDs, Incoterms, delivery, SDRL items, VTA/VTC list, risks[], conflicts[], manufacturer_decisions[]. Items carry file, page, the most specific location the text shows (block locator, table row and cell ordinals of the extracted table, the row label, and a column title only where the source marks the header row, heading), the quote (for a table cell, the cell text only), a `quote_basis` (`verbatim`, or `layout_normalized` for PDF, image and slide text read from a page layout), the document revision and `also_at` for further places stating the same fact. The report groups repeated occurrences into one row that lists every citation; conflicts are never grouped.
- `DraftDeviation`: kind (`deviation` | `clarification`), title, draft_text, clause_reference, source_document, page/locator, quote; always `draft` and `manufacturer_decision` (COM-01 output, consumed by RSP-01)
- `Job`: job_id, package_id, status (`queued` | `running` | `succeeded` | `failed` | `cancelled`), current_step, completed_steps[], progress_percent, attempt, cancel_requested, timings, token_usage, cost_estimate, errors[], issues[] (non-fatal findings such as passages excluded after a content-filter rejection, ORC-05), stages[] (live, content-free stage progress: label, status, counter, started_at, duration_seconds, UX-01), started_at, finished_at
- `JobMessage`: job_id, package_id (IDs only)
- `ManufacturerProfile`: see §8

## 8. Manufacturer profile (static company data)
- Fields: legal_name, trading_name, registered_address, contact_name, contact_email, contact_phone, company_registration_no, vat_no, bank_details, quality_certifications[], country_of_origin, standard_payment_terms, standard_incoterms, standard_warranty, standard_quote_validity_days.
- The repository contains `config/manufacturer_profile.example.yaml` with `[TBD]` values. The currently tracked development profile is synthetic and must be untracked by FND-01 while preserving the local copy. No real populated profile is committed. When configured, a profile is loaded at runtime from access-controlled Blob Storage using managed identity; the profile path and blob identifier are configuration, not profile contents.
- Unknown values are the literal `[TBD]`. A field filled from the profile gets `profile`; if the value is `[TBD]` it gets `manufacturer_decision` and the placeholder is written as is. Profile values never override values extracted from the package.
- No real profile is available for the MVP. If no profile blob is configured, fields remain `[TBD]` and receive `manufacturer_decision`; provisioning a future profile is an out-of-band operation, not a profile-upload feature in the MVP.

## 9. Data residency and retention
- Model deployments are Data Zone Standard (EU); data at rest stays in `swedencentral`.
- Packages expire 30 days (`retention_days`) after creation. Three mechanisms cooperate; none is instant:
  - **Blob lifecycle** deletes `packages/` and `outputs/` blobs 30 days after blob creation. Azure runs lifecycle policies about once a day, so removal can lag by up to a day or more.
  - **Cosmos DB TTL** on `packages`, `jobs` and `results` is a backstop set one day longer than retention (it restarts on every write and cannot reach search or orchestration history).
  - **Cleanup function** (timer, every 15 minutes by default) deletes every package whose `retention_until` has passed or whose deletion was requested: it terminates and purges the package's Durable orchestration history, removes its `package-chunks` search entries, its blobs (`packages/<id>/`, `outputs/<kind>/<id>/`), its `jobs` and `results` items, and finally the package document. The package document goes last so an interrupted deletion is found and resumed by the next run.
- **Manual deletion** is asynchronous. `DELETE /api/packages/{id}` only records `deletion_requested_at` (the web identity cannot delete Cosmos items, search entries or history) and returns `202`; further changes to the package are refused. The next cleanup run performs the deletion, typically within about 15 minutes, longer if an orchestration is still stopping. Once the package document disappears (`404`), the active data is gone.
- Search entries are removed with a `package_id` filter; the catalog index is never touched.
- Service-level backup, soft-delete, and lifecycle execution windows mean deletion is not necessarily physically immediate. Document these limits; never claim that all copies disappear at the instant a delete request is accepted. What applies to this deployment:
  - **Cosmos DB:** the account uses Azure's default periodic backup (a full backup about every 4 hours, the latest two kept; the template does not override `backupPolicy`). Deleted items can remain in those service backups for a few hours and are restorable only through Azure support.
  - **Blob Storage:** the template configures no blob/container soft delete or versioning. If someone enables them on the account out of band, deleted blobs stay recoverable until that window ends.
  - **AI Search:** deletes take effect for queries once applied; physical removal from index storage follows the service's internal merges. There is no customer-visible soft delete or backup.
  - **Durable Task Scheduler:** history is purged explicitly on deletion; the scheduler's own auto-purge (30 days after a terminal state by default) covers anything missed.
  - **Logs:** Log Analytics and Application Insights keep IDs, counts and durations (no content) for the workspace retention period (`retentionDays`).

## 10. Local development and validation
- Unit tests use mocks; do not require a storage emulator configured with shared keys.
- Azure integration tests use developer Entra credentials, are explicitly marked and skipped by default, and are run by a human from a peered machine (private services need that route); no VNet-connected CI runner is assumed. See the [runbook](runbook.md#6-mocked-local-development-vs-azure-integration).
- Validate model availability, deployment type, structured-output and vision support, content-filter applicability, quota and deployable capacity before provisioning. Embedding deployments do not receive text-model content filters.
- Evaluation uses labelled synthetic fixtures, reports unsupported formats and unmeasured criteria, and may read a Manufacturer-approved sample package uploaded through the authenticated web app to Blob Storage. Never copy sample documents into the repository.
