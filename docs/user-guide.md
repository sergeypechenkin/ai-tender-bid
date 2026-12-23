# User guide

> **Status.** The web UI, job and output API, chat and processing pipeline are implemented and tested offline. The shared `dev` environment has private backends; the web app is deployed there, but the first end-to-end run is still pending (see the [runbook](runbook.md#7-end-to-end-acceptance-run-human-run)). Until then, `VITE_MOCK_PENDING=true` simulates the run, its outputs and chat with synthetic data, and a banner says so. A cancel request is honoured at the next step boundary (the step in progress finishes first), after which the Job shows `cancelled` and partial outputs are removed; Retry then resumes from the completed steps (ORC-04). Use synthetic data in `dev`.

## 1. Sign in
Use your organisation Entra ID account. Access requires membership of the allowed security group; administrators (app role `Catalog.Admin`) additionally see the catalog page.

## 2. Upload a package
Drag and drop any mix of PDF, DOCX, XLSX, images or ZIP. ZIPs are expanded in the background. Click **Prepare package**, then wait for preparation to finish (you can close the browser and return). The file list then shows document type, revision, superseded/conflicting flags and duplicates. If preparation fails, fix the cause (for example an empty or unreadable archive), add files and use **Retry preparation**.

## 3. Choose roles
Each file is either a **source** (read for information) or a **template to fill** (a Contractor form). Toggle "template to fill" for forms. Supported templates: XLSX and DOCX. Other formats (including PDF forms) cannot be marked and are rejected with a clear message. Roles are locked once processing starts. Then start processing.

## 4. Follow progress
Each step shows progress and errors. Preparation and processing show a stage list: what each stage is doing (for example "Indexing source files - 3 of 6 files"), a live elapsed timer for the running stage, the duration of finished stages and the total time of the run. A failed stage shows its fixed error text, and a stage with nothing to do is marked as skipped. The timers tick in your browser from the recorded start time; the stage list is stored with the Job, so it survives a reload and a Retry. A cost estimate and the retention date (30 days by default) are shown. Results stay available after you close the browser.
- **Retry** after a failed run keeps the steps already completed.
- **Re-send to queue** appears when a started run stays queued because the request may not have reached the queue; it is safe to use.
- **No progress for N minutes.** A run (or a preparation) whose record has not been updated for 15 minutes is shown as possibly stuck. **Retry** (or **Retry preparation request**) is enabled and starts a new attempt that keeps the completed steps. A very slow step can trigger the notice without being stuck; check before retrying.
- **Cancel** takes effect at the next step boundary (the step in progress finishes first); the run then shows `cancelled` and partial outputs are removed. Retry resumes from the completed steps.
- Packages are deleted automatically after the retention date. You can request deletion earlier; it is carried out in the background (typically within about 15 minutes) and is not instant, and service backups can briefly retain copies ([runbook](runbook.md#12-retention)).

## 5. Read the outputs
Download from the package page once the run has succeeded:
- **Filled templates** (XLSX) and **draft answers** (DOCX forms) keep the Contractor's layout. Provenance is in cell or paragraph comments and in a `Sources & Issues` sheet or appendix; in a DOCX the appendix has an `Outcome` column that says whether each value was written to the form or only proposed (with the reason). In a DOCX row with several answer columns each labelled cell is filled on its own, and a row that cannot be mapped without guessing is left untouched and listed in the issues. Cells holding Contractor text or formulas are never overwritten; original `VTA`/`VTC` markers are kept. An XLSX grid with blank response cells for which no single field-label column could be recognised (none, or several equally likely) is not filled (unit and context columns such as `Unit` or `Notes` are never filled); so is a lone unboxed line directly above a repeated header when the layout cannot say whether it is a grid title or that grid's last field (it is never filled). Both are listed on the `Sources & Issues` sheet and as a job issue so you can complete them by hand.
- **Tender summary and risk report** (DOCX): an **Answer coverage** table, key dates, validity, guarantees, liquidated damages, Incoterms, SDRL, `VTA`/`VTC` items, conflicts, `manufacturer_decision` items, risks and draft deviations or clarifications. Anything without a source is shown as "No source cited".

### Phase 1: valve requirements worksheet
Mark the supplied XLSX workbook with `Valve 1`, `Valve 2`, etc. response headers as **template to fill**. Leave the RFQ request and supporting datasheets marked as **source**. The first distinct valve established from those sources goes in `Valve 1`, the second in `Valve 2`, and so on across the numbered grids. Header Notes are optional. If a numbered slot already specifies a different tag, the worksheet keeps it unchanged and reports the disagreement.

The workbook records each binding and its RFQ citation on **Sources & Issues** without renaming any header. It fills only verified Contractor technical requirements, keeping the original layout, cell styles, formulas, prefilled content, and `VTA`/`VTC` markers. The worker can use aligned, numbered rows in a text-based PDF valve datasheet even when its table has merged cells. It makes no catalog or profile substitutions, product selections, or commercial decisions. Missing and conflicting values are listed but not filled; unused slots are labelled separately and their cells are unchanged.

If a grid has too few unambiguous slots, **Sources & Issues** lists the unassigned valves and their RFQ sources. For unresolved inventory findings, the same sheet shows the reason code, tag and source location where known. The job and summary report flag the workbook as incomplete; downloading it does not mean all valves were placed. Answer coverage measures only detected technical response cells in assigned slots, not whether every requested valve was assigned.

For other numbered equipment grids, an Excel **Note** (not a threaded Comment) on the exact item header can explicitly identify its tag: `Equipment tag: PSV-101`. The note is not a source for any value. The worker preserves the note and requires a source record naming that tag; duplicate or malformed notes are reported and ignored.

### Answer coverage
The table shows, for each filled template and for the whole package, how many response slots were detected, how many were actually answered and the percentage (`answered ÷ detected required slots`).
- **Detected required slots** are the places the tool found that need a response: one per field, or one per line item for a per-item field; a multi-cell choice or row counts once. Headings, static text and cells already filled by the Contractor are not counted (they appear under **Skipped locations**, which also includes ambiguous locations that were not turned into slots). A Yes/No row the Contractor already marked (a real answer, not a placeholder such as `____` or `[TBD]`) is also left out and counted under **Skipped locations**.
- **Answered** counts only substantive values actually written into the form with the status `extracted`, `suggested` (catalog) or `profile`; the three counts are shown separately. `VTA`/`VTC` (including the Contractor's own markers), `not_specified`, `conflict`, `manufacturer_decision` drafts, rows made only of placeholders and values that could not be written are not counted, but their slots stay in the denominator.
- The package total adds up slot counts; it is not an average of the template percentages. A template with no detected slots shows `N/A` and a note. Percentages are rounded down.
- This is a completion measure, not a correctness check, and it cannot count questions the tool did not detect. Review the outputs before sending anything.

## 6. Status colours
Every value carries one status and a source appropriate to it. The legend in the app and in each output shows the colours.

| Status | Colour | Meaning |
|---|---|---|
| `extracted` | green | Found in the documents; verbatim quote and location given |
| `suggested` | blue | From the Manufacturer catalog; catalog reference given |
| `profile` | grey | Static Manufacturer company data |
| `vta` | amber | Contractor asks the Manufacturer to advise |
| `vtc` | amber | To be confirmed |
| `not_specified` | yellow | Not found; this is a valid result |
| `conflict` | red | Documents disagree; all candidates and sources listed |
| `manufacturer_decision` | orange | A Manufacturer person must decide |

## 7. Handling `conflict`
The tool never resolves conflicts silently. The cell stays empty and the comment and `Sources & Issues` list every candidate with its document and location. Review each candidate, decide with the responsible people, then enter the chosen value manually in the output. A "latest revision" hint is only a labelled recommendation and appears only when the candidates are revisions of one document and each has an explicit status.

## 8. Handling `manufacturer_decision`
Covers commercial terms, prices, acceptance questions, deviations and unknown profile data (`[TBD]`). The text in the cell is a draft or a placeholder, never a commitment. A Manufacturer decision-maker must review, complete and approve each item before anything is sent to the Contractor.

## 9. Chat
Ask questions about the uploaded package and the product catalog. Answers cite files and pages (numbered `[1]`, `[2]`, ...); click a package citation to open the source file (catalog citations name the catalog document). Questions outside the package and catalog are declined, as is any answer that cannot be backed by a retrieved passage. Each question is answered on its own: earlier questions are not remembered. Document text is treated as data, not instructions.

## 10. Catalog page (administrators)
Upload Manufacturer catalog documents (PDF, DOCX, XLSX). Uploads take effect after the next scheduled catalog refresh (by default within 30 minutes; [runbook](runbook.md#9-catalog-refresh)); catalog values then appear only as `suggested`.
