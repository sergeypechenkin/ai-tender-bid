# INF-07 web app hosting

One Linux App Service serves the FastAPI API and the built React frontend (`src/webapp`). Ingress
is public; Entra ID is enforced **in the app** (`src/webapp/auth.py`), not by Easy Auth. Deployed to the shared `dev` environment through `deploy-dev.yml`; publishing and Entra
setup are human steps described below.

## Resources (`infra/modules/web/main.bicep`)
| Resource | Notes |
|---|---|
| `plan-web-<token>` | Linux App Service plan, **Basic B1** (smallest SKU with VNet integration and Always On) |
| `app-web-<token>` | Python 3.12, HTTPS only, TLS 1.2+ (also SCM), FTPS disabled, Always On, health check `/healthz` |
| `basicPublishingCredentialsPolicies` `scm` and `ftp` | Basic authentication disabled; publish with Entra |
| Diagnostic settings (app and plan) | Metrics, plus `AppServicePlatformLogs` and `AppServiceAuditLogs` only |

The app runs as the existing `web` user-assigned identity (`infra/modules/identity.bicep`). Its
data-plane grants already exist in the data modules (Cosmos, Blob, Queue, Search, Foundry), so this
module creates **no identity, role assignment, private endpoint, DNS zone or network resource**:
the deployment is purely additive. `platform.bicep` wires it in every mode; `main.bicep` forwards
the two new parameters.

### Settings: identifiers only
`TRA_MANAGED_IDENTITY_CLIENT_ID`, `TRA_ENTRA_TENANT_ID`, `TRA_ENTRA_AUDIENCE`, `TRA_ALLOWED_GROUP_ID`,
`TRA_ADMIN_ROLE`, `TRA_STORAGE_BLOB_ENDPOINT`, `TRA_STORAGE_QUEUE_ENDPOINT`, `TRA_COSMOS_ENDPOINT`,
`TRA_SEARCH_ENDPOINT`, `TRA_FOUNDRY_PROJECT_ENDPOINT`, `TRA_REASONING_DEPLOYMENT`,
`TRA_EMBEDDINGS_DEPLOYMENT`, `TRA_RETENTION_DAYS`, plus the platform settings `WEBSITES_PORT`,
`SCM_DO_BUILD_DURING_DEPLOYMENT` and `ENABLE_ORYX_BUILD`. No key, secret, SAS or connection string
exists (a test checks the names). The `TRA_` names are the fields of `src/shared/config.py`
(the issue text writes them without the prefix). The app does not start until the Entra
identifiers are set (`TokenVerifier` refuses empty values); see below.

| Parameter | Source |
|---|---|
| `entraTenantId` | defaults to the deployment tenant |
| `entraAudience` | application (client) ID of the API app registration; `deploy-dev.yml` passes the `azure-dev` environment variable `TRA_ENTRA_AUDIENCE` |
| `allowedGroupObjectId` | object ID of the security group; `deploy-dev.yml` passes `TRA_ALLOWED_GROUP_ID` |

Keep those two variables authoritative: app settings are part of the template, so a deployment
with an empty value blanks the setting, and a manual `az webapp config appsettings set` is
overwritten by the next deployment.

