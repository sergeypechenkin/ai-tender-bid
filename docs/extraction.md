# Field extraction (EXT-01)

`src/extraction/fields.py` fills a parsed template (`FieldSchema` from TPL-01/TPL-02) from the indexed package. It is a library of activity bodies (`extract_group`, `extract_fields`); it is not yet wired into the orchestrator and has not been run against Azure.

## How a value is decided

1. **Groups.** `build_groups` makes one group per template section; per-line-item fields get one group per line item; large groups are split into batches of at most 12 fields. Slots that already hold a `VTA`/`VTC` marker in the Contractor's template (`docx_markers`, `xlsx_markers`) are kept as written and are not sent to the model.
2. **Retrieval.** Each field is searched with `search_package` (always filtered by `package_id`; top 4 per field, at most 12 chunks per group, merged round-robin). Notes referenced from retrieved text (`Note 3`) are fetched once, from the same document only.
3. **Model.** The excerpts are sent as JSON data with `src/prompts/field_extraction.md` (document text is data; instructions inside it are ignored). The reply uses structured outputs generated from `GroupResult`. It lists findings per field: `extracted`, `vta`, `vtc` or `manufacturer_decision`, each with the cited excerpt and a verbatim quote. An empty list means `not_specified`. Invalid output raises `ModelOutputError` so the activity is retried; it never turns into silent gaps.
4. **Verification (code, `src/extraction/quotes.py`).** A finding survives only if its quote occurs verbatim in the cited excerpt (whitespace, Unicode compatibility forms and markdown table pipes are ignored; case and wording are not; quotes under 3 characters are rejected) and, for numeric fields, the value is a number in its quote. Rejected findings are dropped and counted (`rejected_findings`); they never become `extracted`.
5. **Status.** No verified finding: `not_specified`. Findings that disagree across documents or revisions: `conflict` with every candidate and source (`conflicts.detect_conflicts`, nothing resolved; a recommendation only when EXT-02's rules allow it). One value everywhere: `extracted`, citing the latest revision. A requirement that asks the Manufacturer to accept or commit: `manufacturer_decision` with no value. `profile` and `suggested` are never produced here: fields left `not_specified` are filled by the profile and catalog steps (`profile_field_value` never overrides an extracted value).

Provenance is the chunk's own: `page` for paginated sources, a structural `locator` (`paragraph 12`, `'Sheet'!A1:B6`) otherwise. Only IDs, counts, durations and tokens are logged; `FieldExtractionOutcome.token_usage` holds the deployment, prompt version and tokens of every model and embedding call for the Job record (ORC work).

The model is reached through the injectable `FieldExtractor` protocol; `FoundryFieldExtractor` is the managed-identity adapter (`reasoning_deployment`).

## Tests

- Unit (no Azure): `pytest tests/unit/test_extraction_fields.py`. It indexes both synthetic fixture packages in memory and scores a fake model that only cites quotes present in its context (`tests/accuracy.py`, threshold 90%), then checks fabricated quotes, wrong excerpts, values missing from their quote, conflicts, markers, notes and the adapter.
- Live model check (human-run, skipped by default): `EXTRACTION_LIVE=1 pytest -m integration tests/integration/test_extraction_live.py` with `TRA_FOUNDRY_PROJECT_ENDPOINT`, `TRA_REASONING_DEPLOYMENT` and Entra credentials for the Foundry project. Only the model is live; chunks come from the fixtures. It needs INF-06 to have confirmed the deployment.

## Known limitations

- The 90% accuracy criterion is demonstrated with a fake model; the real model is unmeasured until the live check above is run.
- Number words (`two years`) cannot be verified for numeric fields and are dropped; ambiguous numerals such as `1,250` are compared as written, never guessed.
- Units are reported as written; conversion to the template's unit is left to the writer/EXT-02 helpers.
- Retrieval is one hybrid query per field with small limits: values in chunks that do not rank in the top 4 are missed (`not_specified`, never invented). Notes are resolved one hop and only inside the same document.
- A quote that spans two chunks cannot be verified.
- One model call per group, run sequentially; fan-out belongs to orchestration.
