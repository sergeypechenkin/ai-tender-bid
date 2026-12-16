param location string
param tags object
param resourceToken string
param retentionDays int
param isPrivate bool
param logAnalyticsWorkspaceId string
param webPrincipalId string
param workerPrincipalId string
param deployCosmosRbac bool
param databaseName string
param privateEndpointSubnetId string
param cosmosDnsZoneId string

// TTL restarts on every write and only removes Cosmos items. The retention cleanup deletes expired
// packages explicitly (search entries and orchestration history cannot expire by TTL), so TTL
// waits one extra day as a backstop and cannot remove the package document before the cleanup.
var cleanupGraceDays = 1
var ttlSeconds = (retentionDays + cleanupGraceDays) * 86400
var containerNames = [
  { name: 'packages', partitionKey: '/id' }
  { name: 'jobs', partitionKey: '/package_id' }
  { name: 'results', partitionKey: '/package_id' }
]

// Serverless: lowest cost for a demo workload and supports private endpoints.
resource account 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = {
  name: 'cosmos-${resourceToken}'
  location: location
  tags: tags
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    locations: [
      {
        locationName: location
        failoverPriority: 0
        isZoneRedundant: false
      }
    ]
    capabilities: [
      { name: 'EnableServerless' }
    ]
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
    minimalTlsVersion: 'Tls12'
  }
}

resource database 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: account
  name: databaseName
  properties: {
    resource: { id: databaseName }
  }
}

resource containers 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = [for c in containerNames: {
  parent: database
  name: c.name
  properties: {
    resource: {
      id: c.name
      partitionKey: { paths: [c.partitionKey], kind: 'Hash' }
      defaultTtl: ttlSeconds
    }
  }
}]

var dataActionPrefix = 'Microsoft.DocumentDB/databaseAccounts'
var containerActionPrefix = '${dataActionPrefix}/sqlDatabases/containers'

// Web app: create and read only (jobs). No replace, upsert or delete.
resource webRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions@2024-11-15' = if (deployCosmosRbac) {
  parent: account
  name: guid(account.id, 'web-create-read')
  properties: {
    roleName: 'tender-web-create-read'
    type: 'CustomRole'
    assignableScopes: [account.id]
    permissions: [
      {
        dataActions: [
          '${dataActionPrefix}/readMetadata'
          '${containerActionPrefix}/items/create'
          '${containerActionPrefix}/items/read'
          '${containerActionPrefix}/executeQuery'
        ]
      }
    ]
  }
}

// Web app on packages only: also replace (upload records, preparation state, roles). No upsert or delete.
resource webPackagesRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions@2024-11-15' = if (deployCosmosRbac) {
  parent: account
  name: guid(account.id, 'web-package-write')
  properties: {
    roleName: 'tender-web-package-write'
    type: 'CustomRole'
    assignableScopes: [account.id]
    permissions: [
      {
        dataActions: [
          '${dataActionPrefix}/readMetadata'
          '${containerActionPrefix}/items/create'
          '${containerActionPrefix}/items/read'
          '${containerActionPrefix}/items/replace'
          '${containerActionPrefix}/executeQuery'
        ]
      }
    ]
  }
}

// Worker: full item access, scoped to the application database.
resource workerRole 'Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions@2024-11-15' = if (deployCosmosRbac) {
  parent: account
  name: guid(account.id, 'worker-items')
  properties: {
    roleName: 'tender-worker-items'
    type: 'CustomRole'
    assignableScopes: [account.id]
    permissions: [
      {
        dataActions: [
          '${dataActionPrefix}/readMetadata'
          '${containerActionPrefix}/items/*'
          '${containerActionPrefix}/executeQuery'
          '${containerActionPrefix}/readChangeFeed'
        ]
      }
    ]
  }
}

// Web app gets access to packages and jobs only; results has no web assignment.
resource webAssignments 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = [for name in ['packages', 'jobs']: if (deployCosmosRbac) {
  parent: account
  name: guid(account.id, name == 'packages' ? 'web-package-write' : 'web-create-read', name, webPrincipalId)
  properties: {
    roleDefinitionId: name == 'packages' ? webPackagesRole.id : webRole.id
    principalId: webPrincipalId
    scope: '${account.id}/dbs/${databaseName}/colls/${name}'
  }
  dependsOn: [containers]
}]

resource workerAssignment 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = if (deployCosmosRbac) {
  parent: account
  name: guid(account.id, 'worker-items', workerPrincipalId)
  properties: {
    roleDefinitionId: workerRole.id
    principalId: workerPrincipalId
    scope: '${account.id}/dbs/${databaseName}'
  }
  dependsOn: [database]
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: account
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      { category: 'ControlPlaneRequests', enabled: true }
    ]
    metrics: [
      { category: 'Requests', enabled: true }
    ]
  }
}

module endpoint 'private-endpoint.bicep' = if (isPrivate) {
  name: 'pe-cosmos'
  params: {
    name: 'pe-cosmos-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: account.id
    groupId: 'Sql'
    privateDnsZoneId: cosmosDnsZoneId
  }
}

output id string = account.id
output name string = account.name
output endpoint string = account.properties.documentEndpoint
output databaseName string = database.name
