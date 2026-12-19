# Runbook

How to deploy, operate and accept the single shared `dev` environment. Placeholders in angle brackets (`<...>`) are environment identifiers: take them from the Azure portal or deployment outputs, never commit them. Use synthetic data only.

## 1. Topology

```
Users (Entra ID, one security group)
   |  public HTTPS (Entra-protected)
App Service (FastAPI + React)  --enqueue-->  Storage Queue package-jobs
   |  VNet egress                                   |
   v                                                v
Private endpoints (public access disabled):     Function App (Durable Functions, worker)
Storage, Cosmos DB, AI Search, Key Vault,       VNet egress, private endpoint, public access disabled
Document Intelligence, Foundry, Durable Task Scheduler
```

- There is **one shared environment** (`dev`, resource group `rg-tender-dev`, `swedencentral`) for development and demonstrations. Do not create a second one without separate approval.
- Web ingress is public and protected by Entra ID and one allowed security group. Every backend (Storage, Key Vault, Cosmos DB, AI Search, Document Intelligence, Foundry, Durable Task Scheduler) and the worker Function App use private endpoints and private DNS with public network access disabled. Access is Entra ID and RBAC only; no keys, connection strings with secrets or SAS tokens.
- **Reaching the backends.** Private services are only reachable from the VNet or from a machine on a **peered network** whose DNS forwards the `privatelink` zones to Azure. The peering and the DNS-zone links to the VNet of that DNS server are a human step with network rights, not managed by the pipeline (template parameters `peerVirtualNetworkId` and `dnsLinkedVirtualNetworks`, or `az network vnet peering create` / `az network private-dns link vnet create`); the remote peering side and the DNS forwarding are managed outside this repository; verify both peerings show `Connected`, there is no address-space overlap, and a private FQDN resolves to a private IP (`Resolve-DnsName <storage-account>.blob.core.windows.net`). CI and GitHub-hosted runners have no private path, so they only build Bicep and run what-if/deploy through ARM.
- Data-plane work (publishing worker code, catalog ingestion, model validation, index bootstrap, live acceptance) is run by a human from a peered machine with their own Entra identity.

