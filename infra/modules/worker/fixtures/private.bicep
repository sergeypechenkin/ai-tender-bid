// Synthetic offline fixture only.
var root = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg'
var network = '${root}/providers/Microsoft.Network'

module worker '../main.bicep' = {
  name: 'worker-private'
  params: {
    location: 'swedencentral'
    tags: { workload: 'tender-response-assistant' }
    resourceToken: 'fixture0000000'
    networkMode: 'private'
    workerIdentityId: '${root}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-worker'
    workerClientId: '00000000-0000-0000-0000-000000000001'
    workerPrincipalId: '00000000-0000-0000-0000-000000000002'
    appInsightsName: 'appi-fixture'
    logAnalyticsWorkspaceId: '${root}/providers/Microsoft.OperationalInsights/workspaces/log'
    storageQueueEndpoint: 'https://stfixture.queue.${environment().suffixes.storage}/'
    storageBlobEndpoint: 'https://stfixture.blob.${environment().suffixes.storage}/'
    cosmosEndpoint: 'https://cosmos-fixture.documents.azure.com:443/'
    searchEndpoint: 'https://srch-fixture.search.windows.net'
    documentIntelligenceEndpoint: 'https://di-fixture.cognitiveservices.azure.com/'
    foundryProjectEndpoint: 'https://ais-fixture.services.ai.azure.com/api/projects/tender-response'
    classifierDeployment: 'classifier'
    reasoningDeployment: 'reasoning'
    embeddingsDeployment: 'embeddings'
    workerEgressSubnetId: '${network}/virtualNetworks/vnet/subnets/snet-worker-egress'
    privateEndpointSubnetId: '${network}/virtualNetworks/vnet/subnets/snet-private-endpoints'
    privateDnsZoneIds: {
      'privatelink.blob.${environment().suffixes.storage}': '${network}/privateDnsZones/privatelink.blob.${environment().suffixes.storage}'
      'privatelink.queue.${environment().suffixes.storage}': '${network}/privateDnsZones/privatelink.queue.${environment().suffixes.storage}'
      'privatelink.table.${environment().suffixes.storage}': '${network}/privateDnsZones/privatelink.table.${environment().suffixes.storage}'
      'privatelink.azurewebsites.net': '${network}/privateDnsZones/privatelink.azurewebsites.net'
      'privatelink.durabletask.io': '${network}/privateDnsZones/privatelink.durabletask.io'
    }
  }
}
