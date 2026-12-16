# Data and AI services module (INF-03)

Storage, Cosmos DB, AI Search and Document Intelligence. One module for `networkMode` `public` (dev) and `private` (demo). Entry point: `main.bicep`, wired into `infra/main.bicep`/`platform.bicep`.

Compile fixtures (not deployed): `fixtures/public.bicep`, `fixtures/private.bicep`.

```
az bicep build --file infra/modules/data/main.bicep --stdout
az bicep build --file infra/modules/data/fixtures/public.bicep --stdout
az bicep build --file infra/modules/data/fixtures/private.bicep --stdout
```

## Interface

| Parameter | Default | Notes |
|---|---|---|
| `location`, `tags`, `resourceToken` | required | `resourceToken` 1-22 chars (storage name is `st<token>`). |
| `networkMode` | `public` | `private`: public access off, private endpoints and DNS groups created. |
| `retentionDays` | `30` | Blob lifecycle (`packages/`, `outputs/` by creation time, run by Azure about daily) and Cosmos container `defaultTtl` (retention plus one grace day; the worker cleanup removes expired packages and their search entries and orchestration history first). The web app's `TRA_RETENTION_DAYS` must carry the same value (platform.bicep passes it to the worker as `TRA_RETENTION_DAYS`; set it on the web host too): a larger app value would let Cosmos TTL expire packages before the cleanup selects them. |
| `logAnalyticsWorkspaceId` | required | Diagnostics (content-safe categories only, see Diagnostics notes). |
| `webPrincipalId`, `workerPrincipalId` | required | Principal IDs of `id-web-*` / `id-worker-*` from `identity.bicep`. |
| `bootstrapPrincipalId` | empty | Optional; gets Search Service Contributor to run the index bootstrap. |
| `deployAzureRbac` | `true` | Azure RBAC assignments (needs parent-approved delegation for each role below). |
| `deployCosmosRbac` | `true` | Cosmos SQL role definitions/assignments. |
| `cosmosDatabaseName` | `tender` | |
| `searchSku` / `semanticRankerPlan` | `basic` / `free` | |
| `privateEndpointSubnetId` | empty | Required in private mode: `network.outputs.privateEndpointSubnetId`. |
| `blobDnsZoneId`, `queueDnsZoneId`, `cosmosDnsZoneId`, `searchDnsZoneId`, `cognitiveDnsZoneId` | empty | Required in private mode. |

Private DNS zones the platform network module creates and links to the VNet (this module does not create them, so INF-02 shares the Cognitive Services zone):
`privatelink.blob.core.windows.net`, `privatelink.queue.core.windows.net`, `privatelink.documents.azure.com`, `privatelink.search.windows.net`, `privatelink.cognitiveservices.azure.com`.

Outputs: `STORAGE_ACCOUNT_NAME`, `STORAGE_BLOB_ENDPOINT`, `STORAGE_QUEUE_ENDPOINT`, `COSMOS_ACCOUNT_NAME`, `COSMOS_ENDPOINT`, `COSMOS_DATABASE_NAME`, `SEARCH_SERVICE_NAME`, `SEARCH_ENDPOINT`, `DOCUMENT_INTELLIGENCE_NAME`, `DOCUMENT_INTELLIGENCE_ENDPOINT`.

## Resources

- Storage: `Standard_LRS`, shared key off, public blob access off. Containers `packages`, `outputs`, `catalog`, `config`; queues `package-jobs` and its standard Functions failure queue `package-jobs-poison`; lifecycle deletes `packages/` and `outputs/` blobs `retentionDays` after creation. `catalog` and the out-of-band Manufacturer profile in `config` are persistent.
- Cosmos DB (NoSQL, serverless, local auth off): database `tender`; containers `packages` (pk `/id`), `jobs` and `results` (pk `/package_id`); `defaultTtl = (retentionDays + 1) * 86400` on all three (TTL restarts on each write and only removes Cosmos items, so the worker cleanup is the primary deletion).
- AI Search `basic` (lowest tier with private endpoints), local auth off, semantic ranker on.
- Document Intelligence (`FormRecognizer`, `S0`) in the deployment region (`swedencentral`), local auth off.
- Private endpoints (private mode): blob, queue, Cosmos `Sql`, `searchService`, DI `account`.

## Workload roles (all identity-based)

