// Adapted from the pinned Functions reference documented in README.md.
param location string
param tags object
param resourceToken string
param isPrivate bool
param workerPrincipalId string
param logAnalyticsWorkspaceId string
param privateEndpointSubnetId string
param privateDnsZoneId string

resource scheduler 'Microsoft.DurableTask/schedulers@2026-02-01' = {
  name: 'dts-${resourceToken}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'Consumption' }
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
    ipAllowlist: ['0.0.0.0/0']
  }
}

resource taskHub 'Microsoft.DurableTask/schedulers/taskHubs@2026-02-01' = {
  parent: scheduler
  name: 'worker'
}

var contributorRoleId = '0ad04412-c4d5-4796-b79c-f76d14c8d402'

resource workerAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(scheduler.id, workerPrincipalId, contributorRoleId)
  scope: scheduler
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', contributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

module endpoint '../data/private-endpoint.bicep' = if (isPrivate) {
  name: 'pe-worker-scheduler'
  params: {
    name: 'pe-dts-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: scheduler.id
    groupId: 'scheduler'
    privateDnsZoneId: privateDnsZoneId
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: scheduler
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

output endpoint string = scheduler.properties.endpoint
output taskHubName string = taskHub.name
