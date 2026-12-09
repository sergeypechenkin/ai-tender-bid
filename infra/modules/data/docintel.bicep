param location string
param tags object
param resourceToken string
param isPrivate bool
param logAnalyticsWorkspaceId string
param workerPrincipalId string
param deployAzureRbac bool
param privateEndpointSubnetId string
param cognitiveDnsZoneId string

var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908'

// Only the worker analyses documents; the web app has no access.
resource account 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: 'di-${resourceToken}'
  location: location
  tags: tags
  kind: 'FormRecognizer'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: 'di-${resourceToken}'
    disableLocalAuth: true
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
    networkAcls: {
      defaultAction: isPrivate ? 'Deny' : 'Allow'
    }
  }
}

resource workerUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(account.id, workerPrincipalId, cognitiveServicesUserRoleId)
  scope: account
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: account
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { categoryGroup: 'audit', enabled: true }
    ]
    metrics: [
      { category: 'AllMetrics', enabled: true }
    ]
  }
}

module endpoint 'private-endpoint.bicep' = if (isPrivate) {
  name: 'pe-docintel'
  params: {
    name: 'pe-di-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: account.id
    groupId: 'account'
    privateDnsZoneId: cognitiveDnsZoneId
  }
}

output id string = account.id
output name string = account.name
output endpoint string = account.properties.endpoint
