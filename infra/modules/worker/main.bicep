// Adapted from the pinned Functions reference documented in README.md.
param location string
param tags object
param resourceToken string
@allowed(['public', 'private'])
param networkMode string = 'public'
param devPrivateBackends bool = false
param workerIdentityId string
param workerClientId string
param workerPrincipalId string
param appInsightsName string
param logAnalyticsWorkspaceId string
param storageQueueEndpoint string
param storageBlobEndpoint string
param cosmosEndpoint string
param searchEndpoint string
param documentIntelligenceEndpoint string
param foundryProjectEndpoint string
param classifierDeployment string
param reasoningDeployment string
param embeddingsDeployment string
@description('Same value as the data module retentionDays; the web app must use it too (TRA_RETENTION_DAYS).')
param retentionDays int = 30
@description('NCRONTAB schedule of the catalog refresh (TRA_CATALOG_REFRESH_SCHEDULE). A catalog upload becomes searchable at the next run; lower it to force a refresh sooner.')
param catalogRefreshSchedule string = '0 */30 * * * *'
param workerEgressSubnetId string = ''
param privateEndpointSubnetId string = ''
param privateDnsZoneIds object = {}

var isPrivate = networkMode == 'private'
var corePrivate = isPrivate || devPrivateBackends

module storage 'host-storage.bicep' = {
  name: 'worker-host-storage'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    isPrivate: corePrivate
    workerPrincipalId: workerPrincipalId
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    privateEndpointSubnetId: privateEndpointSubnetId
    privateDnsZoneIds: privateDnsZoneIds
  }
}

module scheduler 'scheduler.bicep' = {
  name: 'worker-scheduler'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    isPrivate: isPrivate
    workerPrincipalId: workerPrincipalId
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    privateEndpointSubnetId: privateEndpointSubnetId
    privateDnsZoneId: isPrivate ? privateDnsZoneIds['privatelink.durabletask.io'] : ''
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}

var metricsPublisherRoleId = '3913510d-42f4-4e42-8a64-420c390055eb'

resource telemetryAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appInsights.id, workerPrincipalId, metricsPublisherRoleId)
  scope: appInsights
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', metricsPublisherRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'plan-worker-${resourceToken}'
  location: location
  tags: tags
  kind: 'functionapp'
  sku: { name: 'FC1', tier: 'FlexConsumption' }
  properties: { reserved: true }
}

var appSettings = [
  { name: 'AzureWebJobsStorage__blobServiceUri', value: storage.outputs.blobEndpoint }
  { name: 'AzureWebJobsStorage__queueServiceUri', value: storage.outputs.queueEndpoint }
  { name: 'AzureWebJobsStorage__tableServiceUri', value: storage.outputs.tableEndpoint }
  { name: 'AzureWebJobsStorage__credential', value: 'managedidentity' }
  { name: 'AzureWebJobsStorage__clientId', value: workerClientId }
  { name: 'PackageJobs__queueServiceUri', value: storageQueueEndpoint }
  { name: 'PackageJobs__credential', value: 'managedidentity' }
  { name: 'PackageJobs__clientId', value: workerClientId }
  { name: 'TRA_MANAGED_IDENTITY_CLIENT_ID', value: workerClientId }
  { name: 'TRA_STORAGE_BLOB_ENDPOINT', value: storageBlobEndpoint }
  { name: 'TRA_COSMOS_ENDPOINT', value: cosmosEndpoint }
  { name: 'TRA_SEARCH_ENDPOINT', value: searchEndpoint }
  { name: 'TRA_DOCUMENT_INTELLIGENCE_ENDPOINT', value: documentIntelligenceEndpoint }
  { name: 'TRA_FOUNDRY_PROJECT_ENDPOINT', value: foundryProjectEndpoint }
  { name: 'TRA_CLASSIFIER_DEPLOYMENT', value: classifierDeployment }
  { name: 'TRA_REASONING_DEPLOYMENT', value: reasoningDeployment }
  { name: 'TRA_EMBEDDINGS_DEPLOYMENT', value: embeddingsDeployment }
  { name: 'TRA_RETENTION_DAYS', value: string(retentionDays) }
  { name: 'TRA_CATALOG_REFRESH_SCHEDULE', value: catalogRefreshSchedule }
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
  { name: 'APPLICATIONINSIGHTS_AUTHENTICATION_STRING', value: 'ClientId=${workerClientId};Authorization=AAD' }
  {
    name: 'DURABLE_TASK_SCHEDULER_CONNECTION_STRING'
    value: 'Endpoint=${scheduler.outputs.endpoint};TaskHub=${scheduler.outputs.taskHubName};Authentication=ManagedIdentity;ClientID=${workerClientId}'
  }
  { name: 'TASKHUB_NAME', value: scheduler.outputs.taskHubName }
  // Never consume real package jobs with a synthetic acceptance activity.
  { name: 'AzureWebJobs.package_job_starter.Disabled', value: 'true' }
]

resource app 'Microsoft.Web/sites@2024-04-01' = {
  name: 'func-worker-${resourceToken}'
  location: location
  tags: tags
  kind: 'functionapp,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${workerIdentityId}': {} }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
    virtualNetworkSubnetId: corePrivate ? workerEgressSubnetId : null
    functionAppConfig: {
      runtime: { name: 'python', version: '3.12' }
      scaleAndConcurrency: {
        maximumInstanceCount: 100
        instanceMemoryMB: 2048
        alwaysReady: []
      }
      deployment: {
        storage: {
          type: 'blobContainer'
          value: storage.outputs.deploymentContainerUrl
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: workerIdentityId
          }
        }
      }
    }
    siteConfig: {
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ftpsState: 'Disabled'
      appSettings: appSettings
    }
  }
  dependsOn: [telemetryAccess]
}

// Full private mode only: the app's main and SCM hostnames resolve privately through the sites group.
module appEndpoint '../data/private-endpoint.bicep' = if (isPrivate) {
  name: 'pe-worker-app'
  params: {
    name: 'pe-worker-app-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: app.id
    groupId: 'sites'
    privateDnsZoneId: isPrivate ? privateDnsZoneIds['privatelink.azurewebsites.net'] : ''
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

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: app
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

output name string = app.name
output hostStorageName string = storage.outputs.name
output schedulerEndpoint string = scheduler.outputs.endpoint
output taskHubName string = scheduler.outputs.taskHubName
