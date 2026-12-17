// Web app host (INF-07): one Linux App Service serving the FastAPI API and the built React frontend.
// Ingress is public; Entra ID is enforced in the app (src/webapp/auth.py), not by Easy Auth.
// Existing resources are inputs: the web identity and its data-plane grants come from the data modules.
param location string
param tags object
param resourceToken string
param webIdentityId string
param webClientId string
param logAnalyticsWorkspaceId string
param storageBlobEndpoint string
param storageQueueEndpoint string
param cosmosEndpoint string
param searchEndpoint string
param foundryProjectEndpoint string
param reasoningDeployment string
param embeddingsDeployment string
@description('Same value as the data module retentionDays (TRA_RETENTION_DAYS).')
param retentionDays int = 30
@description('Identifiers only: tenant, API audience (application ID of the API app registration), allowed security group.')
param entraTenantId string
param entraAudience string = ''
param allowedGroupId string = ''
param adminRole string = 'Catalog.Admin'
@description('Subnet delegated to Microsoft.Web/serverFarms for private egress; empty when the environment has no VNet.')
param appEgressSubnetId string = ''

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'plan-web-${resourceToken}'
  location: location
  tags: tags
  kind: 'linux'
  // Smallest SKU with VNet integration and Always On; no slots or autoscale are needed for the demo.
  sku: { name: 'B1', tier: 'Basic' }
  properties: { reserved: true }
}

// Identifiers only. There is no key, secret, SAS or connection string setting.
var appSettings = [
  { name: 'TRA_MANAGED_IDENTITY_CLIENT_ID', value: webClientId }
  { name: 'TRA_ENTRA_TENANT_ID', value: entraTenantId }
  { name: 'TRA_ENTRA_AUDIENCE', value: entraAudience }
  { name: 'TRA_ALLOWED_GROUP_ID', value: allowedGroupId }
  { name: 'TRA_ADMIN_ROLE', value: adminRole }
  { name: 'TRA_STORAGE_BLOB_ENDPOINT', value: storageBlobEndpoint }
  { name: 'TRA_STORAGE_QUEUE_ENDPOINT', value: storageQueueEndpoint }
  { name: 'TRA_COSMOS_ENDPOINT', value: cosmosEndpoint }
  { name: 'TRA_SEARCH_ENDPOINT', value: searchEndpoint }
  { name: 'TRA_FOUNDRY_PROJECT_ENDPOINT', value: foundryProjectEndpoint }
  { name: 'TRA_REASONING_DEPLOYMENT', value: reasoningDeployment }
  { name: 'TRA_EMBEDDINGS_DEPLOYMENT', value: embeddingsDeployment }
  { name: 'TRA_RETENTION_DAYS', value: string(retentionDays) }
  { name: 'WEBSITES_PORT', value: '8000' }
  // Linux remote build installs requirements.txt from the ZIP (tools/package_web.py).
  { name: 'SCM_DO_BUILD_DURING_DEPLOYMENT', value: 'true' }
  { name: 'ENABLE_ORYX_BUILD', value: 'true' }
]

resource app 'Microsoft.Web/sites@2024-04-01' = {
  name: 'app-web-${resourceToken}'
  location: location
  tags: tags
  kind: 'app,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${webIdentityId}': {} }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    clientAffinityEnabled: false
    publicNetworkAccess: 'Enabled'
    virtualNetworkSubnetId: empty(appEgressSubnetId) ? null : appEgressSubnetId
    // Only RFC 1918 destinations (the private endpoints) use the VNet; no NAT gateway serves this subnet.
    vnetRouteAllEnabled: false
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      appCommandLine: 'python -m uvicorn src.webapp.main:create --factory --host 0.0.0.0 --port 8000'
      alwaysOn: true
      http20Enabled: true
      healthCheckPath: '/healthz'
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ftpsState: 'Disabled'
      appSettings: appSettings
    }
  }
}

resource scmBasicAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: app
  name: 'scm'
  properties: { allow: false }
}

resource ftpBasicAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: app
  name: 'ftp'
  properties: { allow: false }
}

// Platform and audit logs only. HTTP and console logs carry request paths and query strings
// (package and file names), so they are not exported.
resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: app
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [{ category: 'AllMetrics', enabled: true }]
    logs: [
      { category: 'AppServicePlatformLogs', enabled: true }
      { category: 'AppServiceAuditLogs', enabled: true }
    ]
  }
}

resource planDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: plan
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

output name string = app.name
output hostname string = app.properties.defaultHostName
output planName string = plan.name
