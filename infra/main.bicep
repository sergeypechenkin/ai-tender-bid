// INF-01 core platform: resource group, monitoring, Key Vault, workload identities,
// and (private mode only) VNet, private DNS and Key Vault private endpoint.
targetScope = 'subscription'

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

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var allTags = union({
  workload: 'tender-response-assistant'
  environment: environmentName
  networkMode: networkMode
}, tags)

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-tender-${environmentName}'
  location: location
  tags: allTags
}

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  scope: rg
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
    retentionDays: retentionDays
  }
}

module identity 'modules/identity.bicep' = {
  name: 'identity'
  scope: rg
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
  }
}

module network 'modules/network.bicep' = if (networkMode == 'private') {
  name: 'network'
  scope: rg
  params: {
    location: location
    tags: allTags
    resourceToken: resourceToken
  }
}

module keyVault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  scope: rg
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

output AZURE_LOCATION string = location
output AZURE_RESOURCE_GROUP string = rg.name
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
