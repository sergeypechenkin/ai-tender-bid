"""The repeated-grid benchmark: parser coverage and verified correctness are scored apart."""

from __future__ import annotations

from openpyxl import Workbook

from src.shared.schemas import Candidate, FieldValue, Status
from src.templates.xlsx_parser import parse_xlsx_template
from tests.eval.grid_benchmark import LABELS, Evidence, _check, run_grid_benchmark, targets
from tests.unit.test_xlsx_template_parser import _to_bytes


async def test_grid_slots_are_found_and_answers_stay_verified() -> None:
    result = await run_grid_benchmark()
    assert result.found == result.expected == 15
    assert result.false_targets == []
    assert result.misses == []
    assert result.resolved_correct == result.resolved == 4
    assert result.unverified_extracted == 0


async def test_item_names_the_form_cannot_express_stay_unresolved() -> None:
    result = await run_grid_benchmark()
    # the correct value exists in the source, but only under a tag: never attributed to a slot
    assert result.unattributable == result.unattributable_unresolved == 1
    # shared extraction still crosses every field with every grid's items
    assert result.requested == 30 and result.slotless_requests == 15


def test_scalar_field_cells_count_as_targets() -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = "Remarks"
    parsed = parse_xlsx_template(_to_bytes(wb), "tpl-s")
    assert [f.per_line_item for f in parsed.schema.fields] == [False]
    assert targets(parsed) == {"B1"}


def test_wrong_unit_page_or_conflict_evidence_is_not_scored_correct() -> None:
    label = next(item for item in LABELS if item.cell == "C3")
    good = _value(label.evidence[0])
    assert _check(label, good)
    assert not _check(label, good.model_copy(update={"unit": None}))
    assert not _check(label, good.model_copy(update={"page": 9}))

    conflict = next(item for item in LABELS if item.cell == "D8")
    candidates = [
        Candidate(
            value=e.value,
            unit=e.unit,
            source_document=e.document,
            page=e.page,
            revision=e.revision,
            quote=e.quote,
        )
        for e in conflict.evidence
    ]
    value = FieldValue(
        field_id="f", line_item_key="k", status=Status.CONFLICT, candidates=candidates
    )
    assert _check(conflict, value)
    wrong_revision = candidates[0].model_copy(update={"revision": "B"})
    assert not _check(
        conflict, value.model_copy(update={"candidates": [wrong_revision, candidates[1]]})
    )
    wrong_value = candidates[1].model_copy(update={"value": "A351 CF8M-X"})
    assert not _check(
        conflict, value.model_copy(update={"candidates": [candidates[0], wrong_value]})
    )


def _value(e: Evidence) -> FieldValue:
    return FieldValue(
        field_id="f",
        line_item_key="k",
        value=e.value,
        unit=e.unit,
        status=Status.EXTRACTED,
        source_document=e.document,
        page=e.page,
        quote=e.quote,
        quote_verified=True,
    )
