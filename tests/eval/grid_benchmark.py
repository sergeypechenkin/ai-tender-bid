"""Offline technical benchmark for repeated XLSX input grids (synthetic, no Azure, runs in CI).

One workbook holds two stacked technical grids that reuse the item headers ``Item 1..3``, with
section titles in the first column and field labels in the second. Hand-written labels say which
cells are response slots and what a correct, source-verified answer is for each.

Two things are scored separately, because the first says nothing about the second:

* parser coverage: the labelled response cells found as slots, and targets that are not labelled
  (title cells, cells beside a title);
* verified answer correctness: the real extraction and quote verification run over a synthetic
  source with a scripted model; an applicable value needs a verbatim quote that names its item,
  a revision conflict stays a conflict, and anything without evidence stays ``not_specified``.

It also reports what shared extraction asks for beyond the real slots: every per-line-item field is
requested for every item of every grid, so with two grids half the requests have no slot.

``python -m tests.eval.grid_benchmark`` prints the report.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field

from openpyxl.utils import get_column_letter

from src.extraction.fields import FieldKey, extract_fields, schema_keys, xlsx_markers
from src.ingestion.extract import Block
from src.ingestion.index import chunk_blocks, to_document
from src.shared.schemas import FieldValue, PackageFile, Status
from src.templates.xlsx_parser import ParsedXlsxTemplate, parse_location, parse_xlsx_template
from tests.extraction_harness import DIMS, PACKAGE_ID, SETTINGS, OverlapIndex, ZeroEmbedder
from tests.unit.test_extraction_fields import Answer, ScriptedModel
from tests.unit.test_xlsx_template_parser import repeated_grids_workbook

# Response cells of the synthetic workbook: three item columns under each grid's field rows.
EXPECTED_CELLS = frozenset(f"{col}{row}" for col in "CDE" for row in (3, 4, 7, 8, 9))
NOT_TARGETS = frozenset({"A1", "B1", "A2", "B2", "A5", "B5", "A6", "B6"})

# "Item N" is reused by both grids, so a record only counts for a grid when it names the grid's
# section ("Process", "Connection") as well.
REV_A = [
    "In Process, Item 1 Pressure is 10 barg.",
    "In Process, Item 2 Temperature is 150 C.",
    "In Connection, Item 1 Inlet size is 4 inch.",
    "In Connection, Item 2 Material is A216 WCB.",
    "PSV-301 has Inlet size 6 inch.",  # a tag no slot is named after
    "Item 3 Pressure is 12 barg.",  # names an item shared by both grids but neither grid
]
REV_B = ["In Connection, Item 2 Material is A351 CF8M."]


@dataclass(frozen=True)
class Evidence:
    """One labelled value with the source that must back it."""

    value: str
    unit: str | None
    document: str
    page: int
    quote: str
    revision: str | None = None


@dataclass(frozen=True)
class Label:
    """A hand-written label for one response cell."""

    cell: str
    status: str  # "extracted" | "conflict" | "unattributable"
    evidence: tuple[Evidence, ...] = ()


DOC_A, DOC_B = "datasheet_rev_A.pdf", "datasheet_rev_B.pdf"

LABELS = [
    Label("C3", "extracted", (Evidence("10", "barg", DOC_A, 1, REV_A[0]),)),
    Label("D4", "extracted", (Evidence("150", "C", DOC_A, 2, REV_A[1]),)),
    Label("C7", "extracted", (Evidence("4", "inch", DOC_A, 3, REV_A[2]),)),
    Label(
        "D8",
        "conflict",
        (
            Evidence("A216 WCB", None, DOC_A, 4, REV_A[3], "A"),
            Evidence("A351 CF8M", None, DOC_B, 1, REV_B[0], "B"),
        ),
    ),
    # a correct-looking value that must stay unresolved: the source names the item by a tag the
    # form cannot express (E7), or by a generic name shared by two grids without naming one (E3)
    Label("E7", "unattributable", (Evidence("6", "inch", DOC_A, 5, REV_A[4]),)),
    Label("E3", "unattributable", (Evidence("12", "barg", DOC_A, 6, REV_A[5]),)),
]


@dataclass
class GridBenchmark:
    expected: int = 0
    found: int = 0
    false_targets: list[str] = field(default_factory=list)
    answered: int = 0
    answered_correct: int = 0
    resolved: int = 0
    resolved_correct: int = 0
    unattributable: int = 0
    unattributable_unresolved: int = 0
    unverified_extracted: int = 0
    requested: int = 0
    slotless_requests: int = 0
    misses: list[str] = field(default_factory=list)

    def format(self) -> str:
        lines = [
            f"parser coverage: {self.found}/{self.expected} response slots found, "
            f"{len(self.false_targets)} unlabelled target(s) {self.false_targets}",
            f"verified answers: {self.resolved_correct}/{self.resolved} labelled values or "
            f"conflicts correct; {self.answered_correct}/{self.answered} slots correct overall",
            f"unverified `extracted` values: {self.unverified_extracted}",
            f"retrieval limitation: {self.unattributable_unresolved}/{self.unattributable} "
            "values left as not_specified without a value (the form's item names do not match "
            "the source's, or a generic item name shared by two grids is not tied to one)",
            f"shared extraction requests {self.requested} (field, item) pairs; "
            f"{self.slotless_requests} have no slot "
            "(every field is crossed with every grid's items)",
        ]
        return "\n".join(lines)


def _source() -> tuple[list[PackageFile], OverlapIndex]:
    index = OverlapIndex()
    files: list[PackageFile] = []
    for n, (revision, sentences) in enumerate((("A", REV_A), ("B", REV_B))):
        file = PackageFile(
            id=f"f{n}",
            name=f"datasheet_rev_{revision}.pdf",
            sha256=hashlib.sha256(revision.encode()).hexdigest(),
            mime_type="application/pdf",
            doc_type="datasheet",
            document_number="DS-1",
            revision=revision,
        )
        files.append(file)
        blocks = [Block(s, "layout", page=p) for p, s in enumerate(sentences, 1)]
        for chunk in chunk_blocks(PACKAGE_ID, file.id, blocks, 2000):
            index.docs[chunk.id] = to_document(chunk, file, [0.0] * DIMS)
    return files, index


def _answers(parsed: ParsedXlsxTemplate) -> dict[FieldKey, list[Answer]]:
    """What a careful model reports for the labelled cells, keyed by the parser's own slots."""
    by_cell = {cell: key for key, cell in _cells(parsed).items()}
    answers: dict[FieldKey, list[Answer]] = {}
    for label in LABELS:
        if label.cell not in by_cell:
            continue  # a missing slot is a coverage miss, reported by the benchmark
        key = by_cell[label.cell]
        if label.status == "conflict":
            answers[key] = [("extracted", e.value, e.unit, e.quote) for e in label.evidence]
        else:
            e = label.evidence[0]
            answers[key] = [("extracted", e.value, e.unit, e.quote)]
    return answers


