# Web app backend API (WEB-01)

FastAPI service that authenticates, streams uploads to Blob Storage, enqueues ID-only jobs and
reads state. It never parses, indexes or extracts (`tests/unit/test_webapp_boundary.py`).
Run: `uvicorn src.webapp.main:create --factory`. Not deployed by this slice.

## Configuration (`TRA_` env vars, identifiers only)
`ENTRA_TENANT_ID`, `ENTRA_AUDIENCE`, `ALLOWED_GROUP_ID` (required); `ADMIN_ROLE`
(default `Catalog.Admin`), `MAX_UPLOAD_BYTES` (default 2 GiB); storage/Cosmos endpoints as in
`src/shared/config.py`. Managed identity only. Bearer tokens are validated against the tenant
JWKS; the user must carry the group in the `groups` claim; admin = `roles` claim.

## Endpoints
| Method and path | Purpose |
|---|---|
| `POST /api/packages` | Create package |
| `GET /api/packages`, `GET /api/packages/{id}` | List (newest 100) / get |
| `PUT /api/packages/{id}/uploads?filename=` | Raw body streamed in chunks to `packages/{id}/uploads/{upload_id}`; ZIPs stored untouched |
| `POST /api/packages/{id}/prepare` | 202; creates `Job(queued)`, enqueues `{package_id, job_id}`; repeat after a 503 re-enqueues the same job |
| `GET /api/packages/{id}/jobs/{job_id}` | Read preparation progress and errors |
| `PUT /api/packages/{id}/files/{file_id}/role` | Set `source`/`template_to_fill`; only after `preparation_status == prepared`, only for worker-listed files, templates must be XLSX/DOCX (else 422) |
| `DELETE /api/packages/{id}` | 202; records `deletion_requested_at` only. The worker cleanup deletes the data asynchronously (see [architecture section 9](../../docs/architecture.md#9-data-residency-and-retention)); repeats keep the first request time; the package then refuses uploads, preparation and role changes (409) |
| `PUT /api/catalog/uploads?filename=` | Admin only; streamed to `catalog/{uuid}/{filename}` |

## Package document state shared with workers
Package items add `uploads[]`, `preparation_status` (`none|requested|prepared|failed`) and
`preparation_job_id` and `preparation_issues[]`. The preparation worker publishes the file list
and issues together. Unsupported or unreadable entries are reported; a package with no usable
files fails. Incomplete extraction is reported and its partial text is not used for classification.

## Infrastructure grants (in IaC, not yet deployed)
- Cosmos custom role `tender-web-package-write` (create/read/replace/query, no delete/upsert)
  on `packages`; `jobs` stays create/read only; no access to `results`.
- Storage Blob Data Contributor for the web identity on the `catalog` container only.

## Known prerequisites not met by merged infra
- The grants above need a reviewed deployment before these endpoints work in an environment.
- Entra app registration, security group and `Catalog.Admin` app role are not defined in infra.
- Preparation worker deployment and trigger acceptance remain unverified; catalog re-indexing is
  not implemented.
- Not in this issue: start-processing, status/retry/cancel, downloads, chat.

## Human-run preparation acceptance

`tests/integration/test_preparation_live.py` exercises these endpoints against an explicitly
approved public dev API, using a test user's Azure CLI Entra credentials and only synthetic
uploads. It reconnects between upload, polling and role assignment, and checks preparation
failure followed by a new successful Job. It is marked `integration`, deselected by default
and additionally gated by `ORC03_LIVE=1`. It never deploys or enables the worker.
See the [worker runbook](../../infra/modules/worker/README.md#runnable-orc-03-api-acceptance)
for configuration, prerequisites, evidence limits and retention caveats. Live execution
remains for a human or deployed environment; the harness's offline checks are not live acceptance.
