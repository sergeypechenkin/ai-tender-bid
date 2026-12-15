using 'main.bicep'

param environmentName = 'dev'
param networkMode = 'public'
// The existing dev vault was created with 30-day soft delete, which is immutable.
param keyVaultSoftDeleteDays = 30
