"""The repeated-grid benchmark: parser coverage and verified correctness are scored apart."""

from __future__ import annotations

from tests.eval.grid_benchmark import run_grid_benchmark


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
