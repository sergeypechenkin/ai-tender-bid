targetScope = 'subscription'

param location string = 'swedencentral'
param repository string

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

module identity 'identity.bicep' = {
  name: 'deployment-identity'
  scope: bootstrap
  params: {
    location: location
    tags: tags
    repository: repository
  }
}

module access 'access.bicep' = {
  name: 'deployment-access'
  scope: dev
  params: {
    principalId: identity.outputs.principalId
  }
}

output clientId string = identity.outputs.clientId
output tenantId string = tenant().tenantId
output subscriptionId string = subscription().subscriptionId
