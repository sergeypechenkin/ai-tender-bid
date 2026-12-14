// Network-only preparation for an existing environment; does not change backend services.
targetScope = 'resourceGroup'

@minLength(2)
@maxLength(12)
param environmentName string = 'dev'
param location string = 'swedencentral'
@minLength(1)
@description('Resource ID of the approved peer VNet. The peer owner manages the reverse connection.')
param peerVirtualNetworkId string
param tags object = {}

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var allTags = union({
  workload: 'tender-response-assistant'
  environment: environmentName
  networkMode: 'private'
}, tags)

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: 'log-${resourceToken}'
}

module network 'modules/network.bicep' = {
  name: 'network'
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    logAnalyticsWorkspaceId: logAnalytics.id
    fullPrivate: true
    peerVirtualNetworkId: peerVirtualNetworkId
  }
}

output VNET_ID string = network.outputs.vnetId
output APP_EGRESS_SUBNET_ID string = network.outputs.appEgressSubnetId
output WORKER_EGRESS_SUBNET_ID string = network.outputs.workerEgressSubnetId
output PRIVATE_ENDPOINT_SUBNET_ID string = network.outputs.privateEndpointSubnetId
