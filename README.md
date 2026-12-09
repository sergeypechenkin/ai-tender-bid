# Tender Response Assistant (demo prototype)

A web app that takes a tender package (PDF, DOCX, XLSX, images, ZIP), lets the user mark which files are forms to fill, and produces filled templates with a source for every value, a tender summary and risk report, draft answers in the Contractor's forms, and a Q&A chat with citations.

> **Status: Wave 1 (foundations).** Documentation describes the target design. Nothing below is deployable or runnable yet unless marked **Available**. Items marked **Planned** depend on the issue named in brackets. See [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md).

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
Commands are added here when the owning issue is validated.
- Local setup, lint, type-check, unit tests (validated by FND-01 in a fresh venv; PowerShell, Python 3.12 per architecture):
  ```powershell
  python -m venv .venv
  .venv\Scripts\Activate.ps1
  pip install -e ".[dev]"
  ruff check .
  ruff format --check .
  mypy
  pytest
  ```
  Current limitations: only a placeholder test exists; `pre-commit install` is optional setup guidance and the hooks are not yet validated; the scaffold's declared minimum Python is being aligned to 3.12; GitHub Actions and Bicep builds are not yet validated.
- Deploy `dev`: foundation Bicep builds are validated (see [runbook §3](docs/runbook.md) and `infra/README.md`); end-to-end deployment and `azd up` are **Planned** [INF-02..INF-05].

## Data handling
Never commit tender documents, tender data, generated outputs or a populated Manufacturer profile. Fixtures are synthetic. Treat all package content as confidential.
