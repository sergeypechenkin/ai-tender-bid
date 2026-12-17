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
| `embeddingDeployment` | `embeddings`: `text-embedding-3-small` `1`, 50 | Bicep sends no policy (`null`); ARM reports `Microsoft.DefaultV2` anyway, see the embeddings finding. |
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
- `public` (compile fixtures only): public endpoint with Entra auth. `private` (used by `dev`): `publicNetworkAccess: Disabled`, default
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
- The single-environment in-place migration is being prepared. Review the
  Foundry-specific migration and rollback before applying; private connectivity
  and existing project behavior have not been validated in that configuration.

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

Human-run smoke test (after deployment; never run in CI; from a machine on the peered network, signed in with `az login` or
a managed identity holding the OpenAI User role; `pip` install `azure-identity` if missing). The `dev` account is private, so pass `--network-mode private`
(the default is `public`). `scripts/foundry/validate_models.py` ([below](#inf-06-model-validation-runbook-human-run)) runs the same checks and more in one pass without arguments:

```powershell
python scripts/foundry/smoke_test.py --subscription-id <id> --resource-group <rg> `
  --account-name <ais-token> --network-mode private
```

It checks the control plane (keys off, network mode, Data Zone Standard, guardrails on text models only,
no `Trace`) and calls structured output, image input and embeddings with synthetic inputs, printing only
status and token counts. It must run from the peered network (or a VNet-integrated host).
After it, confirm in Log Analytics that no prompt or completion text appears.

## Human acceptance runbook (INF-02, prerequisites for INF-06)

Nothing below is run by CI or by an agent. Use synthetic data only. Record results (PASS/FAIL lines,
deployment metadata, quota numbers) in the issue, never prompts or completions.

### What each credential can prove

The `dev` account is private (public access disabled), so a developer credential only works from a machine on the peered network that resolves the private endpoint; a laptop elsewhere cannot reach the data plane.

| Check | Developer credential (`az login`, from a peered machine) | Workload managed identity (web or Functions) |
|---|---|---|
| Control plane: keys off, Data Zone Standard, region, guardrail policy per deployment, metrics-only diagnostics, quota/listing | Yes (needs Reader on the account/subscription) | No: workloads hold no Reader role by design |
| Data plane: structured output, vision, embeddings | Proves the model/deployment and the OpenAI User role of the **human** only | Required for acceptance ("using managed identity") |
| Role assignment of the web and worker identities | No | Only by a call made as that identity |
| Private endpoint, DNS and VNet-integrated egress (shared private `dev`) | Partly: a peered machine shows the endpoint resolves privately, not that the workloads' egress works | Only from the VNet-integrated host |
| Web identity vs worker identity separation (negative checks) | No | Needs one run per identity |

The script prints the token principal (`oid`, `idtyp`, `managed_identity=`). `--require-managed-identity`
fails for developer tokens; `--expect-principal-id <identity principalId>` pins the exact identity.

### Missing MI-bound execution mechanism (blocker for the "managed identity" criterion)

No workload-bound way to run these scripts exists yet: Flex Consumption provides no SSH/exec shell,
the existing function app only does a synthetic ID-only hello, and no agent-added endpoint may be created
here (shared runtime files are out of scope). Do **not** work around this by attaching the web identity
to the worker, granting a developer the workload identity, sharing tokens, or creating keys/SAS. The
needed piece is an MI-bound acceptance entry point (for example a Functions-hosted, ID-only acceptance
function that imports `scripts/foundry` logic, run once as the worker identity and once as the web
identity) owned by the worker/runtime issues (tracked in the runbook as outstanding). Until it exists,
managed-identity data-plane acceptance for #5 and the #10 validation stays **open**; the steps below
give partial evidence only.

### Embeddings policy finding (DefaultV2 reported on all three deployments)

- Bicep sets `raiPolicyName: null` for embeddings (no explicit attachment) and the text policy explicitly for text models.
- Microsoft Learn, [Default safety policies in Microsoft Foundry](https://learn.microsoft.com/en-us/azure/foundry/guardrails/default-safety-policies)
  (updated 2026-10-09): default safety policies "apply to all models, except transcription models". This makes an
  inherited default plausible, but it is an inference: ARM reporting `Microsoft.DefaultV2` cannot distinguish an
  explicit attachment from a service-inherited default (and no source states how `null` is resolved).
- Not established: deployment intent, or whether DefaultV2 filters anything on embeddings. The page documents
  DefaultV2 settings only for text, vision chat, image generation and audio models, with no embeddings section.
- Consequently the rule "no text content filter on embeddings" is **not verified**. The smoke test no longer
  treats the default as a violation (it fails only for another policy, `--default-policy`) but prints an
  `UNVERIFIED:` line and its control-plane PASS means only "no violations detected". Text deployments must still
  carry a policy.
- Human follow-up: record the observation as unverified in #5/#10; obtain Microsoft documentation or support
  confirmation of effective embeddings behavior, or accept DefaultV2 as a documented service default.

### Steps (developer credential from a peered machine: partial evidence)

1. `az login`; confirm the signed-in user has Reader plus Cognitive Services OpenAI User on the account.
2. Control plane (expected: `PASS: control plane configuration (no violations detected)`, plus an `UNVERIFIED:` line for the embeddings policy, then one
   `deployment ...` line per model with `DataZoneStandard`, expected model/version, `state=Succeeded`):
   ```powershell
   python scripts/foundry/smoke_test.py --mode control-plane --subscription-id <id> `
     --resource-group <rg> --account-name <ais-token> --network-mode private
   ```
   It fails on enabled keys, wrong network mode, non-`DataZoneStandard` SKU, a missing text guardrail
   policy, an embeddings policy other than the service default, any enabled log category, a region other than
   `swedencentral`, or a provisioning state other than `Succeeded`.
3. Data plane (expected: `INFO: data-plane principal ... idtyp=user managed_identity=False`, then `PASS`
   for structured output, image input and embeddings with token counts and vector dimensions only):
   ```powershell
   python scripts/foundry/smoke_test.py --mode data-plane --subscription-id <id> `
     --resource-group <rg> --account-name <ais-token>
   ```
4. Region, quota and listing (expected: `OK:` per model; this is not proof of capacity):
   ```powershell
   python scripts/foundry/check_model_availability.py --location swedencentral `
     --model gpt-5.4:2026-03-05:50 --model gpt-5.4-mini:2026-03-17:50 `
     --model text-embedding-3-small:1:50
   ```
   Deployable capacity is confirmed only by the deployment having `state=Succeeded` (step 2) after
   deploying with the requested capacity. If a deployment fails for capacity, record the error and
   try lower capacity or another candidate (INF-06).
5. Guardrails: step 2 verifies a policy is attached to each text deployment and that embeddings carry no policy other than `Microsoft.DefaultV2`; the default itself is reported `UNVERIFIED` (see below).
   Then in the Foundry portal (Guardrails and controls) confirm the policy is `Microsoft.DefaultV2`
   or the intended one and its filters are enabled. Do not send harmful prompts to prove blocking.
6. Content-free telemetry: the `resource-log categories` check fails (but does not block the smoke tests, which use synthetic inputs) when any resource-log category is enabled. On this subscription a governance policy creates a `setByPolicy-...` diagnostic setting with `allLogs` that the repository cannot remove; it is reported by name. Then, in Log
   Analytics, run a query that only counts rows for the account (for example
   `AzureDiagnostics | where ResourceProvider == "MICROSOFT.COGNITIVESERVICES" | summarize count() by Category`)
   and expect zero rows or `AllMetrics`-style metrics only; also confirm no Application Insights
   component is linked and no agent tracing is enabled on the project.

### Steps (managed identity): after an MI-bound execution mechanism exists

Run `--mode data-plane --require-managed-identity --expect-principal-id <web or worker principalId>`
once as the worker identity and once as the web identity, in `dev` from the VNet-integrated host
(expect `managed_identity=True`, `idtyp=app`, three `PASS` lines). Control-plane checks stay a
developer/operator step with Reader. A permission failure (`HTTP 401/403`) for either identity means the
OpenAI User assignment is missing or not yet propagated; fix via the access bootstrap, not with keys.

### Evidence status (user-reported, not independently verified)

| Item | Status |
|---|---|
| `check_model_availability.py`, `swedencentral`, intended subscription | User reported `OK` for `gpt-5.4` `2026-03-05`, `gpt-5.4-mini` `2026-03-17` and `text-embedding-3-small` `1`: listed with a `DataZoneStandard` SKU and at least 50K TPM quota remaining. Raw output not attached; attach it to the issue. |
| Deployable capacity | **Not proven.** Remaining quota is an allowance, not a capacity guarantee. Only a deployment reaching `state=Succeeded` shows it. |
| Control-plane smoke (guardrails, keys off, diagnostics, region) | User reported the earlier smoke run's control-plane check failed solely because embeddings reported `Microsoft.DefaultV2` (the criterion was then corrected, see the embeddings finding); fresh read-only ARM metadata reportedly showed `Microsoft.DefaultV2` on all three deployments. Not re-run with the corrected script; other control-plane results (keys off, region, diagnostics) were not reported. Raw output not attached. |
| Data-plane smoke (structured output, vision, embeddings) | User reported PASS for structured output, vision input and embeddings using a human (developer) identity (`idtyp=user`, `managed_identity=False`). Raw output not attached; not independently verified. This is **not** managed-identity acceptance and does not show the workload identities hold the OpenAI User role. |
| Managed-identity run | Not run; not possible yet (missing MI-bound mechanism). |

Embeddings policy: observed `Microsoft.DefaultV2`; origin and effective behavior unverified (see finding).
So #5 acceptance and the INF-06 (#10) "tested capacity" and smoke criteria remain open; the human-identity data-plane
result is partial evidence only. #10 may use the
availability result above as its listing/quota input.

### Prerequisites for INF-06 (model validation)

INF-02 deployed and `state=Succeeded` for the candidate versions; the availability/quota output for
every candidate (and alternatives if one is missing in `DataZoneStandard`); the deployment metadata lines
from step 2 and the three data-plane PASS results recorded per model/version/capacity; confirmation
the recorded `UNVERIFIED` embeddings-policy outcome (resolved or accepted as a service default); and the managed-identity run above for any
statement that the workload identity works.

## INF-06 model validation runbook (human-run)

`scripts/foundry/validate_models.py` runs the INF-06 checks in one pass against the candidates in
`infra/model-deployments.json` (the same file the Bicep reads, so the validated combination is the
deployed one). It never deploys and never runs in CI; its unit tests cover only the pure checks.
**No live results are recorded in this repository**; until a human runs it, the INF-06 acceptance
criterion is open.

Prerequisites: INF-02 deployed (`state=Succeeded`); a machine on the peered network whose DNS resolves
the account's private endpoint (the script's first step fails otherwise, because public access is
disabled); Python with `pip install azure-identity` (the Azure CLI is **not** needed). Sign in with
`DefaultAzureCredential`: on an Azure VM with a managed identity it uses that identity (no login);
elsewhere run `az login` first. The signed-in identity needs these roles:

| Scope | Role (or actions) | Used for |
|---|---|---|
| Subscription | `Reader` (or a custom role with `Microsoft.CognitiveServices/locations/models/read` and `Microsoft.CognitiveServices/locations/usages/read`) | regional model listing and quota (subscription-level, so account-scoped Reader is not enough); also finds the subscription |
| Foundry account | `Reader` (inherited from the subscription role; also needs `Microsoft.Insights/diagnosticSettings/read`, included in Reader) | account, deployments and diagnostic settings (control plane) |
| Foundry account | `Cognitive Services OpenAI User` | structured output, image and embeddings calls (data plane) |

An authorization failure on the listings is reported as a failed `model listing and quota` step.
Synthetic inputs only.

If the control-plane check finds a non-`DataZoneStandard` deployment (for example `GlobalStandard`), a
failed candidate check or (in private mode) a non-private endpoint, the script reports
`data-plane smoke tests: FAIL (skipped ...)` and sends no inference requests.

```powershell
python scripts/foundry/validate_models.py --output $env:TEMP\inf06-validation.json
```

The subscription (the only enabled one the identity can see, or `AZURE_SUBSCRIPTION_ID`), the resource
group (`rg-tender-dev`) and the Foundry account (the only `AIServices` account in it) are discovered.
Pass `--subscription-id`, `--resource-group` or `--account-name` only to override.

Optionally add `--also-check NAME:VERSION:K_TPM` (repeatable) to list and quota-check an alternative
(for example a lower-cost model) without deploying or calling it. `--network-mode public` exists only for a
publicly reachable account; the `dev` account is private.

What it records (statuses, token counts, vector sizes and metadata only; never prompts or completions):

| Step | Pass means |
|---|---|
| candidates are Data Zone Standard | `skuName` is `DataZoneStandard` for all three candidates (never Global Standard) |
| endpoint resolves to a private address | the caller is on the private path |
| listing and quota (per candidate) | listed in `swedencentral` with a `DataZoneStandard` SKU and quota remaining of at least the capacity |
| deployed combinations and control plane | deployed model, version, SKU and capacity equal the candidates, `state=Succeeded`, keys off, network mode, guardrail policy on text models, no other policy on embeddings, metrics-only diagnostics, region |
| structured output (reasoning, classifier) | strict JSON-schema response parses to the expected value |
| image input (classifier) | the vision fallback model answers about a synthetic image |
| embeddings | a vector is returned (dimensions recorded) |

**Tested capacity** is the deployed capacity (K TPM) that reached `Succeeded` plus data-plane calls not
throttled (HTTP 429 is reported as a capacity/quota failure). Listing and quota alone are not capacity.
If a candidate fails, record the error, try lower capacity or an alternative (check it with
`--also-check`, compare prices in the table above), update `infra/model-deployments.json`, redeploy and rerun.

Paste the printed Markdown (model/version/deployment table, quota, capacity, step results) into issue
#10. The embeddings guardrail stays reported `UNVERIFIED` (see the finding above) and is not a PASS.
The run uses the caller's token: with a developer identity it shows `idtyp=user`; it is not managed-identity
acceptance (see the blocker above). Afterwards confirm in Log Analytics that no prompt or completion text appears.

## Operating notes

- Change models by editing the deployment parameters and redeploying; keep `skuName` `DataZoneStandard`
  and raise capacity only within quota. Region quota and listing are not proof of deployable capacity;
  the first deployment is the real test.
- Deleting the account soft-deletes it; purge before reusing the name in the same subscription.
