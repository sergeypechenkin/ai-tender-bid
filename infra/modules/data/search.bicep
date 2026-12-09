param location string
param tags object
param resourceToken string
param isPrivate bool
param logAnalyticsWorkspaceId string
param webPrincipalId string
param workerPrincipalId string
param bootstrapPrincipalId string
param deployAzureRbac bool
param skuName string
param semanticSearch string
param privateEndpointSubnetId string
param searchDnsZoneId string

var indexDataReaderRoleId = '1407120a-92aa-4202-b7e9-c0e197c71c8f'
var indexDataContributorRoleId = '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
var serviceContributorRoleId = '7ca78c08-252a-4471-8644-bb5ff32d4ba0'

resource search 'Microsoft.Search/searchServices@2024-06-01-preview' = {
  name: 'srch-${resourceToken}'
  location: location
  tags: tags
  sku: { name: skuName }
  properties: {
    replicaCount: 1
    partitionCount: 1
    hostingMode: 'default'
    semanticSearch: semanticSearch
    disableLocalAuth: true
    publicNetworkAccess: isPrivate ? 'disabled' : 'enabled'
  }
}

// Index-level role scopes cannot be expressed in ARM because indexes are data-plane objects,
// so these assignments are service-scoped. The web app is read-only.
resource webReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(search.id, webPrincipalId, indexDataReaderRoleId)
  scope: search
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', indexDataReaderRoleId)
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource workerContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(search.id, workerPrincipalId, indexDataContributorRoleId)
  scope: search
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', indexDataContributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

// Optional: whoever runs the index bootstrap script. Not granted to any workload by default.
resource bootstrapContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac && !empty(bootstrapPrincipalId)) {
  name: guid(search.id, bootstrapPrincipalId, serviceContributorRoleId)
  scope: search
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', serviceContributorRoleId)
    principalId: bootstrapPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: search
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
  name: 'pe-search'
  params: {
    name: 'pe-search-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: search.id
    groupId: 'searchService'
    privateDnsZoneId: searchDnsZoneId
  }
}

output id string = search.id
output name string = search.name
output endpoint string = 'https://${search.name}.search.windows.net'
