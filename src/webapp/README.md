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
| `POST /api/packages/{id}/chat` | Body `{"question"}` (1-2000 chars). Streams NDJSON events (see [Chat](#chat-orc-02)); 404/409 for missing, deleting or expired packages, 503 if chat is not configured or retrieval fails |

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
- Preparation worker deployment and trigger acceptance remain unverified; catalog re-indexing
  exists as a background run (`python -m src.suggestions.catalog`, see `docs/ingestion.md`) but
  has no trigger or deployed worker yet.
- Not in this issue: start-processing, status/retry/cancel, downloads (chat: see below).

## Chat (ORC-02)

The only model call in the web app (`src/webapp/chat.py`, adapters in `chat_backends.py`, prompt
`src/prompts/chat_answer.md`). Per question: embed it once, query `package-chunks` with the filter
`package_id eq '<id>'` (the same expression the indexer uses) and `catalog-chunks` (no filter), drop
any hit that is not for this package or for a file outside it, then read the answer from the
`TRA_REASONING_DEPLOYMENT` model. Search is queried over its REST data plane with the Entra token
(the web identity is read-only there); embeddings and the answer use the Foundry project client.

- **Events** (`application/x-ndjson`, one JSON object per line): `citations {citations[]}` (each
  `ref`, `source` = `package`|`catalog`, `file_id`, `file_name`, `page`, `locator`; a catalog
  `file_id` is the full catalog blob path) is sent first, then `delta {text}` (the validated
  answer), so a displayed answer always has its sources. A refused or failed question gets only
  `declined {message}` or `error {message}` (the model failed, was cut off by a length or
  content-filter stop, or returned nothing). The model output is validated on the server before
  any text is sent, so the client never shows an unvalidated answer; the response itself is
  streamed only in this event sense.
- **Citations are built in code** from the `[n]` markers the model writes. An answer with no
  marker, or with any marker for a passage that was not retrieved, is replaced by a refusal, so no
  answer is shown without valid citations. No retrieved passage means no model call and a decline;
  a complete `OUT_OF_SCOPE` reply is declined, while an empty or cut-off reply is an error.
- **Not configured:** without `TRA_SEARCH_ENDPOINT` and `TRA_FOUNDRY_PROJECT_ENDPOINT` the app still
  starts and chat answers 503. Also used: `TRA_EMBEDDINGS_DEPLOYMENT`, `TRA_REASONING_DEPLOYMENT`,
  `TRA_SEARCH_INDEX`, `TRA_CATALOG_SEARCH_INDEX`. The web identity needs Search Index Data Reader
  and Cognitive Services OpenAI User; both are already granted in IaC. Web app settings are not
  deployed by this slice.
- Single-turn: no conversation history is sent. Chat is a streaming endpoint, so the 2-second
  response target for non-transfer endpoints does not apply to it; setup (embedding and both
  searches) is bounded at 15 seconds before a 503. Questions, passages and answers are never logged
  (only ids, counts, tokens, duration and a status).
- Live check (human-run, needs deployed dev): `CHAT_LIVE=1 pytest tests/integration/test_chat_live.py -m integration`
  indexes two synthetic packages, then checks citations, isolation and declining; see the module
  docstring for the required roles and settings.

## Human-run preparation acceptance

`tests/integration/test_preparation_live.py` exercises these endpoints against an explicitly
approved public dev API, using a test user's Azure CLI Entra credentials and only synthetic
uploads. It reconnects between upload, polling and role assignment, and checks preparation
failure followed by a new successful Job. It is marked `integration`, deselected by default
and additionally gated by `ORC03_LIVE=1`. It never deploys or enables the worker.
See the [worker runbook](../../infra/modules/worker/README.md#runnable-orc-03-api-acceptance)
for configuration, prerequisites, evidence limits and retention caveats. Live execution
remains for a human or deployed environment; the harness's offline checks are not live acceptance.

## Frontend (WEB-02)

React + Vite + TypeScript single-page app in `src/webapp/frontend/` (hash routes, no UI library).
Entra sign-in uses MSAL (authorization code + PKCE; no secret, no keys). The built app
(`src/webapp/frontend/dist`) is served by the FastAPI app when it exists; `/api` always wins.
Nothing is deployed by this slice (web hosting is INF-05).

```powershell
cd src\webapp\frontend
npm ci
npm run typecheck; npm test; npm run build
npm run dev            # Vite on :5173, proxies /api to http://localhost:8000
```

Configuration is identifiers only, via Vite env (`.env.example`): `VITE_ENTRA_TENANT_ID`,
`VITE_ENTRA_CLIENT_ID`, `VITE_API_SCOPE`, `VITE_ADMIN_ROLE`, `VITE_API_MODE` (`live` or `mock`),
`VITE_MOCK_PENDING`. `VITE_API_MODE=mock` needs no backend or sign-in and uses synthetic data only.

### Real vs mocked endpoints
| Area | Endpoints | State |
|---|---|---|
| Real (WEB-01) | create/list/get package, streamed upload, prepare, preparation job status, set role, catalog upload | Called as documented above |
| Mocked (WEB-03, #42) | start processing, latest processing job, retry, cancel, delete (asynchronous), outputs list and download | Synthetic, kept in `localStorage` so a reload behaves like returning later |
| Real (ORC-02, #31) | chat stream (`POST /api/packages/{id}/chat`) | Mocked while `VITE_MOCK_PENDING=true`. With `false` the real endpoint is called, but the panel only appears for a succeeded processing job, which needs the WEB-03 `/processing` route; package citations are disabled until WEB-03 adds the file content route (`GET .../files/{file}/content`) |

While `VITE_MOCK_PENDING=true` (default) the app shows a banner saying so. The routes the real
client will call once those issues land are **assumed** and listed in `src/api/pending.ts`;
set `VITE_MOCK_PENDING=false` after aligning them. In mock mode a package whose name contains
`[fail]` fails once at a step so Retry can be tried.

Behaviour notes: the file table shows type, revision, flags and duplicates reported by the
preparation worker; the "template to fill" toggle is disabled for non-XLSX/DOCX files (the API
also answers 422) and read-only after a run starts. Status colours come from one TS mapping,
checked against `STATUS_COLOURS` in `tests/unit/test_webapp_frontend.py`. Deletion is shown as
requested/in progress and then completed, without promising immediate physical erasure.
