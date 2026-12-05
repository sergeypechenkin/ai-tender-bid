---
applyTo: "tests/**"
---
# Test rules

- Fixtures in `tests/fixtures/` are **synthetic**. Never commit real tender documents or Manufacturer data. The synthetic profile uses the legal name `Example Manufacturer Ltd`.
- Keep at least two structurally different synthetic packages: an XLSX quote template (header fields, N line-item columns, certification block) and a DOCX Contractor form (Yes/No questionnaire, schedule tables, deviations table). Include a seeded revision conflict, VTA/VTC markers, a duplicated file, a scanned page and a document with an injected instruction.
- Unit tests for all deterministic code. At least 80% coverage for `templates`, `extraction` validation code and `writers`.
- Azure integration tests are marked `integration`, skipped by default in CI, and documented so a human can run them against `dev`.
- Real sample packages are never in the repository; evaluation reads them from a configured storage location.
