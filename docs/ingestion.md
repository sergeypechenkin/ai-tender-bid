# Package normalisation (ING-01)

`src/ingestion/normalise.py` is storage-agnostic; the background activity owns Blob I/O and Job records.

- **ZIP extraction**: entries keep a safe relative path (backslashes normalised). Absolute paths, drive letters, `..`, NUL, encrypted entries, non-regular Unix entries (symlinks, named pipes, sockets, block/character devices, unknown types), size/ratio bombs (500 MB entry, 2 GB total, 200:1), more than 2000 entries and nesting deeper than 3 are rejected with an `Issue` (never dropped silently). Nested ZIP contents are prefixed with the archive name.
- **Unsupported types** (anything outside PDF, DOCX, XLSX, PPTX, PNG/JPEG/TIFF, TXT, CSV) are reported as `unsupported_type`.
- **Deduplication**: SHA-256 over bytes; files are ordered by path and later copies get `duplicate_of` = the first file's id.
- **PDF**: page count is recorded; `render_pdf_pages` renders PNG page images (PyMuPDF, 150 dpi). Encrypted or corrupt PDFs are reported.
- **Legacy Office** (`.doc/.xls/.ppt`) are converted to OOXML via headless LibreOffice (`soffice` on PATH). If unavailable the file is reported as `legacy_conversion_unavailable`; failures as `legacy_conversion_failed`. The activity image must install LibreOffice for conversion to work. **Current status: LibreOffice is not present in the existing Flex Consumption package, and real conversion has not been verified anywhere; only fake-converter unit tests exist. Do not assume legacy conversion works when deployed: until LibreOffice is provided (for example a custom container) legacy files are reported as `legacy_conversion_unavailable`.**

Issue messages never contain file content.

# Document classification and revisions (ING-04)

