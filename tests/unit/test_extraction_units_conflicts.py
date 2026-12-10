"""EXT-02: unit normalisation, range checks and conflict detection."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import pytest

from src.extraction.conflicts import Observation, detect_conflicts, to_field_value
from src.extraction.ranges import RangeOutcome, check_range
from src.extraction.units import UnitError, convert, normalise, parse_number
from src.shared.schemas import Status

FIXTURES = Path(__file__).parents[1] / "fixtures"


@pytest.mark.parametrize(
    ("value", "src", "dst", "expected"),
    [
        ("1", "barg", "psig", 14.5037738),
        ("100", "psig", "barg", 6.89475729),
        ("1", "MPag", "barg", 10),
        ("100", "kPag", "barg", 1),
        ("1", "bara", "psia", 14.5037738),
        ("1", "inch", "mm", 25.4),
        ("3", "in", "mm", 76.2),
        ("3", '"', "mm", 76.2),
        ("2", "m", "cm", 200),
        ("26", "weeks", "days", 182),
        ("48", "hours", "days", 2),
        ("100", "degC", "degF", 212),
        ("32", "degF", "degC", 0),
        ("0", "degC", "kelvin", 273.15),
        ("1", "lb", "kg", 0.45359237),
        ("2", "tonnes", "kg", 2000),
        ("500", "g", "kg", 0.5),
    ],
)
def test_conversions(value: str, src: str, dst: str, expected: float) -> None:
    assert float(convert(value, src, dst)) == pytest.approx(expected, rel=1e-6)


def test_gauge_to_absolute_refused() -> None:
    with pytest.raises(UnitError):
        convert("10", "barg", "bara")


def test_unknown_unit_and_bad_number() -> None:
    with pytest.raises(UnitError):
        normalise("1", "furlongs")
    with pytest.raises(UnitError):
        normalise("about 5", "mm")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12.5", Fraction(25, 2)),
        ("12,5", Fraction(25, 2)),
        ("1,250.5", Fraction(2501, 2)),
        ("90", 90),
    ],
)
def test_parse_number(text: str, expected: Fraction | int) -> None:
    assert parse_number(text) == expected


def test_range_checks() -> None:
    assert check_range("12.5", "barg").outcome is RangeOutcome.OK
    assert check_range("12.5", "kg").outcome is RangeOutcome.OK
    assert check_range("-5", "weeks").outcome is RangeOutcome.OUT_OF_RANGE
    assert check_range("40000", "barg").outcome is RangeOutcome.OUT_OF_RANGE
    assert check_range("12", "parsecs").outcome is RangeOutcome.UNCHECKED
    assert check_range("n/a", "barg").outcome is RangeOutcome.UNCHECKED


def _obs(value: str, unit: str | None, doc: str, revision: str | None, **kw: object) -> Observation:
    return Observation(
        parameter="p",
        label="Param",
        value=value,
        unit=unit,
        source_document=doc,
        locator="paragraph:1",
        revision=revision,
        **kw,  # type: ignore[arg-type]
    )


def test_equivalent_units_are_not_a_conflict() -> None:
    assert detect_conflicts([_obs("26", "weeks", "a", "A"), _obs("182", "days", "b", "B")]) == []


def test_different_dimensions_conflict_without_recommendation_ambiguity() -> None:
    found = detect_conflicts([_obs("5", "weeks", "a", "A"), _obs("5", "barg", "b", "B")])
    assert len(found) == 1


def test_recommendation_is_labelled_latest_revision() -> None:
    [found] = detect_conflicts([_obs("90", "days", "a", "A"), _obs("120", "days", "b", "B")])
    assert found.conflict.recommendation is not None
    assert found.conflict.recommendation.startswith("Recommendation only: revision B")
    assert len(found.conflict.candidates) == 2
    field = to_field_value(found)
    assert field.status is Status.CONFLICT and field.value is None


def test_approved_status_governs_recommendation() -> None:
    obs = [
        _obs("90", "days", "a", "1", revision_status="approved"),
        _obs("120", "days", "b", "2", revision_status="draft"),
    ]
    [found] = detect_conflicts(obs)
    assert found.conflict.recommendation is not None
    assert "latest approved revision" in found.conflict.recommendation
    assert "revision 1" in found.conflict.recommendation

    obs_none = [_obs("90", "days", "a", "1", revision_status="draft"), obs[1]]
    [none_found] = detect_conflicts(obs_none)
    assert none_found.conflict.recommendation is None


def test_no_recommendation_when_not_determinable() -> None:
    [missing] = detect_conflicts([_obs("90", "days", "a", None), _obs("120", "days", "b", "B")])
    assert missing.conflict.recommendation is None
    [mixed] = detect_conflicts([_obs("90", "days", "a", "A"), _obs("120", "days", "b", "2")])
    assert mixed.conflict.recommendation is None
    [same_rev] = detect_conflicts(
        [_obs("90", "days", "a", "B"), _obs("120", "days", "b", "B"), _obs("90", "days", "c", "A")]
    )
    assert same_rev.conflict.recommendation is None


def test_line_items_are_compared_separately() -> None:
    obs = [
        Observation("sp", "Set pressure", "12.5", "a", "barg", "PSV-101", locator="r1"),
        Observation("sp", "Set pressure", "15", "a", "barg", "PSV-102", locator="r2"),
    ]
    assert detect_conflicts(obs) == []


@pytest.mark.parametrize("package", ["package_a_xlsx_quote", "package_b_docx_form"])
def test_seeded_fixture_conflicts_are_all_reported(package: str) -> None:
    expected = json.loads((FIXTURES / package / "expected.json").read_text(encoding="utf-8"))
    seeded = expected["conflicts"]
    assert seeded
    observations = [
        Observation(
            parameter=c["label"],
            label=c["label"],
            value=cand["value"],
            unit=cand.get("unit"),
            source_document=cand["source_document"],
            page=cand.get("page"),
            locator=cand.get("locator"),
            quote=cand["quote"],
            revision=cand["revision"],
        )
        for c in seeded
        for cand in c["candidates"]
    ]
    found = {d.parameter: d.conflict for d in detect_conflicts(observations)}
    assert set(found) == {c["label"] for c in seeded}
    for c in seeded:
        reported = found[c["label"]]
        assert [x.source_document for x in reported.candidates] == [
            x["source_document"] for x in c["candidates"]
        ]
        assert reported.recommendation is not None
        assert reported.recommendation.lower().startswith("recommendation only")
