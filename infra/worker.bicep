// Public-dev worker-only deployment: existing backend resources are references, not updates.
targetScope = 'resourceGroup'

@allowed(['dev'])
param environmentName string = 'dev'
@allowed(['swedencentral'])
param location string = 'swedencentral'
@allowed(['public'])
param networkMode string = 'public'
@description('Name of the existing Foundry project.')
param foundryProjectName string = 'tender-response'
@description('Name of the existing vision-capable deployment.')
param classifierDeployment string = loadJsonContent('model-deployments.json').classifier.name
@description('Name of the existing reasoning deployment.')
param reasoningDeployment string = loadJsonContent('model-deployments.json').reasoning.name
@description('Name of the existing embeddings deployment.')
param embeddingsDeployment string = loadJsonContent('model-deployments.json').embeddings.name
@description('NCRONTAB schedule of the worker catalog refresh (TRA_CATALOG_REFRESH_SCHEDULE).')
param catalogRefreshSchedule string = '0 */30 * * * *'

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var tags = {
  workload: 'tender-response-assistant'
  environment: environmentName
  networkMode: networkMode
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-worker-${resourceToken}'
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: 'st${resourceToken}'
}

resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' existing = {
  name: 'cosmos-${resourceToken}'
}

resource search 'Microsoft.Search/searchServices@2024-06-01-preview' existing = {
  name: 'srch-${resourceToken}'
}

resource docIntel 'Microsoft.CognitiveServices/accounts@2024-10-01' existing = {
  name: 'di-${resourceToken}'
}

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: 'ais-${resourceToken}'
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: 'log-${resourceToken}'
}

module poison 'modules/worker/poison-queue.bicep' = {
  name: 'worker-poison-queue'
  params: {
    storageAccountName: storage.name
    workerPrincipalId: identity.properties.principalId
  }
}

module worker 'modules/worker/main.bicep' = {
  name: 'worker'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    networkMode: networkMode
    workerIdentityId: identity.id
    workerClientId: identity.properties.clientId
    workerPrincipalId: identity.properties.principalId
    appInsightsName: 'appi-${resourceToken}'
    logAnalyticsWorkspaceId: workspace.id
    storageQueueEndpoint: storage.properties.primaryEndpoints.queue
    storageBlobEndpoint: storage.properties.primaryEndpoints.blob
    cosmosEndpoint: cosmos.properties.documentEndpoint
    searchEndpoint: 'https://${search.name}.search.windows.net'
    documentIntelligenceEndpoint: docIntel.properties.endpoint
    foundryProjectEndpoint: 'https://${foundry.name}.services.ai.azure.com/api/projects/${foundryProjectName}'
    classifierDeployment: classifierDeployment
    reasoningDeployment: reasoningDeployment
    embeddingsDeployment: embeddingsDeployment
    catalogRefreshSchedule: catalogRefreshSchedule
  }
}

output WORKER_APP_NAME string = worker.outputs.name
output WORKER_HOST_STORAGE_NAME string = worker.outputs.hostStorageName
output DURABLE_TASK_SCHEDULER_ENDPOINT string = worker.outputs.schedulerEndpoint
output DURABLE_TASK_HUB_NAME string = worker.outputs.taskHubName