`src/ingestion/classify.py` provides `classify_prepared_files(files, extracted_text)` for use after
normalisation and extraction; `extracted_text` maps each file ID to its extracted block text. The
returned records keep their IDs, hashes, roles and duplicate links, and are sorted by a stable
filename/hash/ID key so input ordering does not change the result. The preparation worker does not
invoke this helper yet; persisting and showing its metadata before role selection remains pending
ORC-03 (#32).

- `doc_type` is one of `commercial_instructions`, `form`, `datasheet`, `drawing`, `standard`,
  `sdrl` or `other`. Fixed filename and extracted-text keywords are used; no model is called.
- Document numbers and revisions come from labelled extracted text when available, then from
  supported filename patterns. Revision status is retained when a labelled status or recognized
  issue phrase is found; unknown values are left unset rather than guessed.
- `revision_flags` can contain `superseded` only when the source explicitly states that status.
  Distinct non-duplicate files with the same document number and no explicit superseded status
  receive `conflicting`, including when revision labels are missing or use different schemes.
  Numeric and alphabetic revisions are never ordered or used to select a preferred candidate.
  Conflicts are flags only: files are never discarded or silently selected.
- Classification is deterministic and local. Extracted document text is treated as data and is
  not logged or sent to a model.

# Content extraction (ING-02)

`src/ingestion/extract.py` turns each non-duplicate package file into ordered markdown **blocks**, each with a `page` (paginated sources) or a stable structural `locator`. Blocks are written as one JSON document per file to `outputs/extracted/<package_id>/<file_id>.json` (`src/shared/config.py`: `extract_output_prefix`).

- **PDF, images, PPTX**: Document Intelligence `prebuilt-layout` with markdown output (tables kept), split per page using page spans (`page` = 1-based page/slide). Clients use managed identity (`src/shared/clients.py`).
- **Vision fallback**: a page is unreadable when OCR text is shorter than `extract_min_page_chars` or mean word confidence is below `extract_min_confidence`. It is rendered to PNG and transcribed by the `classifier_deployment` model with structured output (`src/prompts/page_transcription.md`, at most `extract_vision_max_pages` per file). Illegible/unavailable/limit/render failures are recorded as `issues` (`page_unreadable`, `vision_page_limit`, `page_render_failed`); nothing is invented. PPTX has no fallback.
- **DOCX**: `paragraph N` / `table N` locators with the enclosing heading as `section`; tables become markdown tables.
- **XLSX**: `'Sheet'!A1:C50` range locators (50 rows per block, header repeated), cell comments as `Note:` blocks at `'Sheet'!B2`. Cached values are used; a formula with no cached value keeps its formula text and is reported as a non-retryable `formula_no_cached_value` issue (sheet locator and count).
- **TXT/CSV**: `lines 1-100` locators.
- **Idempotency**: output replaces the same blob. The input bytes must hash to `PackageFile.sha256` (otherwise `ValueError`, nothing written). A stored output is reused (`unchanged`) only when its SHA-256, extractor version and schema version match, `complete` is true, and its persisted token usage and extraction duration are valid. Reuse returns the original counts and duration without another model call, including after an interruption following the output write. Older outputs without usage metadata are re-extracted. Outputs with retryable gaps (`page_unreadable`, `vision_page_limit`, `page_render_failed`, `file_unreadable`, `no_content`) are still written, flagged `"complete": false` (`ExtractionOutcome.complete`), and re-extracted on the next run. Duplicates (`duplicate_of`) are skipped.
- **Logging**: only IDs, counts, durations and tokens (`SafeLogger`); no content. Parse errors are recorded as `file_unreadable` without error text.

**Not yet done / not verified live:** no Azure call (Document Intelligence, Foundry vision) has been run; DI span splitting and the vision request shape are verified only against fakes. INF-06 must confirm the `classifier_deployment` supports image input and structured output. The `extract_file` activity is not yet wired into the orchestrator or Job updates (ORC work); fan-out, Job status/tokens/cost recording and retries belong there.

**Packaging:** src/prompts/page_transcription.md ships via [tool.setuptools.package-data] (src/prompts is a package); a test builds a wheel and checks it is included. The separate Flex Consumption worker ZIP (	ools/package_worker.py) allow-lists only src/functions and src/shared, so it does **not** include src/ingestion, src/prompts or the new dependencies' use. Extraction is therefore not deployed or runnable in the worker until the ORC/worker-packaging work adds them; this change does not alter that tool.

# Search indexing (ING-03)

`src/ingestion/index.py` reads the ING-02 output of each non-duplicate file (`outputs/extracted/<package_id>/<file_id>.json`), chunks it, embeds the chunks and writes them to `package-chunks`.

- **Chunks** never span extraction blocks, so each keeps the block's `page` (paginated sources) or structural `locator` (`paragraph 12`, `'Sheet'!A1:F20`, ...) and its `section`. Whole lines are packed up to `index_chunk_max_chars` (2000); longer lines are split at spaces where possible. Markdown table continuations repeat the header and separator when at least half of the chunk remains for rows; otherwise the table is split as plain text. For paginated Markdown (PDF, images, PPTX) `section` is the nearest preceding `#`-heading (carried across pages) and chunks split at headings; DOCX/XLSX keep their own section. The chunk also carries the file's `doc_type`, `document_number` and `revision`; `line_item_keys` is written empty (populated by later extraction work).
- **Index fields:** `locator` and `section` were added to `tools/search_bootstrap/indexes/package-chunks.json`. Re-run the idempotent bootstrap (`python -m tools.search_bootstrap.bootstrap --endpoint ...`, see [data services runbook](../infra/modules/data/README.md)) before indexing into an existing index; adding fields does not require recreating it.
- **Embeddings:** the `embeddings_deployment` uses the project's managed identity client with the Foundry resource-level `/openai/v1/` endpoint. Each batch (`index_embedding_batch_size`, default 16) is checked against `embedding_dimensions` (1536) and uploaded before the next batch is embedded. A failed batch leaves prior writes in place for retry and skips stale-entry cleanup. Input token counts are returned in `IndexOutcome` for the Job record (ORC work).
- **Idempotency:** the document key is a SHA-256 of `(package_id, file_id, ordinal)` and documents are written with merge-or-upload. `AzureIndexOutputs` leases an adjacent `.search-count` blob before reading the current extraction or writing Search entries. The blob records the highest possible chunk count before publishing, so a retry can delete stale ordinals even if Search queries cannot see prior writes yet. The count shrinks only after all uploads and deletions succeed. Retry a publication that loses or cannot acquire the lease. A failed lease release is logged by error type only and never replaces the publication result; the finite lease expires on its own. **Known demo limitation:** a Search write that times out client-side may still commit after the lease expired, so overlapping or late writes from an abandoned attempt can briefly leave stale entries beyond the saved count that later re-indexing does not remove (they are deleted with the package's entries on cleanup, RET work). Generation-scoped keys and continuous lease renewal are not implemented (demo scope). The output must match the package file's SHA-256 and package/file ids. An output flagged `"complete": false` is indexed and reported (`IndexOutcome.complete`); re-index after it is re-extracted.
- **Package isolation:** `search_package(package_id=..., query=...)` always sends `package_id eq '<id>'` with pre-filtered vector search and drops any hit whose `package_id` differs. It retries as keyword + vector without semantic ranking if the free semantic allowance runs out (HTTP 402). It returns `SearchOutcome` with the hits and query embedding input tokens. Chat and extraction must use it rather than querying the index directly.
- **Logging:** only ids, counts, durations and tokens; no content.

**Tests:** `tests/unit/test_ingestion_index.py` covers chunking, publication retries, stale-entry removal, package isolation and the service adapters with fakes. Live check (human-run, skipped by default): `INDEXING_LIVE=1 pytest -m integration tests/integration/test_indexing_live.py` with `TRA_STORAGE_BLOB_ENDPOINT`, `TRA_SEARCH_ENDPOINT`, `TRA_FOUNDRY_PROJECT_ENDPOINT`, `TRA_EMBEDDINGS_DEPLOYMENT` and Entra credentials with Storage Blob Data Contributor on the outputs container, Search Index Data Contributor and access to the embeddings deployment. Private mode needs a VNet-connected host. The test uses synthetic text and deletes its artifacts.

**Not yet done / not verified live:** no call to Azure AI Search or the embeddings deployment has been run. INF-06 must confirm the embeddings deployment and its 1536-dimension output. `index_file` is not yet an activity in the orchestrator and `src/ingestion` is not in the worker package (see the packaging note above); fan-out, Job updates (including tokens and cost) and cleanup of a deleted package's entries belong to ORC/RET work. The `package-chunks` entries of a package are not removed by this change.
