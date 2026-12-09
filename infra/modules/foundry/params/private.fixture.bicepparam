using '../main.bicep'

param resourceToken = 'demofixture01'
param networkMode = 'private'
param logAnalyticsWorkspaceId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.OperationalInsights/workspaces/log-fixture'
param inferenceUserPrincipalIds = ['11111111-1111-1111-1111-111111111111']
param vnetId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Network/virtualNetworks/vnet-fixture'
param privateEndpointSubnetId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Network/virtualNetworks/vnet-fixture/subnets/snet-private-endpoints'
param existingPrivateDnsZoneIds = {}
