# Dev deployment access

One-time bootstrap is performed by a human-authorized administrator using Entra
credentials. Never give deployment agents subscription Owner permissions or
client secrets.

## Bootstrap

Run from the repository root, against the explicitly selected subscription:

```powershell
$repository = gh repo view --json nameWithOwner --jq .nameWithOwner
if ($LASTEXITCODE -ne 0) { throw 'Cannot determine repository' }
$subjectPrefix = gh api "repos/$repository/actions/oidc/customization/sub" --jq .sub_claim_prefix
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($subjectPrefix) -or $subjectPrefix -eq 'null') {
  throw 'Cannot determine the exact GitHub OIDC subject prefix; inspect repository OIDC settings'
}
az deployment sub create --name tender-dev-access --location swedencentral `
  --template-file infra\bootstrap\main.bicep `
  --parameters githubSubjectPrefix=$subjectPrefix
```

Do not construct a subject from the repository name alone. Repositories using
immutable subjects include owner and repository IDs in the prefix. The credential
must match the exact emitted subject with `:environment:azure-dev` appended.
For customized subjects without a reported prefix, inspect the emitted claims
and adapt the credential explicitly; never silently fall back to a guessed subject.

This creates only `rg-tender-dev`, `rg-tender-bootstrap`, the deployment identity,
its GitHub environment federation, and scoped role assignments. It does not
deploy the platform services. The bootstrap identity lives outside the resource
group the deployment identity can manage.

Configure a GitHub environment named `azure-dev`, allow only the `main` branch
(not tags), and set environment variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`,
and `AZURE_SUBSCRIPTION_ID` from the bootstrap outputs. These identifiers are
not secrets. No required reviewer is configured under the approved autonomous
dev policy.

The identity has Contributor on `rg-tender-dev`, plus RBAC Administrator
conditioned to assign/revoke only Key Vault Secrets User to service principals
within that group. It cannot grant itself Owner or manage its own federation.
This initial bootstrap needs no workload identities.

## Opt-in workload role delegation

After the web and worker managed identities exist, an administrator can
re-run the same bootstrap with their principal IDs (look them up, never commit
them):

```powershell
az deployment sub create --name tender-dev-access --location swedencentral `
  --template-file infra\bootstrap\main.bicep `
  --parameters githubSubjectPrefix=$subjectPrefix `
  --parameters workloadPrincipalIds="['<web-principal-id>','<worker-principal-id>']"
```

`workloadPrincipalIds` defaults to empty, which keeps Key-Vault-only
delegation. When supplied it must contain exactly two distinct GUIDs; anything
else fails the deployment rather than broadening or silently ignoring it.
Both assignment creation and deletion are then restricted to those principals,
`ServicePrincipal` type, and exactly nine role IDs: Key Vault Secrets User,
Storage Blob Data Contributor/Reader, Storage Queue Data Contributor/Message
Sender, Search Index Data Reader/Contributor, Cognitive Services User and
Cognitive Services OpenAI User. Search Service Contributor, Cosmos roles
(native SQL grants use Contributor's control-plane permissions), management
roles and subscription grants are not delegated. Reverting means re-running
without the parameter. Resource names, role assignment names and federation
are unchanged. Offline checks: `pytest tests/unit/test_bootstrap_access.py`.

## INF-04 worker-only extension (optional delegation, not applied by default)

The additional `enableWorkerRoleDelegation` parameter defaults to `false`.
Only after separate exact permission approval may an administrator opt in,
retaining the approved `workloadPrincipalIds` from the Wave 2 invocation and
adding `--parameters enableWorkerRoleDelegation=true`.

The root resolves the **existing** dev worker identity from ARM using the same
resource-token naming as the platform. No caller-supplied array of principals
receives the new role types. A separate OR branch permits only that worker,
`ServicePrincipal` type, to receive Storage Blob Data Owner, Storage Table Data
Contributor, Monitoring Metrics Publisher and Durable Task Data Contributor.
The branch is identical for request/create and resource/delete checks; the nine
existing delegated roles and their principal filter are not expanded. Scope
remains `rg-tender-dev`. Both original defaults and assignment names are unchanged.
Reapplying with the flag false removes this extra delegation, not existing
runtime role assignments.

The worker requires five original proposed runtime grants plus one newly
identified poison-queue grant, detailed in the [worker runbook](../modules/worker/README.md).
The Queue Data Contributor type is already in the Wave 2 allowlist; the sixth
grant is on `package-jobs-poison` only. No source-storage account-wide grant,
Reader/management role, Search Service Contributor or human role is added.
Do not apply these code changes under the code-only implementation approval.

## Agent procedure

Only the designated deployment agent dispatches `deploy-dev.yml` on `main`.
Other agents implement changes and submit them through the normal PR process.
Do not use the local administrator's Azure CLI session for agent deployments.

1. Review the approved issue scope and estimate the monthly cost of the
   resources being introduced. An open issue is not itself proof of approval.
2. Dispatch `operation=plan`, with the issue number and content-free cost
   review. Download and review the `deployment-plan` artifact.
3. If the plan is within approved scope and cost, dispatch `operation=deploy`
   with the successful plan run ID and identical issue/cost review.
4. The workflow verifies a successful plan from the same workflow and exact
   commit. A changed `main` requires a new plan. Deployments are serialized.

The workflow uses resource-group-scoped `infra/platform.bicep`, fixed to `dev`,
`private` networking, `keyVaultSoftDeleteDays=30` and `swedencentral`, with incremental
deployment and the peering/DNS parameters from the `azure-dev` environment variables
(see the [runbook](../../docs/runbook.md#3-deploy-dev-infrastructure)). The
existing subscription-scoped `infra/main.bicep` remains an administrator entry point.

Scope and cost review are the designated agent's responsibility, not automatic
approval inferred from workflow inputs. Contributor includes destructive
permissions inside the dev group; incremental mode does not prevent all
replacements. Destructive changes require separate human approval. Budgets are
not spending caps. Region is constrained by reviewed templates, not Azure Policy.
No Azure integration tests are authorized by deployment permission; those remain
human-run or run by a deployed environment.

## Validation and revocation

A successful plan run verifies GitHub OIDC login and Azure what-if access
without deploying platform services. Successful compilation alone does not.
Keep the environment main-only: weakening it expands who can obtain Azure tokens.
GitHub administrators can change environment/workflow rules, so this is not an
isolation boundary against repository administrators.

To revoke access, an administrator removes the
`github-azure-dev` federated credential from `id-tender-dev-deploy` in
`rg-tender-bootstrap` and removes its two dev role assignments. Do not delete
resource groups as an access-revocation shortcut.
