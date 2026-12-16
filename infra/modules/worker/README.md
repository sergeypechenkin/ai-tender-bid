# INF-04 worker host

**Preparation changes are code and offline checks only; not deployed or live-accepted.** Issue #9 is
partial: the web host, Entra user/group rejection and private-network acceptance
are not delivered by this worker slice.

## Reference and adaptations

The official Functions CDN manifest selected
[`durable-orchestrator-python-azd`](https://cdn.functions.azure.com/public/templates-manifest/manifest.json),
repository [Azure-Samples/durable-functions-quickstart-python-azd](https://github.com/Azure-Samples/durable-functions-quickstart-python-azd/tree/f6e866c2e32a8aa59183eb1587aecfbfcfa0ffed),
tag `v1.1.1`, commit `f6e866c2e32a8aa59183eb1587aecfbfcfa0ffed`.
Pinned files inspected: `infra/main.bicep`, `infra/app/api.bicep`,
`infra/app/dts.bicep`, `infra/app/rbac.bicep`,
`infra/app/storage-PrivateEndpoint.bicep`, `src/function_app.py`,
`src/host.json`, `src/requirements.txt` and `LICENSE.md`.
The adapted portions retain their [MIT notice](LICENSE.txt).

The Functions selection/composition recipe is applied to the existing standalone
Bicep layout, not an `azd init` or AZD migration. Local modules replace the sample's
AVM wrappers and reuse the repository's identities, monitoring, data queue, shared
private DNS and endpoint helper. No optional dashboard/developer roles, extra
identity, resource group or monitoring stack are copied. The sample's HTTP
starter and URL-fetch activity are replaced by an ID-only queue. The starter routes
to background preparation; the original synthetic hello functions remain available
but are not the queue target. Python 3.12 and FC1 are retained; `maximumInstanceCount` explicitly retains
the documented platform default of 100 because the Functions API rejects omission.

## Resources and identity

`platform.bicep` wires this module into both root entry points:

- Linux Functions Flex Consumption `FC1`, maximum 100 instances, 2048 MB, zero
  always-ready instances. This configuration is not proof of available execution quota.
- A separate keyless `Standard_LRS` account, `sthost<token>`, for host operations
  and the private `deploymentpackage` container. It is not tender storage.
- Durable Task Scheduler Consumption, one task hub (`worker`), **no Azure Storage
  durable-provider fallback**. Its endpoint is returned by ARM, never constructed.
- Only the existing worker UAMI is attached. Host storage, `PackageJobs`, DTS,
  deployment-package access and App Insights explicitly select that identity.
  App Insights metadata and the identity-only DTS connection string are non-secret.
  Basic SCM/FTP publishing is disabled; there is no publish-profile/key/SAS path.

The original five proposed runtime assignments all target the existing worker:

| Scope | Role | Role ID |
|---|---|---|
| New host storage account | Storage Blob Data Owner | `b7e6dc6d-f1e8-4753-8033-0f276bb0955b` |
| New host storage account | Storage Queue Data Contributor | `974c5e8b-45b9-4653-ba55-5f855dd0fb88` |
| New host storage account | Storage Table Data Contributor | `0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3` |
| Existing Application Insights | Monitoring Metrics Publisher | `3913510d-42f4-4e42-8a64-420c390055eb` |
| New scheduler | Durable Task Data Contributor | `0ad04412-c4d5-4796-b79c-f76d14c8d402` |

**Additional proposed assignment, requiring exact permission review:** the
existing `package-jobs` grant is queue-scoped. The normal Functions failure path
needs `package-jobs-poison`, so `data/storage.bicep` declares that queue and grants
the worker Storage Queue Data Contributor on **that queue only**. This is a sixth
assignment, not account-wide source access, and is not authorized to be applied
by the implementation approval. From the supplied baseline of 161 assignments,
the six proposed additions would total 167; recheck before deployment.

The opt-in bootstrap code adds only the four missing role types to the existing
worker resolved from ARM; creation and deletion conditions are symmetric.
It does not multiply the existing nine-role delegation across principals.
Defaults remain unchanged. The queue role is already delegable under the Wave 2
opt-in. See [bootstrap](../../bootstrap/README.md); **do not apply it yet**.

## Network modes

`public` uses public service endpoints, still Entra/RBAC only. There are no
application HTTP routes. `private` integrates the worker with the existing
`Microsoft.App/environments`-delegated worker subnet, not the web subnet, and
disables public access on the worker, scheduler and host storage. It reuses the
blob/queue DNS zones and adds table and `privatelink.durabletask.io` zones,
VNet links, host blob/queue/table endpoints and a scheduler endpoint
(group `scheduler`). The scheduler IP allowlist remains permissive; private mode
blocks public access with `publicNetworkAccess: Disabled`, not an empty allowlist
that might also reject clients.

References: [scheduler private endpoints](https://learn.microsoft.com/azure/durable-task/scheduler/durable-task-scheduler-private-endpoints)
and [DTS host configuration](https://learn.microsoft.com/azure/durable-task/scheduler/quickstart-durable-task-scheduler).
Private endpoint approval, the returned required DNS zones, DNS resolution,
private package deployment/build connectivity, and identity-authenticated
operations are **deployment/acceptance gates**, not proven by a Bicep build.
The manual workflow below is for public `dev` only, not a private runner solution.

In full private mode (`networkMode=private`, not `devPrivateBackends` alone) the Function
app has `publicNetworkAccess: Disabled` and a `sites` private endpoint in the existing
private-endpoint subnet, linked to the `privatelink.azurewebsites.net` zone. The caller
must supply that zone in `privateDnsZoneIds`; the network module is expected to add it.
SCM and FTP basic publishing stay disabled, so there is still no key, publish profile or
SAS path. **Unverified:** that zone being deployed and linked, DNS from the peer network,
a VNet-connected runner (none exists, none is assumed) and any successful package
deployment, since the hosted-runner workflow cannot reach a private SCM endpoint.

## Preparation boundaries

The queue starter is **disabled by default** using the standard
`AzureWebJobs.package_job_starter.Disabled=true` setting. Infrastructure
reapplication restores that safe default. Do not enable it with real queued jobs.

1. `package_job_starter` reads a shared `JobMessage` with only `package_id` and
   `job_id` (an optional shared schema version is accepted). IDs are constrained
   to 1-100 ASCII letters/digits/underscore/hyphen, starting with a letter/digit.
2. It queries Durable state and starts `preparation_orchestrator` using
   `instance_id=job_id` only if `runtime_status` is absent. The Python SDK returns
   a status object even for a missing instance. Existing instances in **any**
   state, including completed/failed/terminated, are not restarted.
3. The orchestrator calls normalization, fans out extraction per file, and then
   classifies and publishes prepared files and issues. Activities persist package
   state, progress and deterministic outputs. Full processing remains ORC-01.

The state check is not an atomic exactly-once claim. Concurrent deliveries can
race. Durable IDs and the state
check provide ordinary redelivery protection while history exists, not a
persistent production idempotency ledger after history purging.

Malformed input fails with a fixed, content-free exception before Durable I/O;
service failures propagate for normal queue retry/poison handling. Queue retry
limits/concurrency are platform defaults. ORC-01 pipeline and ORC-04 retry/cancel
remain separate work; retention cleanup is described under
[Retention cleanup](#retention-cleanup-ret-01).

Safe application logs use the existing shared logger/exporter. Host function,
worker and Durable logging, input/output tracing, automatic dependencies and
distributed tracing are disabled to avoid bypassing that policy. Resource
diagnostics collect metrics, not document/HTTP request logs. Durable history
contains validated IDs and prepared-file IDs, not document content.
Extraction outputs persist token counts and extraction duration alongside content. An activity
retry reuses that metadata, so a crash after the output write does not lose the original usage
or repeat the model call. Token totals reach the Job after successful fan-in; calls interrupted
before persistence and failed fan-outs are not covered by these totals, so they are not a billing ledger.
The Job also records normalization, cumulative per-file extraction, and classification durations;
the cumulative extraction time is worker time across parallel activities, not wall-clock latency.

## Offline validation and packaging

From the repository root (PowerShell):

```powershell
pip install -e ".[dev]"
ruff check .
ruff format --check .
mypy
python -m src.shared.schema_export --check
pytest
az bicep build --file infra\modules\worker\fixtures\public.bicep --stdout > $null
az bicep build --file infra\modules\worker\fixtures\private.bicep --stdout > $null
python tools\package_worker.py --output "$env:TEMP\worker.zip"
```

The ZIP has `host.json`, `function_app.py`, `requirements.txt`, dependency
metadata and the upstream license notice at its root, plus worker, shared and ingestion
source and the transcription prompt. It excludes
profiles, fixtures, document data, infrastructure, local settings and `.azure`.
`requirements.txt` installs the packaged project during a **Linux remote build**;
do not upload locally built Windows dependencies. Unit tests import the packaged
app in a separate process and check the indexed function bindings.
They do not start a Functions host or contact Azure.

## Manual package deployment (separate approval required)

### Worker-only infrastructure scope

`infra/worker.bicep` is a resource-group entry point restricted to public `dev`
in Sweden Central. It reuses this worker module and references the existing
worker identity, source storage and monitoring. It does not redeploy their parent
resources, backend containers, Cosmos DB, Foundry, Search, Document Intelligence,
Key Vault or backend diagnostics/configuration. Its intentional existing-resource
child/extension writes are the standard poison queue and its worker grant, and
the worker Metrics Publisher grant on Application Insights. The poison helper
is also used by the full platform, preserving queue names and assignment GUIDs.
The same six runtime grants, runtime, costs and disabled starter apply.

The full platform preview can reconcile unrelated backend defaults (including
Cosmos failover settings); do not apply that preview under worker-only approval
or assume those differences harmless. Use the existing manual
`deploy-dev.yml` workflow with **scope `worker`** for both `operation=plan` and
`operation=deploy`. `scope=platform` remains its prior/default broader behavior.
Use issue `9`, the approved cost review, and the same exact main commit.
Review the new worker-only what-if before passing its run ID as `plan_run`.
This path does not support private mode; existing public/private module fixtures
remain offline regression coverage, not authorization to broaden deployment.

Each plan artifact binds commit, issue, cost review, scope and template path.
Deployment rejects any mismatch, uses that selected template, and publishes a
`deployment-review` receipt binding the successful deployment to its plan run.
Old artifacts without scope/template metadata are deliberately rejected: make a
fresh exact-commit plan. The package workflow requires the same **scope `worker`**,
plan run and infrastructure run, verifies the deployment receipt against the
reviewed plan, and cannot substitute a full-platform plan or another scope's
deployment. Both workflows remain manual, main-only and serialized together.

`.github/workflows/deploy-worker.yml` is `workflow_dispatch` only, main-only in
`azure-dev`, using the existing OIDC deployment identity, never the runtime
worker identity. It requires a successful exact-commit reviewed infrastructure
plan with the same issue/cost review and a successful exact-commit infrastructure
deployment from `deploy-dev.yml`. It reads `WORKER_APP_NAME` from that ARM
deployment's outputs, builds the allow-listed ZIP, then uses OIDC/bearer-authenticated
OneDeploy with remote build. It neither provisions infrastructure nor dispatches
acceptance tests. Existing deployment Contributor rights cover code publishing;
no extra deployment grant or human assignment is added.

The workflow fails closed if the target's SCM basic-auth policy is not disabled,
so configuration drift cannot intentionally select the action's basic-auth path.
Worker output resolution accepts ARM's mixed-case output keys but requires exactly
one case-insensitive `WORKER_APP_NAME` match and a strictly validated app name.
The SCM policy is read through its full nested ARM REST resource URL and must
contain JSON boolean `false` for `properties.allow`; missing, ambiguous or
string-valued results fail before upload. This does not relax any reviewed
plan/deployment receipt or exact-commit gate.
The Functions action is pinned to commit
`c5060b3b8bb1ebbcb531abd00c822ecbaa8ea656` (resolved `v1`). Its
`src/publishers/oneDeployFlex.ts`, `KuduServiceUtility.ts` and Kudu service sources
use `/api/publish` for Flex. `AzureAppServiceUtility.getKuduService` reads SCM
metadata and selects a bearer token when basic publishing is disabled; the worker's
`functionAppConfig.deployment.storage.authentication` independently selects
the worker UAMI for the package container. See [action documentation](https://github.com/Azure/functions-action/blob/c5060b3b8bb1ebbcb531abd00c822ecbaa8ea656/README.md).
These are source/configuration checks, not a successful live deployment claim.

## Live acceptance (not run by agents or CI)

The starter now expects a real queued preparation Job and package, so the former
synthetic hello queue procedure no longer applies. Preparation must be validated
separately by a human against a synthetic package only after explicit deployment
and acceptance approval; leave the trigger disabled until then. Check returned
file roles, issues, progress and retries without exposing package contents.

### Runnable ORC-03 API acceptance

`tests/integration/test_preparation_live.py` is an opt-in, human-run acceptance
suite for an approved **public dev** environment. It never deploys code, changes
settings or permissions, injects queue messages, or enables the starter. Default
`pytest` runs deselect it; even `-m integration` skips it unless `ORC03_LIVE=1`.
It does not accept a package path: it uploads only an in-memory archive assembled
from the repository's synthetic fixtures and synthetic revision text.

Before opting in:

1. Review the exact deployed web and worker revisions, endpoints, managed identities,
   backend RBAC and expected consumption charges. Both applications must include the
   ORC-03 code; the web API needs its Entra configuration and package/job permissions.
   The test's HTTPS endpoint must be the approved dev API origin, not the local UI,
   a mocked API, a production service, or the Functions app.
2. Confirm the worker indexes `package_job_starter`, `preparation_orchestrator`,
   `normalise_activity`, `extract_activity`, `classify_activity` and
   `preparation_failure_activity`. An empty function list is a blocker, even if the
   app is Running or a package workflow succeeded. Deployment approval and host
   diagnosis are separate; this test cannot repair either.
3. Keep the starter disabled until an authorized human has reviewed pending queue
   messages and separately approved synthetic acceptance, any required trigger
   enablement, and the post-test trigger state. The suite cannot consume jobs while
   the trigger is disabled; it times out rather than enabling it. This document and
   the opt-in below are not deployment or trigger-change approval.
4. Sign in to the intended tenant with Azure CLI as a test user in the API's allowed
   group. Its app registration must issue a token compatible with the API's v2 issuer,
   audience and `groups` validation, with consent/preauthorization for the CLI client.
   The test uses `AzureCliCredential` for the **API only**; service calls inside the
   web app and worker still use their own managed identities. No user direct-data
   permissions, bearer-token environment variables, keys, SAS or extra roles are needed.

After these prerequisites and approval, a human can run from the repository root
in PowerShell (replace the angle-bracket identifiers; do not commit environment values):

```powershell
az login --tenant <approved-tenant-id>
$env:ORC03_ENVIRONMENT = 'dev'
$env:ORC03_API_URL = 'https://<approved-dev-api-host>'
$env:ORC03_API_SCOPE = 'api://<api-application-id>/.default'
$env:ORC03_LIVE = '1'
try {
  python -m pytest tests\integration\test_preparation_live.py -m integration -q --tb=short -o junit_family=xunit1 --junitxml="$env:TEMP\orc03-acceptance.xml"
} finally {
  Remove-Item Env:ORC03_LIVE
}
```

The explicit dev label is a safety acknowledgment, not automatic Azure environment
discovery; verify the endpoint first. The harness requires an HTTPS origin without
credentials, query strings, fragments or an API path. It does not follow redirects
or use environment proxies. Authentication failures, unexpected HTTP status, failed
jobs and timeouts are test failures, not skips or successful fallbacks.

The first scenario uploads a ZIP with two competing text revisions, a duplicate,
XLSX and DOCX forms, a scanned PDF and an unsupported entry. It closes the initial
HTTP connection, reconnects to poll the package-scoped Job, checks preparation progress,
classification/conflict metadata and reported issues, assigns both supported form
roles twice, rejects PDF filling, and reconnects again to verify persisted roles
without duplicate files or changes to the completed Job. Re-requesting preparation
of an already prepared package must return 409.

The second scenario submits an archive with no supported files, waits for an explicit
failed Job/package, adds a valid synthetic source, then requests preparation again.
It requires a **new** successful Job and leaves the original failed Job unchanged.
This tests the current prepare-again path, not ORC-04 retry/cancel APIs.

Each polling phase is bounded at 20 minutes, with a three-second poll interval and
a 30-second per-request timeout. JUnit evidence contains package/job IDs, file counts
and aggregate token counts; requests, tokens, document text and response bodies are
not printed by the harness. Preserve the command/result, deployed revisions and
resource identifiers with that evidence outside the repository. Do not enable HTTP
debug logs, `--showlocals`, or upload results containing sensitive settings.

**Evidence limits and cleanup:** the suite exercises the real queued worker only
when run against the approved deployed API. Its offline unit tests are not Azure
acceptance. A scan may be readable by Document Intelligence, so success does not
prove that vision fallback ran; zero vision tokens are valid. The API does not expose
extraction quotes/locations or Durable history, so page-level OCR accuracy, the
post-output-write crash window and duplicate queue-delivery behavior remain separately
verified offline, not live claims from this suite. Non-transfer API p95, private
networking and negative service RBAC are not measured here.

Each complete invocation creates two synthetic packages and three Jobs; a failed
or timed-out invocation may leave fewer or still-running Jobs. The harness does not
add direct Blob/Cosmos delete permissions or purge orchestration history; its
synthetic packages are removed by the [retention cleanup](#retention-cleanup-ret-01)
(after they expire, or sooner with `DELETE /api/packages/{id}`), and neither TTL nor
soft-delete implies immediate physical erasure. An authorized operator must inspect timed-out work and restore the
separately approved trigger state, if it was changed.

Flex provisioning
does **not** provide an SSH/exec shell for the standalone Foundry/Search CLI
scripts or bind them automatically to the worker MI. No remote execution
endpoint or additional acceptance functions exist. Separately approved and
implemented MI-bound Foundry/data acceptance entry points are still needed;
the Foundry ARM/inference credential separation, Search schema bootstrap
identity/role and web-versus-worker negative tests remain outside this slice.
Never attach the web identity to the worker as a workaround. Keep #5 and #6 open.

## Retention cleanup (RET-01)

`package_cleanup` is a timer-triggered function (`TRA_CLEANUP_SCHEDULE`, NCRONTAB, default
`0 */15 * * * *`) with the Durable client binding. It is **enabled by default** and only acts on
packages past `retention_until` or with `deletion_requested_at` set. Pause it with the app
setting `AzureWebJobs.package_cleanup.Disabled=true`. It runs as a timer function, not an
orchestration activity, because purging Durable history needs the Durable client.

For each due package, in order and idempotently: terminate a still-running orchestration and
purge the history of every job of the package (a package whose orchestration is still stopping is
kept and retried by the next run); delete its `package-chunks` entries (filter on `package_id`);
delete blobs under `packages/<id>/` and `outputs/<kind>/<id>/`; delete its `jobs` and `results`
items; delete the package document last. Any new output writer must keep the
`outputs/<kind>/<package_id>/...` layout so it is covered. Only IDs, counts and durations are
logged. Failures fail the invocation; the next run retries.

Access uses existing worker grants: Cosmos `tender-worker-items`, Blob Data Contributor on
`packages` and `outputs`, Search Index Data Contributor, and DTS Contributor. The only new
configuration is the `TRA_SEARCH_ENDPOINT` app setting. Cosmos TTL is set to retention plus one
day (`cleanupGraceDays` in `cosmos.bicep`) so it cannot delete the package document before the
cleanup has removed what TTL cannot reach.

**Not validated live.** Unit tests use in-memory fakes. Before relying on it, a human should
confirm on dev that (1) the timer fires on Flex Consumption, (2) `purge_instance_history` /
`terminate` work against Durable Task Scheduler with the worker identity, and (3) the Search
`package_id` filter delete works through the private endpoint where enabled. The runnable
check is `tests/integration/test_retention_live.py`:

```
RETENTION_LIVE=1 TRA_COSMOS_ENDPOINT=... TRA_STORAGE_BLOB_ENDPOINT=... TRA_SEARCH_ENDPOINT=... \
  pytest -m integration tests/integration/test_retention_live.py
```

It uses the caller's Entra credentials (worker-equivalent data roles required), seeds one
synthetic expired package and runs the real cleanup, which deletes **every** due package in the
target environment; run it against dev only. It does not exercise Durable history purge.

Backups and soft delete are documented in
[architecture section 9](../../../docs/architecture.md#9-data-residency-and-retention).

## Remaining deployment gates

No Azure provisioning, provider registration, permissions changes, integration
tests, deployment or workflow dispatch was performed for this implementation.
Before any later deployment: review/apply the exact six worker runtime grants
and opt-in bootstrap delegation separately; register `Microsoft.DurableTask`
only with authorization; confirm actual Flex regional-memory capacity (traditional
VM quota is not evidence); review the exact-commit plan, public/private behavior
and costs. The handoff reports storage 7/250 (8/250 with the new account).

Supplied pricing is Flex $0.000026/GB-s and $0.40/M executions; DTS
**$0.0039/action**, not per thousand. One hundred one-activity/three-action hello
runs cost **$1.17 DTS**, plus compute/storage/monitoring. These are estimates to
recheck, not a spending cap or deployment approval.
