# Tender Response Assistant (demo prototype)

A web app that takes a tender package (PDF, DOCX, XLSX, images, ZIP), lets the user mark which files are forms to fill, and produces filled templates with a source for every value, a tender summary and risk report, draft answers in the Contractor's forms, and a Q&A chat with citations.

> **Status: Waves 1-2 code merged (foundations, shared library, Foundry and data-services infrastructure).** Documentation describes the target design. The Wave 1 foundation is deployed to `dev`; Wave 2 infrastructure is implemented and compiles but is **not deployed** (pending approved role delegation, cost review and exact-commit plan), and the app and compute are not deployed. Nothing else below is runnable yet unless marked **Available**. Items marked **Planned** depend on the issue named in brackets. See [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md).

## Roles
- **Manufacturer**: the company this product is built for. Its data comes only from the Manufacturer profile at runtime.
- **Contractor**: any party that issues a tender to the Manufacturer.

## Documentation
| Doc | Purpose |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | Design, data contracts, networking, retention |
| [`docs/runbook.md`](docs/runbook.md) | Deploy `dev`, local vs Azure testing, profile, catalog, models, cost |
| [`docs/user-guide.md`](docs/user-guide.md) | Upload, mark templates, statuses, chat, conflicts |
| [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md) | Issues, waves, backlog |
| [`.github/copilot-instructions.md`](.github/copilot-instructions.md) | Project rules (naming, security, statuses) |

## Topology at a glance
- `dev`: public service endpoints, Entra ID + RBAC only, synthetic data.
- `demo`: public Entra-protected web ingress; App Service and Functions reach private backends (Storage, Cosmos DB, AI Search, Key Vault, Document Intelligence, Foundry, Durable Task Scheduler) through VNet integration, private endpoints and private DNS.
- No keys, connection strings with secrets or SAS tokens anywhere; managed identity for every service call.

## Quick start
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
  Optionally run `pre-commit install` to run hooks on future commits.
- **Available (FND-02):** shared contracts, settings, identity-based client factories, allow-list logging, OpenTelemetry setup and the Manufacturer profile loader live in `src/shared`. JSON Schemas in `src/shared/json_schemas/` are generated from the models; after changing a contract run `python -m src.shared.schema_export` and commit the result (CI runs `python -m src.shared.schema_export --check`). Settings use `TRA_*` environment variables; `TRA_PROFILE_BLOB` (and optional `TRA_PROFILE_CONTAINER`) only locate the profile blob. With no blob configured the profile is explicit `[TBD]` and fields become `manufacturer_decision`; a configured but unreadable or malformed profile raises an error. Logging is allow-list only: records not emitted through the safe logger are reduced to a fixed event, caller `extra` is dropped, and telemetry auto-instrumentation is disabled.
- Deploy `dev`: the foundation is deployed; Wave 2 Bicep (Foundry [INF-02], Storage/Cosmos DB/AI Search/Document Intelligence [INF-03]) builds are validated but undeployed, and live acceptance is outstanding (see [runbook §3](docs/runbook.md) and `infra/README.md`). App/compute deployment and `azd up` remain **Planned** [INF-04..INF-05].

## Data handling
Dev deployment access uses a scoped GitHub OIDC identity; see
[`infra/bootstrap/README.md`](infra/bootstrap/README.md) for setup, review gates
and limitations. Provisioning access does not authorize application deployment
or Azure integration tests.

Never commit tender documents, tender data, generated outputs or a populated Manufacturer profile. Fixtures are synthetic. Treat all package content as confidential.
