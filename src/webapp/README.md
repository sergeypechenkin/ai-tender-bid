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
| `PUT /api/packages/{id}/files/{file_id}/role` | Set `source`/`template_to_fill`; only after `preparation_status == prepared`, only for worker-listed files, templates must be XLSX/DOCX (else 422) |
| `PUT /api/catalog/uploads?filename=` | Admin only; streamed to `catalog/{uuid}/{filename}` |

## Package document state shared with workers
Package items add `uploads[]`, `preparation_status` (`none|requested|prepared|failed`) and
`preparation_job_id`. Workers (ING-01) must populate `files[]` and set `prepared`/`failed`.

## Known prerequisites not met by merged infra
- Cosmos role `tender-web-create-read` has no `items/replace`; the web app needs it on
  `packages` (upload records, preparation state, roles) before these writes work.
- The web identity has no `catalog` container role; admin catalog upload needs one.
- No worker yet consumes preparation jobs or re-indexes catalog uploads.
- Not in this issue: start-processing, status/retry/cancel, downloads, delete, chat.
