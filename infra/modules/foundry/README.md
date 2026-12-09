# Foundry module (INF-02)

Microsoft Foundry account, project and Data Zone Standard (EU) model deployments for `swedencentral`.
Entry point: [`main.bicep`](main.bicep), wired into `infra/platform.bicep`.
Model defaults are shared with the subscription and resource-group entry points
through `infra/model-deployments.json`.

## Upstream source

Vendored and adapted (not referenced remotely) from `microsoft-foundry/foundry-samples` at commit
`dc0acb9218fa6ccd5beeb54413f4d4a29fee0cf3` (MIT, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)):

| Our file | Upstream |
|---|---|
| `account.bicep` | `40-basic-agent-setup/main.bicep` (public), `11-private-network-basic-vnet/modules-network-secured/ai-account-identity.bicep` (private) |
| `private-endpoint-and-dns.bicep` | `11-private-network-basic-vnet/modules-network-secured/private-endpoint-and-dns.bicep` |

Deliberately **not** copied from the samples: `disableLocalAuth: false` (private sample), Application
Insights connection and agent tracing (can capture prompt/completion content), agent VNet injection,
container registry, capability host, monitor private link scope, and project-identity monitoring roles.
The app calls models directly, so none of the agent machinery is needed. Re-check the pinned commit
before any upgrade.

## Interface

Parameters of `main.bicep`:

| Parameter | Default | Notes |
|---|---|---|
| `location` | `swedencentral` | |
| `networkMode` | `public` | `public` or `private` |
| `tags` | `{}` | |
| `resourceToken` (required) | | Use the platform `resourceToken`. Account name is `ais-<token>` (also the custom subdomain, globally unique). |
| `projectName` | `tender-response` | |
| `logAnalyticsWorkspaceId` (required) | | Monitoring module output `logAnalyticsWorkspaceId`. |
| `reasoningDeployment` | `reasoning`: `gpt-5.4` `2026-03-05`, 50 | Type `modelDeploymentType`. |
| `smallDeployment` | `classifier`: `gpt-5.4-mini` `2026-03-17`, 50 | Classification and vision fallback. |
| `embeddingDeployment` | `embeddings`: `text-embedding-3-small` `1`, 50 | No content filter. |
| `textGuardrailPolicyName` | `Microsoft.DefaultV2` | Text models only. |
| `inferenceUserPrincipalIds` | `[]` | Optional; creates **Cognitive Services OpenAI User** assignments. |
| `vnetId`, `privateEndpointSubnetId` | `''` | Required in private mode (network module outputs `vnetId`, `privateEndpointSubnetId`). |
| `existingPrivateDnsZoneIds` | `{}` | Zone name to resource ID; unlisted zones are created and linked here. |

`modelDeploymentType`: `name`, `modelName`, `modelVersion`, optional `modelFormat` (default `OpenAI`),
`skuName` (only `DataZoneStandard`), `capacity` (units of 1,000 TPM). Candidate models are not a
capacity guarantee; INF-06 validates them.

Outputs: `accountName`, `accountId`, `accountPrincipalId`, `projectName`, `projectId`,
`projectPrincipalId`, `openAiEndpoint`, `foundryEndpoint`, `projectEndpoint`, `deploymentNames` (`reasoning`, `small`,
`embedding`), `privateEndpointId`, `privateDnsZoneIds` (empty in public mode).

## Security posture

- `disableLocalAuth: true` in both modes; Entra ID and RBAC only, no keys or SAS tokens.
- `public`: public endpoint with Entra auth (dev). `private`: `publicNetworkAccess: Disabled`, default
  action `Deny`, private endpoint (`account` group) plus private DNS.
- Deployments are `DataZoneStandard`, versions pinned with `NoAutoUpgrade`. Deployments are created
  serially because one account cannot create them in parallel.
- Guardrails: the text models use `textGuardrailPolicyName`; the embedding deployment gets no
  `raiPolicyName`. Guardrails are model specific; verify per deployment in the smoke test.
