# Runbook

Labels: **Available** = exists in the repo today; **Planned [ID]** = depends on that issue, not yet verified. Exact commands are filled in once the owning issue is validated; do not invent them.

## 1. Topology
```
Users (Entra ID, one security group)
   |  public HTTPS
App Service (FastAPI + React) --enqueue--> Storage Queue package-jobs
   |  VNet egress (demo)                         |
   v                                             v
Cosmos DB, Blob, AI Search, Foundry  <---- Function App (Durable Functions, VNet egress in demo)
```
- `dev`: backend services have public endpoints; access is Entra ID + RBAC only, keys disabled.
- `demo`: only the web ingress is public. Backends use private endpoints and private DNS, public network access disabled where supported. This is a fresh deployment, not an in-place switch from `dev`.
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
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
The templates include foundation, Wave 2 and the new **undeployed** INF-04
worker slice. Worker infrastructure uses the existing worker identity, separate
keyless host/deployment storage and DTS only, without an Azure Storage durable
provider fallback. The hello queue starter is disabled by default. There is no
root `azure.yaml`: **do not use `azd up`**.

The [worker runbook](../infra/modules/worker/README.md) documents the offline
package build, manual OIDC/OneDeploy path and a human-triggered synthetic
hello check after separate approval. Six proposed worker runtime assignments
(including the standard poison queue), worker-only bootstrap delegation,
provider registration, actual Flex capacity and costs require separate review.
Code-only approval authorizes none of those Azure changes.

The initial OIDC deployment setup is manual-dispatch only, with plan and cost
review before deployment; see [deployment access](../infra/bootstrap/README.md).
Automatic application deployment on merge remains future INF-05 work.

**Worker-only scope:** use the public-dev `infra/worker.bicep` entry point via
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
- **Azure integration tests**: marked and skipped by default; a human runs them with developer Entra credentials against public `dev`. Never run against real tender data. **Planned**
- **`demo` smoke tests**: run from the VNet-integrated app/workers; CI has no private-network access and only performs Bicep builds. **Planned [NET-01]**

## 5. Manufacturer profile (future, out of band)
- No profile upload feature exists in the MVP, and no real profile is available.
- Without a configured profile blob, profile fields are the literal `[TBD]` and are marked `manufacturer_decision`.
- When a real profile exists, an operator places it in an access-controlled Blob container using their own Entra identity and RBAC, and sets only the blob identifier in configuration. The app reads it with managed identity. Never commit it or put its contents in app settings.
- Schema: `docs/architecture.md` §8 and `config/manufacturer_profile.example.yaml`. **Planned [FND-02]**

## 6. Catalog refresh (Planned [SUG-01], [WEB-02])
Admins upload catalog documents (admin role); a background job re-indexes into `catalog-chunks`. Catalog values appear only as `suggested`, with a catalog reference. Document the exact steps when SUG-01 is validated.

## 7. Change model deployments (Planned [INF-02], [INF-06])
Deployment names and versions are Bicep parameters (reasoning, small, embeddings). To change: validate availability, structured output, vision, quota and capacity for Data Zone Standard EU in `swedencentral` first; update parameters; redeploy; rerun smoke tests; re-run evaluation on synthetic fixtures. Candidate versions in the plan are not a deployment guarantee.

Current issue follow-up status for #5/#10 is tracked in the [Foundry module runbook](../infra/modules/foundry/README.md#evidence-status-user-reported-not-independently-verified):
- User-reported **human-identity** data-plane smoke evidence exists for structured output, vision input and embeddings.
- `Microsoft.DefaultV2` was observed on all three deployments in control-plane metadata.
- This is partial evidence only: managed-identity smoke execution has not been run, and embeddings-policy behavior remains explicitly `UNVERIFIED`.

## 8. Cost visibility (Planned [ORC-01], [WEB-02], [INF-03])
- Per package: token usage and cost estimate stored in the `Job` record and shown in the UI.
- Platform: Azure Cost Management by resource group. Record estimated SKU costs before provisioning.
- Logs contain IDs, counts, durations, tokens and cost only, never content.

## 9. Retention
Packages and outputs are scheduled for deletion after 30 days (Blob lifecycle, Cosmos TTL, background cleanup). Backups and soft-delete mean deletion is not instantaneous. **Planned [RET-01]**
