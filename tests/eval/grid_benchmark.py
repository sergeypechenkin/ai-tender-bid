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

from src.extraction.fields import FieldKey, extract_fields, schema_keys, xlsx_markers
from src.ingestion.extract import Block
from src.ingestion.index import chunk_blocks, to_document
from src.shared.schemas import FieldValue, PackageFile, Status
from src.templates.xlsx_parser import ParsedXlsxTemplate, parse_xlsx_template
from tests.extraction_harness import DIMS, PACKAGE_ID, SETTINGS, OverlapIndex, ZeroEmbedder
from tests.unit.test_extraction_fields import Answer, ScriptedModel
from tests.unit.test_xlsx_template_parser import repeated_grids_workbook

# Response cells of the synthetic workbook: three item columns under each grid's field rows.
EXPECTED_CELLS = frozenset(f"{col}{row}" for col in "CDE" for row in (3, 4, 7, 8, 9))
NOT_TARGETS = frozenset({"A1", "B1", "A2", "B2", "A5", "B5", "A6", "B6"})

REV_A = [
    "For Item 1, Pressure is 10 barg.",
    "For Item 2, Temperature is 150 C.",
    "For Item 1, Inlet size is 4 inch.",
    "For Item 2, Material is A216 WCB.",
    "PSV-301 has Inlet size 6 inch.",  # a tag no slot is named after
]
REV_B = ["For Item 2, Material is A351 CF8M."]


@dataclass(frozen=True)
class Label:
    """A hand-written label for one response cell."""

    cell: str
    status: str  # "extracted" | "conflict" | "unattributable"
    value: str | None = None
    unit: str | None = None
    quote: str | None = None
    candidates: int = 0


LABELS = [
    Label("C3", "extracted", "10", "barg", REV_A[0]),
    Label("D4", "extracted", "150", "C", REV_A[1]),
    Label("C7", "extracted", "4", "inch", REV_A[2]),
    Label("D8", "conflict", candidates=2),
    # correct value, but the source names the item by a tag the form cannot express
    Label("E7", "unattributable", "6", "inch", REV_A[4]),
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
            "tag-identified values left unresolved (the form's item names do not match the "
            "source's)",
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
            answers[key] = [
                ("extracted", "A216 WCB", None, REV_A[3]),
                ("extracted", "A351 CF8M", None, REV_B[0]),
            ]
        else:
            answers[key] = [("extracted", label.value, label.unit, label.quote or "")]
    return answers


def _cells(parsed: ParsedXlsxTemplate) -> dict[FieldKey, str]:
    return {
        (field_id, item): cell
        for field_id, slots in parsed.slots.items()
        for item, cell in slots.items()
    }


def _check(label: Label | None, value: FieldValue | None) -> bool:
    if label is None:
        return value is not None and value.status is Status.NOT_SPECIFIED
    if value is None:
        return False
    if label.status == "unattributable":
        return value.status is not Status.EXTRACTED
    if label.status == "conflict":
        return value.status is Status.CONFLICT and len(value.candidates) == label.candidates
    return (
        value.status is Status.EXTRACTED
        and value.value == label.value
        and value.quote == label.quote
        and value.quote_verified is True
        and value.source_document is not None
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
    result.false_targets = sorted(set(by_cell) - EXPECTED_CELLS)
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
