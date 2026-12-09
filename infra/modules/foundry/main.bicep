// INF-02 Foundry module entry point, also used by infra/platform.bicep.
// Public mode follows the 40-basic-agent-setup sample, private mode follows 11-private-network-basic-vnet
// (see README.md and THIRD_PARTY_NOTICES.md for the pinned upstream commit and adaptations).
targetScope = 'resourceGroup'

import { modelDeploymentType } from 'account.bicep'

@description('Azure region. Model deployments are Data Zone Standard (EU) in swedencentral.')
@allowed(['swedencentral'])
param location string = 'swedencentral'

@description('Backend network mode. private disables public access and adds a private endpoint with private DNS.')
@allowed(['public', 'private'])
param networkMode string = 'public'

@description('Tags applied to every resource.')
param tags object = {}

@description('Short token that makes account and endpoint names unique, for example the platform resourceToken.')
@minLength(3)
@maxLength(40)
param resourceToken string

@description('Foundry project name.')
param projectName string = 'tender-response'

@description('Resource ID of the Log Analytics workspace that receives diagnostic settings.')
param logAnalyticsWorkspaceId string

@description('Reasoning model deployment. Candidate values are not a capacity guarantee; validate in INF-06.')
param reasoningDeployment modelDeploymentType = loadJsonContent('../../model-deployments.json').reasoning

@description('Small model deployment for classification and vision fallback.')
param smallDeployment modelDeploymentType = loadJsonContent('../../model-deployments.json').classifier

@description('Embedding model deployment. No text content filter is attached.')
param embeddingDeployment modelDeploymentType = loadJsonContent('../../model-deployments.json').embeddings

@description('Guardrail (content filter) policy for the text models only. Never applied to embeddings.')
param textGuardrailPolicyName string = 'Microsoft.DefaultV2'

@description('Principal IDs (workload managed identities) granted Cognitive Services OpenAI User on the account. Leave empty when roles are assigned elsewhere.')
param inferenceUserPrincipalIds array = []

@description('Private mode: resource ID of the VNet to link private DNS zones to.')
param vnetId string = ''

@description('Private mode: resource ID of the private endpoint subnet.')
param privateEndpointSubnetId string = ''

@description('Private mode: map of private DNS zone name to an existing zone resource ID. Zones not listed are created here.')
param existingPrivateDnsZoneIds object = {}

var isPrivate = networkMode == 'private'
var accountName = 'ais-${resourceToken}'

module account 'account.bicep' = {
  name: 'foundry-account'
  params: {
    location: location
    tags: tags
    accountName: accountName
    projectName: projectName
    networkMode: networkMode
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    reasoningDeployment: reasoningDeployment
    smallDeployment: smallDeployment
    embeddingDeployment: embeddingDeployment
    textGuardrailPolicyName: textGuardrailPolicyName
    inferenceUserPrincipalIds: inferenceUserPrincipalIds
  }
}

module privateAccess 'private-endpoint-and-dns.bicep' = if (isPrivate) {
  name: 'foundry-private-access'
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    accountId: account.outputs.accountId
    accountName: accountName
    vnetId: vnetId
    privateEndpointSubnetId: privateEndpointSubnetId
    existingPrivateDnsZoneIds: existingPrivateDnsZoneIds
  }
}

output accountName string = account.outputs.accountName
output accountId string = account.outputs.accountId
output accountPrincipalId string = account.outputs.accountPrincipalId
output projectName string = account.outputs.projectName
output projectId string = account.outputs.projectId
output projectPrincipalId string = account.outputs.projectPrincipalId
output openAiEndpoint string = account.outputs.openAiEndpoint
output foundryEndpoint string = account.outputs.foundryEndpoint
output projectEndpoint string = '${account.outputs.foundryEndpoint}api/projects/${account.outputs.projectName}'
output deploymentNames object = account.outputs.deploymentNames
output privateEndpointId string = isPrivate ? privateAccess!.outputs.privateEndpointId : ''
output privateDnsZoneIds array = isPrivate ? privateAccess!.outputs.privateDnsZoneIds : []
