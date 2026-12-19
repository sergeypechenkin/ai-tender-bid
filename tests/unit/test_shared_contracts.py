from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.shared import schema_export
from src.shared.schemas import (
    ALL_CONTRACTS,
    STATUS_COLOURS,
    TBD,
    Candidate,
    CatalogReference,
    Conflict,
    ContractModel,
    DraftDeviation,
    FieldDef,
    FieldSchema,
    FieldValue,
    Job,
    JobMessage,
    LineItem,
    ManufacturerProfile,
    Package,
    PackageFile,
    PreparationIssue,
    PreparedPackage,
    Risk,
    Section,
    Status,
    SummaryItem,
    TenderSummary,
    TokenUsage,
    UploadRecord,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CAND_A = Candidate(value="10", source_document="doc-a", page=1, quote="ten")
CAND_B = Candidate(value="12", source_document="doc-b", locator="Sheet1!B2")
ITEM = SummaryItem(label="Validity", text="90 days", source_document="doc-a", page=2)


def samples() -> list[ContractModel]:
    return [
        Package(
            id="p1",
            name="pkg",
            uploaded_by="u1",
            created_at=NOW,
            retention_until=NOW,
            files=[PackageFile(id="f1", name="a.xlsx", sha256="0" * 64, mime_type="x/y")],
        ),
        PackageFile(id="f1", name="a.xlsx", sha256="0" * 64, mime_type="x/y", revision="B"),
        UploadRecord(
            upload_id="upload1",
            filename="package.zip",
            size_bytes=100,
            blob_name="p1/uploads/upload1",
            uploaded_at=NOW,
        ),
        PreparationIssue(code="unsupported_type", message="Unsupported file type", path="a.bin"),
        PreparedPackage(
            id="p1",
            name="pkg",
            uploaded_by="u1",
            created_at=NOW,
            retention_until=NOW,
            preparation_status="requested",
            preparation_job_id="j1",
        ),
        FieldSchema(
            template_file_id="f1",
            template_hash="h",
            sections=[Section(section_id="s1", title="General")],
            line_items=[LineItem(key="1", label="Item 1")],
            fields=[FieldDef(field_id="a", label="A", location="Sheet1!A1", per_line_item=True)],
        ),
        FieldValue(
            field_id="a",
            value="1",
            status=Status.EXTRACTED,
            source_document="doc-a",
            page=3,
            quote="one",
            quote_verified=True,
            confidence=0.9,
        ),
        TenderSummary(
            key_dates=[ITEM],
            risks=[Risk(title="t", description="d", severity="high")],
            conflicts=[Conflict(label="x", candidates=[CAND_A, CAND_B], recommendation="B")],
        ),
        DraftDeviation(
            kind="clarification",
            title="Clarify scope",
            draft_text="Please confirm the scope.",
            source_document="doc-a",
            locator="paragraph:3",
            quote="scope",
        ),
        Job(
            job_id="j1",
            package_id="p1",
            token_usage=[TokenUsage(deployment="d", input_tokens=1, output_tokens=2)],
        ),
        JobMessage(job_id="j1", package_id="p1"),
        ManufacturerProfile.tbd(),
    ]


def test_samples_cover_every_contract() -> None:
    assert {type(s) for s in samples()} == set(ALL_CONTRACTS)


@pytest.mark.parametrize("model", samples(), ids=lambda m: type(m).__name__)
def test_round_trip(model: ContractModel) -> None:
    again = type(model).model_validate_json(model.model_dump_json())
    assert again == model
    assert json.loads(model.model_dump_json())["schema_version"] == 1


def test_unsupported_schema_version_and_extra_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        JobMessage.model_validate({"schema_version": 2, "job_id": "j", "package_id": "p"})
    with pytest.raises(ValidationError):
        JobMessage.model_validate({"job_id": "j", "package_id": "p", "content": "x"})


def test_status_values_and_colours_are_exact() -> None:
    assert [s.value for s in Status] == [
        "extracted",
        "suggested",
        "profile",
        "vta",
        "vtc",
        "not_specified",
        "conflict",
        "manufacturer_decision",
    ]
    assert set(STATUS_COLOURS) == set(Status)


def _fv(status: Status, **kw: object) -> FieldValue:
    return FieldValue(field_id="a", status=status, **kw)  # type: ignore[arg-type]


def test_extracted_requires_verified_quote_and_location() -> None:
    ok = {"source_document": "d", "quote": "q", "quote_verified": True}
    assert _fv(Status.EXTRACTED, page=1, **ok).page == 1
    assert _fv(Status.EXTRACTED, locator="Sheet1!A1", **ok).locator
    with pytest.raises(ValidationError):
        _fv(Status.EXTRACTED, **ok)  # no location
    with pytest.raises(ValidationError):
        _fv(Status.EXTRACTED, source_document="d", page=1, quote="q")  # unverified
    with pytest.raises(ValidationError):
        _fv(Status.EXTRACTED, page=1, quote="q", quote_verified=True)  # no document


def test_suggested_profile_conflict_provenance() -> None:
    with pytest.raises(ValidationError):
        _fv(Status.SUGGESTED, value="x")
    _fv(Status.SUGGESTED, value="x", catalog_reference=CatalogReference(document="c", page=4))
    with pytest.raises(ValidationError):
        CatalogReference(document="c")
    with pytest.raises(ValidationError):
        _fv(Status.PROFILE, value="x")
    with pytest.raises(ValidationError):
        _fv(Status.PROFILE, value=TBD, profile_reference="manufacturer_profile.vat_no")
    with pytest.raises(ValidationError):
        _fv(Status.CONFLICT, candidates=[CAND_A])
    assert _fv(Status.CONFLICT, candidates=[CAND_A, CAND_B]).status is Status.CONFLICT
    with pytest.raises(ValidationError):
        _fv(Status.VTA, candidates=[CAND_A, CAND_B])


def test_markers_need_no_invented_source() -> None:
    for status in (Status.VTA, Status.VTC, Status.NOT_SPECIFIED, Status.MANUFACTURER_DECISION):
        assert _fv(status).source_document is None


def test_catalog_reference_shows_the_plain_file_name_and_keeps_the_blob_path() -> None:
    ref = CatalogReference(document="6773156c77cf4fc9adc420cee8f2405b/product_catalog.pdf", page=2)
    assert ref.display() == "product_catalog.pdf, page 2"
    assert ref.document.startswith("6773156c77cf4fc9adc420cee8f2405b/")
    assert CatalogReference(document="a/b/c.xlsx", locator="Sheet1!B4").display() == (
        "c.xlsx, Sheet1!B4"
    )
    assert CatalogReference(document="plain.pdf", page=1).display() == "plain.pdf, page 1"


def test_a_not_specified_slot_explains_why_no_catalog_suggestion_was_made() -> None:
    no_basis = _fv(Status.NOT_SPECIFIED, notes="Kept.", rejected_reasons=["no_basis_to_look_up"])
    note = no_basis.no_suggestion_note()
    assert note is not None and note.startswith("No catalog suggestion: ")
    assert "not established in the tender or is awaiting Manufacturer advice" in note
    assert no_basis.display_notes() == f"Kept. {note}"
    assert no_basis.rejection_issue() is None  # nothing was dropped

    dropped = _fv(
        Status.NOT_SPECIFIED,
        rejected_reasons=["no_identifying_claim", "designation_not_bound", "unit_mismatch"],
    )
    assert dropped.no_suggestion_note() == (
        "No catalog suggestion: a catalog entry could not be tied to the line item's "
        "established attributes."
    )  # one sentence per distinct reason; shared extraction codes are not narrated
    assert dropped.rejection_issue() == (
        "Dropped finding(s): no_identifying_claim, designation_not_bound, unit_mismatch"
    )
    assert _fv(Status.NOT_SPECIFIED).display_notes() is None
    assert _fv(Status.NOT_SPECIFIED, rejected_reasons=["unit_mismatch"]).display_notes() is None
    marker = _fv(Status.VTA, notes="M", rejected_reasons=["no_basis_to_look_up"])
    assert marker.display_notes() == "M"  # only a not_specified slot is explained


def test_profile_rejects_bad_days_and_blank_values() -> None:
    data = ManufacturerProfile.tbd().model_dump()
    for bad in (0, -5, "soon"):
        with pytest.raises(ValidationError):
            ManufacturerProfile.model_validate({**data, "standard_quote_validity_days": bad})
    with pytest.raises(ValidationError):
        ManufacturerProfile.model_validate({**data, "legal_name": "  "})
    assert ManufacturerProfile.model_validate({**data, "standard_quote_validity_days": 90})


def test_checked_in_schemas_match_models() -> None:
    assert schema_export.check() == []


def test_schema_drift_is_detected(tmp_path: Path) -> None:
    schema_export.write(tmp_path)
    assert schema_export.check(tmp_path) == []
    (tmp_path / "Job.json").write_text("{}\n")
    (tmp_path / "Extra.json").write_text("{}\n")
    (tmp_path / "JobMessage.json").unlink()
    assert schema_export.check(tmp_path) == ["Extra.json", "Job.json", "JobMessage.json"]
