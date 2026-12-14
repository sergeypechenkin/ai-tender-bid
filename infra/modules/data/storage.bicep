param location string
param tags object
@minLength(1)
@maxLength(22)
param resourceToken string
param retentionDays int
param isPrivate bool
param logAnalyticsWorkspaceId string
param webPrincipalId string
param workerPrincipalId string
param deployAzureRbac bool
param privateEndpointSubnetId string
param blobDnsZoneId string
param queueDnsZoneId string

var blobContributorRoleId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var blobReaderRoleId = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
var queueContributorRoleId = '974c5e8b-45b9-4653-ba55-5f855dd0fb88'
var queueSenderRoleId = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a'

resource account 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'st${resourceToken}'
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    allowBlobPublicAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
    networkAcls: {
      defaultAction: isPrivate ? 'Deny' : 'Allow'
      bypass: isPrivate ? 'None' : 'AzureServices'
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: account
  name: 'default'
}

resource packages 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'packages'
}

resource outputs 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'outputs'
}

resource catalog 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'catalog'
}

resource config 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'config'
}

resource workerProfileReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(config.id, workerPrincipalId, blobReaderRoleId)
  scope: config
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobReaderRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2023-05-01' = {
  parent: account
  name: 'default'
}

resource jobsQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: queueService
  name: 'package-jobs'
}

module poison '../worker/poison-queue.bicep' = {
  name: 'worker-poison-queue'
  params: {
    storageAccountName: account.name
    workerPrincipalId: workerPrincipalId
    deployAzureRbac: deployAzureRbac
  }
  dependsOn: [queueService]
}

// Temporary data only: packages and outputs expire; catalog is persistent.
resource lifecycle 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = {
  parent: account
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'expire-packages-and-outputs'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: ['blockBlob']
              prefixMatch: ['packages/', 'outputs/']
            }
            actions: {
              baseBlob: {
                delete: { daysAfterCreationGreaterThan: retentionDays }
              }
            }
          }
        }
      ]
    }
  }
}

// Web app: upload and read packages, read outputs for download, enqueue jobs; admin catalog upload (container-scoped).
resource webPackages 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(packages.id, webPrincipalId, blobContributorRoleId)
  scope: packages
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource webCatalog 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(catalog.id, webPrincipalId, blobContributorRoleId)
  scope: catalog
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource webOutputs 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(outputs.id, webPrincipalId, blobReaderRoleId)
  scope: outputs
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobReaderRoleId)
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource webQueue 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(jobsQueue.id, webPrincipalId, queueSenderRoleId)
  scope: jobsQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueSenderRoleId)
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
  }
}

// Worker: owns packages, outputs and catalog blobs and the job queue.
resource workerPackages 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(packages.id, workerPrincipalId, blobContributorRoleId)
  scope: packages
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource workerOutputs 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(outputs.id, workerPrincipalId, blobContributorRoleId)
  scope: outputs
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource workerCatalog 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(catalog.id, workerPrincipalId, blobContributorRoleId)
  scope: catalog
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobContributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource workerQueue 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(jobsQueue.id, workerPrincipalId, queueContributorRoleId)
  scope: jobsQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueContributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource accountDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: account
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [
      { category: 'Transaction', enabled: true }
    ]
  }
}

resource blobDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: blobService
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [
      { category: 'Transaction', enabled: true }
      { category: 'Capacity', enabled: true }
    ]
  }
}

resource queueDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: queueService
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    metrics: [
      { category: 'Transaction', enabled: true }
    ]
  }
}

module blobEndpoint 'private-endpoint.bicep' = if (isPrivate) {
  name: 'pe-storage-blob'
  params: {
    name: 'pe-blob-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: account.id
    groupId: 'blob'
    privateDnsZoneId: blobDnsZoneId
  }
}

module queueEndpoint 'private-endpoint.bicep' = if (isPrivate) {
  name: 'pe-storage-queue'
  params: {
    name: 'pe-queue-${resourceToken}'
    location: location
    tags: tags
    subnetId: privateEndpointSubnetId
    targetResourceId: account.id
    groupId: 'queue'
    privateDnsZoneId: queueDnsZoneId
  }
}

output id string = account.id
output name string = account.name
output blobEndpoint string = account.properties.primaryEndpoints.blob
output queueEndpoint string = account.properties.primaryEndpoints.queue
