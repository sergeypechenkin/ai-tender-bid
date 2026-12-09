# INF-04 worker host

**Code and offline checks only; not deployed or live-accepted.** Issue #9 is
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
starter and URL-fetch activity are replaced by an ID-only queue and pure synthetic
hello. Python 3.12 and FC1 are retained; `maximumInstanceCount` explicitly retains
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

## Synthetic scaffold boundaries

The queue starter is **disabled by default** using the standard
`AzureWebJobs.package_job_starter.Disabled=true` setting. Infrastructure
reapplication restores that safe default. Do not enable it with real queued jobs.

When explicitly enabled for a separately approved human acceptance window:

1. `package_job_starter` reads a shared `JobMessage` with only `package_id` and
   `job_id` (an optional shared schema version is accepted). IDs are constrained
   to 1-100 ASCII letters/digits/underscore/hyphen, starting with a letter/digit.
2. It queries Durable state and starts `infra_hello_orchestrator` using
   `instance_id=job_id` only if `runtime_status` is absent. The Python SDK returns
   a status object even for a missing instance. Existing instances in **any**
   state, including completed/failed/terminated, are not restarted.
3. One deterministic orchestrator calls `infra_hello_activity` once. The pure,
   idempotent activity returns IDs and `status=synthetic_hello`. It does not read
   a tender, mutate a Cosmos Job, mark production processing successful or
   produce outputs. Production activity completion records belong to ORC-01.

The state check is not an atomic exactly-once claim. Concurrent deliveries can
race; this pure activity has no external side effects. Durable IDs and the state
check provide ordinary redelivery protection while history exists, not a
persistent production idempotency ledger after history purging.

Malformed input fails with a fixed, content-free exception before Durable I/O;
service failures propagate for normal queue retry/poison handling. Queue retry
limits/concurrency are platform defaults. ORC-01 pipeline, ORC-04 retry/cancel
and retention/history cleanup remain separate work.

Safe application logs use the existing shared logger/exporter. Host function,
worker and Durable logging, input/output tracing, automatic dependencies and
distributed tracing are disabled to avoid bypassing that policy. Resource
diagnostics collect metrics, not document/HTTP request logs. Durable history
contains only validated IDs and a small synthetic status.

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
metadata and the upstream license notice at its root, plus only worker/shared Python source. It excludes
profiles, fixtures, document data, infrastructure, local settings and `.azure`.
`requirements.txt` installs the packaged project during a **Linux remote build**;
do not upload locally built Windows dependencies. Unit tests import the packaged
app in a separate process and check the actual three indexed function bindings.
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

## Human hello acceptance (not run by agents or CI)

Only after explicit deployment **and acceptance** approval, with the synthetic
package queue empty, a human operator with separately authorized existing
permissions may temporarily enable the starter:

```powershell
$worker = '<WORKER_APP_NAME from deployed outputs>'
az functionapp config appsettings set --resource-group rg-tender-dev --name $worker `
  --settings 'AzureWebJobs.package_job_starter.Disabled=false' --output none
```

Set `TRA_STORAGE_QUEUE_ENDPOINT` to the **tender/source** account queue endpoint.
Using developer Entra credentials with existing message-sender access, enqueue
one synthetic message from the repository root:

```powershell
@'
import asyncio
from src.shared.clients import get_credential, queue_service_client
from src.shared.config import Settings

async def main():
    settings = Settings()
    async with get_credential(settings) as credential:
        async with queue_service_client(settings, credential) as service:
            queue = service.get_queue_client(settings.job_queue)
            await queue.send_message(
                '{"package_id":"synthetic-package","job_id":"synthetic-hello-001"}'
            )

asyncio.run(main())
'@ | python -
```

An operator with separately authorized DTS read access then checks task hub
`worker` in the DTS dashboard: instance `synthetic-hello-001` must be `Completed`
with output `{"package_id":"synthetic-package","job_id":"synthetic-hello-001","status":"synthetic_hello"}`.
Send the same message again; verify the existing execution is not replaced.
Use a new job ID for a deliberately new run. Disable the starter immediately
after the check with the same command using `Disabled=true`. These templates
do not grant dashboard or message-sender roles to a human.

This check proves only the synthetic host/queue/DTS path. Flex provisioning
does **not** provide an SSH/exec shell for the standalone Foundry/Search CLI
scripts or bind them automatically to the worker MI. No remote execution
endpoint or additional acceptance functions exist. Separately approved and
implemented MI-bound Foundry/data acceptance entry points are still needed;
the Foundry ARM/inference credential separation, Search schema bootstrap
identity/role and web-versus-worker negative tests remain outside this slice.
Never attach the web identity to the worker as a workaround. Keep #5 and #6 open.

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