| Resource / scope | Web identity | Worker identity |
|---|---|---|
| Blob container `packages` | Storage Blob Data Contributor | Storage Blob Data Contributor |
| Blob container `outputs` | Storage Blob Data Reader | Storage Blob Data Contributor |
| Blob container `catalog` | Storage Blob Data Contributor (WEB-01 admin catalog upload; built-in role, no narrower one exists) | Storage Blob Data Contributor |
| Blob container `config` | none | Storage Blob Data Reader |
| Queue `package-jobs` | Storage Queue Data Message Sender | Storage Queue Data Contributor |
| Queue `package-jobs-poison` (INF-04 proposal) | none | Storage Queue Data Contributor |
| Cosmos `packages` | custom `tender-web-package-write` (readMetadata, items create/read/replace, executeQuery) | `tender-worker-items` (database scope) |
| Cosmos `jobs` | custom `tender-web-create-read` (readMetadata, items create/read, executeQuery) | `tender-worker-items` (database scope) |
| Cosmos `results` | **none** | `tender-worker-items` |
| AI Search service | Search Index Data Reader | Search Index Data Contributor |
| Document Intelligence | none | Cognitive Services User |

Azure RBAC roles needed by the deployer delegation: Storage Blob Data Contributor, Storage Blob Data Reader, Storage Queue Data Contributor, Storage Queue Data Message Sender, Search Index Data Reader, Search Index Data Contributor, Cognitive Services User (plus Search Service Contributor if `bootstrapPrincipalId` is set). Cosmos SQL roles are not Azure RBAC.

The INF-04 poison-queue declaration/grant is a new **code-only proposal**: the
existing queue-scoped `package-jobs` grant does not cover the trigger's failure
path. It requires separate exact permission/deployment review; no source-account-wide
role is added. See the [worker runbook](../worker/README.md).

## Open decisions (not silently widened)

- Search roles are service-scoped: index objects are data-plane and cannot be ARM role scopes. The web app is read-only; `package_id` isolation is enforced by the query filter in application code.
- Web has `replace` only on Cosmos `packages` (WEB-01: uploads, preparation state, roles, RET-01 deletion request) and no `upsert`/`delete`; `jobs` stays create/read. Deletion itself is done by the worker (RET-01), so no web role change is needed.
- Web gets Blob Data Contributor on `catalog` only for the admin catalog upload (WEB-01); the admin check is enforced in application code.
- Functions host/deployment storage is a separate account/role set in the
  [worker module](../worker/README.md). Durable history uses DTS only, not this
  account or an Azure Storage provider fallback.
- Web has Blob Data Contributor (includes delete) on `packages` because it uploads; Azure has no create-only blob data role.
- Container TTL applies to every item; items need no per-item `ttl`.
- Bootstrap (index create/update) requires Search Service Contributor; no workload gets it by default.
- Diagnostics export Search and Document Intelligence `AllMetrics`; Cosmos log `ControlPlaneRequests` + metric `Requests`; Storage metrics `Transaction` (account, blob, queue) and `Capacity` (blob). Omitted on purpose: Search `OperationLogs` (records query requests), Cosmos `DataPlaneRequests`/`QueryRuntimeStatistics`/`PartitionKeyStatistics` (query text, partition key values), all Document Intelligence resource logs (no documented content-exclusion guarantee, as for Foundry), Storage `StorageRead/Write/Delete` (object names). Compile cannot verify diagnostics support; confirm category availability at the deployment preflight.

## Search access and resource logs (issue #75)

