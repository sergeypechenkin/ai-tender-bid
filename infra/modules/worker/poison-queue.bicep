param storageAccountName string
param workerPrincipalId string
param deployAzureRbac bool = true

resource account 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2023-05-01' existing = {
  parent: account
  name: 'default'
}

// Standard QueueTrigger failure path; source-queue access does not cover this queue.
resource jobsPoisonQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: queueService
  name: 'package-jobs-poison'
}

var queueContributorRoleId = '974c5e8b-45b9-4653-ba55-5f855dd0fb88'

resource workerPoisonQueue 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployAzureRbac) {
  name: guid(jobsPoisonQueue.id, workerPrincipalId, queueContributorRoleId)
  scope: jobsPoisonQueue
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', queueContributorRoleId)
    principalId: workerPrincipalId
    principalType: 'ServicePrincipal'
  }
}
