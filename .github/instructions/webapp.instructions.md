---
applyTo: "src/webapp/**"
---
# Web app rules

- FastAPI backend plus a lightweight React/Vite frontend, Entra ID authentication, one allowed security group.
- The web app **must not** import parsing, OCR, indexing, extraction or file-writing modules. A test asserts this.
- Allowed: create package, stream uploads to Blob in chunks (never buffer whole files, never parse them), set file roles, start processing, read job status, retry/cancel, download outputs, delete package, chat.
- "Start processing" = validate, write `Job(queued)` to Cosmos, put `{package_id, job_id}` on the Storage queue, return `202 Accepted` with the job id. Every non-transfer endpoint answers in under 2 seconds.
- Status comes from the `Job` document in Cosmos (workers write, web app reads). Poll every few seconds. The user can close the browser and return later.
- Uploads always stream through the web app (no SAS tokens, no direct browser-to-storage).
- **Chat is the one allowed model call in the web app.** It does filtered retrieval from AI Search (always filtered by `package_id`, plus the catalog index), calls the reasoning model with streaming, and returns answers with file and page citations. It declines questions outside the package and catalog. No parsing or indexing happens in the chat path.
- Show: per-step progress, errors, Retry/Cancel, cost estimate per package, status colour legend, retention date, downloads.
