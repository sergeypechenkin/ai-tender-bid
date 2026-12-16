// INF-03 data and AI services: Storage, Cosmos DB, AI Search, Document Intelligence.
// Same module for public (dev) and private (demo) backend modes.
param location string
param tags object
param resourceToken string

@allowed(['public', 'private'])
param networkMode string = 'public'
param devPrivateBackends bool = false

@description('Days before packages/outputs blobs and Cosmos items expire.')
param retentionDays int = 30

param logAnalyticsWorkspaceId string

@description('Principal ID of the web app user-assigned identity.')
param webPrincipalId string

@description('Principal ID of the worker user-assigned identity.')
param workerPrincipalId string

@description('Optional principal that runs the search index bootstrap (granted Search Service Contributor). Empty = none.')
param bootstrapPrincipalId string = ''

@description('Create Azure RBAC role assignments. Needs Microsoft.Authorization/roleAssignments/write with delegation for each role used.')
param deployAzureRbac bool = true

@description('Create Cosmos DB SQL role definitions and assignments.')
param deployCosmosRbac bool = true

param cosmosDatabaseName string = 'tender'

@description('Search SKU. basic is the lowest tier that supports private endpoints.')
@allowed(['basic', 'standard'])
param searchSku string = 'basic'

@description('Semantic ranker plan: free (monthly request quota) or standard (pay per use).')
@allowed(['free', 'standard'])
param semanticRankerPlan string = 'free'

@description('Subnet for private endpoints when core backends or all services are private.')
param privateEndpointSubnetId string = ''
@description('Private core backends: privatelink.blob.core.windows.net zone ID.')
param blobDnsZoneId string = ''
@description('Private core backends: privatelink.queue.core.windows.net zone ID.')
param queueDnsZoneId string = ''
@description('Private core backends: privatelink.documents.azure.com zone ID.')
param cosmosDnsZoneId string = ''
@description('Private core backends: privatelink.search.windows.net zone ID.')
param searchDnsZoneId string = ''
@description('Private mode only: privatelink.cognitiveservices.azure.com zone ID.')
param cognitiveDnsZoneId string = ''

var isPrivate = networkMode == 'private'
var corePrivate = isPrivate || devPrivateBackends

module storage 'storage.bicep' = {
  name: 'data-storage'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    retentionDays: retentionDays
    isPrivate: corePrivate
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    webPrincipalId: webPrincipalId
    workerPrincipalId: workerPrincipalId
    deployAzureRbac: deployAzureRbac
    privateEndpointSubnetId: privateEndpointSubnetId
    blobDnsZoneId: blobDnsZoneId
    queueDnsZoneId: queueDnsZoneId
  }
}

module cosmos 'cosmos.bicep' = {
  name: 'data-cosmos'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    retentionDays: retentionDays
    isPrivate: corePrivate
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    webPrincipalId: webPrincipalId
    workerPrincipalId: workerPrincipalId
    deployCosmosRbac: deployCosmosRbac
    databaseName: cosmosDatabaseName
    privateEndpointSubnetId: privateEndpointSubnetId
    cosmosDnsZoneId: cosmosDnsZoneId
  }
}

module search 'search.bicep' = {
  name: 'data-search'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    isPrivate: corePrivate
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    webPrincipalId: webPrincipalId
    workerPrincipalId: workerPrincipalId
    bootstrapPrincipalId: bootstrapPrincipalId
    deployAzureRbac: deployAzureRbac
    skuName: searchSku
    semanticSearch: semanticRankerPlan
    privateEndpointSubnetId: privateEndpointSubnetId
    searchDnsZoneId: searchDnsZoneId
  }
}

module docIntel 'docintel.bicep' = {
  name: 'data-docintel'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    isPrivate: isPrivate
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    workerPrincipalId: workerPrincipalId
    deployAzureRbac: deployAzureRbac
    privateEndpointSubnetId: privateEndpointSubnetId
    cognitiveDnsZoneId: cognitiveDnsZoneId
  }
}

output STORAGE_ACCOUNT_NAME string = storage.outputs.name
output STORAGE_BLOB_ENDPOINT string = storage.outputs.blobEndpoint
output STORAGE_QUEUE_ENDPOINT string = storage.outputs.queueEndpoint
output COSMOS_ACCOUNT_NAME string = cosmos.outputs.name
output COSMOS_ENDPOINT string = cosmos.outputs.endpoint
output COSMOS_DATABASE_NAME string = cosmos.outputs.databaseName
output SEARCH_SERVICE_NAME string = search.outputs.name
output SEARCH_ENDPOINT string = search.outputs.endpoint
output DOCUMENT_INTELLIGENCE_NAME string = docIntel.outputs.name
output DOCUMENT_INTELLIGENCE_ENDPOINT string = docIntel.outputs.endpoint
