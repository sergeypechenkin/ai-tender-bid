---
applyTo: "infra/**"
---
# Infrastructure rules (Bicep, azd)

- Bicep modules under `infra/modules/`, entry point `infra/main.bicep`, azd-compatible (`azure.yaml`).
- Parameters: `location` (default `swedencentral`), `networkMode` (`public` | `private`, default `public`), model deployment names, `retentionDays` (default 30), `allowedGroupObjectId`.
- **Same templates for both modes.** Private endpoints, private DNS zones and VNet integration are deployed only when `networkMode == 'private'`. CI runs `what-if` for both modes.
- Identity: user-assigned managed identities per workload, RBAC role assignments only. Set `disableLocalAuth` / `allowSharedKeyAccess=false` / key auth off on Storage, Cosmos DB, AI Search, Foundry and Document Intelligence in **every** mode.
- Foundry: start from the official samples in `microsoft-foundry/foundry-samples` (`infrastructure/infrastructure-setup-bicep`). Use `40-basic-agent-setup` as the reference for `networkMode=public` and `11-private-network-basic-vnet` for `private`. **Vendor** the needed modules into `infra/modules/foundry/` pinned to a commit SHA; record the URL and SHA in the folder README. Never reference samples remotely.
- Going private is a **new deployment** of the demo environment, not an in-place switch, unless the sample documents an in-place switch.
- Our own Storage, Cosmos DB and AI Search are created by our modules (not by the Foundry sample). Containers/databases/indexes for the app are separate resources inside them.
- Models: Data Zone Standard (EU) deployments only. Names are parameters, never hard-coded.
- Every resource gets diagnostic settings to Log Analytics and standard tags.
- Never put real company, contractor, project or person names in resource names, tags or parameters.
