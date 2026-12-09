// Private endpoint and private DNS for the Foundry account. Deployed only when networkMode == 'private'.
//
// Adapted from microsoft-foundry/foundry-samples at commit dc0acb9218fa6ccd5beeb54413f4d4a29fee0cf3:
//   infrastructure/infrastructure-setup-bicep/11-private-network-basic-vnet/modules-network-secured/private-endpoint-and-dns.bicep
// Copyright (c) 2025 Microsoft Corporation, MIT License (see THIRD_PARTY_NOTICES.md).
//
// Differences from the sample: takes the existing VNet and private endpoint subnet by resource ID, supports
// reusing existing zones by resource ID (for example the Document Intelligence endpoint shares the
// cognitiveservices zone, and a VNet can be linked to a zone only once), and adds tags.
param location string
param tags object
param resourceToken string
param accountId string
param accountName string
param vnetId string
param privateEndpointSubnetId string

@description('Map of private DNS zone name to the resource ID of an existing zone. Zones that are not listed are created and linked to the VNet here.')
param existingPrivateDnsZoneIds object = {}

var zoneNames = [
  'privatelink.services.ai.azure.com'
  'privatelink.openai.azure.com'
  'privatelink.cognitiveservices.azure.com'
]
var zoneConfigNames = ['aiservices', 'openai', 'cognitiveservices']

resource zones 'Microsoft.Network/privateDnsZones@2020-06-01' = [for name in zoneNames: if (!contains(existingPrivateDnsZoneIds, name)) {
  name: name
  location: 'global'
  tags: tags
}]

resource zoneLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2020-06-01' = [for (name, i) in zoneNames: if (!contains(existingPrivateDnsZoneIds, name)) {
  parent: zones[i]
  name: 'link-${resourceToken}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnetId }
  }
}]

var zoneIds = [for (name, i) in zoneNames: existingPrivateDnsZoneIds[?name] ?? zones[i].id]

resource privateEndpoint 'Microsoft.Network/privateEndpoints@2024-01-01' = {
  name: 'pe-${accountName}'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: 'foundry-account'
        properties: {
          privateLinkServiceId: accountId
          groupIds: ['account']
        }
      }
    ]
  }
}

resource dnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-01-01' = {
  parent: privateEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [for (name, i) in zoneNames: {
      name: zoneConfigNames[i]
      properties: { privateDnsZoneId: zoneIds[i] }
    }]
  }
  dependsOn: [
    zoneLinks
  ]
}

output privateEndpointId string = privateEndpoint.id
output privateDnsZoneIds array = zoneIds
