# Runbook

Labels: **Available** = exists in the repo today; **Planned [ID]** = depends on that issue, not yet verified. Exact commands are filled in once the owning issue is validated; do not invent them.

## 1. Topology
```
Users (Entra ID, one security group)
   |  public HTTPS
App Service (FastAPI + React) --enqueue--> Storage Queue package-jobs
   |  VNet egress (target)                       |
   v                                             v
Cosmos DB, Blob, AI Search, Foundry  <---- Function App (Durable Functions, VNet egress in target)
```
- The target is one shared environment for development and demonstrations, with private backend endpoints and public Entra-protected web ingress. In-place migration of the existing `dev` environment is being prepared; it is not deployed or validated.
- The existing `dev` configuration uses public backend endpoints. The mixed-dev option below is an undeployed compatibility configuration, not the target full-private topology.
- Mode is selected by the Bicep `networkMode` parameter (`public` | `private`).
  Foundation and Wave 2 are reported deployed in the implementation handoff;
  the complete app topology and acceptance remain incomplete.

### Cosmos DB network access
- `private`: `publicNetworkAccess` is `Disabled`; a `Sql` private endpoint in the private-endpoint subnet registers in `privatelink.documents.azure.com`. Data-plane access is Entra ID/RBAC only (`disableLocalAuth`). Callers must be VNet-integrated (web app, worker) and resolve the account through that private DNS zone; there is no VNet-connected CI runner, so bootstrap and smoke tests run from the workers.
- `public` (`dev`): `publicNetworkAccess` stays `Enabled` (Entra ID + RBAC, keys off). This is deliberate: `infra.instructions.md` allows private endpoints only in `private` mode and dev has no VNet. Making Cosmos DB private-only in `public` mode needs a repository-rule change (the issue #72 conflict) plus a dev network with the endpoint, DNS and VNet-integrated callers.
- Switching a deployed account between modes is a new deployment, not an in-place change.

## 2. Prerequisites (Planned [INF-01..INF-05])
- Azure subscription with quota for the Foundry model deployments in `swedencentral` (Data Zone Standard EU, never Global Standard); validate per [INF-06].
- Entra ID: one security group of allowed users and an admin app role.
- Tooling: Azure CLI, `azd`, Python 3.12, Node.js.
- GitHub Actions uses OIDC federated credentials; no stored secrets.

## 3. Deploy `dev`

**Available offline**, from the repo root; the entry template is subscription-scoped:
```powershell
az bicep build --file infra\main.bicep --stdout > $null
az bicep build-params --file infra\main.public.bicepparam --stdout > $null
az bicep build-params --file infra\main.mixed.bicepparam --stdout > $null
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
The templates include foundation, Wave 2 and the new **undeployed** INF-04
worker slice. Worker infrastructure uses the existing worker identity, separate
keyless host/deployment storage and DTS only, without an Azure Storage durable
provider fallback. The hello queue starter is disabled by default. There is no
root `azure.yaml`: **do not use `azd up`**.

### Single-environment migration preparation

`infra/private-network-preparation.bicep` is an undeployed, resource-group
scoped network-only preparation template. It uses the same VNet, private DNS
zones, worker NAT and local-side peering as the full-private platform template.
It does not create backend private endpoints or change backend public access.
Its peer ID is required; the remote owner separately manages reverse peering
and DNS forwarding. Review permissions, policy, costs and an exact-revision
what-if before any deployment. Later endpoint setup, worker/package access,
cutover and rollback remain separate unresolved migration steps.

`infra/private-endpoints-preparation.bicep` stages private endpoints for the
existing services after the network and DNS zones exist, without modifying
their public access. It has not been deployed or validated against Azure.
Creation alone does not make the services private; an independently reviewed
cutover and private connectivity verification remain necessary.

For the network owner, the full-private design uses the `privatelink` zones
for Key Vault, Blob, Queue, Table, Cosmos DB, AI Search, Document Intelligence,
Foundry, Durable Task Scheduler and the Function app. Custom DNS must resolve
the services' normal hostnames to the intended private endpoint addresses;
linking zones to the application VNet alone does not configure the peer's
custom DNS. Agree on a forwarding/resolver design with the owner, check both
peering directions and address-space overlap, then verify resolution from the
actual client network. Neither peering nor DNS changes are authorized by this
runbook.

### Mixed-dev private networking

This earlier configuration and its fresh-resource-group workflow do **not**
implement the approved single-environment target. Do not dispatch that workflow
for the in-place migration.

The optional `devPrivateBackends=true` configuration creates a VNet and private
DNS for Key Vault, application Storage (Blob and Queue), worker host Storage
(Blob, Queue and Table), Cosmos DB and AI Search. Their public network access
and trusted-service firewall bypasses are disabled; service access uses Entra
ID and RBAC. Document Intelligence, Foundry and Durable Task Scheduler remain
public in this mode. Worker VNet integration and a NAT gateway with a public
outbound IP provide access to the remaining public services; NAT does not
provide an inbound route. Native Azure Monitor platform metrics monitor NAT:
[NAT Gateway metrics cannot be exported through diagnostic settings](https://learn.microsoft.com/en-us/azure/nat-gateway/monitor-nat-gateway-reference).
The web host is not yet provisioned; the template outputs its future egress
subnet. This configuration has not been deployed or integration-tested.

Set `peerVirtualNetworkId` to the approved peer VNet resource ID; it creates
only the application VNet's side of the peering. Mixed-dev deployment rejects
an empty peer ID. The peer owner must create
the reverse peering. Peering is not transitive, and the address spaces must
not overlap. A linked private DNS zone on the application VNet alone does
not make the peer's custom DNS resolve private endpoints. Coordinate
conditional forwarding and private-zone resolution with the DNS owner.
The checked peer uses custom DNS; its forwarding and effective routes are
not verified. `infra/main.mixed.bicepparam` is an offline fixture with a
synthetic peer ID, not deployment configuration.

The separate manual `deploy-private-dev.yml` workflow targets a **fresh,
already-created empty** resource group named `rg-tender-<environment_name>`
in `swedencentral`; it rejects the existing `dev` and `demo` names. It binds
the peer ID, subscription, tenant, environment, issue, cost review and exact
commit to a what-if receipt, which a later deploy must match. It checks that
the issue is open, but does not verify issue approval or the cost review;
these require human review. Provisioning the resource group,
deployment, remote peering and DNS changes are not authorized by code review.
Before enabling the flag, obtain a separately approved network setup issue,
review permissions on both VNets, resource-provider registration, model and
network quotas, full cost (including eight private endpoints, DNS, NAT, public
IP, peering and data transfer), and complete Azure validation. A successful
what-if alone is not approval. The existing public-dev and worker-only
workflows do not deploy this configuration; the private workflow does not
authorize worker package deployment.

A human must verify both peerings show `Connected`, private FQDNs resolve to the
intended endpoint IPs from the actual DNS client network, private services
reject access outside the private path, and the worker can reach the private
backends and remaining public services. Validate package deployment and startup
separately; no private runner or worker smoke endpoint is assumed. The Search
resource-log confidentiality and existing Azure Policy findings remain open.
The updated full-private templates also disable trusted-service bypass for
Key Vault and application Storage, and provide worker outbound NAT. These
changes are undeployed and require migration and connectivity validation.

A read-only comparison of the exploratory full-private what-if's 25
unclassified role assignments found 23 matching by principal, role and scope,
one missing web catalog Blob Data Contributor grant, and one web Cosmos packages
assignment using a different role than the template. The expected Cosmos
package-write role definition is absent. Assignment resource names and
idempotency were not verified; do not apply grants until the exact change set
and permissions are reviewed.

The [worker runbook](../infra/modules/worker/README.md) documents the offline
package build, manual OIDC/OneDeploy path and a human-triggered synthetic
hello check after separate approval. Six proposed worker runtime assignments
(including the standard poison queue), worker-only bootstrap delegation,
provider registration, actual Flex capacity and costs require separate review.
Code-only approval authorizes none of those Azure changes.

The initial OIDC deployment setup is manual-dispatch only, with plan and cost
review before deployment; see [deployment access](../infra/bootstrap/README.md).
Automatic application deployment on merge remains future INF-05 work.

**Worker-only scope (superseded by the private deployment; `scope=worker` is now rejected in `deploy-dev.yml`):** use the public-dev `infra/worker.bicep` entry point via
manual `deploy-dev.yml`, explicitly choosing `scope=worker` for the plan and
deployment. Review a fresh exact-commit worker-only preview; do not apply the
full platform's unrelated backend reconciliation under that approval. Select
`scope=worker` in `deploy-worker.yml` too. Scope/template metadata and a successful
deployment receipt bind the same plan, issue, cost review and main commit.
The old `platform` default remains unchanged. This isolates worker resources,
the standard poison queue and six existing-worker-only grants; existing backends
and monitoring are referenced, not redeployed. No new runtime or acceptance
behavior is added. See the [scope procedure](../infra/modules/worker/README.md#worker-only-infrastructure-scope).

Flex does not supply an SSH/exec shell for the existing standalone Foundry smoke
and Search bootstrap scripts, nor does provisioning bind their CLI credentials
to the worker identity. This slice adds no remote execution endpoint or extra
acceptance functions. MI-bound Foundry/data acceptance entry points, separate
Search schema bootstrap identity/role and web-versus-worker negative checks are
still outstanding. Do not attach the web identity to the worker or imply that
the synthetic hello passes those checks. Keep INF-04 partial and #5/#6 open.

## 4. Testing: mocked local vs Azure integration
- **Unit tests (local, mocked)**: no Azure, no storage emulator with shared keys.
  Commands: README quick start (`ruff check .`, `ruff format --check .`, `mypy`,
  `pytest`). Worker tests cover real binding indexing from the ZIP, deterministic
  ID-only hello, duplicate/invalid messages, service failure propagation,
  keyless identity/network wiring and symmetric worker-only delegation. They
  do not prove a running Functions host or live Azure acceptance.
- **Azure integration tests**: marked and skipped by default; a human runs them with developer Entra credentials. Private services require a VNet-connected route. Never run against real tender data. **Planned** Available live checks (human-run, synthetic data only, never in CI): `tests/integration/test_pipeline_live.py` (`ORC01_LIVE=1`, ORC-01: end-to-end processing run through the deployed dev API; see the [worker runbook](../infra/modules/worker/README.md#runnable-orc-01-acceptance)), `tests/integration/test_summary_live.py` (`SUMMARY_LIVE=1`, COM-01: reasoning deployment returns sourced, quote-verified summary items; needs Entra access to the Foundry project and `TRA_FOUNDRY_PROJECT_ENDPOINT`). The EVL-01 offline evaluation runs in CI (`pytest tests/eval`); its human-run live counterpart is `python -m tests.eval.live` (see [evaluation.md](evaluation.md)).
- **Private smoke tests**: run from the VNet-integrated app/workers; CI has no private-network access and only performs Bicep builds. **Planned [NET-01]**

## 5. Manufacturer profile (future, out of band)
- No profile upload feature exists in the MVP, and no real profile is available.
- Without a configured profile blob, profile fields are the literal `[TBD]` and are marked `manufacturer_decision`.
- When a real profile exists, an operator places it in an access-controlled Blob container using their own Entra identity and RBAC, and sets only the blob identifier in configuration. The app reads it with managed identity. Never commit it or put its contents in app settings.
- Schema: `docs/architecture.md` §8 and `config/manufacturer_profile.example.yaml`. **Planned [FND-02]**

## 6. Catalog refresh (scheduled SUG-03; [WEB-02] admin operations planned)
Admins upload catalog documents (PDF, DOCX, XLSX; admin role) through `PUT /api/catalog/uploads`. The worker's `catalog_refresh` timer function (`TRA_CATALOG_REFRESH_SCHEDULE`, NCRONTAB, default every 30 minutes, Bicep parameter `catalogRefreshSchedule`) then mirrors the `catalog` container into `catalog-chunks`; see [Catalog ingestion](ingestion.md#catalog-ingestion-sug-01). Catalog values appear only as `suggested`, with a catalog reference. Steps:
1. Upload the catalog files (synthetic only in `dev`).
2. Wait for the next refresh: **an upload or removal is searchable after at most one schedule interval** (plus the run time). Nothing needs to be re-published. To force one sooner, lower the schedule (for example `0 */5 * * * *`) through the `catalogRefreshSchedule` Bicep parameter, or edit the `TRA_CATALOG_REFRESH_SCHEDULE` app setting of the worker (this restarts the app), and restore it afterwards. Alternatively run `python -m src.suggestions.catalog` from a VNet-connected host with Entra credentials (`TRA_*` endpoint settings, same RBAC as the worker); it prints counts only, but it does **not** take the refresh lock, so use it only while the timer is paused (`AzureWebJobs.catalog_refresh.Disabled=true`).
3. Verify: the invocation log shows `catalog.refresh_counts` (counts per step) and `catalog.refresh_issues` (counts per `error_code`, never file names); `catalog-chunks` holds chunks; the next package run produces `suggested` values with a catalog reference.
4. To remove a document, delete its blob from the `catalog` container (no delete endpoint yet); the next refresh removes its chunks. An empty container empties the index.

The refresh is cheap when nothing changed: every file is read and hashed, but unchanged files cause no Document Intelligence, vision or embedding call. Two refreshes never overlap: a refresh holds a short blob lease on `outputs/locks/catalog-refresh` (renewed while it runs) and a refresh that finds the lease held is skipped until the next tick. A crashed run frees the lock after about a minute. Pause the refresh with `AzureWebJobs.catalog_refresh.Disabled=true`. It has not been run live: the human check is to upload `tests/fixtures/catalog/*` on the Catalog page, wait one interval, and confirm `catalog-chunks` is filled and a package run shows a `suggested` value with a catalog reference (and `CATALOG_LIVE=1 pytest -m integration tests/integration/test_catalog_live.py` for the ingestion itself).

## 7. Change model deployments (Planned [INF-02], [INF-06])
Deployment names and versions are Bicep parameters (reasoning, small, embeddings) loaded from `infra/model-deployments.json`. To change: validate availability, structured output, vision, quota and capacity for Data Zone Standard EU in `swedencentral` first; update parameters; redeploy; rerun smoke tests; re-run evaluation on synthetic fixtures. Candidate versions in the plan are not a deployment guarantee.

**Available, human-run (INF-06):** `python scripts/foundry/validate_models.py` from a machine on the peered network (the account has public access disabled); it discovers the subscription, `rg-tender-dev` and the Foundry account, and needs only Python with `azure-identity` (no Azure CLI). It checks listing, `DataZoneStandard` SKU, quota, deployed model/version/capacity, structured output, image input and embeddings, and prints a content-free Markdown record for the issue. See the [INF-06 runbook](../infra/modules/foundry/README.md#inf-06-model-validation-runbook-human-run). No live result has been recorded yet, so the INF-06 acceptance criterion is open.

Current issue follow-up status for #5/#10 is tracked in the [Foundry module runbook](../infra/modules/foundry/README.md#evidence-status-user-reported-not-independently-verified):
- User-reported **human-identity** data-plane smoke evidence exists for structured output, vision input and embeddings.
- `Microsoft.DefaultV2` was observed on all three deployments in control-plane metadata.
- This is partial evidence only: managed-identity smoke execution has not been run, and embeddings-policy behavior remains explicitly `UNVERIFIED`.

## 8. Cost visibility (ORC-01 records it; [WEB-02], [INF-03] planned)
- Per package: the processing `Job` records token usage per deployment and prompt (`field_extraction:1`, `tender_summary:1`, ...) and a `cost_estimate` in USD. The estimate uses `model_prices` in `src/shared/config.py` (estimated Data Zone Standard list prices per 1M tokens, by deployment name; override with `TRA_MODEL_PRICES` as JSON). A deployment without a price makes the estimate unknown (`null`) instead of guessing; prices are not a billing ledger and calls interrupted before their result was stored are not counted.
- Platform: Azure Cost Management by resource group. Record estimated SKU costs before provisioning.
- Logs contain IDs, counts, durations, tokens and cost only, never content.

## 9. Retention (RET-01)
Packages expire 30 days after creation (`TRA_RETENTION_DAYS`). Blob lifecycle (`packages/`, `outputs/`, daily run) and Cosmos TTL (retention plus one day, a backstop) do the bulk; the `package_cleanup` timer function (`TRA_CLEANUP_SCHEDULE`, default every 15 minutes) removes search entries, Durable orchestration history, blobs, `jobs`/`results` items and finally the package document for expired packages and for manual deletion requests (`DELETE /api/packages/{id}` records the request and returns 202). Deletion is asynchronous, not instant; Cosmos periodic backups (about 4-hourly, latest two kept), optional blob soft delete (not configured by the template), Search internal merges and log retention mean copies can outlive the request briefly. See [architecture section 9](architecture.md#9-data-residency-and-retention).

Operate: failures are logged as `retention.package_failed` (ID and error type only) and fail the invocation; the next run retries. To pause cleanup, set the app setting `AzureWebJobs.package_cleanup.Disabled=true`. The live check is `tests/integration/test_retention_live.py` (`RETENTION_LIVE=1`, see the [worker runbook](../infra/modules/worker/README.md#retention-cleanup-ret-01)); it deletes every due package in the target environment, so use dev only.
