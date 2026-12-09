// Foundry (AIServices) account, project, model deployments, diagnostics and optional workload roles.
//
// Adapted from microsoft-foundry/foundry-samples at commit dc0acb9218fa6ccd5beeb54413f4d4a29fee0cf3:
//   infrastructure/infrastructure-setup-bicep/40-basic-agent-setup/main.bicep
//   infrastructure/infrastructure-setup-bicep/11-private-network-basic-vnet/modules-network-secured/ai-account-identity.bicep
// Copyright (c) 2025 Microsoft Corporation, MIT License (see THIRD_PARTY_NOTICES.md).
//
// Deliberate differences from the samples:
//   - disableLocalAuth is always true (the private sample sets false).
//   - No Application Insights connection and no agent tracing (the samples enable tracing that can capture
//     prompt and completion content). Telemetry is a content-free diagnostic setting only.
//   - No agent network injection, container registry or capability host: the app calls models directly.
//   - No role assignment is created for the project identity (the samples grant monitoring data access).
//   - Model deployments are Data Zone Standard only, with versions pinned, never auto-upgraded.
param location string
param tags object
param accountName string
param projectName string
@allowed(['public', 'private'])
param networkMode string
param logAnalyticsWorkspaceId string
param reasoningDeployment modelDeploymentType
param smallDeployment modelDeploymentType
param embeddingDeployment modelDeploymentType
param textGuardrailPolicyName string
param inferenceUserPrincipalIds array

@export()
type modelDeploymentType = {
  @description('Deployment name that the application uses to call the model.')
  name: string
  @description('Model name, as returned by `az cognitiveservices model list`.')
  modelName: string
  @description('Model version, pinned. Deployments are never auto-upgraded.')
  modelVersion: string
  @description('Model format. Defaults to OpenAI.')
  modelFormat: string?
  @description('Data Zone Standard (EU) is the only supported deployment type.')
  skuName: 'DataZoneStandard'
  @description('Capacity in units of 1,000 tokens per minute.')
  @minValue(1)
  capacity: int
}

var isPrivate = networkMode == 'private'
// Cognitive Services OpenAI User: data-plane inference only, no key listing or management.
var openAiUserRoleId = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: accountName
  location: location
  tags: tags
  sku: { name: 'S0' }
  kind: 'AIServices'
  identity: { type: 'SystemAssigned' }
  properties: {
    allowProjectManagement: true
    customSubDomainName: accountName
    disableLocalAuth: true
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
    networkAcls: {
      defaultAction: isPrivate ? 'Deny' : 'Allow'
      virtualNetworkRules: []
      ipRules: []
    }
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: account
  name: projectName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    description: 'Tender response assistant model access'
    displayName: 'Tender response assistant'
  }
}

var deployments = [
  {
    definition: reasoningDeployment
    textGuardrails: true
  }
  {
    definition: smallDeployment
    textGuardrails: true
  }
  {
    // Text-model content filters are not applicable to embeddings, so no guardrail policy is attached.
    definition: embeddingDeployment
    textGuardrails: false
  }
]

// Deployments on one account must be created one at a time.
@batchSize(1)
resource modelDeployments 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [for item in deployments: {
  parent: account
  name: item.definition.name
  sku: {
    name: item.definition.skuName
    capacity: item.definition.capacity
  }
  properties: {
    model: {
      format: item.definition.?modelFormat ?? 'OpenAI'
      name: item.definition.modelName
      version: item.definition.modelVersion
    }
    versionUpgradeOption: 'NoAutoUpgrade'
    raiPolicyName: item.textGuardrails ? textGuardrailPolicyName : null
  }
  dependsOn: [
    project
  ]
}]

// Metrics only. Microsoft documents no metadata-only guarantee for any Microsoft.CognitiveServices/accounts
// resource-log category (Audit, RequestResponse, AzureOpenAIRequestUsage, Trace), so none is enabled.
// Platform metrics are numeric aggregates (tokens, requests, latency); the activity log is automatic.
resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: account
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: []
    metrics: [
      { category: 'AllMetrics', enabled: true }
    ]
  }
}

resource inferenceUsers 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in inferenceUserPrincipalIds: {
  name: guid(account.id, principalId, openAiUserRoleId)
  scope: account
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', openAiUserRoleId)
    principalId: principalId
    principalType: 'ServicePrincipal'
  }
}]

output accountName string = account.name
output accountId string = account.id
output accountPrincipalId string = account.identity.principalId
output projectName string = project.name
output projectId string = project.id
output projectPrincipalId string = project.identity.principalId
output openAiEndpoint string = 'https://${account.name}.openai.azure.com/'
output foundryEndpoint string = 'https://${account.name}.services.ai.azure.com/'
output deploymentNames object = {
  reasoning: reasoningDeployment.name
  small: smallDeployment.name
  embedding: embeddingDeployment.name
}
