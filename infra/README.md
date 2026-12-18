# Infrastructure

Bicep templates for the Tender Response Assistant. Operations (deploying, publishing, acceptance) are in the [runbook](../docs/runbook.md).

| Entry point | Scope | Use |
|---|---|---|
| `platform.bicep` | Resource group | The full platform; deployed to `rg-tender-dev` by `.github/workflows/deploy-dev.yml` |
| `main.bicep` | Subscription | Creates the resource group and wraps `platform.bicep`; administrator entry point only |
| `bootstrap/` | Subscription | One-time deployment identity and GitHub OIDC federation ([deployment access](bootstrap/README.md)) |

Parameter files: `main.public.bicepparam`, `main.private.bicepparam` and `main.mixed.bicepparam` are compile fixtures. `dev` is deployed by the workflow with `networkMode=private`, `keyVaultSoftDeleteDays=30`. The pipeline does not manage the VNet peering or the DNS-zone links to the peer's VNets (see Network modes). There is no root `azure.yaml`; **do not use `azd up`**. `worker.bicep` (worker-only, public networking), `deploy-worker.yml` and `deploy-private-dev.yml` belong to earlier approaches and are not used for `dev`.

## What is deployed
- Resource group `rg-tender-<env>`, standard tags, Log Analytics workspace and workspace-based Application Insights (local auth disabled).
- Key Vault (RBAC, purge protection, soft delete). Purge protection is irreversible, and soft-delete retention (`keyVaultSoftDeleteDays`, default 7, the minimum) is fixed at creation: the `dev` vault has 30 days, so every `dev` deployment passes `30`. A deleted vault's name stays reserved for that period.
- User-assigned managed identities `web` and `worker`; data-plane roles are granted by the modules below.
- [Foundry module](modules/foundry/README.md): account, project and model deployments from `model-deployments.json` (Data Zone Standard, `swedencentral`).
- [Data module](modules/data/README.md): Storage, Cosmos DB, AI Search, Document Intelligence.
- [Worker module](modules/worker/README.md): Flex Consumption Function App, Durable Task Scheduler, separate keyless host storage; the queue starter is disabled by default.
- [Web module](modules/web/README.md) (INF-07, deployed): Basic B1 Linux App Service plan and one Python 3.12 web app running as the `web` identity, HTTPS only, public ingress with Entra ID enforced in the app, VNet-integrated egress into `snet-app-egress` (`APP_EGRESS_SUBNET_ID`), basic-auth publishing disabled. Purely additive: no new identity, role, endpoint or network resource. The module README holds the cost, the human-run package and publish steps (`tools/package_web.py`, Entra identity needed) and the Entra app registration steps; `deploy-dev.yml` passes the `azure-dev` variables `TRA_ENTRA_AUDIENCE` and `TRA_ALLOWED_GROUP_ID`.
- The worker consumes `WORKER_EGRESS_SUBNET_ID` (Flex Consumption uses its own [subnet delegation](https://learn.microsoft.com/en-us/azure/azure-functions/flex-consumption-how-to#subnet-delegation)). Not yet delivered: deployment-on-merge (INF-05) and live acceptance.
- **The web app and the worker share the `Job`/`Package` schemas and are published together when a shared schema changes** (see [runbook section 4](../docs/runbook.md#4-publish-worker-code), which also has the exact check that both ZIPs carry the same `src/shared`). Neither is deployed by the infrastructure workflow; publishing only one of them after a schema change can make the older side reject the newer side's documents. A run that hits such a mismatch still ends `failed` (ORC-06: the failure handlers fall back to a raw update of the fields they own), and the page shows a run without progress for `TRA_STUCK_JOB_MINUTES` (default 15, read by the web app only, so no Bicep parameter) as possibly stuck with Retry enabled.

## Network modes
- `private` (used by `dev`): VNet with web egress (`snet-app-egress`), worker egress (`snet-worker-egress`) and private-endpoint subnets; private DNS zones (Key Vault, Blob, Queue, Table, Cosmos DB, Search, Cognitive Services/OpenAI/AI Services, Durable Task Scheduler, Function App) linked to the VNet; private endpoints for Key Vault, both Storage accounts, Cosmos DB, Search, Document Intelligence, Foundry, Durable Task Scheduler and the worker app; public network access disabled on all of them (trusted-service bypass off for Key Vault and application Storage); worker outbound NAT. The web app keeps public ingress.
- **Peering and external DNS links are a human step.** The pipeline identity has rights only on the environment's own resource group, so `deploy-dev.yml` does not manage the peering to the peer VNet or the DNS-zone links to the VNet hosting the peer's DNS server. They exist already, are created by a human with network rights (template parameters `peerVirtualNetworkId` and `dnsLinkedVirtualNetworks`, or `az network vnet peering create` and `az network private-dns link vnet create`), and incremental pipeline deployments leave them untouched. When a human deploys the platform template directly, pass both parameters again so the template and Azure agree. Network IDs are never committed.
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
Use the **Deploy dev infrastructure** workflow (`plan`, then `deploy`); see [runbook section 3](../docs/runbook.md#3-deploy-dev-infrastructure) for the review gates. Local `az deployment` runs are for administrators only, after separate approval.
