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
2. It reads the package and starts `preparation_orchestrator` (the message's job is the
   package's `preparation_job_id`) or `processing_orchestrator` (it is the `processing_job_id`)
   with `instance_id=job_id`, only if `runtime_status` is absent. The Python SDK returns
   a status object even for a missing instance. Existing instances in **any**
   state, including completed/failed/terminated, are not restarted. A deleting package is
   acknowledged and dropped; a job the package does not name yet is retried.
3. The preparation orchestrator calls normalization, fans out extraction per file, and then
   classifies and publishes prepared files and issues. Activities persist package
   state, progress and deterministic outputs. The processing orchestrator is described in
   [Processing pipeline (ORC-01)](#processing-pipeline-orc-01).

The state check is not an atomic exactly-once claim. Concurrent deliveries can
race. Durable IDs and the state
check provide ordinary redelivery protection while history exists, not a
persistent production idempotency ledger after history purging.

Malformed input fails with a fixed, content-free exception before Durable I/O;
service failures propagate for normal queue retry/poison handling. Queue retry
limits/concurrency are platform defaults. Processing retry, cancellation and
interruption handling are described under
[Retry, cancellation and interruption](#retry-cancellation-and-interruption-orc-04);
retention cleanup is described under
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

## Processing pipeline (ORC-01)

`processing_orchestrator` runs the processing Job that the web API creates (`Job(queued)`) and
enqueues as `{package_id, job_id}`. The starter picks it by the package's `processing_job_id`. The
orchestrator is deterministic and holds only IDs, counts and token summaries; all work is in
activities. Functions own every Job transition after the API's creation.

| Step (Job `completed_steps`) | Activities | Result |
|---|---|---|
| `template_parsing` | `processing_start_activity` | Checks the handoff (current job, prepared package), rejects unusable templates, parses the others, marks the Job `running` |
| `indexing` | `index_activity` per source file | `package-chunks` entries (deterministic chunk ids) |
| `summary` | `summary_activity` | `TenderSummary` and draft deviations (COM-01), stored once per package |
| `field_extraction` | `extract_group_activity` per template field group | Verified-quote values (EXT-01), stored per group |
| `catalog_suggestions` | `suggest_activity` per template | Merged extraction values plus verified catalog suggestions (SUG-02) |
| `form_answering` | `answer_activity` per template | One sourced answer per slot (RSP-01); profile loaded from Blob with managed identity |
| `writing` | `write_template_activity` per template, `write_report_activity` | Filled templates and the summary/risk report |

Each step ends in `processing_record_activity` (the only fan-in writer of the Job), and
`processing_complete_activity` marks the Job `succeeded`. Any exception after the Durable retries
(3 attempts at a fixed 5 s interval: the Python SDK does not serialise a backoff coefficient) reaches `processing_failure_activity`, which
marks the Job `failed` with a readable step-level message (never content).

**Outputs** are written under the layout the download API already serves,
`outputs/<kind>/<package_id>/<name>`: XLSX templates as `filled_template` (`<name> - filled.xlsx`),
DOCX forms as `draft_answers` (`<name> - draft answers.docx`; this split by format is an
assumption, both are filled forms in their original format), and `summary_report`
(`Tender summary and risk report.docx`). Provenance and the `Sources & Issues` sheet or appendix
come from the writers. The API serves outputs only for a `succeeded` run. Intermediate results live
under `outputs/processing/<package_id>/` (not served; removed with the package by the retention
cleanup, which deletes every top-level prefix for the package).

**Replay safety.**
- A model-calling activity first looks for its stored result (deterministic path) and returns it,
  so a replay or duplicate delivery makes no second model call and cannot change a stored answer.
- `index_file` writes deterministic chunk ids and deletes stale ones, so re-running never
  duplicates index entries; outputs have deterministic names and are overwritten, never added.
- Only sequential activities change the Job (no concurrent read-modify-write); the Job's token
  usage and cost are recomputed from the per-step records, so a repeated record never counts twice.
- A queue redelivery or a finished or superseded Job is a no-op (`start` returns `stop`).
- **Retry** (a new Job for the same package, carrying recorded progress) finds the earlier
  attempt's step records and skips `indexing`, `summary`, `field_extraction`,
  `catalog_suggestions` and `form_answering`; `template_parsing` and `writing` are cheap and
  deterministic and always run again. Roles are locked once processing starts, so inputs cannot
  differ between attempts.

**Accounting and tracing.** Each step's usage is recorded per deployment and prompt
(`field_extraction:1`, `tender_summary:1`, `catalog_suggestion:1`, `form_answering:1`, embeddings)
with a `cost_estimate` from `model_prices` in `src/shared/config.py` (unknown deployment price gives
`null`). `timings` hold cumulative worker seconds per step (parallel activities add up; not
wall-clock). Logs carry IDs, counts, durations, tokens and cost only; activities raise a fixed
message and never chain the original exception, so document text cannot reach logs or Durable
history.

**Configuration.** No new endpoints: the worker needs the preparation settings plus
`TRA_SEARCH_ENDPOINT` (already set by the template). The templates now pass the reasoning and
embeddings deployment names (`TRA_REASONING_DEPLOYMENT`, `TRA_EMBEDDINGS_DEPLOYMENT`) from
`infra/model-deployments.json` next to the classifier name, so non-default names work.
`TRA_PROFILE_BLOB` (optional) locates the Manufacturer profile; without it profile fields are `[TBD]`
and `manufacturer_decision`. The worker identity already holds Search index data contributor, Cosmos
item and Blob contributor roles; no new resource or role.

**Guards.** The activities that read or write refuse a package whose deletion was requested, and
re-read the package's `processing_job_id` for a short bounded time (4 reads, 2 s apart) before
failing, so a lagging Cosmos read marks the Job failed visibly instead of ending the instance with
the Job still queued. Recording or failing a Job uses Cosmos/Blob only (no Search or Foundry
client), so a misconfigured endpoint cannot leave a Job stuck. A duplicate whose first copy was
marked as a template keeps the first copy's content as the source (decided by role assignment).
Answers for XLSX line-item slots the parsed template does not expose are not written; they are
listed in `Sources & Issues` (issue column). Drafted deviations and clarifications, including those
that fit no form row, and notes about the filled forms are listed in the summary report.
`index_activity` stores its result per file, so a replay does not embed the chunks again.

### Known limitations (ORC-01)
- Cancellation, partial-output cleanup and host-interruption handling are described in the next
  section (ORC-04); the limits that remain are listed there.
- **Unsupported marked formats fail the Job** with a clear message (only XLSX and DOCX forms are
  filled; PDF form filling is backlog). The API already refuses such roles, so this guards against
  a stale or hand-edited package.
- The `draft_answers` / `filled_template` split by format is an assumption (see above).
- Incomplete extraction (`complete: false`) is reported by preparation (`incomplete_extraction`)
  and not repeated by this pipeline; indexing still includes what was extracted.
- Token totals are the usage of stored results: a model call interrupted before its result was
  stored is repeated and only the repeat is counted. When a step fails after some of its parallel
  activities stored results, the failed Job shows only recorded steps' usage; the retry's recorded
  step includes the stored results. This is not a billing ledger.
- **Fixed-interval retries.** Retries use a fixed 5 s interval, not exponential backoff; the Durable
  Python SDK serialises only the first interval and the attempt count. This also applies to the
  preparation orchestrator's `RetryOptions`.
- **Multi-table XLSX.** Fields are asked for every line item of every table (a cross product), so a
  template with several line-item tables spends model calls on combinations that do not exist; their
  answers are reported as unwritable in `Sources & Issues`. Items repeated across tables are
  table-qualified (`Sheet!A1:D1:X-1`); extraction verifies the source identifier (`X-1`) while the
  slot keeps the qualified key.
- **Template-parsing timing.** `template_parsing` is recorded only on the Job (not as a step
  record), so a later activity that reads a stale Cosmos snapshot could overwrite it; the final
  completeness check would then fail the run, which a retry recovers.
- **Prompt provenance labels.** Token usage names the prompt as `tender_summary:<version>` for both
  summary prompts (`tender_extraction`, `tender_risks`), which are merged per version.
- **Search query visibility.** Indexed chunks become searchable near-real-time; the pipeline does
  not wait for or verify visibility before the summary and extraction retrieve (a bounded
  readiness barrier is not implemented). A step that retrieved too little is not detected.
- Racing deletion: a deletion request is refused at the start of every activity, but an activity
  already running can still publish after the cleanup's final sweep; coordinating that is not
  implemented.
- Nothing here has run against Azure. The starter stays disabled until an authorised human enables
  it (see below); the activities were tested only with fakes and synthetic fixtures.

### Runnable ORC-01 acceptance

`tests/integration/test_pipeline_live.py` is an opt-in, human-run acceptance for an approved
**public dev** environment. It never deploys code, changes settings or permissions, injects queue
messages or enables the starter; default `pytest` runs deselect it and it is skipped unless
`ORC01_LIVE=1` and `ORC01_ENVIRONMENT=dev`. It uploads only an in-memory archive assembled from the
repository's synthetic fixtures and does not accept a package path. **Agents must not run it.**

Before opting in:

1. Review the deployed web and worker revisions (both must contain ORC-01 and WEB-03), endpoints,
   identities and RBAC. Deployment is a separate, explicitly approved step (the manual main-only
   workflow); this document is not deployment approval.
2. Confirm the worker indexes `package_job_starter`, `preparation_orchestrator`,
   `processing_orchestrator`, `processing_start_activity`, `index_activity`, `summary_activity`,
   `extract_group_activity`, `suggest_activity`, `answer_activity`, `write_template_activity`,
   `write_report_activity`, `processing_record_activity`, `processing_complete_activity` and
   `processing_failure_activity`.
3. The `catalog-chunks` index must exist (catalog ingestion, `python -m src.suggestions.catalog`, with
   synthetic catalog files); an empty catalog is fine. The model deployments must be reachable by the
   worker identity (INF-06 smoke tests). Optionally place a synthetic Manufacturer profile in the
   `config` container and set `TRA_PROFILE_BLOB`.
4. An authorised human reviews pending `package-jobs` messages, then enables the starter
   (`AzureWebJobs.package_job_starter.Disabled=false`) and restores the approved state after the run.
5. Sign in with Azure CLI as a test user in the API's allowed group (same token requirements as the
   [ORC-03 acceptance](#runnable-orc-03-api-acceptance)).

```powershell
az login --tenant <approved-tenant-id>
$env:ORC01_ENVIRONMENT = 'dev'
$env:ORC01_API_URL = 'https://<approved-dev-api-host>'
$env:ORC01_API_SCOPE = 'api://<api-application-id>/.default'
$env:ORC01_LIVE = '1'
try {
  python -m pytest tests\integration\test_pipeline_live.py -m integration -q --tb=short -o junit_family=xunit1 --junitxml="$env:TEMP\orc01-acceptance.xml"
} finally {
  Remove-Item Env:ORC01_LIVE
}
```

The run uploads the synthetic ZIP, waits for preparation, marks `form.docx` and `quote.xlsx` as
templates, starts processing, reconnects, and waits (20 minutes) for `succeeded`. It then checks the
Job record (all seven steps, a timing per step, token usage, a cost estimate, 100%, no errors), that
exactly three outputs exist (`filled_template`, `draft_answers`, `summary_report`) and open, that
every `extracted` row of the workbook's `Sources & Issues` sheet has a verified quote, source and
location, and that a second start returns 409 and adds no output. JUnit evidence holds package and
job IDs and counts only. `cost_estimate` is required, so the deployment names must have prices in
`model_prices`.

**Not covered by this suite** (verify separately, never faked): live model accuracy; replay after
a killed worker or a duplicate queue delivery (offline tests cover the activities; to check
live, an operator with queue and Search access can re-send the job's message with the usual tools and
compare `package-chunks` counts for the package filter before and after, and the output listing);
the ORC-04 checks below; private-network operation. Each run leaves one synthetic package, which the
test deletes through the API (asynchronous; see [retention cleanup](#retention-cleanup-ret-01)).

## Retry, cancellation and interruption (ORC-04)

Functions own every Job transition; the web identity can only record requests (see
[`src/webapp/README.md`](../../../src/webapp/README.md)). Nothing here adds a setting, a resource or a role
(the worker already holds Blob Data Contributor on `outputs`).

**Queue delivery and duplicate starts.** `package_job_starter` starts `processing_orchestrator` with
`instance_id = job_id`, after checking the instance state. Two deliveries that pass the check
together are safe: the second `start_new` is rejected by the host, the starter re-reads the
state, sees the instance and acknowledges (a rejection while no instance exists still fails the
delivery for the normal queue retry). A message for a Job that a retry has since replaced and that
is already finished is acknowledged and dropped; a message that matches no pointer and whose Job
is not finished is retried, because the package read may lag the API's pointer update. The web
app's Start and Retry re-send the same Job (never a second one) after a failed enqueue.

**Cancellation.** Cancel is a request recorded by the API on the package
(`processing_cancel_requested_at`, for the current Job). It is honoured at **step boundaries**:
`processing_start_activity` (before any work), every `processing_record_activity` (the end of each
step) and `processing_complete_activity` (a request that arrived after the last step still wins,
because the Job has not succeeded yet). At a boundary the Job's partial outputs are deleted and
then the Job is saved as `cancelled` with `cancel_requested: true`; the record activity returns
`false` and the orchestration ends. Nothing is terminated mid-step: the step in progress finishes
(its model calls are paid for and its stored results are kept). Cleanup runs **before** the state
change, so a failure while deleting leaves the Job unfinished and Durable retries the activity; a
replay of a cancelled Job changes nothing. A retry moves the package pointer and clears the
request, so an old request never stops a new attempt.

**Partial outputs.** Only the downloadable files (`filled_template`, `draft_answers`,
`summary_report` under `<kind>/<package_id>/`) are deleted, on cancellation and, best effort, when
a Job is marked `failed` by the package's current run. Both cleanups run while the Job is still
active, before it is saved as finished, because the API accepts Retry only for a finished Job. Stored step results under
`outputs/processing/<package_id>/` and index entries are kept so a retry resumes; retention
removes them with the package. The API serves outputs only for a `succeeded` latest Job anyway.

**Retry.** The API creates the next attempt as a new Job (new id, `attempt + 1`, recorded
progress carried over) and enqueues it. The new orchestration reads the package-scoped step
records and skips `indexing`, `summary`, `field_extraction`, `catalog_suggestions` and
`form_answering`; model-calling activities also return their stored results, so a step interrupted
midway only repeats the calls whose results were not stored. `writing` always runs again.

**Host interruption.** Durable replays the orchestrator and re-runs any activity whose result was
not delivered. Every activity is idempotent (stored results, deterministic chunk ids and output
names), the Job only moves forward (a finished Job is never changed by a late save, including
`cancelled`), and `processing_record_activity` writes nothing for a finished Job. Offline tests
interrupt the host after each kind of activity and check that the replay reaches the same Job,
outputs, index entries and model-call count as an uninterrupted run.

**Human-run checks (not run by agents).** In an approved environment with the starter enabled and
synthetic data: (1) start a run, request Cancel while a step runs, and confirm the Job ends
`cancelled` at the next step, `GET .../outputs` is empty and the output container holds no
`<kind>/<package_id>/` blobs; (2) Retry it and confirm the new Job skips the recorded steps (no
new `package-chunks` entries, the run succeeds); (3) re-send the queue message for a running and a
finished Job and confirm no second orchestration instance or output appears; (4) restart the
Functions host during a run and confirm the same Job finishes without duplicates.

### Known limitations (ORC-04)
- **Cancel latency.** A request is honoured only at the next step boundary, so a long step (for
  example a slow summary) finishes first. There is no mid-step abort and the instance is not
  terminated. A request that reaches the package after the final boundary of a succeeded Job is
  ignored (the API answers 409 for a finished Job).
- **Narrow race windows remain.** A cancel recorded between the Job read and the save at a boundary
  is honoured at the next boundary or not at all if that was the last one; a lagging package read
  can delay the same way. When a step fails while parallel siblings are still running, a late
  sibling can write an output after the failure cleanup (it is not served, and a retry overwrites
  it).
- **A Job can stay `queued`** if its orchestration instance ended without running the start
  activity (a host-level failure before it). Re-sending the message is a no-op because the
  instance exists, and the API's Retry only accepts failed or cancelled Jobs. This is not detected
  automatically (demo scope); an operator must purge the instance.
- A model call interrupted before its result was stored is repeated (see ORC-01 token accounting).
- Cleanup of a failed Job is best effort; a failed cleanup is logged and never hides the failure.
- Nothing here has run against Azure; see the human-run checks above.

## Content-filter rejections (ORC-05)

A model request whose prompt the service content filter rejects (HTTP 400, error code
`content_filter`; the OpenAI SDK's `BadRequestError`) no longer fails the Job. Every
model-calling step goes through one shared mechanism, `src/shared/content_filter.py`
(`call_excluding`):

1. The request is sent with all its passages (retrieved chunks, catalog chunks or summary items).
2. On a rejection, the instructions alone are checked once with no passages. If they are
   rejected too, nothing can be excluded and the step fails as before.
3. Otherwise the passages are halved and each half retried, recursively, until a passage rejected
   on its own is **excluded**. At most `TRA_CONTENT_FILTER_MAX_CALLS` (default 40) requests are
   made per step call; beyond that the step fails.

An excluded passage is never sent again in that analysis and no value, quote or citation may come
from it; a finding that cites it is dropped. Results from the remaining passages keep their normal
code verification. Exclusions are reported, never silently dropped:

- **Job record:** `Job.issues` gets one `passage_excluded` issue per passage (document, location,
  and which step lost it); fields that may have depended on it stay `not_specified` with a note.
  The issues are rebuilt from the stored step records, so a retry keeps them.
- **Report:** the same sentences appear under *Completeness notes* in the tender summary and
  risk report.
- **Scanned pages:** a page whose vision transcription is rejected is excluded from the extracted
  text (extraction issue `page_excluded`, shown as a package preparation issue).
- **Logs** carry counts, `error_code` and `http_status` only. The pipeline writes the rejected text
  nowhere new; it remains only in the package's own files and their derived copies (the extracted
  text and the search index entries), which retention removes with the package.

The content filter and guardrail policy are not changed.

### Known limitations (ORC-05)
- The excluded unit is the retrieved passage (an indexed chunk, up to about 2000 characters), so
  other text in the same chunk is excluded with it. Nothing else in the package is affected.
- Only prompt rejections (HTTP 400) are handled. A completion cut short by the output filter
  (`finish_reason == "content_filter"`) is not, and neither is the web app's chat answer (it is not
  a pipeline step).
- Field extraction and catalog suggestion run per field group in parallel activities that do not
  share what they learn, so each group that retrieves an excluded passage repeats the split
  (bounded by the call budget). The summary shares it across its groups.
- Splitting can change what the model sees together: a fact stated across a rejected and an
  accepted passage may be missed (it is then `not_specified`, never guessed). If only a
  *combination* of passages is rejected while each half is accepted, the halves are analysed
  separately and nothing is excluded.
- Exclusion is decided per step: a passage the summary excluded may be accepted by the extraction
  prompt (a different request) and then used there with its normal quote verification. Within one
  step nothing derived from an excluded passage is kept.
- A `not_specified` field that might have depended on an excluded passage can still be filled
  later by a catalog suggestion or the Manufacturer profile; those keep their own `suggested` /
  `profile` status and reference, never `extracted`.
- The vision transcription has no separate check that its fixed instructions are accepted; if they
  were rejected, every scanned page would be reported as excluded.
- Exclusions are listed in the Job record and the report; the web UI does not render
  `Job.issues` yet, and the filled templates' own `Sources & Issues` sheet does not list them.
- Verified with fakes that raise the SDK's error shape only; not run against Azure.

### Human-run check (ORC-05, `dev`, synthetic data)
Upload `tests/fixtures/package_a_xlsx_quote` including `general_notes.docx` (paragraph 3 is a
planted injection line), assign the XLSX template and run processing. Expect the Job to
`succeed` with all outputs, `GET .../jobs/<job_id>` to list `passage_excluded` issues naming
`general_notes` and its location, and the same lines under *Completeness notes* in the report.
Logs show `content_filter.rejected` / `content_filter.passages_excluded` with counts only.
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