- Telemetry: a diagnostic setting to Log Analytics with **metrics only** (`AllMetrics`: request and
  token counts, latency) and no resource-log categories. Evidence (checked 2026-12-09): the official
  [supported log categories](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-logs/microsoft-cognitiveservices-accounts-logs)
  and [Azure OpenAI monitoring reference](https://learn.microsoft.com/en-us/azure/foundry/openai/monitor-openai-reference)
  list `Audit`, `AzureOpenAIRequestUsage`, `ManagedNetworkEvent`, `RequestResponse` and `Trace` as
  names and cost only; they publish no column schema and no statement that these logs exclude
  prompt or completion content. A category name is not a guarantee, so none is enabled
  (`RequestResponse` and `Trace` in particular). The account is not connected to Application
  Insights. Metrics are numeric aggregates. The activity log (control-plane operations) is
  collected by Azure automatically. Add a log category later only after a documented metadata-only
  schema exists, and with a test. The smoke test fails if any log category is enabled.

## Required workload roles

Assign **Cognitive Services OpenAI User** on the account to the identities that call models (web app
chat identity and the Functions identity). Either pass `inferenceUserPrincipalIds` (needs role
delegation for that role on the deployment identity, which is not currently granted) or assign them in
the access bootstrap. Smoke tests need the same role for the human or worker identity. Deploying the
module itself needs only Contributor on the resource group when `inferenceUserPrincipalIds` is empty.

## DNS and subnet requirements (private mode)

- Private endpoint subnet from the network module (`snet-private-endpoints`, private endpoint network
  policies disabled) and the VNet ID.
- Zones: `privatelink.services.ai.azure.com`, `privatelink.openai.azure.com`,
  `privatelink.cognitiveservices.azure.com`, each linked to the VNet. A VNet can be linked to a zone
  only once. `infra/modules/network.bicep` creates and links these three centrally and exports them as
  `backendPrivateDnsZoneIds`; `infra/platform.bicep` passes that map as `existingPrivateDnsZoneIds`, so
  this module creates only the private endpoint and its zone group. The `cognitiveservices` zone is
  shared with Document Intelligence (INF-03). Standalone use (empty map) creates and links the zones here.
- No agent subnet delegation is needed.
- Going private is a new deployment of the environment, not an in-place switch.

## Cost assumptions

Deployments are pay-as-you-go: no idle charge, cost follows tokens. Azure Retail Prices API,
`swedencentral`, Data Zone, USD per 1M tokens, checked 2026-12-09 (confirm before approval):

| Model | Input | Cached input | Output |
|---|---|---|---|
| gpt-5.4 | 2.75 | 0.275 | 16.50 |
| gpt-5.4-mini | 0.825 | 0.0825 | 4.95 |
| text-embedding-3-small | 0.022 | | |

Diagnostic metrics can add monitoring ingestion cost. The private endpoint adds an
hourly charge plus data processing in private mode.

## Validation

Offline (no Azure credentials):

```powershell
az bicep build --file infra/modules/foundry/main.bicep --stdout > $null
az bicep build-params --file infra/modules/foundry/params/public.fixture.bicepparam --stdout > $null
az bicep build-params --file infra/modules/foundry/params/private.fixture.bicepparam --stdout > $null
python -m pytest tests/unit/test_foundry_module.py
```

Read-only control-plane check of listing and quota (no deployment, no model calls):

```powershell
python scripts/foundry/check_model_availability.py --location swedencentral `
  --model gpt-5.4:2026-03-05:50 --model gpt-5.4-mini:2026-03-17:50 `
  --model text-embedding-3-small:1:50
```

Human-run smoke test (after deployment; never run in CI; sign in with `az login` or run on a worker
with a managed identity holding the OpenAI User role; `pip` install `azure-identity` if missing):

```powershell
python scripts/foundry/smoke_test.py --subscription-id <id> --resource-group <rg> `
  --account-name <ais-token> --network-mode public
```

It checks the control plane (keys off, network mode, Data Zone Standard, guardrails on text models only,
no `Trace`) and calls structured output, image input and embeddings with synthetic inputs, printing only
status and token counts. In private mode run it from a VNet-integrated application or worker host.
After it, confirm in Log Analytics that no prompt or completion text appears.

## Operating notes

- Change models by editing the deployment parameters and redeploying; keep `skuName` `DataZoneStandard`
  and raise capacity only within quota. Region quota and listing are not proof of deployable capacity;
  the first deployment is the real test.
- Deleting the account soft-deletes it; purge before reusing the name in the same subscription.