**Not yet delivered:** deployment-on-merge (INF-05). The Entra app registrations, security group and `Catalog.Admin` role are created by hand ([section 5](#5-web-app-entra-sign-in-and-publish)). Retry and cancellation (ORC-04) are implemented and tested offline only.

## 2. Access you need

| Task | Identity and role |
|---|---|
| Dispatch infrastructure workflows | Repository write access; the `azure-dev` GitHub environment holds the deployment identity (Contributor on `rg-tender-dev`, see [deployment access](../infra/bootstrap/README.md)) |
| Publish worker code | Machine on the peered network; your or the machine's Entra identity needs **Website Contributor** on the worker Function App |
| Model validation | **Reader** on the subscription and **Cognitive Services OpenAI User** on the Foundry account |
| Catalog refresh | Storage Blob Data Contributor on the `catalog` container, Search Index Data Contributor on the Search service, Cognitive Services User on Document Intelligence, Cognitive Services OpenAI User on Foundry |
| Manufacturer profile blob | Storage Blob Data Contributor on the `config` container; Website Contributor on the worker to set the blob name |
| Search index bootstrap | A user-assigned managed identity with Search Service Contributor, run on a host where it is attached |

Roles are assigned by an administrator; workloads never get human roles, and humans never get keys.

## 3. Deploy `dev` infrastructure

Infrastructure is deployed only through `.github/workflows/deploy-dev.yml` (manual, `main` only, environment `azure-dev`, OIDC; serialized). It deploys `infra/platform.bicep` into the existing `rg-tender-dev` with `networkMode=private` and `keyVaultSoftDeleteDays=30`; the workflow itself fixes those, so `dev` can never fall back to public access.

One-time setup (administrator):
1. Bootstrap the deployment identity and `azure-dev` environment: [deployment access](../infra/bootstrap/README.md).
2. The peering to the peer VNet and the DNS-zone links to the VNet hosting the peer's DNS server already exist and are not managed by the pipeline (it has no rights outside `rg-tender-dev`); a human with network rights creates or changes them ([topology](#1-topology)). Incremental pipeline deployments leave them untouched. If you deploy `infra/platform.bicep` directly, pass `peerVirtualNetworkId` and `dnsLinkedVirtualNetworks` again so the template and Azure agree.

Each deployment:
1. Compile locally: `az bicep build --file infra\main.bicep --stdout > $null` (also `infra\platform.bicep`; CI does this).
2. Dispatch **Deploy dev infrastructure** with `operation=plan`, `scope=platform`, the open issue number and a content-free cost review. Review the `deployment-plan` artifact (what-if).
3. Dispatch it again with `operation=deploy`, the same issue and cost review, and the successful `plan_run` ID. The plan must come from the same `main` commit; a new commit needs a new plan.
4. Deployments are incremental. **Re-apply out-of-band app settings** (profile blob name, starter enabled state) afterwards: the template owns the worker's app settings and resets them, including the safe default `AzureWebJobs.package_job_starter.Disabled=true`.
5. Publish the worker code ([section 4](#4-publish-worker-code)).

Not used any more: `scope=worker` (rejected), `.github/workflows/deploy-worker.yml` (a GitHub-hosted runner cannot reach the private worker), `deploy-private-dev.yml`, `main.mixed.bicepparam` and `devPrivateBackends` (an earlier mixed public/private design for a fresh resource group). `infra/main.bicep` (subscription scope) is only the administrator entry point.

Facts to keep in mind:
- **Key Vault** has purge protection (irreversible) and 30-day soft delete (immutable after creation, hence the pinned parameter). A deleted vault keeps its name reserved for 30 days.
- **Search resource logs are intentionally not enabled**: the only category records query text, which can contain tender content. Only metrics are exported. The audit policy asking for Search resource logs therefore stays unmet unless someone approves an exemption.
- Private endpoint approvals, DNS and RBAC are verified by humans, not CI ([data services live checks](../infra/modules/data/README.md#live-validation-human-or-deployed-environment)).

## 4. Publish worker code

Worker code is published from a machine on the peered network, because the Function App (including its SCM endpoint `<app>.scm.azurewebsites.net`) has no public access. SCM and FTP basic publishing are disabled: there is no publish profile, key or SAS; authentication is Entra ID.

```powershell
python tools\package_worker.py --output "$env:TEMP\worker.zip"          # allow-listed source; Linux remote build installs dependencies
az login                                                                  # or: az login --identity (machine with a managed identity)
$app = az functionapp list --resource-group rg-tender-dev --query "[?starts_with(name,'func-worker-')].name | [0]" --output tsv
az functionapp deployment source config-zip --resource-group rg-tender-dev --name $app `
  --src "$env:TEMP\worker.zip" --build-remote true
az functionapp function list --resource-group rg-tender-dev --name $app --query "[].name" --output tsv
```

- The signed-in identity needs **Website Contributor** on the app. Do not build the ZIP's dependencies on Windows; always use `--build-remote true`.
- Check that the function list contains the starter, both orchestrators (`preparation_orchestrator`, `processing_orchestrator`), their activities and `package_cleanup`. An empty list is a failed deployment even if the app is `Running`.
- The queue starter stays **disabled** by default (`AzureWebJobs.package_job_starter.Disabled=true`) so synthetic or stale messages are not consumed. A human enables it only for an acceptance run ([section 7](#7-end-to-end-acceptance-run-human-run)). `package_cleanup` is enabled by default.
- Details of the worker (resources, identities, RBAC, pipeline): [worker runbook](../infra/modules/worker/README.md).
- **Publish the web app and the worker together whenever a shared schema changes** (`src/shared/schemas.py`, for example a new `Job` field). Both read and write the same Cosmos `Job` and `Package` items. A web app that is older than the worker rejected the worker's new `issues` field in the last live run, and a worker that is older than the web app can reject what the web app writes: in the stage-progress release (UX-01) an older worker's strict `Job` model rejected the web app's new `stages` field, `normalise_activity` failed, so did the failure handler, and the package stayed "Preparing" for an hour. Since UX-01 both sides load a `Job` with `Job.from_document`, which ignores unknown fields and unreadable stage data, and every new field is optional with a default. That only softens a short mismatch for builds that already contain `Job.from_document`. **A web app published before UX-01 validates Jobs strictly**, so for this change (and any other that adds `Job` fields) do not publish the worker first and leave the web app behind: keep the queue starter disabled and no run in progress (a Job the new worker has written makes status requests fail on the old web app), publish the worker ([section 4](#4-publish-worker-code)) and the web app ([section 5](#5-web-app-entra-sign-in-and-publish)) in the same sitting, check that a job status loads on the page, and only then enable the starter again. Until the web app is published, the page shows the plain step list instead of the live stages.
- **Check that both ZIPs carry the schema you mean to publish** (from the repository root, after building each ZIP from the same commit and before publishing either). Every line must end in `OK`; `MISMATCH` means that ZIP was built from other sources:

  ```powershell
  python tools\package_web.py --output "$env:TEMP\web.zip"   # needs the built frontend, see the web app runbook
  python -c "import hashlib,pathlib,sys,zipfile; h=lambda b: hashlib.sha256(b).hexdigest(); [print(a, 'OK' if all(h(zipfile.ZipFile(a).read(f.as_posix()))==h(f.read_bytes()) for f in pathlib.Path('src/shared').glob('*.py')) else 'MISMATCH') for a in sys.argv[1:]]" "$env:TEMP\worker.zip" "$env:TEMP\web.zip"
  ```

  This compares `src/shared/*.py` (the schemas and the failure handling both sides share) in each ZIP with the working tree. It cannot show what is already deployed: after publishing, check that a job status loads on the page and that the function list is complete.
- **Drain in-flight processing runs before publishing a worker that changes the `writing` activity sequence (answer coverage).** Durable orchestrations replay their history against the new code, and the `writing` step now runs `write_template_activity` for every template first and then `write_report_activity` (one fan-out followed by one call, instead of one parallel fan-out). A processing orchestration that is mid-`writing` (or later) when the new worker starts can fail replay with a non-determinism error. Before publishing: agree a maintenance window with the people who use the app, pause new starts and retries (no new package submissions or **Retry** clicks), and leave the queue starter enabled so existing work can drain. Then verify that no Job is queued or running and that no `processing_orchestrator` instance is `Pending` or `Running` in the Durable Task Scheduler, and only then publish. If intake cannot be paused safely, postpone publishing; do not disable the starter for this. A run that is stuck or abandoned is retried with **Retry** (new Job ID, completed steps skipped). The report also reads the per-template `coverage.json` written by the template step, so a run started on the old worker cannot be finished by the new one.
- **A failed run always ends `failed` (ORC-06).** If a stored `Job` or package does not validate against the worker's models (version drift), `preparation_failure_activity` and `processing_failure_activity` fall back to a raw update of only the fields they own (Job `status`, `errors`, `finished_at`; package `preparation_status`) and keep every other stored field. If Cosmos itself is unavailable, the activity raises `FailureNotRecorded`, and the orchestration retries it after waits of 10, 30, 90 and 270 seconds (about 7 minutes) before it ends failed; the logs then show `failure.not_recorded` with `error_type`, `error_code` and `http_status` (IDs only, never content), and `worker.failure_not_recorded` for the orchestration.
- **How a stuck run looks and how to retry it.** The page computes it when it reads the Job, from the time the Job was last written (Cosmos `_ts`; there is no background job). A queued or running Job, or the Job of a package in `requested` preparation, that has not been written for `TRA_STUCK_JOB_MINUTES` (default 15, set in `src/shared/config.py`; the worker does not read it, so it is not a Bicep parameter) shows "No progress for N minutes. This may be a stuck run; you can retry." with **Retry** (processing) or **Retry preparation request** (preparation) enabled. Retry creates a new attempt under a new Job ID, so it also works when the old orchestration already ended; completed steps are skipped, unless they were recorded before the current evidence rules: `EVIDENCE_POLICY_VERSION` (`src/functions/processing.py`) is stored in `processing/<package_id>/policy.json`, and when it differs the retry discards the summary, field-extraction, suggestion and answer results and the stored templates (indexing is kept) and recomputes them. Bump it whenever the evidence or party rules change. A step that runs longer than the threshold without writing progress (for example one very large OCR file) is shown the same way; retrying it abandons that run, so check the Durable instance (`<job id>`) before retrying a run you expect to be slow, or raise the default.

## 5. Web app: Entra sign-in and publish

The web app is deployed with the platform template (INF-07): a Basic B1 App Service plan and one web app in the same private environment, with public ingress, Entra ID enforced in the app (not Easy Auth), VNet-integrated egress to the private backends, and the `web` managed identity. SCM and FTP basic authentication are off, so a human publishes it with Entra (Website Contributor on the app). `deploy-dev.yml` passes the `azure-dev` variables `TRA_ENTRA_AUDIENCE` (API app client ID) and `TRA_ALLOWED_GROUP_ID` (group object ID); keep them set, because every deployment rewrites the app settings.

The Entra app registrations, the allowed security group, the `Catalog.Admin` role, the frontend build, packaging (`tools/package_web.py`), the publish command and the web acceptance checks are in the [web app runbook](../infra/modules/web/README.md); they are not repeated here. Settings and the grants of the `web` identity are listed there and in the [data module](../infra/modules/data/README.md#workload-roles-all-identity-based).

## 6. Mocked local development vs Azure integration

**Local, mocked (no Azure, no keys; what CI runs).** From the repo root in PowerShell (Python 3.12):
```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
ruff check .; ruff format --check .; mypy; pytest
python -m src.shared.schema_export --check
cd src\webapp\frontend; npm ci; npm run typecheck; npm test; npm run build
```
`pytest tests/eval` is the offline evaluation (scripted fakes, synthetic fixtures). The frontend with `VITE_API_MODE=mock` (`npm run dev`) needs no backend or sign-in and shows synthetic data only. `VITE_API_MODE=live` with `VITE_MOCK_PENDING=false` talks to a real API and shows real runs, outputs and chat.

**Azure integration (human-run, synthetic data only, never in CI or by agents).** Tests are marked `integration`, skipped by default and gated by an environment variable. Run them from a peered machine with your Entra identity (`az login`):

| Check | Gate | What it proves |
|---|---|---|
| `tests/integration/test_data_services_live.py` | `DATA_LIVE_ENDPOINTS=1` | Package isolation and negative RBAC |
| `tests/integration/test_preparation_live.py` | `ORC03_LIVE=1` | Upload, preparation and role assignment through the API |
| `tests/integration/test_pipeline_live.py` | `ORC01_LIVE=1`, `ORC01_ENVIRONMENT=dev` | Full processing run, outputs, job record |
| `tests/integration/test_processing_live.py` | `WEB03_LIVE=1` | Job/output API behaviour and timing |
| `tests/integration/test_chat_live.py` | `CHAT_LIVE=1` | Chat citations, isolation, declining |
| `tests/integration/test_catalog_live.py` | `CATALOG_LIVE=1` | Catalog re-ingestion is a no-op |
| `tests/integration/test_retention_live.py` | `RETENTION_LIVE=1` | Cleanup (deletes every due package: dev only) |
| `python -m tests.eval.live` | see [evaluation](evaluation.md) | Live model quality |

Run each with `python -m pytest <file> -m integration`; required settings are in the module docstring. Record results with identifiers and counts only.

## 7. End-to-end acceptance run (human-run)

Goal: one synthetic package goes from upload to downloadable outputs in `dev`. It needs the web app published and the Entra setup of [section 5](#5-web-app-entra-sign-in-and-publish). Never use real tender data, and never attach the web identity to the worker or grant yourself data roles to work around a gap.

Preconditions (check, do not assume):
1. The latest `main` is deployed (infrastructure plan reviewed, [section 3](#3-deploy-dev-infrastructure)) and the worker published ([section 4](#4-publish-worker-code)).
2. The Search indexes `package-chunks` and `catalog-chunks` exist. If not: `python -m tools.search_bootstrap.bootstrap --endpoint https://<search-service>.search.windows.net --managed-identity-client-id <client-id>` on a peered host where that identity is attached.
3. Model deployments are validated ([section 10](#10-change-model-deployments)) and every deployment name has an entry in `model_prices`.
4. A synthetic catalog is ingested ([section 9](#9-catalog-refresh)); an empty catalog is also valid.
5. Optionally a synthetic Manufacturer profile is configured ([section 8](#8-manufacturer-profile-out-of-band)); without it profile fields are `[TBD]` and `manufacturer_decision`.

Run:
1. A human reviews pending `package-jobs` messages, then enables the starter: `az functionapp config appsettings set --resource-group rg-tender-dev --name $app --settings AzureWebJobs.package_job_starter.Disabled=false`.
2. Either run the automated check (needs `az login` as a user in the allowed group):
   ```powershell
   $env:ORC01_ENVIRONMENT = 'dev'; $env:ORC01_API_URL = 'https://<dev-web-host>'
   $env:ORC01_API_SCOPE = 'api://<api-application-id>/.default'; $env:ORC01_LIVE = '1'
   python -m pytest tests\integration\test_pipeline_live.py -m integration -q
   Remove-Item Env:ORC01_LIVE
   ```
   or follow the [user guide](user-guide.md) in the browser with the synthetic fixtures from `tests/fixtures` (a ZIP with an XLSX and a DOCX form plus sources).
3. Expected: preparation completes; both forms can be marked as templates; processing reaches `succeeded` with all steps, timings, token usage and a cost estimate; exactly three outputs (`filled_template`, `draft_answers`, `summary_report`) open; every `extracted` value has a quote and location in `Sources & Issues`; a second start answers 409; chat answers with citations and declines unrelated questions; a seeded disagreement shows as `conflict` and commitments as `manufacturer_decision`.
4. Restore the starter: set `AzureWebJobs.package_job_starter.Disabled=true`. Delete the synthetic package (`DELETE /api/packages/{id}` or the UI); the cleanup removes it within about 15 minutes.
5. Record commit, run and package IDs, durations, token counts and cost, and any gaps. Not covered: live model accuracy (`python -m tests.eval.live`), cancel/retry (ORC-04) and replay after a killed worker (exercise them separately by hand).

## 8. Manufacturer profile (out of band)

There is no profile upload feature and no real profile in the MVP. Without a configured profile, profile fields are the literal `[TBD]` with status `manufacturer_decision`.

When a real profile exists, an operator on a peered machine, using their own Entra identity:
1. Prepare a YAML file following `config/manufacturer_profile.example.yaml` and `docs/architecture.md` §8. Never commit it.
2. Upload it to the access-controlled `config` container: `az storage blob upload --auth-mode login --account-name <storage-account> --container-name config --name manufacturer_profile.yaml --file <local-file>`.
3. Tell the worker which blob to read (a name only): `az functionapp config appsettings set --resource-group rg-tender-dev --name $app --settings TRA_PROFILE_BLOB=manufacturer_profile.yaml`. Optionally `TRA_PROFILE_CONTAINER` (default `config`).
4. Re-apply the setting after each infrastructure deployment ([section 3](#3-deploy-dev-infrastructure)). Only the worker can read the container; the web app has no grant.

A configured but unreadable or malformed profile fails the run with a content-free error; an unconfigured one never fails.

## 9. Catalog refresh
Admins upload catalog documents (PDF, DOCX, XLSX; admin role) through `PUT /api/catalog/uploads`. The worker's `catalog_refresh` timer function (`TRA_CATALOG_REFRESH_SCHEDULE`, NCRONTAB, default every 30 minutes, Bicep parameter `catalogRefreshSchedule`) then mirrors the `catalog` container into `catalog-chunks`; see [Catalog ingestion](ingestion.md#catalog-ingestion-sug-01). Catalog values appear only as `suggested`, with a catalog reference. Steps:
1. Upload the catalog files (synthetic only) as `<uuid>/<file name>` through the admin page or `PUT /api/catalog/uploads`, or with `az storage blob upload --auth-mode login ...` from a peered machine.
2. Wait for the next refresh: **an upload or removal is searchable after at most one schedule interval** (plus the run time). Nothing needs to be re-published. To force one sooner, lower the schedule (for example `0 */5 * * * *`) through the `catalogRefreshSchedule` Bicep parameter, or edit the `TRA_CATALOG_REFRESH_SCHEDULE` app setting of the worker (this restarts the app), and restore it afterwards. Alternatively run `python -m src.suggestions.catalog` from a VNet-connected host with Entra credentials (`TRA_*` endpoint settings, same RBAC as the worker); it prints counts only, but it does **not** take the refresh lock, so use it only while the timer is paused (`AzureWebJobs.catalog_refresh.Disabled=true`).
3. Verify: the invocation log shows `catalog.refresh_counts` (counts per step) and `catalog.refresh_issues` (counts per `error_code`, never file names); `catalog-chunks` holds chunks; the next package run produces `suggested` values with a catalog reference.
4. To remove a document, delete its blob (`DELETE /api/catalog/files/{uuid}/{filename}` or `az storage blob delete`); the next refresh removes its chunks. An empty container empties the index.

The refresh is cheap when nothing changed: every file is read and hashed, but unchanged files cause no Document Intelligence, vision or embedding call. Two refreshes never overlap: a refresh holds a short blob lease on `outputs/locks/catalog-refresh` (renewed while it runs) and a refresh that finds the lease held is skipped until the next tick. A crashed run frees the lock after about a minute. Pause the refresh with `AzureWebJobs.catalog_refresh.Disabled=true`. It has not been run live: the human check is to upload `tests/fixtures/catalog/*` on the Catalog page, wait one interval, and confirm `catalog-chunks` is filled and a package run shows a `suggested` value with a catalog reference (and `CATALOG_LIVE=1 pytest -m integration tests/integration/test_catalog_live.py` for the ingestion itself).

## 10. Change model deployments

Deployments are defined in `infra/model-deployments.json` (`reasoning`, `classifier`, `embeddings`), all Data Zone Standard (EU) in `swedencentral`, never Global Standard. Names match the application defaults (`TRA_REASONING_DEPLOYMENT`, `TRA_CLASSIFIER_DEPLOYMENT`, `TRA_EMBEDDINGS_DEPLOYMENT`). To change one:
1. Check a candidate without deploying it: `python scripts/foundry/validate_models.py --also-check <model>:<version>:<capacity>`.
2. Edit `infra/model-deployments.json` (and `model_prices` in `src/shared/config.py`, or `TRA_MODEL_PRICES`, if the deployment name changes), open a PR, then plan and deploy through [section 3](#3-deploy-dev-infrastructure).
3. Changing the embeddings model or its dimensions requires recreating `package-chunks` and `catalog-chunks` (`--vector-dimensions`, default 1536) and re-ingesting the catalog.
4. Re-run validation and the offline evaluation; then the live evaluation if quality may have changed.

Model validation is human-run and needs no arguments (`pip install azure-identity` is the only prerequisite; the script discovers the subscription, resource group and Foundry account and uses Entra ID, not the Azure CLI):
```powershell
python scripts/foundry/validate_models.py
```
Run it from a peered machine (the account has public access disabled; a pre-flight DNS check reports otherwise), signed in with **Reader** on the subscription and **Cognitive Services OpenAI User** on the Foundry account (on an Azure VM its managed identity works without a login). It checks listing, `DataZoneStandard`, quota, deployed model/version/capacity, structured output, image input and embeddings, and prints a content-free Markdown record for the issue. Listing and quota are not a capacity guarantee. See the [Foundry module runbook](../infra/modules/foundry/README.md#inf-06-model-validation-runbook-human-run). No live result is recorded in this repository, so INF-06 stays open until a human posts one.

## 11. Cost visibility

- **Per package:** the processing `Job` (shown in the UI) records token usage per deployment and prompt and a `cost_estimate` in USD from `model_prices` in `src/shared/config.py` (estimated list prices per 1M tokens; override with `TRA_MODEL_PRICES` as JSON). A deployment without a price makes the estimate `null`. It is not a billing ledger; calls interrupted before their result was stored are not counted.
- **Platform:** Azure Cost Management, scope `rg-tender-dev`. Fixed costs to watch: AI Search Basic, the private endpoints and private DNS, the worker NAT gateway and public IP, VNet peering data transfer, and per-use Document Intelligence and model tokens. Record the estimate in each deployment's `cost_review`.
- Logs and telemetry hold IDs, counts, durations, tokens and cost only, never content.

## 12. Retention

Packages expire 30 days after creation (`TRA_RETENTION_DAYS`, which must equal the infrastructure `retentionDays`). Blob lifecycle and Cosmos TTL (retention plus one day) are the backstop; the `package_cleanup` timer function (default every 15 minutes) removes search entries, Durable history, blobs, `jobs`/`results` items and the package document for expired packages and manual deletion requests. Deletion is asynchronous and service backups can briefly retain copies ([architecture §9](architecture.md#9-data-residency-and-retention)). Pause it with `AzureWebJobs.package_cleanup.Disabled=true`; failures are logged as `retention.package_failed` (ID and error type only) and retried by the next run.
