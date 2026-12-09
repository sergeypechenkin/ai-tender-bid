// Compile fixture only: not deployed.
var sub = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.Network'

module data '../main.bicep' = {
  name: 'data-private'
  params: {
    location: 'swedencentral'
    tags: { workload: 'tender-response-assistant' }
    resourceToken: 'fixture0000000'
    networkMode: 'private'
    logAnalyticsWorkspaceId: '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.OperationalInsights/workspaces/log'
    webPrincipalId: '00000000-0000-0000-0000-000000000001'
    workerPrincipalId: '00000000-0000-0000-0000-000000000002'
    bootstrapPrincipalId: '00000000-0000-0000-0000-000000000003'
    privateEndpointSubnetId: '${sub}/virtualNetworks/vnet/subnets/snet-private-endpoints'
    blobDnsZoneId: '${sub}/privateDnsZones/privatelink.blob.core.windows.net'
    queueDnsZoneId: '${sub}/privateDnsZones/privatelink.queue.core.windows.net'
    cosmosDnsZoneId: '${sub}/privateDnsZones/privatelink.documents.azure.com'
    searchDnsZoneId: '${sub}/privateDnsZones/privatelink.search.windows.net'
    cognitiveDnsZoneId: '${sub}/privateDnsZones/privatelink.cognitiveservices.azure.com'
  }
}
