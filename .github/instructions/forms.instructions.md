---
applyTo: "src/templates/**,src/writers/**"
---
# Template parsing and writing rules

- Parsers turn any marked template/form into a dynamic `FieldSchema` (sections, line-item slots such as "Item 1..N", fields with label, location, expected type, unit hint, synonyms). Never assume a fixed number of fields or line items.
- Detect where values go (sheet/cell, DOCX table cell or paragraph) from structure plus an LLM pass for semantics; deterministic code decides locations.
- Writers fill values **in place**. Keep formulas, styles, merged cells, headers and row/column order untouched. Never delete or rename anything.
- Colour-code by status with a legend: `extracted` none/green, `suggested` blue, `profile` grey, `vta`/`vtc` amber, `not_specified` yellow, `conflict` red, `manufacturer_decision` orange. Colours are a single mapping in `src/shared`.
- Provenance: a cell/field comment with source document, page, quote and status, plus an added `Sources & Issues` sheet (XLSX) or appendix (DOCX).
- Round-trip tests: open the output with the same library and with a second reader; the original structure must be unchanged.
