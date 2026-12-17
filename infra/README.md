# Infrastructure

Bicep templates for the Tender Response Assistant. Operations (deploying, publishing, acceptance) are in the [runbook](../docs/runbook.md).

| Entry point | Scope | Use |
|---|---|---|
| `platform.bicep` | Resource group | The full platform; deployed to `rg-tender-dev` by `.github/workflows/deploy-dev.yml` |
| `main.bicep` | Subscription | Creates the resource group and wraps `platform.bicep`; administrator entry point only |
| `bootstrap/` | Subscription | One-time deployment identity and GitHub OIDC federation ([deployment access](bootstrap/README.md)) |

Parameter files: `main.public.bicepparam`, `main.private.bicepparam` and `main.mixed.bicepparam` are compile fixtures. `dev` is deployed by the workflow with `networkMode=private`, `keyVaultSoftDeleteDays=30` and the peering/DNS parameters below. There is no root `azure.yaml`; **do not use `azd up`**. `worker.bicep` (worker-only, public networking), `deploy-worker.yml` and `deploy-private-dev.yml` belong to earlier approaches and are not used for `dev`.

## What is deployed
- Resource group `rg-tender-<env>`, standard tags, Log Analytics workspace and workspace-based Application Insights (local auth disabled).
- Key Vault (RBAC, purge protection, soft delete). Purge protection is irreversible, and soft-delete retention (`keyVaultSoftDeleteDays`, default 7, the minimum) is fixed at creation: the `dev` vault has 30 days, so every `dev` deployment passes `30`. A deleted vault's name stays reserved for that period.
- User-assigned managed identities `web` and `worker`; data-plane roles are granted by the modules below.
- [Foundry module](modules/foundry/README.md): account, project and model deployments from `model-deployments.json` (Data Zone Standard, `swedencentral`).
- [Data module](modules/data/README.md): Storage, Cosmos DB, AI Search, Document Intelligence.
- [Worker module](modules/worker/README.md): Flex Consumption Function App, Durable Task Scheduler, separate keyless host storage; the queue starter is disabled by default.
- Not yet delivered: App Service web host and Entra app registration (INF-05). The web host will consume `APP_EGRESS_SUBNET_ID`; the worker consumes `WORKER_EGRESS_SUBNET_ID` (Flex Consumption uses its own [subnet delegation](https://learn.microsoft.com/en-us/azure/azure-functions/flex-consumption-how-to#subnet-delegation)).

## Network modes
- `private` (used by `dev`): VNet with web egress (`snet-app-egress`), worker egress (`snet-worker-egress`) and private-endpoint subnets; private DNS zones (Key Vault, Blob, Queue, Table, Cosmos DB, Search, Cognitive Services/OpenAI/AI Services, Durable Task Scheduler, Function App) linked to the VNet; private endpoints for Key Vault, both Storage accounts, Cosmos DB, Search, Document Intelligence, Foundry, Durable Task Scheduler and the worker app; public network access disabled on all of them (trusted-service bypass off for Key Vault and application Storage); worker outbound NAT; the local side of the peering to `peerVirtualNetworkId`. The web app keeps public ingress.
- `dnsLinkedVirtualNetworks` (array of `{ name, id }`) additionally links every private zone to the VNets of the peered network's DNS server, so it can resolve the private endpoints. Network IDs are workflow inputs, never committed.
- `public` (default for fixtures only): public endpoints, still Entra ID and RBAC only. The earlier `devPrivateBackends` option (only Key Vault, Storage, Cosmos DB and Search private) is not used.
- Switching an existing environment between modes is a reviewed migration, not a parameter flip. Private endpoint approval, DNS from the peered network and negative access checks are verified by humans, not by CI.

## Roles and diagnostics
- Identity-based only: keys, shared keys and local auth are off on Storage, Cosmos DB, Search, Foundry and Document Intelligence in every mode. The web identity gets the grants listed in the [data module](modules/data/README.md#workload-roles-all-identity-based); the worker identity gets its data, scheduler and metrics grants.
- Every resource sends diagnostics to Log Analytics, content-free categories only. Search resource logs are intentionally not enabled (they record query text); NAT Gateway metrics use native platform metrics.
- Role assignments need the deployment identity's scoped delegation ([deployment access](bootstrap/README.md)); do not disable role creation to bypass permission gates.

## Compile (no Azure login needed)
```powershell
az bicep build --file infra\main.bicep --stdout > $null
az bicep build --file infra\platform.bicep --stdout > $null
az bicep build-params --file infra\main.public.bicepparam --stdout > $null
az bicep build-params --file infra\main.mixed.bicepparam --stdout > $null
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
CI (`bicep.yml`) does the same; authenticated `what-if` runs only in the deploy workflow's plan step.

## Deploy
Use the **Deploy dev infrastructure** workflow (`plan`, then `deploy`); see [runbook section 3](../docs/runbook.md#3-deploy-dev-infrastructure) for the required `azure-dev` environment variables (`PEER_VIRTUAL_NETWORK_ID`, `DNS_LINKED_VIRTUAL_NETWORKS`) and review gates. Local `az deployment` runs are for administrators only, after separate approval.
