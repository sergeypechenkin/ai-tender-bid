# Tender Response Assistant (demo prototype)

A web app that takes a tender package (PDF, DOCX, XLSX, images, ZIP), lets the user mark which files are forms to fill, and produces filled templates with a source for every value, a tender summary and risk report, draft answers in the Contractor's forms, and a Q&A chat with citations.

> **Status: foundations and Wave 2 infrastructure implemented; background preparation is implemented but not deployed or live-accepted.** The implementation handoff reports foundation and Wave 2 deployed to `dev`; live Foundry/data acceptance remains open. The worker's package queue starter remains disabled by default. A public-dev worker-only entry point and explicit workflow scope isolate deployment from existing backend reconciliation. Full processing orchestration remains planned. See the [worker runbook](infra/modules/worker/README.md) for boundaries and deployment gates, and [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md) for the target design.

## Roles
- **Manufacturer**: the company this product is built for. Its data comes only from the Manufacturer profile at runtime.
- **Contractor**: any party that issues a tender to the Manufacturer.

## Documentation
| Doc | Purpose |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | Design, data contracts, networking, retention |
| [`docs/runbook.md`](docs/runbook.md) | Deploy `dev`, local vs Azure testing, profile, catalog, models, cost |
| [`docs/user-guide.md`](docs/user-guide.md) | Upload, mark templates, statuses, chat, conflicts |
| [`docs/ingestion.md`](docs/ingestion.md) | Package normalisation, deterministic file classification and revision flags, catalog ingestion |
| [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md) | Issues, waves, backlog |
| [`.github/copilot-instructions.md`](.github/copilot-instructions.md) | Project rules (naming, security, statuses) |
| [`src/webapp/README.md`](src/webapp/README.md) | Web backend API, frontend (real vs mocked endpoints), config, prerequisites |

## Topology at a glance
- Target: one shared environment for development and demonstrations with private backends. In-place migration of existing `dev` is being prepared; it is not deployed or validated.
- Existing `dev` deployment: public service endpoints, Entra ID + RBAC only, synthetic data. An undeployed mixed-network option is not the target topology.
- Target topology: public Entra-protected web ingress; App Service and Functions reach private backends (Storage, Cosmos DB, AI Search, Key Vault, Document Intelligence, Foundry, Durable Task Scheduler) through VNet integration, private endpoints and private DNS.
- No keys, connection strings with secrets or SAS tokens anywhere; managed identity for every service call.