- Network: `publicNetworkAccess` is `disabled` and a `searchService` private endpoint with `privatelink.search.windows.net` is deployed in `private` mode; local auth is off in every mode; access is Entra ID + RBAC with managed identities. In `public` (dev) mode Search stays publicly reachable (still RBAC-only). Covered by `tests/unit/test_search_infra.py`.
- **Open conflict (not implemented):** a "mixed dev" design (private Search/Key Vault/Cosmos DB, other backends public) contradicts `infra.instructions.md` (backend private endpoints and DNS only when `networkMode == 'private'`) and needs an approved networking-rule change plus dev VNet connectivity (VNet-integrated workloads, a linked `privatelink.search.windows.net` zone, and a VNet-connected path for the index bootstrap). Shared VNet/DNS changes are being handled in separate work, so this module is unchanged for it. The mixed-dev direction (private-only Key Vault, Cosmos DB and Search; other dev backends may stay public) has been approved by the owner, but implementation waits for the shared networking-rule update (prepared in the Key Vault work) and a decision on the developer VPN/connectivity route; no instructions are overridden here. Until then, setting `publicNetworkAccess: disabled` in dev would leave workloads unable to reach Search.
- **Blocker, resource logs not enabled:** per Microsoft Learn ([data reference](https://learn.microsoft.com/azure/search/monitor-azure-cognitive-search-data-reference)), `OperationLogs` is the only Search resource-log category and the data reference documents no field-level exclusion. Its `Properties.Query_s` records query parameters (e.g. `?search=beach access&...`), so it can contain content derived from tenders. The [supported-logs reference](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-logs/microsoft-search-searchservices-logs) lists `OperationLogs` in `AzureDiagnostics` with "Supports ingestion-time transformation: No", so a Log Analytics transformation cannot be relied on to drop `Query_s`. This violates "never log document content, extracted values, prompts or completions", so it stays off; only `AllMetrics` is exported. Retention is the Log Analytics workspace default. Remaining uncertainty: other destinations (e.g. Storage or Event Hubs) were not assessed, and whether Microsoft redacts `Query_s` is undocumented; do not enable the category without a documented, tested guarantee and an approved policy decision. The audit policy "Resource logs in Search services should be enabled" is therefore **not** satisfied; it needs an exemption or an explicit decision to accept query-string logging.

## Search indexes and bootstrap

Definitions: `tools/search_bootstrap/indexes/{package-chunks,catalog-chunks}.json` (HNSW cosine vector profile, semantic configuration `default`, `package_id` filterable). Vector dimensions default to 1536 (`text-embedding-3-small`); changing dimensions on an existing index requires deleting and recreating it.

```
python -m tools.search_bootstrap.bootstrap --endpoint https://<search>.search.windows.net [--vector-dimensions 1536]
```

Requires `azure-identity` (declared by FND-02) and a user-assigned managed identity: pass `--managed-identity-client-id <client id>` (or set `AZURE_CLIENT_ID`) and run on a host where that identity is attached (the identity needs Search Service Contributor, e.g. via `bootstrapPrincipalId`). There is no Azure CLI or developer-credential fallback. If `azure-identity` is missing the script exits with an explicit error. It PUTs both indexes (create-or-update), so reruns converge. In private mode it needs a separately implemented/deployed VNet-connected execution path, not a CI runner. Provisioning the INF-04 Flex host does not supply an SSH/exec shell or a bootstrap entry point; this standalone script is not included in the synthetic worker package.

## Estimated costs (assumptions, not totals)

No totals are given. The official pages render prices client-side per region/currency, so Sweden Central figures could not be read from them here; verify in the Azure pricing calculator for `swedencentral` before approval.

- AI Search Basic (dedicated, one scale unit, one replica): hourly base price, billed even when idle; regional price **unverified**, no numerical estimate (https://azure.microsoft.com/en-us/pricing/details/search/). Basic is the lowest dedicated tier with private endpoints; this is the dominant fixed cost. The Free tier is excluded because it has no private endpoint support.
- Semantic ranker, plan `free` (default): per Microsoft Learn (https://learn.microsoft.com/en-us/azure/search/semantic-how-to-enable-disable) the free plan gives a monthly request allowance at no charge, and after it is consumed requests return a billing error; paid usage starts only if the service is switched to the `standard` plan (`semanticRankerPlan` parameter). Allowance size and standard rate: see the pricing page, unverified for the region.
- Cosmos DB serverless: pay per request unit consumed plus transactional storage (https://azure.microsoft.com/en-us/pricing/details/cosmos-db/serverless/; the page lists $0.25 per 1M RU, region not verified). No idle compute charge. Free tier cannot be combined with serverless.
- Storage Standard LRS and private endpoints: per-GB/transaction and hourly endpoint pricing (https://azure.microsoft.com/pricing/details/storage/blobs/, https://azure.microsoft.com/pricing/details/private-link/). Private mode adds 5 private endpoints.
- Document Intelligence S0: per-page pay-as-you-go (https://azure.microsoft.com/pricing/details/ai-document-intelligence/); no fixed charge.

## Live validation (human or deployed environment)

Offline tests and compile do not prove these acceptance criteria. After deployment and bootstrap:

1. Package isolation: obtain Search/Cosmos tokens for the worker identity and the web identity by your own approved means (this is test input only, unrelated to the bootstrap), then:
   ```
   $env:DATA_LIVE_ENDPOINTS=1; $env:DATA_SEARCH_ENDPOINT='https://<search>.search.windows.net'
   $env:DATA_COSMOS_ENDPOINT='https://<cosmos>.documents.azure.com'
   $env:DATA_WORKER_SEARCH_TOKEN='<worker token>'; $env:DATA_WEB_SEARCH_TOKEN='<web token>'
   $env:DATA_WEB_COSMOS_TOKEN='<web token for https://cosmos.azure.com>'
   python -m pytest tests/integration/test_data_services_live.py -m integration
   ```
   It seeds two synthetic documents, checks a `package_id` filter returns only one, then deletes them.
2. Negative RBAC: the same file asserts the web identity gets 403 writing indexes and querying Cosmos `results`.
3. Negative tests require an authenticated positive control first (a permitted call with the same token must succeed), then the denied call must return 403; 401 is a failure (invalid token). Search isolation retries the filtered query for a bounded time to allow indexing visibility and checks per-document upload results; unexpected denied-write successes are cleaned up.
4. Also confirm manually: web can create/read/replace `packages` and create/read `jobs` items but not replace `jobs` or delete either; web can write `catalog` blobs; web can upload to `packages`, read `outputs`, send to `package-jobs`, but not receive queue messages; Document Intelligence rejects the web identity.
5. Private mode: repeat from the VNet-integrated app/worker; confirm public access is rejected and DNS resolves to private IPs.
