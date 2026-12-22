# Web app backend API (WEB-01, WEB-03)

FastAPI service that authenticates, streams uploads to Blob Storage, enqueues ID-only jobs,
reads state and serves downloads. It never parses, indexes or extracts (`tests/unit/test_webapp_boundary.py`).
Run: `uvicorn src.webapp.main:create --factory`. Hosting (App Service, packaging, Entra setup) is
described in the [INF-07 runbook](../../infra/modules/web/README.md); the app is deployed to `dev`.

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
| `GET /api/packages/{id}/jobs/{job_id}` | Read a job (preparation or processing) with progress and errors |
| `POST /api/packages/{id}/start` | 202; needs `preparation_status == prepared`. Records `processing_job_id` on the package, creates `Job(queued)`, enqueues `{package_id, job_id}`. Repeating after a 503 re-sends the same job; a running job is returned unchanged; a finished one answers 409 (use Retry) |
| `GET /api/packages/{id}/processing` | Latest processing Job; 404 until started |
| `POST /api/packages/{id}/jobs/{job_id}/retry` | 202; only for the latest job. From a `failed`/`cancelled` job it creates the next attempt (`attempt + 1`, new job id, same completed steps, timings, tokens and cost, no errors) and enqueues it; a `queued` job is re-sent; `running`/`succeeded` answer 409 |
| `POST /api/packages/{id}/jobs/{job_id}/cancel` | 202; only for an active latest job. Records `processing_cancel_requested_at` on the package (the web identity cannot update Jobs); the response and status show `cancel_requested: true` until the pipeline acts on it |
| `GET /api/packages/{id}/outputs`, `GET .../outputs/{kind}/{name}` | Output files under `outputs/{kind}/{package_id}/` (`filled_template`, `summary_report`, `draft_answers`), listed and served only when the latest job `succeeded`; always `attachment` with an allowlisted content type |
| `GET /api/packages/{id}/files/{file_id}/content` | A prepared source file (for chat citations) from `packages/{id}/prepared/{file_id}`; always `attachment` + `nosniff`; type from an extension allowlist, never from stored metadata |
| `PUT /api/packages/{id}/files/{file_id}/role` | Set `source`/`template_to_fill`; only after `preparation_status == prepared` and before processing starts (409 after), only for worker-listed files, templates must be XLSX/DOCX (else 422) |
| `DELETE /api/packages/{id}` | 202; records `deletion_requested_at` only. The worker cleanup deletes the data asynchronously (see [architecture section 9](../../docs/architecture.md#9-data-residency-and-retention)); repeats keep the first request time; the package then refuses uploads, preparation, processing, role changes and downloads (409) |
| `PUT /api/catalog/uploads?filename=` | Admin only; streamed to `catalog/{uuid}/{filename}` |
| `GET /api/catalog/files`, `DELETE /api/catalog/files/{uuid}/{filename}` | Admin only; list / remove uploaded catalog blobs (the index follows on the next catalog ingestion run) |
| `POST /api/packages/{id}/chat` | Body `{"question"}` (1-2000 chars). Streams NDJSON events (see [Chat](#chat-orc-02)); 404/409 for missing, deleting or expired packages, 503 if chat is not configured or retrieval fails |

## Package document state shared with workers
Package items add `uploads[]`, `preparation_status` (`none|requested|prepared|failed`) and
`preparation_job_id` and `preparation_issues[]`. The preparation worker publishes the file list
and issues together. Unsupported or unreadable entries are reported; a package with no usable
files fails. Incomplete extraction is reported and its partial text is not used for classification.
WEB-03 adds `processing_job_id` (latest processing Job; set before the Job is created) and
`processing_cancel_requested_at` (a user's cancel request, cleared when a retry moves
`processing_job_id`). The web app owns both; the pipeline (ORC-04) reads the cancel request at step
boundaries.

## Job handoff and failure windows
Start records `processing_job_id` (etag-guarded), then creates the Job (an existing one is reused),
then enqueues; every step is repeatable, and the starter de-duplicates on the job id, so a repeat
re-sends the same job and can never create a second run. An enqueue failure answers 503 with the job
id and leaves a visible `queued` Job; the UI offers "Re-send to queue", which calls Retry on a
`queued` job. A package that points at a missing Job (crash between the first two steps) reads as
"not started" and Start completes it. Retry creates the next Job before moving the package pointer;
a Job that is never claimed is inert (nothing is enqueued) and is removed with the package.
The worker's queue starter (`delivery_route` in `src/functions/worker.py`) starts `preparation_orchestrator`
when the package's `preparation_job_id` is the message's job and `processing_orchestrator` when its
`processing_job_id` is; a deleting package is acknowledged and dropped. Any other mismatch may be a
delivery read before the API's pointer update became visible (Cosmos Session consistency), so the
function fails and the queue retries it (ending in the poison queue) instead of losing it. A Job
that was never started stays `queued` and "Re-send to queue" (or a repeated Start) sends it again.
A Job created just as deletion completes can
be left behind; it is inert (its message is skipped for a missing package) and Cosmos TTL removes it.

## Infrastructure grants (in IaC)
- Cosmos custom role `tender-web-package-write` (create/read/replace/query, no delete/upsert)
  on `packages`; `jobs` stays create/read only; no access to `results`. WEB-03 needs no new
  grant: Jobs are only created and read, cancel is recorded on the package.
- Storage Blob Data Contributor for the web identity on the `packages` and `catalog` containers,
  Blob Data Reader on `outputs`, Queue Data Message Sender on `package-jobs`.

## Known prerequisites not met by merged infra
- The web host is deployed (INF-07: App Service, `web` identity, `snet-app-egress` integration, settings from
  the template). The Entra app registrations, security group and `Catalog.Admin` role and the code publish are
  human steps: see the [INF-07 runbook](../../infra/modules/web/README.md).
- The worker's queue starter is disabled by default and its latest code is not republished or live-accepted.
  The `catalog_refresh` timer function in the worker re-indexes the catalog on a schedule
  (`docs/ingestion.md`), but it has not run in a deployed worker yet.
- A catalog upload becomes searchable only after the next scheduled refresh (default every 30
  minutes, `TRA_CATALOG_REFRESH_SCHEDULE`); the Catalog page does not show indexing progress. To
  force one sooner, lower the schedule setting (see the
  [runbook](../../docs/runbook.md#9-catalog-refresh)).

## Known limitations (WEB-03)
- **Live stage progress (UX-01).** The job endpoints return `stages[]`, `started_at` and `finished_at`
  on the `Job` (all optional; a Job written before they existed shows the plain step list). The page
  computes elapsed time in the browser from `started_at`, so a browser clock that differs from the
  server's makes the timers read slightly off (never negative). The web app loads Jobs with
  `Job.from_document`, which ignores unknown fields; publish the web app and the worker together when
  a shared schema changes ([runbook](../../docs/runbook.md#4-publish-worker-code)). A stored stage
  with a status this version does not know resets the stage display only: the page falls back to the
  plain step list, and the next worker save rebuilds the stages from the recorded steps.
- **Pipeline implemented, not live-accepted.** The Durable pipeline (ORC-01, #37) writes outputs and
  advances the Job once the worker's starter is enabled (see the
  [worker runbook](../../infra/modules/worker/README.md#processing-pipeline-orc-01)); while the starter is
  disabled a started Job stays `queued` and `outputs` is empty.
- **Retry** creates a new Job carrying the old Job's recorded progress; the pipeline (ORC-04) skips
  steps it finds recorded for the package, and rewrites outputs under the same names. A cancelled or
  failed run's partial outputs are removed by the pipeline (see the
  [runbook](../../infra/modules/worker/README.md#retry-cancellation-and-interruption-orc-04)).
- **Cancel** is a recorded request (`processing_cancel_requested_at` on the package). The pipeline
  honours it at the next step boundary and then marks the Job `cancelled`; the step in progress
  finishes first, so the Job shows `cancel_requested: true` until then.
- The 2-second target is covered by an offline test against in-memory ports; the human-run check
  below measures it against a deployed API.
- The live check pools timings of three GET routes into one p95 (a smoke check, not a per-route
  SLO): read a pass as "no tail above 2 s across those routes"; Start, queued Retry, Cancel and
  catalog listing are only checked for status, not timed, and the succeeded-output listing needs a
  live pipeline.
- Lists (outputs, catalog files) return at most 500 blobs without pagination; a demo package has a
  handful of outputs and the catalog is small.
- Admin catalog operations are API-only (list, remove); the UI still only uploads.
- Live check (human-run, needs deployed dev): `WEB03_LIVE=1 pytest -m integration tests/integration/test_processing_live.py`;
  see the module docstring for the environment variables. Never run by CI.

## Chat (ORC-02)

The only model call in the web app (`src/webapp/chat.py`, adapters in `chat_backends.py`, prompt
`src/prompts/chat_answer.md`). Per question: embed it once, query `package-chunks` with the filter
`package_id eq '<id>'` (the same expression the indexer uses) and `catalog-chunks` (no filter), drop
any hit that is not for this package or for a file outside it, then read the answer from the
`TRA_REASONING_DEPLOYMENT` model. Search is queried over its REST data plane with the Entra token
(the web identity is read-only there); embeddings and the answer use the Foundry project client.

- If the free semantic ranker quota is exhausted, chat retries hybrid search without semantic
  ranking. For the package query it considers up to 50 ranked hits and gives the strongest
  direct matches to checkbox labels room in the six passages, including equally specific
  selections that disagree. The catalog fallback is unchanged.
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
  and Cognitive Services OpenAI User; both are already granted in IaC. Web app settings come
  from the INF-07 template.
- Single-turn: no conversation history is sent. Chat is a streaming endpoint, so the 2-second
  response target for non-transfer endpoints does not apply to it; setup (embedding and both
  searches) is bounded at 15 seconds before a 503. Questions, passages and answers are never logged
  (only ids, counts, tokens, duration and a status).
- Live check (human-run, needs deployed dev): `CHAT_LIVE=1 pytest tests/integration/test_chat_live.py -m integration`
  indexes two synthetic packages, then checks citations, isolation and declining; see the module
  docstring for the required roles and settings.

## Human-run preparation acceptance

`tests/integration/test_preparation_live.py` exercises these endpoints against an explicitly
approved dev API, using a test user's Azure CLI Entra credentials and only synthetic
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
Nothing is deployed by this slice; hosting and the publish steps are in the
[INF-07 runbook](../../infra/modules/web/README.md).

```powershell
cd src\webapp\frontend
npm ci
npm run typecheck; npm test; npm run build
npm run dev            # Vite on :5173, proxies /api to http://localhost:8000
```

Configuration is identifiers only, via Vite env (`.env.example`): `VITE_ENTRA_TENANT_ID`,
`VITE_ENTRA_CLIENT_ID`, `VITE_API_SCOPE`, `VITE_ADMIN_ROLE`, `VITE_API_MODE` (`live` or `mock`),
`VITE_MOCK_PENDING`. `VITE_API_MODE=mock` needs no backend or sign-in and uses synthetic data only.

### Real vs simulated routes
| Area | Endpoints | State |
|---|---|---|
| Real (WEB-01) | create/list/get package, streamed upload, prepare, preparation job status, set role, catalog upload | Called as documented above |
| Real since WEB-03 (#42), always | delete (asynchronous, `DELETE /api/packages/{id}`, completion = package `404`; a deletion requested before a reload shows as "Deletion in progress") | Real in live mode regardless of `VITE_MOCK_PENDING`; the old "deletion is unavailable while mocked" guard is gone |
| Real since WEB-03, when `VITE_MOCK_PENDING=false` | start processing, latest processing job, retry, cancel, outputs list and download, package source content (`GET .../files/{file}/content`, opened from chat citations) | Simulated with `true` (default) because no pipeline runs a real job yet; simulated citations open a synthetic source, never a real file |
| Real (ORC-02, #31), when `VITE_MOCK_PENDING=false` | chat stream (`POST /api/packages/{id}/chat`) | Simulated with `true`: it needs the search index a pipeline run fills |

`VITE_MOCK_PENDING=true` (default) now means "simulate only what needs the missing Durable
pipeline (ORC-01)": the run, its outputs and the chat. A banner says so. Set it to `false` once the
pipeline is deployed. Retry on a still-queued job re-sends it ("Re-send to queue" in the UI) rather
than restarting it. In mock mode (`VITE_API_MODE=mock`) a package whose name contains `[fail]` fails
once at a step so Retry can be tried.

Behaviour notes: the file table shows type, revision, flags and duplicates reported by the
preparation worker; the "template to fill" toggle is disabled for non-XLSX/DOCX files (the API
also answers 422) and read-only after a run starts. Status colours come from one TS mapping,
checked against `STATUS_COLOURS` in `tests/unit/test_webapp_frontend.py`. Deletion is shown as
requested/in progress and then completed, without promising immediate physical erasure.
