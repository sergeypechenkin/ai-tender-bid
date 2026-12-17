// Shared platform: monitoring, identities, services and optional private networking.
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

@description('Use private endpoints for the core dev backends.')
param devPrivateBackends bool = false

@description('Optional resource ID of the VNet to peer with the application VNet. The remote peering is managed separately.')
param peerVirtualNetworkId string = ''

@description('Optional extra VNets to link to the private DNS zones, as objects with name and id. Use for the VNet hosting the DNS server that peered networks use.')
param dnsLinkedVirtualNetworks array = []

@description('Log retention and data retention in days.')
param retentionDays int = 30

@description('NCRONTAB schedule of the worker catalog refresh (TRA_CATALOG_REFRESH_SCHEDULE).')
param catalogRefreshSchedule string = '0 */30 * * * *'

@description('Key Vault soft-delete retention (7-90 days), fixed at vault creation. An existing vault keeps its original value, so redeploying it with a different value fails; the current dev vault was created with 30.')
@minValue(7)
@maxValue(90)
param keyVaultSoftDeleteDays int = 7

@description('Object ID of the Entra ID security group allowed to use the app (TRA_ALLOWED_GROUP_ID).')
param allowedGroupObjectId string = ''

@description('Entra tenant ID that issues the user tokens (identifier, not a secret).')
param entraTenantId string = tenant().tenantId

@description('Audience of the API access token: the application (client) ID of the API app registration. See infra/modules/web/README.md.')
param entraAudience string = ''

@description('Extra tags merged into the standard tags.')
param tags object = {}

param reasoningDeployment modelDeploymentType = loadJsonContent('model-deployments.json').reasoning
param smallDeployment modelDeploymentType = loadJsonContent('model-deployments.json').classifier
param embeddingDeployment modelDeploymentType = loadJsonContent('model-deployments.json').embeddings

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var corePrivate = networkMode == 'private' || devPrivateBackends
var validatedPeerVirtualNetworkId = networkMode == 'public' && devPrivateBackends && empty(peerVirtualNetworkId)
  ? fail('peerVirtualNetworkId is required for private dev backends.')
  : peerVirtualNetworkId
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

module network 'modules/network.bicep' = if (corePrivate) {
  name: 'network'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    fullPrivate: networkMode == 'private'
    peerVirtualNetworkId: validatedPeerVirtualNetworkId
    dnsLinkedVirtualNetworks: dnsLinkedVirtualNetworks
  }
}

module keyVault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    softDeleteRetentionInDays: keyVaultSoftDeleteDays
    networkMode: networkMode
    devPrivateBackends: devPrivateBackends
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    secretReaderPrincipalIds: [
      identity.outputs.webPrincipalId
      identity.outputs.workerPrincipalId
    ]
    privateEndpointSubnetId: corePrivate ? network!.outputs.privateEndpointSubnetId : ''
    privateDnsZoneId: corePrivate ? network!.outputs.keyVaultDnsZoneId : ''
  }
}

