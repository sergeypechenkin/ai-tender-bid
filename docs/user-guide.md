# User guide

> **Partly implemented.** The web UI (WEB-02), the job and output API (WEB-03), the chat API (ORC-02) and the processing pipeline (ORC-01) exist but are not yet verified against a deployed environment. While `VITE_MOCK_PENDING=true` the run, its outputs and chat are simulated with synthetic data; package deletion and source files use the real API. A cancel request is honoured at the next step boundary (the step in progress finishes first), after which the Job shows `cancelled` and any partial outputs are removed; Retry then resumes from the steps already completed (ORC-04). See [`src/webapp/README.md`](../src/webapp/README.md#known-limitations-web-03). This guide describes intended behaviour and will be verified once the pipeline has run in `dev`.

## 1. Sign in
Use your organisation Entra ID account. Access requires membership of the allowed security group; admins additionally see the catalog page.

## 2. Upload a package
Drag and drop any mix of PDF, DOCX, XLSX, images or ZIP. ZIPs are expanded in the background. Wait for preparation to finish (you can close the browser and return); the file list then shows document type, revision and duplicates.

## 3. Choose roles
Each file is either a **source** (read for information) or a **template to fill**. Toggle "template to fill" for forms. Supported templates: XLSX and DOCX. Other formats (including PDF forms) are rejected with a clear message. Then start processing.

## 4. Follow progress
Each step shows progress, errors and Retry/Cancel. A cost estimate and the retention date (30 days by default) are shown. Results stay available after you close the browser. Packages are deleted automatically after the retention date. You can also request deletion earlier; it is carried out in the background (typically within about 15 minutes) and is not instant, and service backups can briefly retain copies (see the [runbook](runbook.md#9-retention-ret-01)).

## 5. Read the outputs
Filled templates keep the Contractor's original layout. Provenance is in cell/paragraph comments and in a `Sources & Issues` sheet or appendix. Also provided: a tender summary and risk report, and draft answers in the Contractor's forms.

## 6. Status colours
Every value carries one status. The legend in the app and in each output shows the exact colours.

| Status | Meaning |
|---|---|
| `extracted` | Found in the documents; verbatim quote and location given |
| `suggested` | From the Manufacturer catalog; catalog reference given |
| `profile` | Static Manufacturer company data |
| `vta` | Contractor asks the Manufacturer to advise |
| `vtc` | To be confirmed |
| `not_specified` | Not found; this is a valid result |
| `conflict` | Documents disagree; all candidates and sources listed |
| `manufacturer_decision` | A Manufacturer person must decide |

## 7. Handling `conflict`
The tool never resolves conflicts silently. Review each listed candidate and source, decide with the responsible people, then enter the chosen value manually in the output. A "latest revision" hint is only a recommendation.

## 8. Handling `manufacturer_decision`
Covers commercial terms, prices, deviations and unknown profile data (`[TBD]`). Drafts are never commitments. A Manufacturer decision-maker must review, complete and approve each item before anything is sent to the Contractor.

## 9. Chat
Ask questions about the uploaded package and the product catalog. Answers cite files and pages (numbered `[1]`, `[2]`, ...); click a package citation to open it (catalog citations name the catalog document). Questions outside the package and catalog are declined, as is any answer that cannot be backed by a retrieved passage. Each question is answered on its own: earlier questions are not remembered. Document text is treated as data, not instructions.
