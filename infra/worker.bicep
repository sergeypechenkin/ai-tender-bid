// Public-dev worker-only deployment: existing backend resources are references, not updates.
targetScope = 'resourceGroup'

@allowed(['dev'])
param environmentName string = 'dev'
@allowed(['swedencentral'])
param location string = 'swedencentral'
@allowed(['public'])
param networkMode string = 'public'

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
  }
}

output WORKER_APP_NAME string = worker.outputs.name
output WORKER_HOST_STORAGE_NAME string = worker.outputs.hostStorageName
output DURABLE_TASK_SCHEDULER_ENDPOINT string = worker.outputs.schedulerEndpoint
output DURABLE_TASK_HUB_NAME string = worker.outputs.taskHubName
