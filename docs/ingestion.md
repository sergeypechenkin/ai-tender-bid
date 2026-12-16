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

# Catalog ingestion (SUG-01)

`src/suggestions/catalog.py` mirrors the Manufacturer catalog (`catalog` container: PDF, DOCX, XLSX uploaded by admins through the web app) into the persistent `catalog-chunks` index. It runs in the background (worker/CLI), never in the web app: `python -m src.suggestions.catalog` (managed identity / Entra credentials, `TRA_*` settings) prints counts and issues only.

- **Extraction and chunking**: the ING-02 extractors are reused (Document Intelligence layout with vision fallback for PDFs, local parsing for DOCX/XLSX). Blocks are split to at most 2000 characters; markdown tables keep their header row on every piece. Each chunk records `source_document` (the full blob name, so same-named uploads stay distinct), `page` (PDF) or `locator` (DOCX/XLSX), which SUG-02 needs for the catalog reference.
- **Facets**: `product_line`, `model`, `materials`, `sizes`, `ratings` and `certifications` are best-effort regex filters on the chunk text; `model` is set only when unambiguous. They are never values: only the retrieved `content` may support a suggestion.
- **Embeddings**: the `embeddings_deployment` through the Foundry project client, 16 chunks per call; vectors are stored in `vector`.
- **Idempotency**: chunk ids are `<sha256[:32]>-<embeddings deployment tag>-v<ingest version>-<n>`, so changing the embeddings deployment name re-embeds (a model upgrade behind the same name is not detected: use a new deployment name), so re-ingestion overwrites the same documents. A file whose chunks are all present for the current version (`chunk_count` matches) is skipped without extraction or embedding calls. Extraction with retryable gaps is indexed with `chunk_count = 0` and reported as incomplete, so the next run retries it. Identical content uploaded twice is indexed once.
- **Mirror semantics**: chunks of deleted or replaced files and of older ingest versions are removed at the end of a successful run (after all upserts, so a failed run never deletes current data). Removing a blob and re-running removes its chunks. An **empty catalog** (no blobs) is valid: the index is emptied and nothing fails.
- **Failures**: a corrupt or password-protected file is reported (`file_failed`) and skipped, keeps its previous chunks, and the rest of the refresh and stale cleanup still run. Throttling, 5xx, authentication and configuration errors abort the run so it can be retried. Files larger than `TRA_CATALOG_MAX_FILE_BYTES` (default 64 MiB; blobs are read fully into worker memory) are reported as `file_too_large` and not read.
- **Unsupported files** (anything but PDF/DOCX/XLSX) are reported as `unsupported_type` and not indexed.
- **Retention**: the `catalog` container and `catalog-chunks` are persistent and separate from package data (lifecycle rules cover `packages` and `outputs` only; package cleanup, a separate issue, is scoped to `package-chunks` by `package_id`).
- **Logging**: counts, durations and token usage only (`SafeLogger`); no file names or content.

**Not yet done / not verified live:** no trigger or worker deployment runs it (the worker ZIP does not package `src/suggestions`); Azure calls are verified only against fakes. Human check: `CATALOG_LIVE=1 pytest -m integration tests/integration/test_catalog_live.py` against `dev` after uploading synthetic catalog files. The new index fields (`source_document`, `source_hash`, `chunk_count`, `locator`) are applied by the idempotent index bootstrap (adding fields to an existing index is allowed).

**Known limitations (demo, no locking):** overlapping runs and Azure Search's eventual consistency can make one run see a stale index snapshot (re-embedding, or removing chunks that a concurrent run just wrote); run one refresh at a time and wait a few seconds between runs. A file whose pages exceed the vision-fallback allowance (TRA_EXTRACT_VISION_MAX_PAGES) or stays unreadable is reported as incomplete and re-processed on every run (repeating the vision calls): raise the limit or fix the file. When identical content is uploaded under two names and the first-sorted blob is removed, citations keep the removed name until the file changes. Table chunking repeats the header only for blocks that are pure pipe tables.
