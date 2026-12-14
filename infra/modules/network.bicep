// Deployed when private backends need a VNet.
param location string
param tags object
param resourceToken string
param logAnalyticsWorkspaceId string
param fullPrivate bool = true
param peerVirtualNetworkId string = ''
@description('Optional extra VNets to link to the private DNS zones, as objects with name and id.')
param dnsLinkedVirtualNetworks array = []

param addressPrefix string = '10.20.0.0/16'
param appEgressPrefix string = '10.20.0.0/24'
param privateEndpointPrefix string = '10.20.1.0/24'
param workerEgressPrefix string = '10.20.2.0/24'

resource workerPublicIp 'Microsoft.Network/publicIPAddresses@2024-01-01' = {
  name: 'pip-worker-egress-${resourceToken}'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: { publicIPAllocationMethod: 'Static' }
}

resource workerNat 'Microsoft.Network/natGateways@2024-01-01' = {
  name: 'nat-worker-${resourceToken}'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    publicIpAddresses: [{ id: workerPublicIp.id }]
  }
}

resource workerPublicIpDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: workerPublicIp
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-01-01' = {
  name: 'vnet-${resourceToken}'
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [addressPrefix] }
    subnets: [
      {
        name: 'snet-app-egress'
        properties: {
          addressPrefix: appEgressPrefix
          delegations: [
            {
              name: 'web-serverfarms'
              properties: { serviceName: 'Microsoft.Web/serverFarms' }
            }
          ]
        }
      }
      {
        name: 'snet-private-endpoints'
        properties: {
          addressPrefix: privateEndpointPrefix
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
      {
        name: 'snet-worker-egress'
        properties: {
          addressPrefix: workerEgressPrefix
          delegations: [
            {
              name: 'flex-environments'
              properties: { serviceName: 'Microsoft.App/environments' }
            }
          ]
          defaultOutboundAccess: false
          natGateway: { id: workerNat.id }
        }
      }
    ]
  }
}

resource peer 'Microsoft.Network/virtualNetworks/virtualNetworkPeerings@2024-01-01' = if (!empty(peerVirtualNetworkId)) {
  parent: vnet
  name: 'peer-external'
  properties: {
    remoteVirtualNetwork: { id: peerVirtualNetworkId }
    allowVirtualNetworkAccess: true
    allowForwardedTraffic: false
    allowGatewayTransit: false
    useRemoteGateways: false
  }
}

// Key Vault zone, plus centrally linked backend zones. Each service module creates its own private endpoint.
resource keyVaultZone 'Microsoft.Network/privateDnsZones@2020-06-01' = {
  name: 'privatelink.vaultcore.azure.net'
  location: 'global'
  tags: tags
}

var coreBackendZoneNames = [
  'privatelink.blob.${environment().suffixes.storage}'
  'privatelink.queue.${environment().suffixes.storage}'
  'privatelink.table.${environment().suffixes.storage}'
  'privatelink.documents.azure.com'
  'privatelink.search.windows.net'
]

var otherBackendZoneNames = [
  'privatelink.durabletask.io'
  'privatelink.cognitiveservices.azure.com'
  'privatelink.openai.azure.com'
  'privatelink.services.ai.azure.com'
  'privatelink.azurewebsites.net'
]

var backendZoneNames = concat(coreBackendZoneNames, fullPrivate ? otherBackendZoneNames : [])

resource backendZones 'Microsoft.Network/privateDnsZones@2020-06-01' = [for name in backendZoneNames: {
  name: name
  location: 'global'
  tags: tags
}]

resource backendZoneLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for (name, i) in backendZoneNames: {
  parent: backendZones[i]
  name: 'link-${resourceToken}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnet.id }
  }
}]

resource keyVaultZoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = {
  parent: keyVaultZone
  name: 'link-${resourceToken}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnet.id }
  }
}

// Extra VNets (for example the one hosting a custom DNS server for peered networks) that must resolve the private zones.
var allZoneNames = concat(['privatelink.vaultcore.azure.net'], backendZoneNames)
var extraZoneLinks = flatten(map(allZoneNames, zone => map(dnsLinkedVirtualNetworks, link => {
  name: '${zone}/link-${link.name}'
  vnetId: link.id
})))

resource extraZoneLinkResources 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for link in extraZoneLinks: {
  name: link.name
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: link.vnetId }
  }
  dependsOn: [
    backendZones
    keyVaultZone
  ]
}]

output vnetId string = vnet.id
output appEgressSubnetId string = vnet.properties.subnets[0].id
output privateEndpointSubnetId string = vnet.properties.subnets[1].id
output workerEgressSubnetId string = vnet.properties.subnets[2].id
output keyVaultDnsZoneId string = keyVaultZone.id
output backendPrivateDnsZoneIds object = toObject(backendZoneNames, name => name, name => resourceId('Microsoft.Network/privateDnsZones', name))