def _cells(parsed: ParsedXlsxTemplate) -> dict[FieldKey, str]:
    return {
        (field_id, item): cell
        for field_id, slots in parsed.slots.items()
        for item, cell in slots.items()
    }


def targets(parsed: ParsedXlsxTemplate) -> set[str]:
    """Every cell the parser offers for filling: per-item slots and scalar field cells."""
    found = set(_cells(parsed).values())
    for field_def in parsed.schema.fields:
        if field_def.per_line_item:
            continue
        _, c1, r1, c2, r2 = parse_location(field_def.location)
        found |= {
            f"{get_column_letter(c)}{r}" for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)
        }
    return found


def _check(label: Label | None, value: FieldValue | None) -> bool:
    if label is None:
        return value is not None and value.status is Status.NOT_SPECIFIED
    if value is None:
        return False
    if label.status == "unattributable":
        return (
            value.status is Status.NOT_SPECIFIED
            and value.value is None
            and value.unit is None
            and value.quote is None
            and value.source_document is None
            and not value.candidates
        )
    if label.status == "conflict":
        expected = {
            (e.value, e.unit, e.document, e.page, e.revision, e.quote) for e in label.evidence
        }
        actual = {
            (c.value, c.unit, c.source_document, c.page, c.revision, c.quote)
            for c in value.candidates
        }
        return (
            value.status is Status.CONFLICT
            and actual == expected
            and len(value.candidates) == len(expected)
        )
    e = label.evidence[0]
    return (
        value.status is Status.EXTRACTED
        and value.value == e.value
        and value.unit == e.unit
        and value.quote == e.quote
        and value.quote_verified is True
        and value.source_document == e.document
        and value.page == e.page
    )


async def run_grid_benchmark() -> GridBenchmark:
    data = repeated_grids_workbook()
    parsed = parse_xlsx_template(data, "tpl-grid")
    files, index = _source()
    outcome = await extract_fields(
        parsed.schema,
        package_id=PACKAGE_ID,
        files=files,
        index=index,
        embedder=ZeroEmbedder(),
        model=ScriptedModel(_answers(parsed)),
        settings=SETTINGS,
        markers=xlsx_markers(parsed, data),
    )
    cells = _cells(parsed)
    by_cell = {cell: key for key, cell in cells.items()}
    values = {(v.field_id, v.line_item_key): v for v in outcome.values}
    labels = {label.cell: label for label in LABELS}

    result = GridBenchmark(expected=len(EXPECTED_CELLS))
    result.found = len(EXPECTED_CELLS & set(by_cell))
    result.false_targets = sorted(targets(parsed) - EXPECTED_CELLS)
    for cell in sorted(EXPECTED_CELLS & set(by_cell)):
        label, value = labels.get(cell), values.get(by_cell[cell])
        ok = _check(label, value)
        result.answered += 1
        result.answered_correct += ok
        if label and label.status != "unattributable":
            result.resolved += 1
            result.resolved_correct += ok
        if label and label.status == "unattributable":
            result.unattributable += 1
            result.unattributable_unresolved += ok
        if not ok:
            result.misses.append(cell)
    result.unverified_extracted = sum(
        v.status is Status.EXTRACTED and not (v.quote_verified and v.quote and v.source_document)
        for v in outcome.values
    )
    requested = schema_keys(parsed.schema)
    result.requested = len(requested)
    result.slotless_requests = sum(key not in cells for key in requested)
    return result


def main() -> None:
    print(asyncio.run(run_grid_benchmark()).format())


if __name__ == "__main__":
    main()
