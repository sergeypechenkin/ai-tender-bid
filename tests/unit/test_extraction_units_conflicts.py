"""EXT-02: unit normalisation, range checks and conflict detection."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import pytest

from src.extraction.conflicts import Observation, detect_conflicts, to_field_value
from src.extraction.ranges import Bounds, RangeOutcome, check_range
from src.extraction.units import AmbiguousNumberError, UnitError, convert, normalise, parse_number
from src.shared.schemas import Status

FIXTURES = Path(__file__).parents[1] / "fixtures"


@pytest.mark.parametrize(
    ("value", "src", "dst", "expected"),
    [
        ("1", "barg", "psig", 14.5037738),
        ("100", "psig", "barg", 6.894757293168),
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


def test_ambiguous_thousands_or_decimal_is_rejected() -> None:
    with pytest.raises(AmbiguousNumberError):
        parse_number("1,234")
    with pytest.raises(AmbiguousNumberError):
        normalise("1,234", "barg")
    assert parse_number("1,234,567") == 1234567


def test_range_checks_never_approve_without_supplied_bounds() -> None:
    assert check_range("12.5", "barg").outcome is RangeOutcome.UNVERIFIED
    assert check_range("12", "parsecs").outcome is RangeOutcome.UNVERIFIED
    assert check_range("n/a", "barg").outcome is RangeOutcome.UNVERIFIED
    assert check_range("1,234", "barg").outcome is RangeOutcome.UNVERIFIED
    assert check_range("-5", "weeks").outcome is RangeOutcome.OUT_OF_RANGE
    assert check_range("-300", "degC").outcome is RangeOutcome.OUT_OF_RANGE
    assert check_range("-2", "barg").outcome is RangeOutcome.UNVERIFIED  # no ambient reference


def test_empty_bounds_are_unverified_and_inverted_bounds_rejected() -> None:
    empty = {"pressure_gauge": Bounds()}
    assert check_range("12.5", "barg", empty).outcome is RangeOutcome.UNVERIFIED
    assert check_range("-5", "weeks", {"duration": Bounds()}).outcome is RangeOutcome.OUT_OF_RANGE
    with pytest.raises(ValueError, match="invalid bounds"):
        Bounds(minimum=Fraction(10), maximum=Fraction(1))
    assert Bounds(minimum=Fraction(5), maximum=Fraction(5)).minimum == 5


def test_range_checks_against_supplied_bounds() -> None:
    bounds = {"pressure_gauge": Bounds(minimum=Fraction(0), maximum=Fraction(100))}
    assert check_range("12.5", "barg", bounds).outcome is RangeOutcome.WITHIN_BOUNDS
    assert check_range("150", "barg", bounds).outcome is RangeOutcome.OUT_OF_RANGE
    assert check_range("12", "mm", bounds).outcome is RangeOutcome.UNVERIFIED


def _obs(
    value: str,
    unit: str | None,
    doc: str,
    revision: str | None,
    document_number: str | None = "D1",
    **kw: object,
) -> Observation:
    return Observation(
        parameter="p",
        label="Param",
        value=value,
        unit=unit,
        source_document=doc,
        locator="paragraph:1",
        revision=revision,
        document_number=document_number,
        **kw,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("a", "b"),
    [("12.5", "12.50001"), ("90", "90.1"), ("100", "99.9")],
)
def test_close_but_unequal_values_are_reported(a: str, b: str) -> None:
    assert len(detect_conflicts([_obs(a, "days", "a", "A"), _obs(b, "days", "b", "B")])) == 1


def test_close_values_across_units_are_reported() -> None:
    # 100 psig is 6.894757... barg; a rounded 6.89 barg is a discrepancy, not an equivalence.
    assert (
        len(detect_conflicts([_obs("100", "psig", "a", "A"), _obs("6.89", "barg", "b", "B")])) == 1
    )
    assert detect_conflicts([_obs("1", "inch", "a", "A"), _obs("25.4", "mm", "b", "B")]) == []


def test_unknown_or_missing_units_are_not_collapsed() -> None:
    assert (
        len(detect_conflicts([_obs("5", "furlongs", "a", "A"), _obs("5", "parsecs", "b", "B")]))
        == 1
    )
    assert len(detect_conflicts([_obs("5", "furlongs", "a", "A"), _obs("5", "mm", "b", "B")])) == 1
    assert len(detect_conflicts([_obs("5", None, "a", "A"), _obs("5", "mm", "b", "B")])) == 1
    assert (
        detect_conflicts([_obs("5", "Furlongs", "a", "A"), _obs("5", "furlongs", "b", "B")]) == []
    )


def test_ambiguous_numeral_is_not_equated_with_either_reading() -> None:
    assert len(detect_conflicts([_obs("1,234", "kg", "a", "A"), _obs("1234", "kg", "b", "B")])) == 1
    assert (
        len(detect_conflicts([_obs("1,234", "kg", "a", "A"), _obs("1.234", "kg", "b", "B")])) == 1
    )


def test_equivalent_units_are_not_a_conflict() -> None:
    assert detect_conflicts([_obs("26", "weeks", "a", "A"), _obs("182", "days", "b", "B")]) == []


def test_different_dimensions_conflict_without_recommendation_ambiguity() -> None:
    found = detect_conflicts([_obs("5", "weeks", "a", "A"), _obs("5", "barg", "b", "B")])
    assert len(found) == 1


def test_no_recommendation_when_all_statuses_missing() -> None:
    [found] = detect_conflicts([_obs("90", "days", "a", "A"), _obs("120", "days", "b", "B")])
    assert found.conflict.recommendation is None
    assert len(found.conflict.candidates) == 2


def test_recommendation_is_labelled_latest_approved_revision() -> None:
    [found] = detect_conflicts(
        [
            _obs("90", "days", "a", "A", revision_status="approved"),
            _obs("120", "days", "b", "B", revision_status="approved"),
        ]
    )
    assert found.conflict.recommendation is not None
    assert found.conflict.recommendation.startswith("Recommendation only: revision B")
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


def test_ifc_and_missing_statuses_are_not_treated_as_approved() -> None:
    ifc = [
        _obs("90", "days", "a", "1", revision_status="IFC"),
        _obs("120", "days", "b", "2", revision_status="IFC"),
    ]
    assert detect_conflicts(ifc)[0].conflict.recommendation is None
    partial = [
        _obs("90", "days", "a", "1", revision_status="approved"),
        _obs("120", "days", "b", "2"),
    ]
    assert detect_conflicts(partial)[0].conflict.recommendation is None


def test_no_recommendation_across_unrelated_documents() -> None:
    different = [
        _obs("90", "days", "a", "A", document_number="D1"),
        _obs("120", "days", "b", "B", document_number="D2"),
    ]
    assert detect_conflicts(different)[0].conflict.recommendation is None
    unnumbered = [
        _obs("90", "days", "a", "A", document_number=None),
        _obs("120", "days", "b", "B", document_number=None),
    ]
    assert detect_conflicts(unnumbered)[0].conflict.recommendation is None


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
    numbers = {f["path"]: f.get("document_number") for f in expected["files"]}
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
            document_number=numbers[cand["source_document"]],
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
        assert reported.recommendation is None
        assert len(reported.candidates) >= 2
