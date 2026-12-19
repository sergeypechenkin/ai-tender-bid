"""Tender summary and risk report (DOCX) built from ``TenderSummary`` and ``FieldValue``s.

Pure rendering: nothing is inferred or decided here. Every item shows only the provenance it
actually carries; items without a source say so instead of inventing one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.document import Document as DocumentType
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import _Cell  # pyright: ignore[reportPrivateUsage]

from src.shared.schemas import (
    STATUS_COLOURS,
    Candidate,
    DraftDeviation,
    FieldValue,
    Risk,
    Status,
    SummaryItem,
    TenderSummary,
)
from src.writers.coverage import TemplateCoverage, combine, format_percent
from src.writers.report_grouping import (
    Evidence,
    ItemGroup,
    consolidate_notes,
    group_items,
    group_risks,
    item_evidence,
)

_NL = chr(10)
NO_SOURCE = "No source cited"
NONE_FOUND = "None identified."
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SEVERITY_COLOURS = {"high": "FF9999", "medium": "FFC000", "low": "C6EFCE"}

# Field values surfaced as open points, in report order.
_OPEN_STATUSES = (Status.VTA, Status.VTC, Status.MANUFACTURER_DECISION, Status.CONFLICT)


def format_location(page: int | None, locator: str | None) -> str:
    parts = []
    if page is not None:
        parts.append(f"p. {page}")
    if locator:
        parts.append(locator)
    return ", ".join(parts)


def format_source(document: str | None, page: int | None, locator: str | None) -> str:
    if not document:
        return NO_SOURCE
    location = format_location(page, locator)
    return f"{document}, {location}" if location else document


def format_candidate(candidate: Candidate) -> str:
    value = candidate.value + (f" {candidate.unit}" if candidate.unit else "")
    revision = f" (rev {candidate.revision})" if candidate.revision else ""
    source = format_source(candidate.source_document, candidate.page, candidate.locator)
    return f"{value} - {source}{revision}"


LAYOUT_TAG = "[layout-normalized] "
LAYOUT_LEGEND = (
    "Quotes tagged [layout-normalized] come from the reading order of a page layout (PDF, "
    "image or slide). Whitespace and line breaks may differ from the original, so find them by "
    "page and nearby row or heading rather than by exact characters."
)


def _place(e: Evidence) -> str:
    if not e.document:
        return NO_SOURCE
    revision = f" (rev {e.revision})" if e.revision else ""
    return format_source(e.document, e.page, e.locator) + revision


def _quoted(e: Evidence) -> str:
    if not e.quote:
        return ""
    return (LAYOUT_TAG if e.quote_basis == "layout_normalized" else "") + e.quote


def source_cell(evidence: Sequence[Evidence]) -> str:
    """One place as is; several places numbered, so every occurrence stays citable."""
    if len(evidence) == 1:
        return _place(evidence[0])
    lines = [f"{n}. {_place(e)}" for n, e in enumerate(evidence, 1)]
    return _NL.join([f"{len(evidence)} occurrences:", *lines])


def quote_cell(evidence: Sequence[Evidence]) -> str:
    """A quote shared by every occurrence is shown once; differing quotes are numbered."""
    if len({(" ".join((e.quote or "").split()), e.quote_basis) for e in evidence}) == 1:
        return _quoted(evidence[0])
    return _NL.join(f"{n}. {_quoted(e)}" for n, e in enumerate(evidence, 1))


def field_value_source(fv: FieldValue) -> str:
    """Status-appropriate provenance for a field value; never fabricated."""
    if fv.status is Status.EXTRACTED:
        return format_source(fv.source_document, fv.page, fv.locator)
    if fv.status is Status.SUGGESTED and fv.catalog_reference is not None:
        return "Catalog: " + fv.catalog_reference.display()
    if fv.status is Status.PROFILE and fv.profile_reference:
        return f"Manufacturer profile: {fv.profile_reference}"
    if fv.status is Status.CONFLICT:
        return "; ".join(format_candidate(c) for c in fv.candidates)
    if fv.source_document:
        return format_source(fv.source_document, fv.page, fv.locator)
    return NO_SOURCE


def _shade(cell: _Cell, colour: str) -> None:
    props = cell._tc.get_or_add_tcPr()  # pyright: ignore[reportPrivateUsage]
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), colour)
    props.append(shading)


def _table(doc: DocumentType, headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for cell, header in zip(table.rows[0].cells, headers, strict=True):
        cell.text = ""
        cell.paragraphs[0].add_run(header).bold = True
    for row in rows:
        cells = table.add_row().cells
        for cell, text in zip(cells, row, strict=True):
            cell.text = text


def _item_rows(
    groups: Sequence[ItemGroup],
) -> list[list[str]]:
    return [[g.label, g.text, source_cell(g.evidence), quote_cell(g.evidence)] for g in groups]


def _items_section(
    doc: DocumentType,
    title: str,
    items: Sequence[SummaryItem],
    *,
    by_quote: bool = False,
    count_line: bool = False,
) -> None:
    doc.add_heading(title, level=2)
    if not items:
        doc.add_paragraph(NONE_FOUND)
        return
    groups = group_items(items, by_quote=by_quote)
    if count_line:
        cited = sum(len(g.evidence) for g in groups)
        doc.add_paragraph(f"{cited} citation(s) in {len(groups)} distinct statement(s).")
    _table(doc, ["Item", "Detail", "Source", "Quote"], _item_rows(groups))


def _risks_section(doc: DocumentType, risks: Sequence[Risk]) -> None:
    doc.add_heading("Risks", level=1)
    if not risks:
        doc.add_paragraph(NONE_FOUND)
        return
    groups = sorted(group_risks(risks), key=lambda g: SEVERITY_ORDER[g.severity])
    _table(
        doc,
        ["Severity", "Risk", "Description", "Source", "Quote"],
        [
            [
                g.severity.upper(),
                g.title,
                g.description,
                source_cell(g.evidence),
                quote_cell(g.evidence),
            ]
            for g in groups
        ],
    )
    table = doc.tables[-1]
    for group, row in zip(groups, table.rows[1:], strict=True):
        _shade(row.cells[0], SEVERITY_COLOURS[group.severity])


def _conflicts_section(
    doc: DocumentType,
    summary: TenderSummary,
    values: Sequence[FieldValue],
    labels: Mapping[str, str],
) -> None:
    doc.add_heading("Conflicts", level=1)
    doc.add_paragraph(
        "Conflicts are reported, not resolved. Any recommendation is labelled as such and "
        "needs a decision by the Manufacturer."
    )
    rows: list[list[str]] = []
    for conflict in summary.conflicts:
        rows.append(
            [
                conflict.label,
                _NL.join(format_candidate(c) for c in conflict.candidates),
                f"Recommendation (not a decision): {conflict.recommendation}"
                if conflict.recommendation
                else "",
            ]
        )
    for fv in values:
        if fv.status is Status.CONFLICT:
            rows.append(
                [
                    _label(fv, labels),
                    _NL.join(format_candidate(c) for c in fv.candidates),
                    fv.notes or "",
                ]
            )
    if not rows:
        doc.add_paragraph(NONE_FOUND)
        return
    _table(doc, ["Conflict", "Candidates and sources", "Recommendation / notes"], rows)


def _label(fv: FieldValue, labels: Mapping[str, str]) -> str:
    label = labels.get(fv.field_id, fv.field_id)
    return f"{label} [{fv.line_item_key}]" if fv.line_item_key else label


def _field_values_section(
    doc: DocumentType,
    title: str,
    statuses: Sequence[Status],
    values: Sequence[FieldValue],
    labels: Mapping[str, str],
) -> list[FieldValue]:
    doc.add_heading(title, level=2)
    matching = [fv for fv in values if fv.status in statuses]
    if not matching:
        doc.add_paragraph(NONE_FOUND)
        return matching
    _table(
        doc,
        ["Field", "Status", "Value", "Source / reference", "Notes"],
        [
            [
                _label(fv, labels),
                fv.status.value,
                (fv.value or "") + (f" {fv.unit}" if fv.value and fv.unit else ""),
                field_value_source(fv),
                fv.display_notes() or "",
            ]
            for fv in matching
        ],
    )
    table = doc.tables[-1]
    for fv, row in zip(matching, table.rows[1:], strict=True):
        _shade(row.cells[1], STATUS_COLOURS[fv.status])
    return matching


def _drafts_section(doc: DocumentType, drafts: Sequence[DraftDeviation]) -> None:
    doc.add_heading("Draft deviations and clarifications", level=2)
    doc.add_paragraph(
        "Drafts only: each needs a decision by the Manufacturer. Those that fit a row of a "
        "form are also placed there; the rest are listed only here."
    )
    if not drafts:
        doc.add_paragraph(NONE_FOUND)
        return
    _table(
        doc,
        ["Kind", "Title", "Draft text", "Clause", "Source", "Quote", "Status"],
        [
            [
                d.kind,
                d.title,
                "DRAFT - " + d.draft_text,
                d.clause_reference or "",
                format_source(d.source_document, d.page, d.locator),
                d.quote,
                d.status.value,
            ]
            for d in drafts
        ],
    )
    for row in doc.tables[-1].rows[1:]:
        _shade(row.cells[6], STATUS_COLOURS[Status.MANUFACTURER_DECISION])


def _has_layout_quotes(summary: TenderSummary) -> bool:
    items = [
        *summary.key_dates,
        *summary.guarantees,
        *summary.tc_highlights,
        *summary.liquidated_damages,
        *summary.sdrl_items,
        *summary.vta_vtc,
        *summary.manufacturer_decisions,
        *(i for i in (summary.validity, summary.incoterms, summary.delivery) if i is not None),
    ]
    places = (p for i in items for p in item_evidence(i))
    return any(e.quote_basis == "layout_normalized" and e.quote for e in places) or any(
        r.quote_basis == "layout_normalized" and r.quote for r in summary.risks
    )


def _coverage_section(doc: DocumentType, coverage: Sequence[tuple[str, TemplateCoverage]]) -> None:
    if not coverage:
        return
    doc.add_heading("Answer coverage", level=1)
    doc.add_paragraph(
        "Answered is the share of detected required slots for which a substantive value was "
        "actually written into the form. It measures completion, not correctness, and it cannot "
        "count questions the template detection did not find. Placeholders (VTA, VTC, "
        "[Not specified], [Manufacturer decision]), conflicts and values the writer withheld do "
        "not count as answered. Prefilled or ambiguous locations are left out of the slot count "
        "and shown separately."
    )
    rows: list[list[str]] = []
    for name, item in coverage:
        note = "" if item.required else "No required slots detected in this template"
        rows.append(_coverage_row(name, item, note))
    rows.append(_coverage_row("Package total", combine(c for _, c in coverage), ""))
    _table(
        doc,
        [
            "Template",
            "Detected required slots",
            "Answered",
            "Extracted",
            "Suggested (catalog)",
            "Profile",
            "Coverage",
            "Skipped locations",
            "Note",
        ],
        rows,
    )


def _coverage_row(name: str, item: TemplateCoverage, note: str) -> list[str]:
    return [
        name,
        str(item.required),
        str(item.answered),
        str(item.extracted),
        str(item.suggested),
        str(item.profile),
        format_percent(item),
        str(item.skipped),
        note,
    ]


def build_summary_report(
    summary: TenderSummary,
    field_values: Sequence[FieldValue] = (),
    field_labels: Mapping[str, str] | None = None,
    *,
    title: str = "Tender Summary and Risk Report",
    drafts: Sequence[DraftDeviation] = (),
    notes: Sequence[str] = (),
    coverage: Sequence[tuple[str, TemplateCoverage]] = (),
) -> DocumentType:
    """Render the report. ``field_labels`` maps ``field_id`` to a human label.

    ``drafts`` are every drafted deviation or clarification, including those that could not be
    placed in a form; ``notes`` are fixed, content-free remarks about the filled forms;
    ``coverage`` is the per-template answer coverage computed from the writers' outcomes.
    """
    labels = field_labels or {}
    doc = Document()
    doc.add_heading(title, level=0)
    doc.add_paragraph(
        "Draft for Manufacturer review. Nothing in this report accepts terms, prices or "
        "deviations on behalf of the Manufacturer."
    )

    if notes:
        doc.add_heading("Completeness notes", level=1)
        doc.add_paragraph(
            "The lists below may be incomplete: items that could not be verified or processed "
            "are not shown, so an empty list does not mean nothing was proposed or found."
        )
        for note in consolidate_notes(notes):
            doc.add_paragraph(note, style="List Bullet")

    if _has_layout_quotes(summary):
        doc.add_paragraph(LAYOUT_LEGEND)
    _coverage_section(doc, coverage)

    doc.add_heading("Key terms", level=1)
    _items_section(doc, "Key dates", summary.key_dates)
    singles = [
        item for item in (summary.validity, summary.incoterms, summary.delivery) if item is not None
    ]
    _items_section(doc, "Validity, Incoterms and delivery", singles)
    _items_section(doc, "Guarantees", summary.guarantees)
    _items_section(doc, "Terms and conditions highlights", summary.tc_highlights)
    _items_section(doc, "Liquidated damages", summary.liquidated_damages)
    _items_section(doc, "SDRL items", summary.sdrl_items)

    doc.add_heading("Open points", level=1)
    _items_section(doc, "VTA / VTC", summary.vta_vtc, by_quote=True, count_line=True)
    _field_values_section(
        doc, "VTA / VTC field values", (Status.VTA, Status.VTC), field_values, labels
    )
    _items_section(doc, "Manufacturer decisions", summary.manufacturer_decisions, by_quote=True)
    _field_values_section(
        doc,
        "Manufacturer decision field values",
        (Status.MANUFACTURER_DECISION,),
        field_values,
        labels,
    )

    _drafts_section(doc, drafts)
    _conflicts_section(doc, summary, field_values, labels)
    _risks_section(doc, summary.risks)

    doc.add_heading("Status legend", level=1)
    legend = doc.add_table(rows=0, cols=2)
    legend.style = "Table Grid"
    for status in Status:
        cells = legend.add_row().cells
        cells[0].text = status.value
        _shade(cells[0], STATUS_COLOURS[status])
        cells[1].text = "Open point" if status in _OPEN_STATUSES else ""
    return doc


def write_summary_report(
    path: Path | str,
    summary: TenderSummary,
    field_values: Sequence[FieldValue] = (),
    field_labels: Mapping[str, str] | None = None,
) -> None:
    build_summary_report(summary, field_values, field_labels).save(str(path))


def summary_report_bytes(
    summary: TenderSummary,
    field_values: Sequence[FieldValue] = (),
    field_labels: Mapping[str, str] | None = None,
    *,
    drafts: Sequence[DraftDeviation] = (),
    notes: Sequence[str] = (),
    coverage: Sequence[tuple[str, TemplateCoverage]] = (),
) -> bytes:
    buffer = BytesIO()
    build_summary_report(
        summary, field_values, field_labels, drafts=drafts, notes=notes, coverage=coverage
    ).save(buffer)
    return buffer.getvalue()
