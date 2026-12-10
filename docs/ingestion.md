# Package normalisation (ING-01)

`src/ingestion/normalise.py` is storage-agnostic; the background activity owns Blob I/O and Job records.

- **ZIP extraction**: entries keep a safe relative path (backslashes normalised). Absolute paths, drive letters, `..`, NUL, encrypted entries, non-regular Unix entries (symlinks, named pipes, sockets, block/character devices, unknown types), size/ratio bombs (500 MB entry, 2 GB total, 200:1), more than 2000 entries and nesting deeper than 3 are rejected with an `Issue` (never dropped silently). Nested ZIP contents are prefixed with the archive name.
- **Unsupported types** (anything outside PDF, DOCX, XLSX, PPTX, PNG/JPEG/TIFF, TXT, CSV) are reported as `unsupported_type`.
- **Deduplication**: SHA-256 over bytes; files are ordered by path and later copies get `duplicate_of` = the first file's id.
- **PDF**: page count is recorded; `render_pdf_pages` renders PNG page images (PyMuPDF, 150 dpi). Encrypted or corrupt PDFs are reported.
- **Legacy Office** (`.doc/.xls/.ppt`) are converted to OOXML via headless LibreOffice (`soffice` on PATH). If unavailable the file is reported as `legacy_conversion_unavailable`; failures as `legacy_conversion_failed`. The activity image must install LibreOffice for conversion to work. **Current status: LibreOffice is not present in the existing Flex Consumption package, and real conversion has not been verified anywhere; only fake-converter unit tests exist. Do not assume legacy conversion works when deployed: until LibreOffice is provided (for example a custom container) legacy files are reported as `legacy_conversion_unavailable`.**

Issue messages never contain file content.