## Quick start
**Background preparation (ORC-03):** the disabled-by-default worker expands uploads, extracts
content, classifies files and records revision flags before roles are assigned. Prepared bytes
and extraction outputs use deterministic blob paths; the package records any preparation issues.
The host requires the `TRA_STORAGE_BLOB_ENDPOINT`, `TRA_COSMOS_ENDPOINT`,
`TRA_DOCUMENT_INTELLIGENCE_ENDPOINT` and `TRA_FOUNDRY_PROJECT_ENDPOINT` settings in addition to
its existing identity and queue configuration. The infrastructure templates pass these endpoints;
the changes have not been deployed or live-accepted.
Extraction outputs persist vision token counts and extraction duration, so retries that reuse a
completed output return its original usage without another model call. The preparation Job records
these counts after fan-in. Counts can still omit calls interrupted before output persistence or a
failed fan-out; this is not a billing ledger.
Opt-in, human-run live Azure acceptance is implemented in
`tests/integration/test_preparation_live.py`; prerequisites, commands, evidence limits and
cleanup boundaries are in the [worker runbook](infra/modules/worker/README.md#runnable-orc-03-api-acceptance).
The acceptance harness is tested offline; no live acceptance is claimed.

**Available:** local setup, lint, type-check, unit tests and pre-commit hooks (PowerShell; Python 3.12 minimum):
  ```powershell
  python -m venv .venv
  .venv\Scripts\Activate.ps1
  pip install -e ".[dev]"
  ruff check .
  ruff format --check .
  mypy
  pytest
  pre-commit run --all-files
  ```
  Current limitations: Python 3.12 is the declared minimum and CI target. Local validation used Python 3.13 with lint/type-check targets set to 3.12; hosted Python 3.12 CI has passed. Bicep builds are validated locally without Azure credentials.
- **Available (WEB-02, WEB-03; run simulated):** React/Vite frontend in `src/webapp/frontend` (Node 22; `npm ci`, `npm run typecheck`, `npm test`, `npm run build`, `npm run dev`). Upload, preparation, roles, catalog upload, package deletion and source-file opening use the real API. The job and output API (start, status, retry, cancel request, outputs, downloads; WEB-03) is implemented, but the Durable pipeline (ORC-01) is not, so with `VITE_MOCK_PENDING=true` (default) the run, its outputs and chat are simulated with synthetic data. See [`src/webapp/README.md`](src/webapp/README.md#known-limitations-web-03) and [`src/webapp/README.md`](src/webapp/README.md#frontend-web-02).
  Optionally run `pre-commit install` to run hooks on future commits.
- **Available (ING-03):** `src/ingestion/index.py` chunks extracted content, embeds it and indexes it into `package-chunks` idempotently; every retrieval is restricted to one `package_id`. It is not yet wired into the worker or orchestrator and has not been run against Azure; see [docs/ingestion.md](docs/ingestion.md#search-indexing-ing-03).
- **Available (EXT-02):** `src/extraction` holds deterministic helpers for extraction: `units.py` (exact unit normalisation; gauge and absolute pressure are never interconverted; ambiguous numerals such as `1,234` are rejected), `ranges.py` (values are `unverified` unless the caller supplies bounds; only physical impossibilities fail by default, and gauge pressure has none because the ambient reference is unknown; values are never altered) and `conflicts.py` (groups observations by parameter and line item, reports every candidate with its source as `conflict` (exact comparison; unknown or missing units are never treated as equal), and attaches a labelled "Recommendation only" latest approved revision note only within one document number and when every observation carries a status (only an explicit `approved` counts; no statuses means no recommendation). Shared contracts are unchanged.
- **Available (FND-02):** shared contracts, settings, identity-based client factories, allow-list logging, OpenTelemetry setup and the Manufacturer profile loader live in `src/shared`. JSON Schemas in `src/shared/json_schemas/` are generated from the models; after changing a contract run `python -m src.shared.schema_export` and commit the result (CI runs `python -m src.shared.schema_export --check`). Settings use `TRA_*` environment variables; `TRA_PROFILE_BLOB` (and optional `TRA_PROFILE_CONTAINER`) only locate the profile blob. With no blob configured the profile is explicit `[TBD]` and fields become `manufacturer_decision`; a configured but unreadable or malformed profile raises an error. Logging is allow-list only: records not emitted through the safe logger are reduced to a fixed event, caller `extra` is dropped, and telemetry auto-instrumentation is disabled.
- **Available (INF-04 worker portion):** Flex Consumption/Durable Task Scheduler Bicep, keyless host/package storage, offline packaging and tests. The worker includes preparation activities in addition to the synthetic hello scaffold; the queue starter remains disabled and preparation has not been live-accepted. The manual main-only OIDC package workflow requires exact-commit reviewed infrastructure planning and deployment; no deployment or Azure acceptance is authorized by implementation approval. See [worker runbook](infra/modules/worker/README.md). There is no root `azure.yaml`; `azd up` is not the deployment path. Web hosting and deployment-on-merge remain **Planned** [INF-04..INF-05].
- **Available (RET-01):** `src/functions/retention.py` and the `package_cleanup` timer function delete expired packages and manual deletion requests (`DELETE /api/packages/{id}`, asynchronous): search entries, Durable orchestration history, blobs, `jobs`/`results` items, then the package document. Blob lifecycle and Cosmos TTL (retention plus one day) are the backstop. Deletion is not instant and backups/soft-delete windows apply; see [architecture section 9](docs/architecture.md#9-data-residency-and-retention) and the [worker runbook](infra/modules/worker/README.md#retention-cleanup-ret-01). Not deployed or live-validated; `tests/integration/test_retention_live.py` is the human-run check.
- **Available (WRT-03):** `src.writers.summary_report` renders a DOCX tender summary and risk report from `TenderSummary` plus optional `FieldValue`s (key dates, SDRL, VTA/VTC, conflicts, `manufacturer_decision` items, risks, status legend). Each item shows only the provenance it carries (document and page/locator, catalog or profile reference); items without a source show "No source cited". Conflicts are listed with all candidates and any recommendation is labelled as one. Pipeline wiring is **Planned** (orchestration issue).
- **Available (COM-01):** `src.commercial.summary.build_tender_summary` populates a `TenderSummary` and a list of `DraftDeviation` drafts for one package. Per field group (dates, validity, guarantees, Incoterms, delivery, liquidated damages, payment terms, SDRL, identity, other terms) it retrieves passages with `search_package` (always filtered by `package_id`) and asks a model, through the injectable `StructuredModel` interface (`src/commercial/model.py`, prompts `tender_extraction.md` and `tender_risks.md`), to return items that cite a passage and quote it. Code, not the model, fills document, page and locator, keeps an item only if its quote is verbatim in the passage and its text is made of words and numbers from that quote (single-valued terms are shown only as their verified value, unit and qualifier such as the reference event), compares single-valued terms and same-label items across documents and revisions with `detect_conflicts` (differences become a `conflict` plus a risk; nothing is chosen), finds `VTA`/`VTC` markers by regular expression over the extracted text, and lists guarantees, liquidated damages and model-flagged commitments as `manufacturer_decision` items. Drafts are always marked as drafts and `manufacturer_decision`. Unit tests use fakes and the synthetic fixtures; the Foundry adapter has **not** been run live (model validation, INF-06, is open) and the step is not yet wired into the worker or orchestrator. Human-run live check: `SUMMARY_LIVE=1 pytest tests/integration/test_summary_live.py -m integration` (see [runbook](docs/runbook.md#4-testing-mocked-local-vs-azure-integration)).

- **Available (WRT-01):** `src/writers/xlsx_writer.py` — `write_xlsx(template_bytes, parsed, values)` fills `FieldValue`s into the original workbook in place and returns `XlsxWriteResult(content, issues)`. Targets come only from the parser (`schema` location for header fields, `slots[field_id][line_item_key]` for line items); unknown fields/slots or duplicate targets raise `XlsxWriteError`. Only the target cell's value, fill (`STATUS_COLOURS`) and comment change, plus an appended `Sources & Issues` sheet (legend + one row per value). Cells holding Contractor text or formulas are never overwritten and stay fully unchanged (value, style, comment; reported in `issues` and on the sources sheet only); `VTA`/`VTC` markers are always kept, and a catalog suggestion, other value or differing marker proposed for a marker cell is recorded as proposed in its comment, the sources sheet and issues only. A value whose unit differs from the field's unit hint is never converted or written (cell unchanged, mismatch reported); numbers become numeric cells only with at most 15 significant digits (Excel's precision); longer values stay exact text. The workbook must match schema.template_hash or XlsxWriteError is raised. `conflict`/`not_specified` leave the cell empty; `vta`/`vtc` write the marker only into an empty cell. Comments carry status-appropriate provenance (document + page/locator + quote for `extracted`, catalog or profile reference, all conflict candidates). Document text is always written as text (never a formula). Limit: openpyxl may drop charts, images, VBA and extension-based conditional formats on save.
- **Available (TPL-01):** `src/templates/xlsx_parser.py` turns a marked XLSX form into a `FieldSchema` using structure only (no hard-coded fields): headings become sections, label + empty/`VTA`/`VTC` cell becomes a field, and line-item tables (items as columns or rows, inferred from identifier-like keys) become `per_line_item` fields. Locations are `Sheet!B4` or `Sheet!B15:D15` (quoted for odd sheet names; see `parse_location`); `parse_xlsx_template` returns a `ParsedXlsxTemplate` (`schema`, exact cell per line-item key in `slots`, and every omitted prefilled field in `skipped`, so omissions are never silent). Prefilled cells (anything but blank, `____`-style boxes or `VTA`/`VTC`), formula cells and hidden sheets are never fields; omitted prefilled labels are listed in `ParsedXlsxTemplate.skipped`, and `slots` only contains writable cells. Line-item keys are unique per table (duplicates become `X #2`); a key that appears in more than one table is qualified with its table (`Sheet!A1:D1:X-1`, label `X-1 [Sheet!A1:D1]`) so independent tables never share an item. `schema.line_items` and `slots` use the same keys; always map values through `slots`. Limits: non-XLSX files are not handled here, tables without keys need borders to be detected, and richer semantics (synonyms, typing) are left to a later LLM pass.
- **Available (TPL-01):** `src/templates/xlsx_parser.py` turns a marked XLSX form into a `FieldSchema` using structure only (no hard-coded fields): headings become sections, label + empty/`VTA`/`VTC` cell becomes a field, and line-item tables (items as columns or rows, inferred from identifier-like keys) become `per_line_item` fields. Locations are `Sheet!B4` or `Sheet!B15:D15` (quoted for odd sheet names; see `parse_location`); `parse_xlsx_template` returns a `ParsedXlsxTemplate` (`schema`, exact cell per line-item key in `slots`, and every omitted prefilled field in `skipped`, so omissions are never silent). Prefilled cells (anything but blank, `____`-style boxes or `VTA`/`VTC`), formula cells and hidden sheets are never fields; omitted prefilled labels are listed in `ParsedXlsxTemplate.skipped`, and `slots` only contains writable cells. Line-item keys are unique per table (duplicates become `X #2`); a key that appears in more than one table is qualified with its table (`Sheet!A1:D1:X-1`, label `X-1 [Sheet!A1:D1]`) so independent tables never share an item. `schema.line_items` and `slots` use the same keys; always map values through `slots`. Sheets larger than 2000 rows x 100 columns (or with merged ranges beyond that) raise `TemplateParseError` instead of being truncated. Limits: non-XLSX files are not handled here, tables without keys need borders to be detected, and richer semantics (synonyms, typing) are left to a later LLM pass.

## Data handling
Dev deployment access uses a scoped GitHub OIDC identity; see
[`infra/bootstrap/README.md`](infra/bootstrap/README.md) for setup, review gates
and limitations. Provisioning access does not authorize application deployment
or Azure integration tests.

For the mixed-network option, peering, private DNS forwarding and a fresh
environment require separate setup and approval; see the [runbook](docs/runbook.md).
The remote peering and DNS are managed by the other network's owner.

Never commit tender documents, tender data, generated outputs or a populated Manufacturer profile. Fixtures are synthetic. Treat all package content as confidential.
