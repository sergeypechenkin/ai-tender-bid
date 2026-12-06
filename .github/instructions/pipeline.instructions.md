---
applyTo: "src/functions/**,src/ingestion/**,src/extraction/**,src/suggestions/**,src/commercial/**,src/response/**,src/shared/**"
---
# Background pipeline rules

- **Orchestration is code: Azure Durable Functions (Python v2 model) on Flex Consumption.** Orchestrator functions only coordinate; all real work (parsing, OCR, model calls, writing files) happens in **activity** functions. Orchestrators must be deterministic (no I/O, no random, no current time).
- Start: a queue-triggered starter function reads `{package_id, job_id}` from the Storage queue `package-jobs` and starts the orchestration with `instance_id = job_id` (this also de-duplicates). Messages carry IDs only.
- Queue delivery is at least once. The starter checks orchestration state before starting, and API enqueue failures are surfaced so a queued Job cannot silently become stuck.
- ZIP preparation/classification is a background step that produces the prepared file list before users assign file roles; it must not make assumptions about document schemas.
- Fan out per file and per field group; fan in to merge. Pass IDs and small summaries between activities, never document content (keeps orchestration history small).
- Every activity is idempotent and records completion in the `Job` document in Cosmos DB (status, step, progress, timings, tokens, cost, user-readable error). Re-running a completed step must not duplicate outputs or index entries.
- Job creation is performed by the web app when it atomically hands off a processing request as far as the services allow; functions own subsequent state transitions and cleanup. All cross-service failure windows have explicit retry/reconciliation behavior.
- Retry: use Durable retry options with exponential backoff for 429/5xx. After the retry limit mark the Job `failed` with a readable reason. **Retry** (user action) starts a new orchestration that skips steps already recorded as complete. **Cancel** sets `cancel_requested` and terminates the instance.
- Models: call Foundry deployments through the project client with `DefaultAzureCredential`. Use **structured outputs** (JSON Schema from the pydantic models). Use a reasoning model for extraction and drafting, a small model for classification, an embeddings model for search. Deployment names come from configuration.
- Validate the selected deployment version, regional/Data Zone availability, structured-output and image-input support, quota and capacity before deployment. Text content filters do not apply to embedding models; do not claim otherwise.
- Prompts live in `src/prompts/*.md` (see prompt rules). Retrieve only relevant pages/chunks per field group; never send a whole package to a model.
- Record deployment name, prompt version and token usage for every model call in the `Job` record.
- Foundry agents are not used by the pipeline. Do not introduce Foundry workflows or Microsoft Agent Framework unless an issue says so.
- Async I/O for Azure SDK calls; `mypy --strict` for `src/shared`.
