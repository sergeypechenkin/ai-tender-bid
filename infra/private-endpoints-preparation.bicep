// Stage private endpoints for existing services without changing their public access.
targetScope = 'resourceGroup'

@minLength(2)
@maxLength(12)
param environmentName string = 'dev'
param location string = 'swedencentral'
param tags object = {}

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var allTags = union({
  workload: 'tender-response-assistant'
  environment: environmentName
  networkMode: 'private'
}, tags)
var subnetId = resourceId('Microsoft.Network/virtualNetworks/subnets', 'vnet-${resourceToken}', 'snet-private-endpoints')
var zoneNames = [
  'privatelink.services.ai.azure.com'
  'privatelink.openai.azure.com'
  'privatelink.cognitiveservices.azure.com'
]
var foundryZoneIds = toObject(zoneNames, name => name, name => resourceId('Microsoft.Network/privateDnsZones', name))
var coreEndpoints = [
  {
    name: 'pe-kv-${resourceToken}'
    target: resourceId('Microsoft.KeyVault/vaults', 'kv-${resourceToken}')
    group: 'vault'
    connection: 'keyvault'
    zone: 'privatelink.vaultcore.azure.net'
  }
  {
    name: 'pe-blob-${resourceToken}'
    target: resourceId('Microsoft.Storage/storageAccounts', 'st${resourceToken}')
    group: 'blob'
    connection: 'blob'
    zone: 'privatelink.blob.${environment().suffixes.storage}'
  }
  {
    name: 'pe-queue-${resourceToken}'
    target: resourceId('Microsoft.Storage/storageAccounts', 'st${resourceToken}')
    group: 'queue'
    connection: 'queue'
    zone: 'privatelink.queue.${environment().suffixes.storage}'
  }
]

var hostEndpoints = [for service in ['blob', 'queue', 'table']: {
    name: 'pe-worker-host-${service}-${resourceToken}'
    target: resourceId('Microsoft.Storage/storageAccounts', 'sthost${resourceToken}')
    group: service
    connection: service
    zone: 'privatelink.${service}.${environment().suffixes.storage}'
}]

var serviceEndpoints = [
  {
    name: 'pe-cosmos-${resourceToken}'
    target: resourceId('Microsoft.DocumentDB/databaseAccounts', 'cosmos-${resourceToken}')
    group: 'Sql'
    zone: 'privatelink.documents.azure.com'
  }
  {
    name: 'pe-search-${resourceToken}'
    target: resourceId('Microsoft.Search/searchServices', 'srch-${resourceToken}')
    group: 'searchService'
    zone: 'privatelink.search.windows.net'
  }
  {
    name: 'pe-di-${resourceToken}'
    target: resourceId('Microsoft.CognitiveServices/accounts', 'di-${resourceToken}')
    group: 'account'
    zone: 'privatelink.cognitiveservices.azure.com'
  }
  {
    name: 'pe-dts-${resourceToken}'
    target: resourceId('Microsoft.DurableTask/schedulers', 'dts-${resourceToken}')
    group: 'scheduler'
    zone: 'privatelink.durabletask.io'
  }
  {
    name: 'pe-worker-app-${resourceToken}'
    target: resourceId('Microsoft.Web/sites', 'func-worker-${resourceToken}')
    group: 'sites'
    zone: 'privatelink.azurewebsites.net'
  }
]

var otherEndpoints = [for endpoint in serviceEndpoints: union(endpoint, { connection: endpoint.group })]
var allEndpoints = concat(coreEndpoints, hostEndpoints, otherEndpoints)

module endpoints 'modules/data/private-endpoint.bicep' = [for (endpoint, i) in allEndpoints: {
  name: 'private-endpoint-preparation-${i}'
  params: {
    name: endpoint.name
    location: location
    tags: allTags
    subnetId: subnetId
    targetResourceId: endpoint.target
    groupId: endpoint.group
    connectionName: endpoint.connection
    privateDnsZoneId: resourceId('Microsoft.Network/privateDnsZones', endpoint.zone)
  }
}]

module foundry 'modules/foundry/private-endpoint-and-dns.bicep' = {
  name: 'foundry-private-access-preparation'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    accountId: resourceId('Microsoft.CognitiveServices/accounts', 'ais-${resourceToken}')
    accountName: 'ais-${resourceToken}'
    vnetId: resourceId('Microsoft.Network/virtualNetworks', 'vnet-${resourceToken}')
    privateEndpointSubnetId: subnetId
    existingPrivateDnsZoneIds: foundryZoneIds
  }
}
