# Architecture: Tender Response Assistant (demo prototype)

## 1. Overview
A user uploads a tender package and marks which files are templates/forms. Background functions analyse the package, fill the templates and Contractor forms, produce a summary and risk report, and keep the package searchable for a chat with citations. The web app only uploads, shows status, serves downloads and hosts the chat.

## 2. Technology stack

| Concern | Choice |
|---|---|
| Language | Python 3.12 (functions, tooling, web backend); React + Vite frontend |
| Orchestration | **Azure Durable Functions** (Python v2) on Flex Consumption; state backend: Azure Durable Task Scheduler (Consumption SKU), Azure Storage provider as fallback |
| AI platform | Microsoft Foundry: model deployments **Data Zone Standard (EU)** in `swedencentral`, guardrails (content safety, prompt shields), tracing |
| Document processing | Azure Document Intelligence (layout, tables, OCR); vision-capable model as page-level fallback |
| Search | Azure AI Search (hybrid vector + keyword + semantic ranker): `package-chunks` (temporary, filtered by `package_id`) and `catalog-chunks` (persistent) |
| Storage | Azure Blob Storage (`packages`, `outputs`, `catalog`); Azure Queue Storage (`package-jobs`); Azure Cosmos DB for NoSQL (`packages`, `jobs`, `results`, with TTL) |
| Web app | FastAPI + React, App Service or Container Apps, Entra ID auth (one security group, one admin role) |
| File writing | `openpyxl` (XLSX), `python-docx` (DOCX), `pypdf` (backlog) |
| IaC / CI | Bicep + azd; GitHub Actions with OIDC (no stored secrets) |
| Observability | Application Insights (OpenTelemetry), Foundry tracing, cost per package in the `Job` record |

## 3. Decoupling: web app vs processing (mandatory)

```
Browser -> Web app (FastAPI)                 Background (Azure Functions, separate app)
           - auth, upload (stream to Blob)   +---------------------------------------------+
           - Job(queued) in Cosmos           | Starter (queue trigger on package-jobs)     |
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
- Workers never call the web app. Status flows through Cosmos DB.
- Retry and cancel: see `.github/instructions/pipeline.instructions.md`.
- Web app and functions scale independently; functions scale to zero.

## 4. Why code orchestration (Microsoft guidance)
Microsoft's guidance on Foundry agent types: prompt (declarative) agents fit straightforward tool-use loops that behaviour instructions can express, and a prompt that starts to look like application code (branching, retry logic, state-machine behaviour) is a sign that logic belongs in code. Flows with branching, fan-out/fan-in, deterministic state machines and document validation steps point to code-owned orchestration. This pipeline is exactly that, so orchestration is Durable Functions and models are called directly with structured outputs. Foundry agents, Foundry workflows and Microsoft Agent Framework stay in the backlog; the durable agent extension for Agent Framework is not used because its hosting packages are still pre-release.

## 5. Environments and networking
- `dev`: `networkMode=public`. Public endpoints are allowed to speed up development. Entra ID + RBAC only, no keys, synthetic data by default.
- `demo`: `networkMode=private`, deployed from the same Bicep by issue NET-01: VNet, private endpoints and DNS for Storage, Cosmos DB, AI Search, Key Vault, Document Intelligence, Foundry and the Durable Task Scheduler; Functions and web app VNet-integrated. This is a new deployment, not an in-place switch.
- Data plane bootstrap (index creation, smoke tests) in `demo` runs from a VNet-connected host, not from GitHub-hosted runners.

## 6. Repository layout
```
/.github               copilot-instructions.md, instructions/*.instructions.md, workflows, templates
/infra                 Bicep modules, main.bicep, parameters, azure.yaml (azd)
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
Modules are independent behind the contracts in `src/shared`, so issues can be built in parallel.

## 7. Core data contracts (`src/shared/schemas.py`)
Implement once, reuse everywhere, never create parallel variants. Every model has `schema_version` and is JSON-serialisable; JSON Schemas are generated from them for structured outputs.
- `Package`: id, name, uploaded_by, created_at, retention_until, files[]
- `PackageFile`: id, name, sha256, mime_type, role (`source` | `template_to_fill`), doc_type, document_number, revision, revision_status, duplicate_of
- `FieldSchema`: template_file_id, template_hash, sections[], line_items[], fields[] (`field_id`, `label`, `location`, `expected_type`, `unit_hint`, `synonyms`, `per_line_item`)
- `FieldValue`: field_id, line_item_key, value, unit, status, source_document, page, quote, confidence, catalog_reference, candidates[], notes
- `TenderSummary`: key dates, validity, guarantees, T&C highlights, LDs, Incoterms, delivery, SDRL items, VTA/VTC list, risks[], conflicts[], manufacturer_decisions[]
- `Job`: job_id, package_id, status (`queued` | `running` | `succeeded` | `failed` | `cancelled`), current_step, completed_steps[], progress_percent, attempt, cancel_requested, timings, token_usage, cost_estimate, errors[]
- `JobMessage`: job_id, package_id (IDs only)
- `ManufacturerProfile`: see §8

## 8. Manufacturer profile (static company data)
- Fields: legal_name, trading_name, registered_address, contact_name, contact_email, contact_phone, company_registration_no, vat_no, bank_details, quality_certifications[], country_of_origin, standard_payment_terms, standard_incoterms, standard_warranty, standard_quote_validity_days.
- Loaded from a YAML file whose path is configuration (default `config/manufacturer_profile.yaml`, git-ignored). The real file is supplied by the project owner and deployed with app settings; never committed. Commit only `config/manufacturer_profile.example.yaml` (every value `[TBD]`). Tests use a synthetic profile (`Example Manufacturer Ltd`).
- Unknown values are the literal `[TBD]`. A field filled from the profile gets `profile`; if the value is `[TBD]` it gets `manufacturer_decision` and the placeholder is written as is. Profile values never override values extracted from the package.

## 9. Data residency and retention
- Model deployments are Data Zone Standard (EU); data at rest stays in `swedencentral`.
- Packages are deleted after 30 days by default: Blob lifecycle policy and Cosmos DB TTL, plus a daily cleanup function for index entries. Users can delete a package manually (enqueued, executed by a function). Only the product catalog index and the Manufacturer profile persist.

## 10. Open items
- None blocking. Confirm model deployment names in `swedencentral` during INF-02 (all required models are expected to be available).
