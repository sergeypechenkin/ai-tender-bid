param principalId string

@description('Managed identity principal IDs (web, worker) that may receive the delegated Wave 2 data-plane roles. Empty keeps the initial Key-Vault-only delegation.')
param workloadPrincipalIds array = []

@description('Guard that fails the deployment when workloadPrincipalIds contains a value that is not a GUID, so malformed input cannot change delegation.')
@minValue(1)
param workloadPrincipalIdsCheck int = 1

@description('Existing dev worker principal resolved by the root template only when its INF-04 opt-in is enabled. Empty preserves existing delegation.')
param workerPrincipalId string = ''

var contributor = 'b24988ac-6180-42a0-ab88-20f7382dd24c'
var rbacAdministrator = 'f58310d9-a9f6-439a-9e8d-f62e7b41a168'

var keyVaultSecretsUser = '4633458b-17de-408a-b874-0445c86b69e6'
var workloadRoleIds = [
  'ba92f5b4-2d11-453d-a403-e96b0029c9fe' // Storage Blob Data Contributor
  '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1' // Storage Blob Data Reader
  '974c5e8b-45b9-4653-ba55-5f855dd0fb88' // Storage Queue Data Contributor
  'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a' // Storage Queue Data Message Sender
  '1407120a-92aa-4202-b7e9-c0e197c71c8f' // Search Index Data Reader
  '8ebe5a00-799e-43f5-93ac-243d3dce84a7' // Search Index Data Contributor
  'a97b65f3-24c7-4388-baec-2e87135dc908' // Cognitive Services User
  '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd' // Cognitive Services OpenAI User
]

var delegateWorkloadRoles = workloadPrincipalIdsCheck == 1 && !empty(workloadPrincipalIds)
var allowedRoleIds = join(delegateWorkloadRoles ? concat([keyVaultSecretsUser], workloadRoleIds) : [keyVaultSecretsUser], ', ')
var principalIds = join(workloadPrincipalIds, ', ')

var workerRoleIds = join([
  'b7e6dc6d-f1e8-4753-8033-0f276bb0955b' // Storage Blob Data Owner
  '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3' // Storage Table Data Contributor
  '3913510d-42f4-4e42-8a64-420c390055eb' // Monitoring Metrics Publisher
  '0ad04412-c4d5-4796-b79c-f76d14c8d402' // Durable Task Data Contributor
], ', ')

// Create checks the request (@Request); delete checks the existing assignment (@Resource).
func principalFilter(scope string, principalIds string) string => empty(principalIds) ? '' : ' AND @${scope}[Microsoft.Authorization/roleAssignments:PrincipalId] ForAnyOfAnyValues:GuidEquals {${principalIds}}'

func allowedAssignment(scope string, roleIds string, principalIds string) string => '(@${scope}[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${roleIds}} AND @${scope}[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {\'ServicePrincipal\'}${principalFilter(scope, principalIds)})'

func permittedAssignment(scope string, roleIds string, principalIds string, workerRoleIds string, workerPrincipalId string) string => empty(workerPrincipalId) ? allowedAssignment(scope, roleIds, principalIds) : '(${allowedAssignment(scope, roleIds, principalIds)} OR ${allowedAssignment(scope, workerRoleIds, workerPrincipalId)})'

resource deployer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(resourceGroup().id, principalId, contributor)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', contributor)
  }
}

resource roleAssigner 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(resourceGroup().id, principalId, rbacAdministrator)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', rbacAdministrator)
    conditionVersion: '2.0'
    condition: '((!(ActionMatches{\'Microsoft.Authorization/roleAssignments/write\'})) OR ${permittedAssignment('Request', allowedRoleIds, principalIds, workerRoleIds, workerPrincipalId)}) AND ((!(ActionMatches{\'Microsoft.Authorization/roleAssignments/delete\'})) OR ${permittedAssignment('Resource', allowedRoleIds, principalIds, workerRoleIds, workerPrincipalId)})'
  }
}
