# Infrastructure

Bicep templates for the Tender Response Assistant. Entry point: `infra/main.bicep` (subscription scope, creates the resource group).

For scoped GitHub OIDC deployment access, see [bootstrap](bootstrap/README.md).
`infra/platform.bicep` deploys the same services into an existing resource group;
the subscription entry point wraps it without granting agents subscription access.

## Delivered by INF-01
- Resource group `rg-tender-<env>`, standard tags.
- Log Analytics workspace and workspace-based Application Insights (local auth disabled, `retentionDays` retention).
- Key Vault (RBAC authorization, soft delete with purge protection, diagnostics to Log Analytics). Purge protection is irreversible once applied: a deleted vault or secret cannot be purged and its name stays reserved until the soft-delete retention ends. That retention (`keyVaultSoftDeleteDays`, default 7, the minimum) is fixed when the vault is created and cannot be changed later. The current dev vault was created with 30 days, so redeploying it must pass `keyVaultSoftDeleteDays=30`; a new or recreated vault gets 7. Applying this template to an existing vault enables purge protection permanently.
- User-assigned managed identities per workload: `web` and `worker` (both get Key Vault Secrets User). Later issues grant data-plane roles.
- `networkMode`:
  - `public` (default): Key Vault is reachable on its public endpoint, still Entra ID + RBAC only.
  - `private`: adds a VNet with separate web egress (`snet-app-egress`, delegated to `Microsoft.Web/serverFarms`), Flex Consumption worker egress (`snet-worker-egress`, delegated to `Microsoft.App/environments`), and private endpoint subnets; the Key Vault private DNS zone and private endpoint; and disables Key Vault public access. The web app keeps public ingress in both modes.

### Key Vault network access
- `private`: `publicNetworkAccess=Disabled`, ACL default `Deny`, private endpoint (`vault`) in the private-endpoint subnet and a `privatelink.vaultcore.azure.net` zone group linked to the VNet. Only the VNet-integrated web app and worker (managed identity + RBAC, no keys) can reach the data plane.
- `public` (dev): the vault stays on its public endpoint (Entra ID + RBAC only) because `.github/instructions/infra.instructions.md` allows public dev backends and requires backend private endpoints only in `private` mode. Forcing private-only here would break dev access from developer machines and CI, which have no VNet path.
- **Open conflict:** a "private-only in every mode" requirement contradicts that rule. It needs an explicit decision (amend the rule, or give dev a VNet path) before the `public` branch changes.
- Migration: switching an existing vault from `public` to `private` is a new deployment of the environment, not an in-place switch. Secrets must be re-created in the new vault; soft-deleted vault names stay reserved for the retention period.
- Validation (run by a human from the VNet-integrated app/worker, not CI): the vault FQDN resolves to a private IP; the same call from outside the VNet is rejected with 403.

## Wave 2 implementation
Both entry points include the [Foundry module](modules/foundry/README.md) (INF-02) and the
[data services module](modules/data/README.md) (INF-03: Storage, Cosmos DB, AI Search,
Document Intelligence). Private mode centrally creates and VNet-links the backend private
DNS zones in `modules/network.bicep` and exports them as `backendPrivateDnsZoneIds`:
Cognitive Services, OpenAI and AI Services (Foundry), plus blob, queue, Cosmos DB documents
and Search (data). Worker hosting additionally uses table and Durable Task Scheduler
zones. The Cognitive Services zone is shared between Foundry and Document
Intelligence. Each module reuses the shared zones and creates only its own private endpoints.
The `config` Blob container holds an out-of-band Manufacturer profile; only the worker
receives Blob Data Reader there, the web app has no grant. No profile is provisioned by
these templates.

Model defaults live in `model-deployments.json`. Both entry points accept
`reasoningDeployment`, `smallDeployment` and `embeddingDeployment` overrides, with Data
Zone Standard enforced. Deployment names match the shared application defaults:
`reasoning`, `classifier`, `embeddings`. Outputs include backend endpoints and
`FOUNDRY_PROJECT_ENDPOINT` (for `TRA_FOUNDRY_PROJECT_ENDPOINT`). The synthetic
worker slice wires only its host, queue, scheduler and safe monitoring settings;
it does not introduce Foundry/data acceptance functions.

The implementation handoff reports foundation and Wave 2 deployed, with live
Foundry/data acceptance still open. Model listing and quota checks do not prove
deployable capacity, structured outputs or vision. Package isolation, negative
RBAC and model acceptance remain human/deployed-environment checks. Do not disable
role creation to bypass permission gates or use a local privileged identity.

## INF-04 worker slice (code only, not deployed)

