// Shared platform: monitoring, Key Vault, workload identities, Foundry, and (private mode only)
// VNet, private DNS and private endpoints.
targetScope = 'resourceGroup'

import { modelDeploymentType } from 'modules/foundry/account.bicep'

@description('Short environment name, used in resource names and tags.')
@minLength(2)
@maxLength(12)
param environmentName string = 'dev'

@description('Azure region for all resources.')
param location string = 'swedencentral'

@description('Backend network mode. private adds VNet, private DNS and private endpoints for backend services; web ingress stays public.')
@allowed(['public', 'private'])
param networkMode string = 'public'

@description('Log retention and data retention in days.')
param retentionDays int = 30

@description('Object ID of the Entra ID security group allowed to use the app. Consumed by later web app issues.')
param allowedGroupObjectId string = ''

@description('Extra tags merged into the standard tags.')
param tags object = {}

param reasoningDeployment modelDeploymentType = loadJsonContent('model-deployments.json').reasoning
param smallDeployment modelDeploymentType = loadJsonContent('model-deployments.json').classifier
param embeddingDeployment modelDeploymentType = loadJsonContent('model-deployments.json').embeddings

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var allTags = union({
  workload: 'tender-response-assistant'
  environment: environmentName
  networkMode: networkMode
}, tags)

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    retentionDays: retentionDays
  }
}

module identity 'modules/identity.bicep' = {
  name: 'identity'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
  }
}

module network 'modules/network.bicep' = if (networkMode == 'private') {
  name: 'network'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
  }
}

module keyVault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    retentionDays: retentionDays
    networkMode: networkMode
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    secretReaderPrincipalIds: [
      identity.outputs.webPrincipalId
      identity.outputs.workerPrincipalId
    ]
    privateEndpointSubnetId: networkMode == 'private' ? network!.outputs.privateEndpointSubnetId : ''
    privateDnsZoneId: networkMode == 'private' ? network!.outputs.keyVaultDnsZoneId : ''
  }
}

module data 'modules/data/main.bicep' = {
  name: 'data-services'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    networkMode: networkMode
    retentionDays: retentionDays
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    webPrincipalId: identity.outputs.webPrincipalId
    workerPrincipalId: identity.outputs.workerPrincipalId
    privateEndpointSubnetId: networkMode == 'private' ? network!.outputs.privateEndpointSubnetId : ''
    blobDnsZoneId: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds['privatelink.blob.${environment().suffixes.storage}'] : ''
    queueDnsZoneId: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds['privatelink.queue.${environment().suffixes.storage}'] : ''
    cosmosDnsZoneId: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds['privatelink.documents.azure.com'] : ''
    searchDnsZoneId: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds['privatelink.search.windows.net'] : ''
    cognitiveDnsZoneId: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds['privatelink.cognitiveservices.azure.com'] : ''
  }
}

module foundry 'modules/foundry/main.bicep' = {
  name: 'foundry'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    networkMode: networkMode
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    reasoningDeployment: reasoningDeployment
    smallDeployment: smallDeployment
    embeddingDeployment: embeddingDeployment
    inferenceUserPrincipalIds: [
      identity.outputs.webPrincipalId
      identity.outputs.workerPrincipalId
    ]
    vnetId: networkMode == 'private' ? network!.outputs.vnetId : ''
    privateEndpointSubnetId: networkMode == 'private' ? network!.outputs.privateEndpointSubnetId : ''
    existingPrivateDnsZoneIds: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds : {}
  }
}

module worker 'modules/worker/main.bicep' = {
  name: 'worker'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    networkMode: networkMode
    workerIdentityId: identity.outputs.workerId
    workerClientId: identity.outputs.workerClientId
    workerPrincipalId: identity.outputs.workerPrincipalId
    appInsightsName: monitoring.outputs.appInsightsName
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    storageQueueEndpoint: data.outputs.STORAGE_QUEUE_ENDPOINT
    storageBlobEndpoint: data.outputs.STORAGE_BLOB_ENDPOINT
    cosmosEndpoint: data.outputs.COSMOS_ENDPOINT
    documentIntelligenceEndpoint: data.outputs.DOCUMENT_INTELLIGENCE_ENDPOINT
    foundryProjectEndpoint: foundry.outputs.projectEndpoint
    classifierDeployment: smallDeployment.name
    workerEgressSubnetId: networkMode == 'private' ? network!.outputs.workerEgressSubnetId : ''
    privateEndpointSubnetId: networkMode == 'private' ? network!.outputs.privateEndpointSubnetId : ''
    privateDnsZoneIds: networkMode == 'private' ? network!.outputs.backendPrivateDnsZoneIds : {}
  }
}

output AZURE_LOCATION string = location
output AZURE_RESOURCE_GROUP string = resourceGroup().name
output NETWORK_MODE string = networkMode
output ALLOWED_GROUP_OBJECT_ID string = allowedGroupObjectId
output LOG_ANALYTICS_WORKSPACE_ID string = monitoring.outputs.logAnalyticsWorkspaceId
output APPLICATIONINSIGHTS_RESOURCE_ID string = monitoring.outputs.appInsightsId
output KEY_VAULT_NAME string = keyVault.outputs.name
output WEB_IDENTITY_ID string = identity.outputs.webId
output WEB_IDENTITY_CLIENT_ID string = identity.outputs.webClientId
output WORKER_IDENTITY_ID string = identity.outputs.workerId
output WORKER_IDENTITY_CLIENT_ID string = identity.outputs.workerClientId
output APP_EGRESS_SUBNET_ID string = networkMode == 'private' ? network!.outputs.appEgressSubnetId : ''
output WORKER_EGRESS_SUBNET_ID string = networkMode == 'private' ? network!.outputs.workerEgressSubnetId : ''
output PRIVATE_ENDPOINT_SUBNET_ID string = networkMode == 'private' ? network!.outputs.privateEndpointSubnetId : ''
output STORAGE_ACCOUNT_NAME string = data.outputs.STORAGE_ACCOUNT_NAME
output STORAGE_BLOB_ENDPOINT string = data.outputs.STORAGE_BLOB_ENDPOINT
output STORAGE_QUEUE_ENDPOINT string = data.outputs.STORAGE_QUEUE_ENDPOINT
output COSMOS_ACCOUNT_NAME string = data.outputs.COSMOS_ACCOUNT_NAME
output COSMOS_ENDPOINT string = data.outputs.COSMOS_ENDPOINT
output COSMOS_DATABASE_NAME string = data.outputs.COSMOS_DATABASE_NAME
output SEARCH_SERVICE_NAME string = data.outputs.SEARCH_SERVICE_NAME
output SEARCH_ENDPOINT string = data.outputs.SEARCH_ENDPOINT
output DOCUMENT_INTELLIGENCE_NAME string = data.outputs.DOCUMENT_INTELLIGENCE_NAME
output DOCUMENT_INTELLIGENCE_ENDPOINT string = data.outputs.DOCUMENT_INTELLIGENCE_ENDPOINT
output FOUNDRY_ACCOUNT_NAME string = foundry.outputs.accountName
output FOUNDRY_PROJECT_ENDPOINT string = foundry.outputs.projectEndpoint
output MODEL_DEPLOYMENT_NAMES object = foundry.outputs.deploymentNames
output WORKER_APP_NAME string = worker.outputs.name
output WORKER_HOST_STORAGE_NAME string = worker.outputs.hostStorageName
output DURABLE_TASK_SCHEDULER_ENDPOINT string = worker.outputs.schedulerEndpoint
output DURABLE_TASK_HUB_NAME string = worker.outputs.taskHubName
