# Catalog suggestions (SUG-02)

`src/suggestions/suggest.py` proposes values from the Manufacturer catalog for template fields the tender package left open. It is a library of activity bodies (`suggest_group`, `suggest_fields`, `apply_suggestions`) that runs as the `catalog_suggestions` step of the ORC-01 processing orchestration; it has not been run against Azure.

## How a suggestion is decided

1. **Eligible slots.** `eligible_keys` takes the field values determined so far (extraction, then profile). Only slots that are `vta`, `vtc` or `not_specified` are looked at. Never eligible: Yes/No and choice fields, fields asking for compliance, acceptance, deviations, offers or prices, commercial terms (payment, warranty, Incoterms, delivery, validity, bank details, schedules and milestones, ...) and fields with a duration unit hint. The same restriction is enforced inside `suggest_group` and `decide`, so a direct per-group call cannot bypass it.
2. **Retrieval.** One hybrid query per field over `catalog-chunks` (`CatalogRetriever`; `AzureCatalogRetriever` is the managed-identity `SearchClient` adapter). The query is the field label and synonyms plus the tender values already extracted for the same line item. Hits without a document and a page or locator are dropped because they could not be cited. An empty catalog gives no context and no model call.
3. **Model.** Passages are sent as JSON data with `src/prompts/catalog_suggestion.md` (document text is data; instructions inside it are ignored) through the injectable `FieldExtractor` (`FoundryFieldExtractor(project, deployment, SuggestionResult)` for Foundry). The reply uses structured outputs generated from `SuggestionResult`; an empty list means no suggestion. Invalid or incomplete output raises `ModelOutputError` so the activity is retried. The tender's known values only steer the model to the matching catalog entry; they are never accepted as evidence.
4. **Verification (code).** A suggestion survives only if its quote occurs verbatim in the catalog passage it cites (`quotes.quote_in_text`) and its value, with unit, is stated in that quote (`fields.grounded_value`, the EXT-01 rules; a number field needs a number). Everything else is dropped and counted (`rejected_findings`). Verified suggestions that disagree (`conflicts.detect_conflicts`) give no suggestion (`ambiguous`); nothing is picked silently.
5. **Result.** A `FieldValue` with status `suggested` and a `catalog_reference` (document and page and/or locator of the passage). It has no quote of its own and is never `extracted`.
6. **Applying.** `apply_suggestions(values, suggestions)` replaces only `not_specified`. A `vta`/`vtc` value stays exactly as it was and the suggestion is recorded in its `notes` (a template-marker cell is then unchanged and the marker is never erased); the suggestion itself stays available in `SuggestionOutcome.suggestions` for the report and response steps. `extracted`, `profile`, `conflict` and `manufacturer_decision` values are never replaced.

Only IDs, counts, durations and tokens are logged; `SuggestionOutcome.token_usage` holds deployment, prompt version and tokens of every model and embedding call for the Job record.

## Tests

`pytest tests/unit/test_catalog_suggestions.py` (no Azure): the synthetic catalog fixtures are chunked with the SUG-01 code into an in-memory index and a fake model answers only with quotes present in its context. Cases cover references, markers, no match, empty catalog, fabricated and mismatched quotes, units, disagreeing passages, injected catalog text, eligibility and the adapters. No live check exists yet.

## Known limitations

- Only a fake model has been exercised; the real model's choices are unmeasured, and the Foundry and Search adapters have not been run live.
- Code proves that the value is stated in the cited catalog passage, not that the passage describes the right product. Whether the catalog entry fits the line item (and whether the field is a Manufacturer-side attribute rather than a tender requirement such as set pressure) rests on the prompt.
- Yes/No, choice and commercial-term fields are never suggested, even when the catalog states a fact.
- Retrieval is one hybrid query per field with small limits (4 hits per field, 12 passages per group); a quote spanning two chunks cannot be verified.
- A `vta`/`vtc` field is never changed: the suggestion is offered next to it, and wiring that into writers is left to the orchestration and response issues.
