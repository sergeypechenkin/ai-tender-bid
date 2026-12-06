---
applyTo: "infra/**"
---
# Infrastructure rules (Bicep, azd)

- Bicep modules under `infra/modules/`, entry point `infra/main.bicep`, azd-compatible (`azure.yaml`).
- Parameters: `location` (default `swedencentral`), backend `networkMode` (`public` | `private`, default `public`), model deployment names, `retentionDays` (default 30), `allowedGroupObjectId`.
- **Same templates for both modes.** Backend private endpoints and private DNS are deployed only when `networkMode == 'private'`. The web app keeps public ingress in both modes; private mode adds VNet integration for web-app and Functions egress. CI builds Bicep for both modes. Authenticated `what-if` and private data-plane checks are not assumed in CI.
- Identity: user-assigned managed identities per workload, RBAC role assignments only. Set `disableLocalAuth` / `allowSharedKeyAccess=false` / key auth off on Storage, Cosmos DB, AI Search, Foundry and Document Intelligence in **every** mode.
- Foundry: start from the official samples in `microsoft-foundry/foundry-samples` (`infrastructure/infrastructure-setup-bicep`). Use `40-basic-agent-setup` as the reference for `networkMode=public` and `11-private-network-basic-vnet` for `private`. **Vendor** the needed modules into `infra/modules/foundry/` pinned to a commit SHA; record the URL and SHA in the folder README. Never reference samples remotely.
- Going private is a **new deployment** of the demo environment, not an in-place switch, unless the sample documents an in-place switch. The demo web app remains publicly reachable behind Entra ID and the allowed security group.
- Our own Storage, Cosmos DB and AI Search are created by our modules (not by the Foundry sample). Containers/databases/indexes for the app are separate resources inside them.
- Models: Data Zone Standard (EU) deployments only. Names and versions are parameters, never hard-coded. Validate each model's region, deployment type, structured-output and vision support, quota and deployable capacity before provisioning. Do not configure text content filters on embeddings.
- Private-mode bootstrap and smoke tests run from the VNet-integrated application/workers; do not assume a VNet-connected CI runner.
- Every resource gets diagnostic settings to Log Analytics and standard tags.
- Never put real company, contractor, project or person names in resource names, tags or parameters.
