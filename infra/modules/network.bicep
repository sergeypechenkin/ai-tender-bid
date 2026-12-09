// Deployed only when networkMode == 'private'.
param location string
param tags object
param resourceToken string

param addressPrefix string = '10.20.0.0/16'
param appEgressPrefix string = '10.20.0.0/24'
param privateEndpointPrefix string = '10.20.1.0/24'
param workerEgressPrefix string = '10.20.2.0/24'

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
        }
      }
    ]
  }
}

// Key Vault zone only; later issues add zones for the services they deploy.
resource keyVaultZone 'Microsoft.Network/privateDnsZones@2020-06-01' = {
  name: 'privatelink.vaultcore.azure.net'
  location: 'global'
  tags: tags
}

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

output vnetId string = vnet.id
output appEgressSubnetId string = vnet.properties.subnets[0].id
output privateEndpointSubnetId string = vnet.properties.subnets[1].id
output workerEgressSubnetId string = vnet.properties.subnets[2].id
output keyVaultDnsZoneId string = keyVaultZone.id
