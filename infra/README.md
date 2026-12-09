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

## Not yet delivered (later issues)
Foundry (INF-02), Storage/Cosmos DB/AI Search/Document Intelligence (INF-03), compute and orchestration, private endpoints and DNS zones for those services, and the App Service/Functions VNet integration itself (they consume `APP_EGRESS_SUBNET_ID` and `WORKER_EGRESS_SUBNET_ID`, respectively). Flex Consumption requires its own [subnet delegation](https://learn.microsoft.com/en-us/azure/azure-functions/flex-consumption-how-to#subnet-delegation); it cannot share the App Service subnet. Private mode is a new deployment, not an in-place switch.

## Compile (no Azure login needed)
```powershell
az bicep build --file infra\main.bicep --stdout > $null
az bicep build-params --file infra\main.public.bicepparam --stdout > $null
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
Both parameter files compile the same template; the private one sets `networkMode = 'private'`.

## Deploy public mode (human step)
Prerequisites: Azure subscription with Owner (or Contributor + User Access Administrator), `az login`.
```powershell
az deployment sub create --name tender-dev --location swedencentral `
  --template-file infra\main.bicep --parameters infra\main.public.bicepparam
```
Optional: `--parameters allowedGroupObjectId=<group object id>`. Outputs include identity IDs, Key Vault name and workspace IDs. `infra/main.parameters.json` supports `azd` once a root `azure.yaml` exists. Authenticated `what-if` is not part of CI.