Both entry points now include the [worker module](modules/worker/README.md):
Python 3.12 Flex Consumption, DTS Consumption and one hub, separate keyless host
storage and existing worker identity/monitoring. The private fixture wires the
existing correctly delegated worker subnet and private host-storage/DTS endpoints.
The synthetic starter is disabled by default and cannot report tender-processing
success. Public/private fixtures compile in existing CI.

There are five original proposed runtime grants plus a sixth, queue-scoped
`package-jobs-poison` grant. The opt-in worker-only bootstrap delegation, all
runtime grants, actual Flex quota/capacity, provider registration, cost review
and exact-commit infrastructure plan require **separate deployment approval**.
The manual `deploy-worker.yml` package path is main-only OIDC/OneDeploy, not
automatic deployment-on-merge, and has not been dispatched.

**Private deployment (current):** `deploy-dev.yml` deploys `infra/platform.bicep` with `networkMode=private` and `keyVaultSoftDeleteDays=30`. `scope=worker` is rejected because the worker-only slice targets public networking. The pipeline identity has rights only on the environment's own resource group, so it does **not** manage anything that touches a network outside it: the peering to the peer VNet and the DNS-zone links to the VNet hosting the peer's DNS server. Those exist already, are created by a human with network rights (parameters `peerVirtualNetworkId` and `dnsLinkedVirtualNetworks` of `infra/main.bicep`/`platform.bicep`, or the equivalent `az network vnet peering create` and `az network private-dns link vnet create` commands), and are left untouched by incremental pipeline deployments. When a human deploys the platform template directly, pass both parameters again so the template and Azure agree. Worker code cannot be published from GitHub-hosted runners (the app has no public endpoint); publish it from a machine on the peered network.

The text below describes the former worker-only public-dev scope and is kept for history.

For an approved **worker-only public-dev deployment**, use `infra/worker.bicep`
through `deploy-dev.yml` with `scope=worker` for planning and deployment.
Existing identity, backend storage and monitoring are references only; the poison
queue and the two worker grants at existing-resource child/extension scopes are
intentional writes. Other resources/diagnostics created are worker-owned.
Do not use the full platform preview under worker-only approval: unrelated backend
default/read-only reconciliation is outside that scope. Both workflows preserve
the `platform` default; explicitly select `worker` in the package workflow too.
Plan metadata and successful deployment receipts bind the template/scope and exact
commit across all three operations. See the [worker runbook](modules/worker/README.md#worker-only-infrastructure-scope).

## INF-07 web app hosting (code only, not deployed)

Both entry points include the [web module](modules/web/README.md): a Basic B1 Linux App Service plan
and one Python 3.12 web app that runs as the existing `web` identity, with HTTPS only, TLS 1.2+, no
FTP or basic-auth publishing, public ingress (Entra ID is enforced in the app) and, when the
environment has a VNet, integration into the existing app egress subnet. It is purely additive:
no new identity, role, endpoint or network resource. `deploy-dev.yml` passes the `azure-dev`
variables `TRA_ENTRA_AUDIENCE` and `TRA_ALLOWED_GROUP_ID`. The module README documents the cost,
the human-run package and publish steps (`tools/package_web.py`), the Entra app registration steps
and the acceptance check.

## Not yet delivered (later issues)
Production orchestration and live/private acceptance. The web host (INF-07) consumes
`APP_EGRESS_SUBNET_ID`; the worker consumes `WORKER_EGRESS_SUBNET_ID`. Flex Consumption uses its own [subnet delegation](https://learn.microsoft.com/en-us/azure/azure-functions/flex-consumption-how-to#subnet-delegation),
not the App Service subnet. Private mode is a new deployment, not an in-place switch.
## Compile (no Azure login needed)
```powershell
az bicep build --file infra\main.bicep --stdout > $null
az bicep build --file infra\worker.bicep --stdout > $null
az bicep build-params --file infra\main.public.bicepparam --stdout > $null
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
Both parameter files compile the same template; the private one sets `networkMode = 'private'`.

## Deploy public mode (administrator entry point, after separate deployment approval)
Prerequisites: Azure subscription with Owner (or Contributor + User Access Administrator), `az login`.
```powershell
az deployment sub create --name tender-dev --location swedencentral `
  --template-file infra\main.bicep --parameters infra\main.public.bicepparam
```
Optional: `--parameters keyVaultSoftDeleteDays=<days>` (the dev parameter file and workflow pass 30 for the existing vault; azd reads `KEY_VAULT_SOFT_DELETE_DAYS`), `--parameters allowedGroupObjectId=<group object id>`. Outputs include identity IDs, Key Vault name and workspace IDs. `infra/main.parameters.json` supports `azd` once a root `azure.yaml` exists. Authenticated `what-if` is not part of CI.