module data 'modules/data/main.bicep' = {
  name: 'data-services'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    networkMode: networkMode
    devPrivateBackends: devPrivateBackends
    retentionDays: retentionDays
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    webPrincipalId: identity.outputs.webPrincipalId
    workerPrincipalId: identity.outputs.workerPrincipalId
    privateEndpointSubnetId: corePrivate ? network!.outputs.privateEndpointSubnetId : ''
    blobDnsZoneId: corePrivate ? network!.outputs.backendPrivateDnsZoneIds['privatelink.blob.${environment().suffixes.storage}'] : ''
    queueDnsZoneId: corePrivate ? network!.outputs.backendPrivateDnsZoneIds['privatelink.queue.${environment().suffixes.storage}'] : ''
    cosmosDnsZoneId: corePrivate ? network!.outputs.backendPrivateDnsZoneIds['privatelink.documents.azure.com'] : ''
    searchDnsZoneId: corePrivate ? network!.outputs.backendPrivateDnsZoneIds['privatelink.search.windows.net'] : ''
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
    devPrivateBackends: devPrivateBackends
    workerIdentityId: identity.outputs.workerId
    workerClientId: identity.outputs.workerClientId
    workerPrincipalId: identity.outputs.workerPrincipalId
    appInsightsName: monitoring.outputs.appInsightsName
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    storageQueueEndpoint: data.outputs.STORAGE_QUEUE_ENDPOINT
    storageBlobEndpoint: data.outputs.STORAGE_BLOB_ENDPOINT
    cosmosEndpoint: data.outputs.COSMOS_ENDPOINT
    searchEndpoint: data.outputs.SEARCH_ENDPOINT
    documentIntelligenceEndpoint: data.outputs.DOCUMENT_INTELLIGENCE_ENDPOINT
    foundryProjectEndpoint: foundry.outputs.projectEndpoint
    classifierDeployment: smallDeployment.name
    reasoningDeployment: reasoningDeployment.name
    embeddingsDeployment: embeddingDeployment.name
    retentionDays: retentionDays
    catalogRefreshSchedule: catalogRefreshSchedule
    workerEgressSubnetId: corePrivate ? network!.outputs.workerEgressSubnetId : ''
    privateEndpointSubnetId: corePrivate ? network!.outputs.privateEndpointSubnetId : ''
    privateDnsZoneIds: corePrivate ? network!.outputs.backendPrivateDnsZoneIds : {}
  }
}

module web 'modules/web/main.bicep' = {
  name: 'web'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    webIdentityId: identity.outputs.webId
    webClientId: identity.outputs.webClientId
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsWorkspaceId
    storageBlobEndpoint: data.outputs.STORAGE_BLOB_ENDPOINT
    storageQueueEndpoint: data.outputs.STORAGE_QUEUE_ENDPOINT
    cosmosEndpoint: data.outputs.COSMOS_ENDPOINT
    searchEndpoint: data.outputs.SEARCH_ENDPOINT
    foundryProjectEndpoint: foundry.outputs.projectEndpoint
    reasoningDeployment: reasoningDeployment.name
    embeddingsDeployment: embeddingDeployment.name
    retentionDays: retentionDays
    entraTenantId: entraTenantId
    entraAudience: entraAudience
    allowedGroupId: allowedGroupObjectId
    appEgressSubnetId: corePrivate ? network!.outputs.appEgressSubnetId : ''
  }
}

output AZURE_LOCATION string = location
output AZURE_RESOURCE_GROUP string = resourceGroup().name
output NETWORK_MODE string = networkMode
output VNET_ID string = corePrivate ? network!.outputs.vnetId : ''
output ALLOWED_GROUP_OBJECT_ID string = allowedGroupObjectId
output LOG_ANALYTICS_WORKSPACE_ID string = monitoring.outputs.logAnalyticsWorkspaceId
output APPLICATIONINSIGHTS_RESOURCE_ID string = monitoring.outputs.appInsightsId
output KEY_VAULT_NAME string = keyVault.outputs.name
output WEB_IDENTITY_ID string = identity.outputs.webId
output WEB_IDENTITY_CLIENT_ID string = identity.outputs.webClientId
output WORKER_IDENTITY_ID string = identity.outputs.workerId
output WORKER_IDENTITY_CLIENT_ID string = identity.outputs.workerClientId
output APP_EGRESS_SUBNET_ID string = corePrivate ? network!.outputs.appEgressSubnetId : ''
output WORKER_EGRESS_SUBNET_ID string = corePrivate ? network!.outputs.workerEgressSubnetId : ''
output PRIVATE_ENDPOINT_SUBNET_ID string = corePrivate ? network!.outputs.privateEndpointSubnetId : ''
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
output WEB_APP_NAME string = web.outputs.name
output WEB_APP_HOSTNAME string = web.outputs.hostname
output WORKER_APP_NAME string = worker.outputs.name
output WORKER_HOST_STORAGE_NAME string = worker.outputs.hostStorageName
output DURABLE_TASK_SCHEDULER_ENDPOINT string = worker.outputs.schedulerEndpoint
output DURABLE_TASK_HUB_NAME string = worker.outputs.taskHubName
