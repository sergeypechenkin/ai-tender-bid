using '../main.bicep'

param resourceToken = 'devfixture01'
param networkMode = 'public'
param logAnalyticsWorkspaceId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.OperationalInsights/workspaces/log-fixture'
param inferenceUserPrincipalIds = []
