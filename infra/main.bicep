targetScope = 'subscription'

import { modelDeploymentType } from 'modules/foundry/account.bicep'

@minLength(2)
@maxLength(12)
param environmentName string = 'dev'
param location string = 'swedencentral'
@allowed(['public', 'private'])
param networkMode string = 'public'
@description('Use private endpoints for the core dev backends.')
param devPrivateBackends bool = false
@description('Optional resource ID of the VNet to peer with the application VNet. The remote peering is managed separately.')
param peerVirtualNetworkId string = ''
@description('Optional extra VNets to link to the private DNS zones, as objects with name and id.')
param dnsLinkedVirtualNetworks array = []
param retentionDays int = 30
@description('NCRONTAB schedule of the worker catalog refresh (TRA_CATALOG_REFRESH_SCHEDULE).')
param catalogRefreshSchedule string = '0 */30 * * * *'
@description('Key Vault soft-delete retention (7-90 days), fixed at vault creation; an existing vault must be redeployed with its original value.')
@minValue(7)
@maxValue(90)
param keyVaultSoftDeleteDays int = 7
param allowedGroupObjectId string = ''
@description('Entra tenant ID for user tokens (identifier). Defaults to the deployment tenant.')
param entraTenantId string = tenant().tenantId
@description('Application (client) ID of the API app registration; the audience of the access token.')
param entraAudience string = ''
param tags object = {}
param reasoningDeployment modelDeploymentType = loadJsonContent('model-deployments.json').reasoning
param smallDeployment modelDeploymentType = loadJsonContent('model-deployments.json').classifier
param embeddingDeployment modelDeploymentType = loadJsonContent('model-deployments.json').embeddings

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-tender-${environmentName}'
  location: location
  tags: union({
    workload: 'tender-response-assistant'
    environment: environmentName
    networkMode: networkMode
  }, tags)
}

module platform 'platform.bicep' = {
  name: 'platform'
  scope: rg
  params: {
    environmentName: environmentName
    location: location
    networkMode: networkMode
    devPrivateBackends: devPrivateBackends
    peerVirtualNetworkId: peerVirtualNetworkId
    dnsLinkedVirtualNetworks: dnsLinkedVirtualNetworks
    retentionDays: retentionDays
    catalogRefreshSchedule: catalogRefreshSchedule
    keyVaultSoftDeleteDays: keyVaultSoftDeleteDays
    allowedGroupObjectId: allowedGroupObjectId
    entraTenantId: entraTenantId
    entraAudience: entraAudience
    tags: tags
    reasoningDeployment: reasoningDeployment
    smallDeployment: smallDeployment
    embeddingDeployment: embeddingDeployment
  }
}

output AZURE_LOCATION string = platform.outputs.AZURE_LOCATION
output AZURE_RESOURCE_GROUP string = rg.name
output NETWORK_MODE string = platform.outputs.NETWORK_MODE
output VNET_ID string = platform.outputs.VNET_ID
output ALLOWED_GROUP_OBJECT_ID string = platform.outputs.ALLOWED_GROUP_OBJECT_ID
output LOG_ANALYTICS_WORKSPACE_ID string = platform.outputs.LOG_ANALYTICS_WORKSPACE_ID
output APPLICATIONINSIGHTS_RESOURCE_ID string = platform.outputs.APPLICATIONINSIGHTS_RESOURCE_ID
output KEY_VAULT_NAME string = platform.outputs.KEY_VAULT_NAME
output WEB_IDENTITY_ID string = platform.outputs.WEB_IDENTITY_ID
output WEB_IDENTITY_CLIENT_ID string = platform.outputs.WEB_IDENTITY_CLIENT_ID
output WORKER_IDENTITY_ID string = platform.outputs.WORKER_IDENTITY_ID
output WORKER_IDENTITY_CLIENT_ID string = platform.outputs.WORKER_IDENTITY_CLIENT_ID
output APP_EGRESS_SUBNET_ID string = platform.outputs.APP_EGRESS_SUBNET_ID
output WORKER_EGRESS_SUBNET_ID string = platform.outputs.WORKER_EGRESS_SUBNET_ID
output PRIVATE_ENDPOINT_SUBNET_ID string = platform.outputs.PRIVATE_ENDPOINT_SUBNET_ID
output STORAGE_ACCOUNT_NAME string = platform.outputs.STORAGE_ACCOUNT_NAME
output STORAGE_BLOB_ENDPOINT string = platform.outputs.STORAGE_BLOB_ENDPOINT
output STORAGE_QUEUE_ENDPOINT string = platform.outputs.STORAGE_QUEUE_ENDPOINT
output COSMOS_ACCOUNT_NAME string = platform.outputs.COSMOS_ACCOUNT_NAME
output COSMOS_ENDPOINT string = platform.outputs.COSMOS_ENDPOINT
output COSMOS_DATABASE_NAME string = platform.outputs.COSMOS_DATABASE_NAME
output SEARCH_SERVICE_NAME string = platform.outputs.SEARCH_SERVICE_NAME
output SEARCH_ENDPOINT string = platform.outputs.SEARCH_ENDPOINT
output DOCUMENT_INTELLIGENCE_NAME string = platform.outputs.DOCUMENT_INTELLIGENCE_NAME
output DOCUMENT_INTELLIGENCE_ENDPOINT string = platform.outputs.DOCUMENT_INTELLIGENCE_ENDPOINT
output FOUNDRY_ACCOUNT_NAME string = platform.outputs.FOUNDRY_ACCOUNT_NAME
output FOUNDRY_PROJECT_ENDPOINT string = platform.outputs.FOUNDRY_PROJECT_ENDPOINT
output MODEL_DEPLOYMENT_NAMES object = platform.outputs.MODEL_DEPLOYMENT_NAMES
output WEB_APP_NAME string = platform.outputs.WEB_APP_NAME
output WEB_APP_HOSTNAME string = platform.outputs.WEB_APP_HOSTNAME
output WORKER_APP_NAME string = platform.outputs.WORKER_APP_NAME
output WORKER_HOST_STORAGE_NAME string = platform.outputs.WORKER_HOST_STORAGE_NAME
output DURABLE_TASK_SCHEDULER_ENDPOINT string = platform.outputs.DURABLE_TASK_SCHEDULER_ENDPOINT
output DURABLE_TASK_HUB_NAME string = platform.outputs.DURABLE_TASK_HUB_NAME
