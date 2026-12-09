targetScope = 'subscription'

param location string = 'swedencentral'
@description('Exact repository subject prefix reported by the GitHub OIDC customization API.')
param githubSubjectPrefix string

@description('Opt-in Wave 2 delegation: exactly the web and worker managed identity principal IDs. Empty (default) keeps Key-Vault-only delegation.')
param workloadPrincipalIds array = []

@description('Opt-in INF-04 code: delegate four additional runtime role types to the existing dev worker identity only. Applying this requires separate administrator approval.')
param enableWorkerRoleDelegation bool = false

var hex = '0123456789abcdefABCDEF'
var dashPositions = [8, 13, 18, 23]
var malformedPrincipalIds = filter(workloadPrincipalIds, id => length(id) != 36 || !empty(filter(range(0, 36), i => contains(dashPositions, i) ? substring(id, i, 1) != '-' : !contains(hex, substring(id, i, 1)))))
var principalIdsValid = empty(workloadPrincipalIds) || (length(workloadPrincipalIds) == 2 && empty(malformedPrincipalIds) && toLower(workloadPrincipalIds[0]) != toLower(workloadPrincipalIds[1]))

var tags = {
  workload: 'tender-response-assistant'
  environment: 'dev'
}

resource dev 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-tender-dev'
  location: location
  tags: tags
}

resource bootstrap 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-tender-bootstrap'
  location: location
  tags: tags
}

resource workerIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = if (enableWorkerRoleDelegation) {
  scope: dev
  name: 'id-worker-${toLower(uniqueString(subscription().id, 'dev', location))}'
}

module identity 'identity.bicep' = {
  name: 'deployment-identity'
  scope: bootstrap
  params: {
    location: location
    tags: tags
    githubSubjectPrefix: githubSubjectPrefix
  }
}

module access 'access.bicep' = {
  name: 'deployment-access'
  scope: dev
  params: {
    principalId: identity.outputs.principalId
    workloadPrincipalIds: workloadPrincipalIds
    workloadPrincipalIdsCheck: principalIdsValid ? 1 : 0
    workerPrincipalId: enableWorkerRoleDelegation ? workerIdentity!.properties.principalId : ''
  }
}

output clientId string = identity.outputs.clientId
output tenantId string = tenant().tenantId
output subscriptionId string = subscription().subscriptionId
