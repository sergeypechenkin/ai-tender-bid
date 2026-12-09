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
- Mode is selected by the available Bicep `networkMode` parameter (`public` | `private`). Only foundation resources exist so far [INF-01]; the complete topology remains planned.

## 2. Prerequisites (Planned [INF-01..INF-05])
- Azure subscription with quota for the Foundry model deployments in `swedencentral` (Data Zone Standard EU, never Global Standard); validate per [INF-06].
- Entra ID: one security group of allowed users and an admin app role.
- Tooling: Azure CLI, `azd`, Python 3.12, Node.js.
- GitHub Actions uses OIDC federated credentials; no stored secrets.

## 3. Deploy `dev`

**Available today (INF-01 foundation only, validated without Azure credentials)**, from the repo root; entry template is subscription-scoped, Bicep 0.46.1:
```powershell
az bicep build --file infra\main.bicep --stdout > $null
az bicep build-params --file infra\main.public.bicepparam --stdout > $null
az bicep build-params --file infra\main.private.bicepparam --stdout > $null
```
The foundation deploys only the resource group, monitoring, Key Vault, managed identities, and (private mode) the VNet with Key Vault private endpoint and DNS. It does not deploy compute, VNet integration, or the remaining data/AI services. Exact human-run deployment instructions live in `infra/README.md`; follow that file, not this one. There is no root `azure.yaml` yet, so **`azd up` does not work today**.

**Planned [INF-02..INF-05]: end-to-end deployment.** Intended flow, to be replaced by validated commands:
1. Sign in with `az login` and `azd auth login` (Entra ID; no keys).
2. Create an `azd` environment for `dev`, set subscription, region `swedencentral`, `networkMode=public`, and the allowed security group.
3. `azd up` provisions infra and deploys the Function App and web app.
4. Run the human-run smoke tests (hello-world orchestration; unauthenticated and out-of-group users rejected).
5. Verify model deployments (structured output, vision, embeddings) with managed identity.

The initial OIDC deployment setup is manual-dispatch only, with plan and cost
review before deployment; see [deployment access](../infra/bootstrap/README.md).
Automatic application deployment on merge remains future INF-05 work.

## 4. Testing: mocked local vs Azure integration
- **Unit tests (local, mocked)**: no Azure, no storage emulator with shared keys. Commands: see README quick start (`ruff check .`, `ruff format --check .`, `mypy`, `pytest`). Validated with a placeholder test only; hosted Python 3.12 CI has passed.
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

## 8. Cost visibility (Planned [ORC-01], [WEB-02], [INF-03])
- Per package: token usage and cost estimate stored in the `Job` record and shown in the UI.
- Platform: Azure Cost Management by resource group. Record estimated SKU costs before provisioning.
- Logs contain IDs, counts, durations, tokens and cost only, never content.

## 9. Retention
Packages and outputs are scheduled for deletion after 30 days (Blob lifecycle, Cosmos TTL, background cleanup). Backups and soft-delete mean deletion is not instantaneous. **Planned [RET-01]**
