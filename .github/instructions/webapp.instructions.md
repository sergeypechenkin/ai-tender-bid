---
applyTo: "src/webapp/**"
---
# Web app rules

- FastAPI backend plus a lightweight React/Vite frontend, Entra ID authentication, one allowed security group.
- The web app **must not** import parsing, OCR, indexing, extraction or file-writing modules. A test asserts this.
- Allowed: create package, stream uploads to Blob in chunks (never buffer whole files, never parse them), request background ZIP preparation, set roles on prepared files, start processing, read job status, retry/cancel, download outputs, delete package, chat, and upload the Manufacturer catalog through an authenticated admin flow.
- Only XLSX and DOCX forms are fillable in the MVP. Reject attempts to mark unsupported forms with a clear response; PDF form filling remains backlog.
- "Start processing" = validate, create `Job(queued)` in Cosmos, enqueue `{package_id, job_id}` on the Storage queue, return `202 Accepted` with the job id. Make the handoff retry-safe: report enqueue failures explicitly and avoid orphaned jobs or duplicate processing. The web app may create the initial queued Job; workers own subsequent Job updates. Every non-transfer endpoint answers in under 2 seconds.
- Status comes from the `Job` document in Cosmos (workers write, web app reads). Poll every few seconds. The user can close the browser and return later.
- Uploads always stream through the web app (no SAS tokens, no direct browser-to-storage). ZIP expansion and file classification happen in background workers before role selection; the web app never inspects archive contents.
- **Chat is the one allowed model call in the web app.** It does filtered retrieval from AI Search (always filtered by `package_id`, plus the catalog index), calls the reasoning model with streaming, and returns answers with file and page citations. It declines questions outside the package and catalog. No parsing or indexing happens in the chat path.
- Show: per-step progress, errors, Retry/Cancel, cost estimate per package, status colour legend, retention date, downloads.
- Manual deletion is asynchronous and its completion is shown. Do not promise immediate physical erasure where service backups or soft-delete retention apply.
- Load a configured Manufacturer profile from access-controlled Blob Storage using managed identity; if none is configured, use explicit `[TBD]` values. Never store profile contents in source control or app settings.
