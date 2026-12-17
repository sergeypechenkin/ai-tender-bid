"""Scoring of produced field values against the hand-written ``expected.json`` labels (EVL-01).

Reuses ``tests/accuracy.py`` for extraction-step statuses. Profile, catalog and decision labels
are scored strictly here, because they only apply once the later steps have run. Locators are
not compared (labels use paragraph/cell locators, extraction reports the chunk's own location).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from src.shared.schemas import FieldValue, Status
from tests.accuracy import same_unit, same_value, score
from tests.eval.checks import has_provenance
from tests.eval.metrics import Metric
from tests.extraction_harness import FixturePackage

VTA_VTC_TARGET = 0.95

Labelled = tuple[FixturePackage, list[FieldValue]]  # a fixture package and the values produced


def attribute(reference: str | None) -> str:
    """The profile attribute of ``manufacturer_profile.yaml#x`` or ``manufacturer_profile.x``."""
    return (reference or "").replace("#", ".").rsplit(".", 1)[-1]


def by_key(values: Sequence[FieldValue]) -> dict[tuple[str, str | None], FieldValue]:
    return {(v.field_id, v.line_item_key): v for v in values}


def _strict(label: dict[str, Any], got: FieldValue) -> bool:
    if label["status"] == "manufacturer_decision":
        return got.status is Status.MANUFACTURER_DECISION
    if label["status"] == "profile":
        return (
            got.status is Status.PROFILE
            and attribute(got.profile_reference) == attribute(label["profile_reference"])
            and same_value(label["value"], got.value)
        )
    reference = label["catalog_reference"]
    return (
        got.status is Status.SUGGESTED
        and got.catalog_reference is not None
        and got.catalog_reference.document == reference["document"]
        and got.catalog_reference.page == reference["page"]
        and same_value(label["value"], got.value)
        and same_unit(label.get("unit"), got.unit)
    )


def label_correct(
    package: FixturePackage, final: Sequence[FieldValue], label: dict[str, Any]
) -> bool:
    """A label is met by the final form values; profile, catalog and decision labels strictly."""
    ids = package.field_ids[label["field_id"]]
    index = by_key(final)
    if label["status"] in ("profile", "suggested", "manufacturer_decision"):
        gots = [index.get((i, label.get("line_item_key"))) for i in ids]
        return all(g is not None and _strict(label, g) for g in gots)
    return score([label], list(final), {label["field_id"]: ids}).correct == 1


def conflict_found(values: Sequence[FieldValue], label: dict[str, Any]) -> bool:
    """Reported with every candidate cited, left unresolved, and any recommendation labelled."""
    wanted = sorted((c["value"], c.get("unit") or "") for c in label["candidates"])
    for v in values:
        if v.status is not Status.CONFLICT or v.value is not None:
            continue
        got = sorted((c.value, c.unit or "") for c in v.candidates)
        located = all(
            c.source_document and c.quote and (c.page is not None or c.locator)
            for c in v.candidates
        )
        recommended = "recommend" in (v.notes or "").casefold()
        labelled = not recommended or "Recommendation only" in (v.notes or "")
        if got == wanted and located and labelled:
            return True
    return False


def marker_found(
    package: FixturePackage, values: Sequence[FieldValue], label: dict[str, Any]
) -> bool:
    ids = package.field_ids[label["field_id"]]
    got = by_key(values).get((ids[0], label.get("line_item_key")))
    return got is not None and got.status.value == label["kind"]


def shared_metrics(items: Sequence[Labelled]) -> list[Metric]:
    """Criteria that already apply to the extraction step's output (and to any later one)."""
    extracted = [v for _, values in items for v in values if v.status is Status.EXTRACTED]
    conflicts = [(vals, c) for pkg, vals in items for c in pkg.expected["conflicts"]]
    markers = [(pkg, vals, m) for pkg, vals in items for m in pkg.expected["vta_vtc"]]
    return [
        Metric(
            "Extracted values with verified quote and location",
            sum(has_provenance(v) for v in extracted),
            len(extracted),
            1.0,
        ),
        Metric(
            "Seeded revision conflicts reported, unresolved and cited",
            sum(conflict_found(vals, c) for vals, c in conflicts),
            len(conflicts),
            1.0,
        ),
        Metric(
            "VTA/VTC items found",
            sum(marker_found(pkg, vals, m) for pkg, vals, m in markers),
            len(markers),
            VTA_VTC_TARGET,
        ),
    ]