### Network
- Public ingress (`publicNetworkAccess=Enabled`); no access restriction, no private endpoint.
- When the environment has a VNet (`networkMode=private`, or `devPrivateBackends`) the app is
  VNet-integrated into the existing delegated `snet-app-egress` subnet (`APP_EGRESS_SUBNET_ID`).
  `vnetRouteAllEnabled=false`: only private (RFC 1918) addresses, that is the private endpoints,
  use the VNet, and their names resolve through the private DNS zones already linked to it.
  Everything else (for example Entra's public key endpoint) leaves directly; the subnet has no NAT
  gateway, so route-all would cut the app off from the internet.
- In `networkMode=public` without `devPrivateBackends` there is no VNet and no integration.

### Cost
Linux B1 is listed at 0.018 USD per hour in `swedencentral` (Azure Retail Prices API, 2026-12-17),
about **13.14 USD per month** (730 hours), one instance, always on. VNet integration and the
platform metrics are free; the diagnostic settings add Log Analytics ingestion of platform/audit
logs and metrics, which is a few MB per month for a demo. Re-check the price before approving.

## Package and publish (human-run; no workflow, no deployment from CI)
`tools/package_web.py` zips an allow-list: `requirements.txt` (`src/webapp/requirements.txt`, the
web runtime dependencies only), `src/shared/*.py`, `src/webapp/*.py`, the chat prompt and the built
frontend under `src/webapp/frontend/dist`. No worker code, parsing libraries, fixtures, tests,
infrastructure or local settings. Azure installs `requirements.txt` with a Linux remote build
(Oryx); do not upload locally built dependencies.

The frontend reads its Entra identifiers at **build** time (identifiers only, no secrets):
```powershell
$ErrorActionPreference = "Stop"
Remove-Item "$env:TEMP\web.zip" -ErrorAction SilentlyContinue
cd src\webapp\frontend
Remove-Item dist -Recurse -Force -ErrorAction SilentlyContinue
$env:VITE_ENTRA_TENANT_ID = "<tenant-id>"
$env:VITE_ENTRA_CLIENT_ID = "<spa-app-client-id>"
$env:VITE_API_SCOPE       = "api://<api-app-client-id>/access_as_user"
npm ci; if ($LASTEXITCODE) { throw "npm ci failed" }
npm run build; if ($LASTEXITCODE) { throw "frontend build failed" }
cd ..\..\..
python tools\package_web.py --output "$env:TEMP\web.zip"; if ($LASTEXITCODE) { throw "packaging failed" }
az login
az webapp deploy --resource-group <resource-group> --name <web-app-name> `
  --src-path "$env:TEMP\web.zip" --type zip
```
`VITE_MOCK_PENDING` stays at its default `true` until the processing pipeline is enabled (see the
[frontend notes](../../../src/webapp/README.md#frontend-web-02)). `<web-app-name>` and the hostname
are the deployment outputs `WEB_APP_NAME` and `WEB_APP_HOSTNAME`.

The SCM (Kudu) endpoint is **public** and not restricted by this change; basic authentication is
off, so publishing needs an Entra identity with *Website Contributor* (or Contributor) on the web
app. The first publish runs the remote build and starts
`python -m uvicorn src.webapp.main:create --factory --host 0.0.0.0 --port 8000`.

## Entra ID setup (human steps, placeholders only)
Needs permission to create app registrations and groups. Replace every `<placeholder>`; never
commit the real values. The app expects v2 access tokens whose `aud` is the API app's client ID,
whose issuer is the tenant, with the allowed group in `groups` and administrators carrying the
`Catalog.Admin` role in `roles`.

```powershell
$webHost = "<web-app-hostname>"            # WEB_APP_HOSTNAME output

# 1. Security group and members (the single allowed group)
$group = az ad group create --display-name "<group-name>" --mail-nickname "<group-mail-nickname>" --query id -o tsv
az ad group member add --group $group --member-id "<user-object-id>"

# 2. App registrations: API first (its client ID is the audience), then the SPA
$api = az ad app create --display-name "<api-app-name>" --sign-in-audience AzureADMyOrg | ConvertFrom-Json
$spa = az ad app create --display-name "<spa-app-name>" --sign-in-audience AzureADMyOrg | ConvertFrom-Json
$scopeId = [guid]::NewGuid().ToString(); $roleId = [guid]::NewGuid().ToString()

# 3. API app: identifier URI, v2 tokens, group claim, the access_as_user scope and the Catalog.Admin role
$apiSettings = @{
  requestedAccessTokenVersion = 2
  oauth2PermissionScopes = @(@{
    id = $scopeId; value = "access_as_user"; type = "User"; isEnabled = $true
    adminConsentDisplayName = "Use the Tender Response Assistant API"
    adminConsentDescription = "Allows the app to call the API on behalf of the signed-in user."
    userConsentDisplayName = "Use the Tender Response Assistant"
    userConsentDescription = "Allows the app to call the API on your behalf."
  })
}
@{
  identifierUris = @("api://$($api.appId)")
  groupMembershipClaims = "SecurityGroup"
  api = $apiSettings
  appRoles = @(@{
    id = $roleId; value = "Catalog.Admin"; displayName = "Catalog administrator"
    description = "Can upload and remove Manufacturer catalog files."
    isEnabled = $true; allowedMemberTypes = @("User")
  })
} | ConvertTo-Json -Depth 8 | Set-Content "$env:TEMP\api-app.json"
az rest --method PATCH --url "https://graph.microsoft.com/v1.0/applications/$($api.id)" `
  --headers "Content-Type=application/json" --body "@$env:TEMP\api-app.json"

# 3b. Pre-authorise the SPA for the scope (no consent prompt). A separate call: Graph checks the scope
#     ID against scopes that already exist, so if it is rejected as unknown, wait a minute and repeat.
$apiSettings.preAuthorizedApplications = @(@{ appId = $spa.appId; delegatedPermissionIds = @($scopeId) })
@{ api = $apiSettings } | ConvertTo-Json -Depth 8 | Set-Content "$env:TEMP\api-preauth.json"
az rest --method PATCH --url "https://graph.microsoft.com/v1.0/applications/$($api.id)" `
  --headers "Content-Type=application/json" --body "@$env:TEMP\api-preauth.json"

# 4. SPA app: redirect URIs of the web app (the frontend signs in with its origin) and local development
@{
  spa = @{ redirectUris = @("https://$webHost", "https://$webHost/", "http://localhost:5173") }
  requiredResourceAccess = @(@{ resourceAppId = $api.appId; resourceAccess = @(@{ id = $scopeId; type = "Scope" }) })
} | ConvertTo-Json -Depth 8 | Set-Content "$env:TEMP\spa-app.json"
az rest --method PATCH --url "https://graph.microsoft.com/v1.0/applications/$($spa.id)" `
  --headers "Content-Type=application/json" --body "@$env:TEMP\spa-app.json"

# 5. Service principals (the SPA needs one to sign users in), then give an administrator (user or group)
#    the Catalog.Admin role
az ad sp create --id $spa.appId | Out-Null
$apiSp = az ad sp create --id $api.appId | ConvertFrom-Json
@{ principalId = "<admin-user-object-id>"; resourceId = $apiSp.id; appRoleId = $roleId } |
  ConvertTo-Json | Set-Content "$env:TEMP\role.json"
az rest --method POST --url "https://graph.microsoft.com/v1.0/servicePrincipals/$($apiSp.id)/appRoleAssignedTo" `
  --headers "Content-Type=application/json" --body "@$env:TEMP\role.json"

# 6. Identifiers to hand over: $api.appId (audience), $spa.appId (SPA client ID), $group, the tenant ID
Remove-Item "$env:TEMP\api-app.json", "$env:TEMP\api-preauth.json", "$env:TEMP\spa-app.json", "$env:TEMP\role.json"
```
Then set the `azure-dev` environment variables `TRA_ENTRA_AUDIENCE` (= API app client ID) and
`TRA_ALLOWED_GROUP_ID` (= group object ID) and run `deploy-dev.yml` (plan, review, deploy);
use the SPA client ID and the API scope for the frontend build above. If sign-in reports
`AADSTS50011`, the redirect URI registered in step 4 differs from the site origin. A user in more
than 200 groups gets no `groups` claim (overage) and is answered 403 by the API; use
`groupMembershipClaims = "ApplicationGroup"` with the group assigned to the API's enterprise
application if that matters.

## Human-run acceptance (not run by agents or CI)
After the infrastructure deployment, the publish and the Entra setup:
1. `GET https://<web-app-hostname>/healthz` returns `{"status":"ok"}` and `GET /api/packages`
   without a token returns 401.
2. Open `https://<web-app-hostname>/` and sign in as a member of the group: the package list loads
   (a read of the **private** Cosmos DB) and a small synthetic upload succeeds (the **private**
   Storage account). Chat additionally exercises private Search and Foundry, but only after the
   pipeline has indexed a package **and** the frontend was rebuilt with `VITE_MOCK_PENDING=false`
   (otherwise the browser simulates chat); alternatively call `POST /api/packages/{id}/chat` directly.
3. Sign in as a user who is **not** in the group: the API answers 403 ("User is not in the allowed
   security group") and no package data is shown.
4. As a `Catalog.Admin`, the catalog page can upload; as a group member without the role, the
   API answers 403 on `/api/catalog/*`.
5. Diagnostics: the app's platform and audit logs and metrics appear in Log Analytics; confirm no
   HTTP/console log category is exported.

## Known limitations
- **Not live-accepted.** Offline checks compile the Bicep, inspect the compiled
  properties, build the package and import the app and its Azure backends from the extracted files.
  Installing `requirements.txt` in a clean environment was a one-off manual check, not part of
  CI (`pip install -r requirements.txt` from the extracted ZIP, then import `src.webapp.main` and
  `src.webapp.azure_backends`). The Oryx build, the startup command and the private paths are
  only proven by the human run above.
- Single B1 instance: no SLA, no slots, a short outage on each publish and restart.
- Uploads stream through the app, and App Service closes a request after about 230 seconds without
  a response; very large uploads on a slow link can hit that limit.
- The SCM endpoint is public (basic authentication off, Entra and RBAC required); an IP
  restriction is not configured.
- HTTP and console logs are not exported because they include request paths and query strings
  (package and file names); only platform and audit logs and metrics are.
- Frontend identifiers are fixed at build time; changing the SPA registration needs a rebuild.
- The `deploy-private-dev.yml` workflow (fresh environments, not the shared `dev`) does not pass the
  Entra identifiers, so a web app created there stays unconfigured until they are supplied.
- The existing `tender-web-package-write` Cosmos role (WEB-01) has no `readChangeFeed`; if the
  human-run package list is refused with 403, that grant needs a separate, reviewed change to an
  existing resource (this change is additive only).
- Changes to the shared environment: this is the first web resource; the what-if against the live
  resource group shows only the six new web resources as creations (plan, site, the two
  publishing-credential policies and two diagnostic settings). The existing resources keep the
  same what-if differences that the current `main` already shows (read-only properties and
  defaults that Azure reports as changes); none is introduced here.
