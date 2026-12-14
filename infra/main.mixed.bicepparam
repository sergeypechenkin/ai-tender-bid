// Offline fixture only. Supply a real peer VNet ID and fresh environment at deployment time.
using 'main.bicep'

param environmentName = 'devnext'
param networkMode = 'public'
param devPrivateBackends = true
param peerVirtualNetworkId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Network/virtualNetworks/vnet-fixture'
