---
applyTo: "tests/**"
---
# Test rules

- Fixtures in `tests/fixtures/` are **synthetic**. Never commit real tender documents, populated Manufacturer data, or outputs generated from real packages. Use `[TBD]` values unless a test specifically needs a synthetic, non-identifying value.
- Keep at least two structurally different synthetic packages: an XLSX quote template (header fields, N line-item columns, certification block) and a DOCX Contractor form (Yes/No questionnaire, schedule tables, deviations table). Include a seeded revision conflict, VTA/VTC markers, a duplicated file, a scanned page and a document with an injected instruction.
- Unit tests for all deterministic code. At least 80% coverage for `templates`, `extraction` validation code and `writers`.
- Azure integration tests are marked `integration`, skipped by default in CI, and documented so a human can run them against public-endpoint `dev` using Entra credentials.
- Manufacturer-approved sample packages are uploaded through the authenticated web app to access-controlled Blob Storage; they are never committed. Evaluation reads them from that configured storage location.
- Private demo smoke tests run through VNet-integrated application/workers; do not require a VNet-connected CI runner.
