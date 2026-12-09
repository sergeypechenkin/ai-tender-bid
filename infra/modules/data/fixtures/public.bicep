// Compile fixture only: not deployed.
module data '../main.bicep' = {
  name: 'data-public'
  params: {
    location: 'swedencentral'
    tags: { workload: 'tender-response-assistant' }
    resourceToken: 'fixture0000000'
    networkMode: 'public'
    logAnalyticsWorkspaceId: '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.OperationalInsights/workspaces/log'
    webPrincipalId: '00000000-0000-0000-0000-000000000001'
    workerPrincipalId: '00000000-0000-0000-0000-000000000002'
  }
}
