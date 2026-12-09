# Infrastructure

Bicep templates for the Tender Response Assistant. Entry point: `infra/main.bicep` (subscription scope, creates the resource group).

For scoped GitHub OIDC deployment access, see [bootstrap](bootstrap/README.md).
`infra/platform.bicep` deploys the same services into an existing resource group;
the subscription entry point wraps it without granting agents subscription access.

## Delivered by INF-01
- Resource group `rg-tender-<env>`, standard tags.
- Log Analytics workspace and workspace-based Application Insights (local auth disabled, `retentionDays` retention).
- Key Vault (RBAC authorization, soft delete, diagnostics to Log Analytics).
- User-assigned managed identities per workload: `web` and `worker` (both get Key Vault Secrets User). Later issues grant data-plane roles.
- `networkMode`:
  - `public` (default): Key Vault is reachable on its public endpoint, still Entra ID + RBAC only.
  - `private`: adds a VNet with separate web egress (`snet-app-egress`, delegated to `Microsoft.Web/serverFarms`), Flex Consumption worker egress (`snet-worker-egress`, delegated to `Microsoft.App/environments`), and private endpoint subnets; the Key Vault private DNS zone and private endpoint; and disables Key Vault public access. The web app keeps public ingress in both modes.

## Wave 2 implementation (not deployed)
Both entry points include the [Foundry module](modules/foundry/README.md) (INF-02) and the
[data services module](modules/data/README.md) (INF-03: Storage, Cosmos DB, AI Search,
Document Intelligence). Private mode centrally creates and VNet-links the backend private
DNS zones in `modules/network.bicep` and exports them as `backendPrivateDnsZoneIds`:
Cognitive Services, OpenAI and AI Services (Foundry), plus blob, queue, Cosmos DB documents
and Search (data). The Cognitive Services zone is shared between Foundry and Document
Intelligence. Each module reuses the shared zones and creates only its own private endpoints.
The `config` Blob container holds an out-of-band Manufacturer profile; only the worker
receives Blob Data Reader there, the web app has no grant. No profile is provisioned by
these templates.

Model defaults live in `model-deployments.json`. Both entry points accept
`reasoningDeployment`, `smallDeployment` and `embeddingDeployment` overrides, with Data
Zone Standard enforced. Deployment names match the shared application defaults:
`reasoning`, `classifier`, `embeddings`. Outputs include backend endpoints and
`FOUNDRY_PROJECT_ENDPOINT` (for `TRA_FOUNDRY_PROJECT_ENDPOINT`); compute/app-setting wiring
remains a later issue.

**Do not deploy Wave 2 yet.** The current scoped OIDC identity can delegate only Key Vault
Secrets User, not the additional storage, Cosmos SQL, search and inference roles required
here. Prerequisites: an explicitly approved, narrowly conditioned bootstrap update
(storage/search/inference delegation), a regional cost review and a fresh exact-commit plan.
Do not disable role creation to bypass that gate or use a local privileged identity. Model
listing and quota checks do not prove deployable capacity, structured outputs or vision.
Human or deployed-environment acceptance checks (package isolation, negative RBAC, model
capacity) remain outstanding.

## Not yet delivered (later issues)
Compute and orchestration, and the App Service/Functions VNet integration itself (they consume `APP_EGRESS_SUBNET_ID` and `WORKER_EGRESS_SUBNET_ID`, respectively). Flex Consumption requires its own [subnet delegation](https://learn.microsoft.com/en-us/azure/azure-functions/flex-consumption-how-to#subnet-delegation); it cannot share the App Service subnet. Private mode is a new deployment, not an in-place switch.
## Compile (no Azure login needed)
```powershell
az bicep build --file infra\main.bicep --stdout > $null
az bicep build-params --file infra\main.public.bicepparam --stdout > $null
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
Both parameter files compile the same template; the private one sets `networkMode = 'private'`.

## Deploy public mode (human step, after the Wave 2 gates above)
Prerequisites: Azure subscription with Owner (or Contributor + User Access Administrator), `az login`.
```powershell
az deployment sub create --name tender-dev --location swedencentral `
  --template-file infra\main.bicep --parameters infra\main.public.bicepparam
```
Optional: `--parameters allowedGroupObjectId=<group object id>`. Outputs include identity IDs, Key Vault name and workspace IDs. `infra/main.parameters.json` supports `azd` once a root `azure.yaml` exists. Authenticated `what-if` is not part of CI.
