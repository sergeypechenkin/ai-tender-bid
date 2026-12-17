// Synthetic offline fixture only.
var root = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg'

module worker '../main.bicep' = {
  name: 'worker-public'
  params: {
    location: 'swedencentral'
    tags: { workload: 'tender-response-assistant' }
    resourceToken: 'fixture0000000'
    workerIdentityId: '${root}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-worker'
    workerClientId: '00000000-0000-0000-0000-000000000001'
    workerPrincipalId: '00000000-0000-0000-0000-000000000002'
    appInsightsName: 'appi-fixture'
    logAnalyticsWorkspaceId: '${root}/providers/Microsoft.OperationalInsights/workspaces/log'
    storageQueueEndpoint: 'https://stfixture.queue.${environment().suffixes.storage}/'
    storageBlobEndpoint: 'https://stfixture.blob.${environment().suffixes.storage}/'
    cosmosEndpoint: 'https://cosmos-fixture.documents.azure.com:443/'
    searchEndpoint: 'https://srch-fixture.search.windows.net'
    documentIntelligenceEndpoint: 'https://di-fixture.cognitiveservices.azure.com/'
    foundryProjectEndpoint: 'https://ais-fixture.services.ai.azure.com/api/projects/tender-response'
    classifierDeployment: 'classifier'
    reasoningDeployment: 'reasoning'
    embeddingsDeployment: 'embeddings'
  }
}
