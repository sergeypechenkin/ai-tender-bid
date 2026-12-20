"""RSP-01 tests: Contractor form answering (fakes and synthetic fixtures only; no live Azure)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from openpyxl import load_workbook

from src.commercial.model import ModelResponse
from src.extraction.fields import ModelOutputError, marker_value
from src.response.answers import DRAFT_HEADING, FormAnswers, Proposal, Proposals, answer_form
from src.response.deviations import (
    docx_row_headers,
    is_deviation_field,
    place_drafts,
    row_segments,
)
from src.shared.config import Settings
from src.shared.profile import parse_profile
from src.shared.schemas import (
    TBD,
    Candidate,
    CatalogReference,
    Conflict,
    DraftDeviation,
    ExpectedType,
    FieldDef,
    FieldSchema,
    FieldValue,
    RejectionReason,
    Section,
    Status,
    SummaryItem,
    TenderSummary,
)
from src.templates.docx_parser import parse_docx_form
from src.templates.xlsx_parser import parse_xlsx_template
from src.writers.docx_writer import write_docx_form
from src.writers.xlsx_writer import write_xlsx

FIX = Path(__file__).parent.parent / "fixtures"
B_DIR, A_DIR = FIX / "package_b_docx_form", FIX / "package_a_xlsx_quote"
SETTINGS = Settings(embedding_dimensions=4)
PROFILE = parse_profile((FIX / "manufacturer_profile.yaml").read_text(encoding="utf-8"))


class FakeModel:
    """Points each open field to what a faithful model would; records every call."""

    def __init__(self, pointers: dict[str, dict[str, Any]] | None = None, raw: str | None = None):
        self.pointers = pointers or {}
        self.raw = raw
        self.payloads: list[dict[str, Any]] = []

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        payload = json.loads(user)
        self.payloads.append(payload)
        if self.raw is not None:
            return ModelResponse(self.raw)
        proposals = [
            Proposal(
                field_id=f["field_id"],
                line_item_key=None,
                summary_id=None,
                value=None,
                unit=None,
                profile_attribute=None,
            ).model_copy(update=self.pointers.get(f["field_id"], {}))
            for f in payload["fields"]
        ]
        return ModelResponse(Proposals(proposals=proposals).model_dump_json(), 10, 5)


def _summary() -> TenderSummary:
    data = json.loads((B_DIR / "expected.json").read_text(encoding="utf-8"))["summary"]
    return TenderSummary.model_validate(data)


def _draft(kind: str = "deviation", n: int = 1, clause: str | None = "4.2") -> DraftDeviation:
    return DraftDeviation(
        kind=kind,  # type: ignore[arg-type]
        title=f"Draft {n}",
        draft_text=f"Propose an alternative for point {n}.",
        clause_reference=clause,
        source_document="tender_conditions_rev1.docx",
        locator=f"paragraph:{n}",
        quote="Warranty period is 24 months from commissioning.",
    )


def _not_specified(schema: FieldSchema) -> list[FieldValue]:
    return [
        FieldValue(field_id=f.field_id, status=Status.NOT_SPECIFIED)
        for f in schema.fields
        if not f.per_line_item
    ]


def _by_id(answers: FormAnswers) -> dict[str, FieldValue]:
    return {v.field_id: v for v in answers.values}


async def _docx_answers(
    model: FakeModel,
    template: bytes,
    drafts: list[DraftDeviation],
    *,
    values: list[FieldValue] | None = None,
    profile: Any = PROFILE,
    summary: TenderSummary | None = None,
) -> tuple[Any, FormAnswers]:
    parse = parse_docx_form(template, "bid")
    answers = await answer_form(
        schema=parse.schema,
        values=values if values is not None else _not_specified(parse.schema),
        summary=summary or _summary(),
        drafts=drafts,
        profile=profile,
        model=model,
        settings=SETTINGS,
        row_headers=docx_row_headers(template, parse.schema),
    )
    return parse, answers


def _id_of(model: FakeModel, label: str) -> str:
    return str(next(i["id"] for i in model.payloads[0]["summary_items"] if i["label"] == label))


async def test_docx_every_item_answered_and_written_in_place() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    material = FieldValue(
        field_id="q_are_material_certificates_to_en_10204_3_1",
        value="Yes",
        status=Status.EXTRACTED,
        source_document="tender_conditions_rev1.docx",
        locator="paragraph:9",
        quote=(
            "Material certificates to EN 10204 3.1 are required for all pressure-retaining parts."
        ),
        quote_verified=True,
    )
    markers = {m.field_id: marker_value((m.field_id, None), m.text) for m in parse.markers}
    values = [
        markers.get(v.field_id, material if v.field_id == material.field_id else v)
        for v in _not_specified(parse.schema)
    ]
    model = FakeModel()
    # First call only reveals the summary ids; the pointers are set from the real payload.
    await _docx_answers(model, template, [], values=values)
    model.pointers = {
        "company_name": {"profile_attribute": "legal_name"},
        "contact_name": {"profile_attribute": "contact_name"},
        "contact_email": {"profile_attribute": "contact_email"},
        "q_does_the_manufacturer_hold_iso_9001": {"profile_attribute": "quality_certifications"},
        "q_can_the_manufacturer_comply_with_the_24_month": {
            "summary_id": _id_of(model, "Warranty"),
            "profile_attribute": "standard_warranty",
            "value": "Yes",
        },
    }
    drafts = [_draft("deviation", 1), _draft("deviation", 2, clause=None)]
    parse, answers = await _docx_answers(model, template, drafts, values=values)
    got = _by_id(answers)

    assert [v.field_id for v in answers.values] == [f.field_id for f in parse.schema.fields]
    assert got["company_name"].status is Status.PROFILE
    assert got["company_name"].value == "Fixture Manufacturer Ltd"
    assert got["contact_email"].profile_reference == "manufacturer_profile.contact_email"
    assert got["q_does_the_manufacturer_hold_iso_9001"].value == "Yes"
    assert got["q_does_the_manufacturer_hold_iso_9001"].status is Status.PROFILE
    assert got["valves_in_scope"].status is Status.NOT_SPECIFIED
    assert got["q_are_spare_parts_for_two_years_of_operation"].status is Status.NOT_SPECIFIED
    assert got["q_are_material_certificates_to_en_10204_3_1"] == material
    assert got["q_is_the_manufacturer_able_to_provide_fire_safe"].status is Status.VTA

    commit = got["q_can_the_manufacturer_comply_with_the_24_month"]
    assert commit.status is Status.MANUFACTURER_DECISION
    assert commit.value is not None and commit.value.startswith(DRAFT_HEADING)
    assert commit.value != "Yes"  # the model's "Yes" is never used
    assert "24 months from commissioning" in commit.value
    assert "standard_warranty = 12 months from delivery" in commit.value
    assert commit.source_document == "sources/tender_conditions_rev1.docx"

    rows = [got["rows_deviations_row_1"], got["rows_deviations_row_2"]]
    assert all(r.status is Status.MANUFACTURER_DECISION for r in rows)
    first = (rows[0].value or "").split("\t")
    assert first[0] == "Draft 1" and first[1] == "4.2"
    assert first[2].startswith("[DRAFT - deviation]")
    assert "tender_conditions_rev1.docx, paragraph:1" in first[3]
    assert (rows[1].value or "").split("\t")[1] == "[not stated]"
    assert not answers.issues

    out = write_docx_form(template, parse, answers.values).content
    original, filled = Document(io.BytesIO(template)), Document(io.BytesIO(out))
    for before, after in zip(original.tables, filled.tables[: len(original.tables)], strict=True):
        assert [len(r.cells) for r in before.rows] == [len(r.cells) for r in after.rows]
        for r_before, r_after in zip(before.rows, after.rows, strict=True):
            for c_before, c_after in zip(r_before.cells, r_after.cells, strict=True):
                assert c_after.text.startswith(c_before.text)  # original text is never replaced
    questionnaire = filled.tables[1]
    assert questionnaire.rows[4].cells[3].text.startswith("VTA")
    assert questionnaire.rows[2].cells[3].text.startswith("DRAFT - Manufacturer decision")
    assert questionnaire.rows[2].cells[1].text == questionnaire.rows[2].cells[2].text == ""
    assert filled.tables[3].rows[1].cells[2].text.startswith("[DRAFT - deviation]")
    assert filled.tables[0].rows[0].cells[1].text == "Fixture Manufacturer Ltd"


async def test_missing_profile_keeps_tbd_as_manufacturer_decision() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    model = FakeModel({"company_name": {"profile_attribute": "legal_name"}})
    _, answers = await _docx_answers(model, template, [], profile=None)
    company = _by_id(answers)["company_name"]
    assert (company.status, company.value) == (Status.MANUFACTURER_DECISION, TBD)


async def test_no_drafts_leaves_rows_undeclared() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    _, answers = await _docx_answers(FakeModel(), template, [])
    rows = [v for v in answers.values if v.field_id.startswith("rows_deviations")]
    assert len(rows) == 2
    assert all(r.status is Status.MANUFACTURER_DECISION and r.value is None for r in rows)
    assert all("No deviation is declared" in (r.notes or "") for r in rows)


async def test_drafts_that_do_not_fit_are_reported() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    drafts = [_draft("deviation", n) for n in (1, 2, 3)]
    _, answers = await _docx_answers(FakeModel(), template, drafts)
    last = _by_id(answers)["rows_deviations_row_2"]
    assert "1 more draft(s) did not fit the form: Draft 3" in (last.notes or "")


async def test_summary_value_must_be_in_its_quote() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    summary = _summary().model_copy(
        update={
            "sdrl_items": [
                SummaryItem(
                    label="Drawings",
                    text="4 weeks after purchase order",
                    source_document="tender_conditions_rev1.docx",
                    locator="paragraph:7",
                    quote="Submission of drawings is required within 4 weeks after purchase order.",
                )
            ]
        }
    )
    probe = FakeModel()
    await _docx_answers(probe, template, [], summary=summary)
    ids = {i["label"]: i["id"] for i in probe.payloads[0]["summary_items"]}
    model = FakeModel(
        {
            # Faithful: the number and unit are in the quote.
            "submission_of_drawings": {"summary_id": ids["Drawings"], "value": "4"},
            # Invented number: not in the quote.
            "delivery_of_goods": {"summary_id": ids["Drawings"], "value": "6", "unit": "weeks"},
            # Yes/No answers are never derived from a summary item (polarity and subject).
            "q_are_spare_parts_for_two_years_of_operation": {
                "summary_id": ids["Drawings"],
                "value": "Yes",
            },
            # Liquidated damages are context only, never an answer value.
            "valves_in_scope": {"summary_id": ids["Liquidated damages"], "value": "10%"},
            # A rejected package value is not replaced by the Manufacturer's standard.
            "inspection_and_testing": {
                "summary_id": ids["Liquidated damages"],
                "profile_attribute": "standard_warranty",
            },
            "contact_name": {"profile_attribute": "not_a_profile_field"},
        }
    )
    _, answers = await _docx_answers(model, template, [], summary=summary)
    got = _by_id(answers)
    ok = got["submission_of_drawings"]
    assert (ok.status, ok.value, ok.unit) == (Status.EXTRACTED, "4", "weeks")
    assert ok.quote_verified and ok.locator == "paragraph:7"
    for rejected in (
        "delivery_of_goods",
        "q_are_spare_parts_for_two_years_of_operation",
        "valves_in_scope",
        "inspection_and_testing",
        "contact_name",
    ):
        assert got[rejected].status is Status.NOT_SPECIFIED
    assert [i.code for i in answers.issues] == ["proposal_rejected"]
    assert answers.token_usage[0].prompt_version == "1"


async def test_profile_and_suggestions_never_override_package_values() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    extracted = FieldValue(
        field_id="company_name",
        value="Name from tender",
        status=Status.EXTRACTED,
        source_document="d.docx",
        locator="paragraph:1",
        quote="Name from tender",
        quote_verified=True,
    )
    values = [extracted] + [v for v in _not_specified(parse.schema) if v.field_id != "company_name"]
    ref = CatalogReference(document="catalog.pdf", page=2)
    suggestions = [
        FieldValue(
            field_id="contact_name",
            value="Catalog name",
            status=Status.SUGGESTED,
            catalog_reference=ref,
        ),
        FieldValue(
            field_id="q_can_the_manufacturer_comply_with_the_24_month",
            value="Yes",
            status=Status.SUGGESTED,
            catalog_reference=ref,
        ),
    ]
    order = {f.field_id: n for n, f in enumerate(parse.schema.fields)}
    values.sort(key=lambda v: order[v.field_id])
    model = FakeModel({"company_name": {"profile_attribute": "legal_name"}})
    answers = await answer_form(
        schema=parse.schema,
        values=values,
        summary=_summary(),
        drafts=[],
        profile=PROFILE,
        model=model,
        settings=SETTINGS,
        suggestions=suggestions,
    )
    got = _by_id(answers)
    assert got["company_name"] == extracted
    # A catalog suggestion never fills a field about the Manufacturer's own details.
    assert got["contact_name"].status is Status.NOT_SPECIFIED
    # A commitment is never answered from a catalog suggestion.
    assert (
        got["q_can_the_manufacturer_comply_with_the_24_month"].status
        is Status.MANUFACTURER_DECISION
    )
    assert "company_name" not in {f["field_id"] for f in model.payloads[0]["fields"]}


async def test_summary_conflict_is_reported_with_all_candidates() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    model = FakeModel({"delivery_of_goods": {"summary_id": "C1"}})
    _, answers = await _docx_answers(model, template, [])
    delivery = _by_id(answers)["delivery_of_goods"]
    assert delivery.status is Status.CONFLICT and delivery.value is None
    assert [c.value for c in delivery.candidates] == ["30", "34"]
    assert "Recommendation only" in (delivery.notes or "")


async def test_invalid_model_output_raises() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    with pytest.raises(ModelOutputError):
        await _docx_answers(FakeModel(raw="{not json"), template, [])


async def test_unknown_or_duplicate_values_are_refused() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    unknown = [FieldValue(field_id="nope", status=Status.NOT_SPECIFIED)]
    with pytest.raises(ValueError, match="unknown field"):
        await _docx_answers(FakeModel(), template, [], values=unknown)
    twice = [FieldValue(field_id="company_name", status=Status.NOT_SPECIFIED)] * 2
    with pytest.raises(ValueError, match="duplicate"):
        await _docx_answers(FakeModel(), template, [], values=twice)
    assert parse.schema.fields


async def test_a_profile_or_suggestion_answer_keeps_the_dropped_finding_reason_codes() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    codes = {
        "company_name": [RejectionReason.NO_IDENTIFYING_CLAIM],
        "valves_in_scope": [RejectionReason.QUOTE_NOT_IN_SOURCE, RejectionReason.CATALOG_CONFLICT],
    }
    values = [
        v.model_copy(update={"rejected_reasons": codes.get(v.field_id, [])})
        for v in _not_specified(parse.schema)
    ]
    # A suggestion carries the catalog codes itself; only the tender's extra code is added.
    suggestion = FieldValue(
        field_id="valves_in_scope",
        value="Catalog name",
        status=Status.SUGGESTED,
        catalog_reference=CatalogReference(document="catalog.pdf", page=2),
        rejected_reasons=[RejectionReason.CATALOG_CONFLICT],
    )
    answers = await answer_form(
        schema=parse.schema,
        values=values,
        summary=_summary(),
        drafts=[],
        profile=PROFILE,
        model=FakeModel({"company_name": {"profile_attribute": "legal_name"}}),
        settings=SETTINGS,
        suggestions=[suggestion],
    )
    got = _by_id(answers)
    assert got["company_name"].status is Status.PROFILE
    assert got["company_name"].rejected_reasons == codes["company_name"]
    assert got["valves_in_scope"].status is Status.SUGGESTED
    assert sorted(got["valves_in_scope"].rejected_reasons) == sorted(codes["valves_in_scope"])


async def test_xlsx_quote_every_slot_answered_and_written() -> None:
    template = (A_DIR / "template" / "quote_template.xlsx").read_bytes()
    parsed = parse_xlsx_template(template, "quote")
    model = FakeModel(
        {
            "manufacturer_name": {"profile_attribute": "legal_name"},
            "payment_terms": {"profile_attribute": "standard_payment_terms"},
            "quote_validity": {"profile_attribute": "standard_quote_validity_days"},
            "bank_details": {"profile_attribute": "bank_details"},
        }
    )
    answers = await answer_form(
        schema=parsed.schema,
        values=[],
        summary=TenderSummary(),
        drafts=[],
        profile=PROFILE,
        model=model,
        settings=SETTINGS,
    )
    slots = sum(
        len(parsed.schema.line_items) if f.per_line_item else 1 for f in parsed.schema.fields
    )
    assert len(answers.values) == slots
    got = {(v.field_id, v.line_item_key): v for v in answers.values}
    assert got[("bank_details", None)].status is Status.MANUFACTURER_DECISION
    assert got[("bank_details", None)].value == TBD
    assert got[("quote_validity", None)].value == "60"
    assert got[("set_pressure", "PSV-101")].status is Status.NOT_SPECIFIED
    assert all(f["field_id"] != "set_pressure" for f in model.payloads[0]["fields"])

    out = write_xlsx(template, parsed, answers.values)
    sheet = load_workbook(io.BytesIO(out.content))["Quote"]
    assert sheet["B5"].value == "Fixture Manufacturer Ltd"
    assert sheet["B12"].value == TBD
    assert "Sources & Issues" in load_workbook(io.BytesIO(out.content)).sheetnames


async def test_single_deviation_field_collects_unplaced_drafts() -> None:
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    schema = parse.schema.model_copy(
        update={"fields": [f for f in parse.schema.fields if not f.field_id.startswith("rows_")]}
    )
    single = parse.schema.fields[0].model_copy(
        update={
            "field_id": "deviations",
            "label": "List any deviations",
            "location": "table1/row1/col2",
        }
    )
    schema = schema.model_copy(update={"fields": [*schema.fields, single]})
    answers = await answer_form(
        schema=schema,
        values=[],
        summary=TenderSummary(),
        drafts=[_draft("deviation", 1), _draft("deviation", 2)],
        profile=PROFILE,
        model=FakeModel(),
        settings=SETTINGS,
    )
    value = _by_id(answers)["deviations"]
    assert value.status is Status.MANUFACTURER_DECISION
    assert (value.value or "").count("[DRAFT - ") == 2
    assert "tender_conditions_rev1.docx, paragraph:1" in (value.value or "")


def _choice(fid: str, label: str, location: str = "table2/row2/col2:3") -> FieldDef:
    return FieldDef(field_id=fid, label=label, location=location, expected_type=ExpectedType.CHOICE)


async def _answer(
    fields: list[FieldDef],
    model: FakeModel,
    *,
    values: list[FieldValue] | None = None,
    suggestions: list[FieldValue] | None = None,
    summary: TenderSummary | None = None,
    profile: Any = PROFILE,
    sections: list[Section] | None = None,
) -> dict[str, FieldValue]:
    schema = FieldSchema(
        template_file_id="t", template_hash="h", fields=fields, sections=sections or []
    )
    answers = await answer_form(
        schema=schema,
        values=values or [],
        summary=summary or TenderSummary(),
        drafts=[],
        profile=profile,
        model=model,
        settings=SETTINGS,
        suggestions=suggestions or [],
    )
    return _by_id(answers)


async def test_certification_yes_needs_the_complete_requirement_in_the_profile() -> None:
    cert = {"profile_attribute": "quality_certifications"}
    labels = {
        "ok": "Does the Manufacturer hold ISO 9001 certification?",
        "subtype": "Does the Manufacturer hold EN 10204 3.2 certificates?",
        "second": "Does the Manufacturer hold ISO 9001 and API 6D certification?",
        "suspended": "Has the Manufacturer's ISO 9001 certification been suspended?",
        "expiry": "Does the Manufacturer's ISO 9001 certificate expire this year?",
    }
    profile = PROFILE.model_copy(
        update={"quality_certifications": ["ISO 9001:2015", "EN 10204 3.1"]}
    )
    got = await _answer(
        [_choice(k, v) for k, v in labels.items()],
        FakeModel({k: cert for k in labels}),
        profile=profile,
    )
    assert (got["ok"].status, got["ok"].value) == (Status.PROFILE, "Yes")
    for k in ("subtype", "second", "suspended", "expiry"):
        assert got[k].status is Status.NOT_SPECIFIED


async def test_offered_fields_are_decisions_never_tender_requirements() -> None:
    summary = _summary()
    probe = FakeModel()
    field = FieldDef(field_id="pay", label="Payment terms offered", location="Quote!B8")
    await _answer([field], probe, summary=summary)
    ids = {i["label"]: i["id"] for i in probe.payloads[0]["summary_items"]}
    got = await _answer(
        [field],
        FakeModel({"pay": {"summary_id": ids["Tender validity"], "value": "60 days"}}),
        summary=summary,
    )
    assert got["pay"].status is Status.MANUFACTURER_DECISION
    assert got["pay"].value is None  # XLSX: the draft stays in the notes
    assert DRAFT_HEADING in (got["pay"].notes or "")


async def test_conflict_is_not_hidden_by_a_suggestion_or_the_profile() -> None:
    ref = CatalogReference(document="catalog.pdf", page=2)
    suggestion = FieldValue(
        field_id="delivery_of_goods", value="20", status=Status.SUGGESTED, catalog_reference=ref
    )
    template = (B_DIR / "template" / "bid_form.docx").read_bytes()
    parse = parse_docx_form(template, "bid")
    answers = await answer_form(
        schema=parse.schema,
        values=_not_specified(parse.schema),
        summary=_summary(),
        drafts=[],
        profile=PROFILE,
        model=FakeModel(
            {"delivery_of_goods": {"summary_id": "C1", "profile_attribute": "standard_warranty"}}
        ),
        settings=SETTINGS,
        suggestions=[suggestion],
    )
    delivery = _by_id(answers)["delivery_of_goods"]
    assert delivery.status is Status.CONFLICT
    assert [c.value for c in delivery.candidates] == ["30", "34"]


async def test_conflicting_summary_item_resolves_to_its_conflict() -> None:
    summary = _summary()
    item = summary.tc_highlights[0]
    candidates = [
        Candidate(
            value="24 months", source_document=item.source_document, locator="p1", quote=item.quote
        ),
        Candidate(value="12 months", source_document="other.docx", locator="p2", quote="x y z w"),
    ]
    summary = summary.model_copy(
        update={"conflicts": [Conflict(label="Warranty", candidates=candidates)]}
    )
    probe = FakeModel()
    field = FieldDef(field_id="w", label="Warranty period", location="Quote!B11")
    await _answer([field], probe, summary=summary)
    sid = next(i["id"] for i in probe.payloads[0]["summary_items"] if i["label"] == item.label)
    got = await _answer([field], FakeModel({"w": {"summary_id": sid}}), summary=summary)
    assert got["w"].status is Status.CONFLICT and len(got["w"].candidates) == 2


async def test_catalog_suggestion_is_used_when_nothing_else_applies() -> None:
    ref = CatalogReference(document="catalog.pdf", page=2)
    sug = FieldValue(field_id="f", value="1", status=Status.SUGGESTED, catalog_reference=ref)
    got = await _answer(
        [FieldDef(field_id="f", label="Orifice", location="Quote!B3")],
        FakeModel(),
        suggestions=[sug],
    )
    assert got["f"] == sug


async def test_verified_requirement_stays_in_the_draft_without_a_summary_match() -> None:
    existing = FieldValue(
        field_id="c",
        status=Status.MANUFACTURER_DECISION,
        source_document="tender.docx",
        locator="paragraph:8",
        quote="Warranty period is 24 months from commissioning.",
        quote_verified=True,
    )
    field = _choice("c", "Can the Manufacturer comply with the 24-month warranty?")
    got = await _answer([field], FakeModel(), values=[existing])
    assert 'Tender requirement: "Warranty period is 24 months from commissioning."' in (
        got["c"].notes or ""
    )
    assert got["c"].quote == existing.quote and got["c"].quote_verified


async def test_commitment_choice_draft_goes_to_comments_only_for_docx() -> None:
    question = "Can the Manufacturer comply with the warranty requirement?"
    docx = _choice("d", question, "table2/row3/col2:3")
    xlsx = _choice("x", question, "Quote!B30")
    got = await _answer([docx, xlsx], FakeModel())
    assert (got["d"].value or "").startswith(DRAFT_HEADING)
    assert got["x"].value is None and DRAFT_HEADING in (got["x"].notes or "")


async def test_marker_stays_and_carries_the_catalog_suggestion() -> None:
    marker = marker_value(("f", None), "VTA")
    ref = CatalogReference(document="catalog.pdf", page=3)
    sug = FieldValue(field_id="f", value="SV-100", status=Status.SUGGESTED, catalog_reference=ref)
    field = FieldDef(field_id="f", label="Model", location="Quote!B3")
    got = await _answer([field], FakeModel(), values=[marker], suggestions=[sug])
    assert got["f"].status is Status.VTA and got["f"].value is None
    assert got["f"].catalog_reference == ref
    assert "SV-100" in (got["f"].notes or "") and "catalog.pdf" in (got["f"].notes or "")


ISO_FIELD = FieldDef(field_id="iso", label="ISO 9001 certificate", location="Quote!B23")
ISO_SUGGESTION = FieldValue(
    field_id="iso",
    value="ISO 9001:2015",
    status=Status.SUGGESTED,
    catalog_reference=CatalogReference(document="catalog.pdf", page=2),
)
ISO_POINTER = FakeModel({"iso": {"profile_attribute": "quality_certifications"}})


async def test_profile_value_wins_over_a_catalog_suggestion() -> None:
    both = await _answer([ISO_FIELD], ISO_POINTER, suggestions=[ISO_SUGGESTION])
    assert both["iso"].status is Status.PROFILE and both["iso"].value == "ISO 9001:2015"
    assert both["iso"].catalog_reference is None and both["iso"].profile_reference

    only_suggestion = await _answer(
        [ISO_FIELD],
        FakeModel(),  # the model points to no profile attribute
        suggestions=[ISO_SUGGESTION],
    )
    assert only_suggestion["iso"] == ISO_SUGGESTION


async def test_a_tbd_profile_value_is_no_value_so_the_suggestion_stands() -> None:
    tbd = PROFILE.model_copy(update={"quality_certifications": [TBD]})
    got = await _answer([ISO_FIELD], ISO_POINTER, suggestions=[ISO_SUGGESTION], profile=tbd)
    assert got["iso"] == ISO_SUGGESTION
    none = await _answer([ISO_FIELD], ISO_POINTER, profile=tbd)
    assert (none["iso"].status, none["iso"].value) == (Status.MANUFACTURER_DECISION, TBD)


async def test_a_marker_is_kept_with_the_suggestion_beside_it_despite_a_profile_value() -> None:
    marker = marker_value(("iso", None), "VTC")
    got = await _answer([ISO_FIELD], ISO_POINTER, values=[marker], suggestions=[ISO_SUGGESTION])
    assert got["iso"].status is Status.VTC and got["iso"].value is None
    assert got["iso"].catalog_reference == ISO_SUGGESTION.catalog_reference
    assert "ISO 9001:2015" in (got["iso"].notes or "")


def _item(label: str, quote: str, n: int) -> SummaryItem:
    return SummaryItem(
        label=label,
        text=quote,
        source_document="tender_conditions_rev1.docx",
        locator=f"paragraph:{n}",
        quote=quote,
    )


async def test_answers_need_the_right_party_and_not_the_forms_own_prompt() -> None:
    summary = TenderSummary(
        sdrl_items=[
            _item("Contractor contact", "Contractor contact: Jane Doe, jane@example.invalid", 1),
            _item("Delivery", "Delivery is required within 12 weeks after purchase order.", 2),
            _item("Form prompt", "Please state the delivery period for each item.", 3),
        ]
    )
    fields = [
        FieldDef(field_id="mf_contact", label="Contact person", location="Quote!B2"),
        FieldDef(field_id="mf_email", label="Contact email", location="Quote!B3"),
        FieldDef(
            field_id="mf_sign", label="Signature of authorised representative", location="Quote!B4"
        ),
        FieldDef(field_id="mf_name", label="Company name", location="Quote!B5"),
        FieldDef(field_id="mf_wrong_attr", label="Company name (legal)", location="Quote!B6"),
        FieldDef(field_id="delivery", label="Delivery time", location="Quote!B7"),
        FieldDef(field_id="prompt", label="Delivery period", location="Quote!B8"),
        FieldDef(field_id="cx_contact", label="Contractor contact person", location="Quote!B9"),
    ]
    probe = FakeModel()
    await _answer(fields, probe, summary=summary)
    ids = {i["label"]: i["id"] for i in probe.payloads[0]["summary_items"]}
    pointers = {
        # The Contractor's contact must not become the Manufacturer's.
        "mf_contact": {"summary_id": ids["Contractor contact"], "value": "Jane Doe"},
        "mf_email": {"summary_id": ids["Contractor contact"], "value": "jane@example.invalid"},
        "mf_sign": {"summary_id": ids["Contractor contact"], "value": "Jane Doe"},
        "mf_name": {"profile_attribute": "legal_name"},
        "mf_wrong_attr": {"profile_attribute": "standard_warranty"},
        "delivery": {"summary_id": ids["Delivery"], "value": "12", "unit": "weeks"},
        "prompt": {"summary_id": ids["Form prompt"], "value": "Please state the delivery period"},
        "cx_contact": {"summary_id": ids["Contractor contact"], "value": "Jane Doe"},
    }
    got = await _answer(fields, FakeModel(pointers), summary=summary)

    for key in ("mf_contact", "mf_email"):
        assert got[key].status is Status.NOT_SPECIFIED and got[key].value is None
        assert got[key].rejected_reasons == [RejectionReason.WRONG_PARTY]
    assert got["mf_sign"].status is Status.MANUFACTURER_DECISION and got["mf_sign"].value is None
    assert got["mf_sign"].rejected_reasons == []  # decided before any proposal is considered
    assert (got["mf_name"].status, got["mf_name"].value) == (
        Status.PROFILE,
        "Fixture Manufacturer Ltd",
    )
    assert got["mf_wrong_attr"].status is Status.NOT_SPECIFIED
    assert got["mf_wrong_attr"].rejected_reasons == [RejectionReason.WRONG_PARTY]
    # A genuine answer from a legitimate source, and a Contractor-side field, stay available.
    assert (got["delivery"].status, got["delivery"].value) == (Status.EXTRACTED, "12")
    assert got["delivery"].quote_verified and got["delivery"].locator == "paragraph:2"
    assert (got["cx_contact"].status, got["cx_contact"].value) == (Status.EXTRACTED, "Jane Doe")
    # The form's own prompt is not an answer.
    assert got["prompt"].status is Status.NOT_SPECIFIED
    assert got["prompt"].rejected_reasons == [RejectionReason.PROMPT_AS_ANSWER]


async def test_signatures_fax_and_unclear_ownership_are_never_filled_automatically() -> None:
    summary = TenderSummary(
        sdrl_items=[_item("Contact", "Contractor contact: Jane Doe", 1)],
    )
    fields = [
        FieldDef(field_id="sign", label="Authorised signature", location="Q!B1"),
        FieldDef(field_id="sign_vta", label="Signature of bidder", location="Q!B2"),
        FieldDef(field_id="fax", label="Fax number", location="Q!B3"),
        FieldDef(field_id="legal", label="Company name (legal)", location="Q!B4"),
        FieldDef(field_id="trading", label="Trading name", location="Q!B5"),
        FieldDef(field_id="both", label="Company name (Supplier or Contractor)", location="Q!B6"),
        FieldDef(field_id="person", label="Contact person", location="Q!B7", section_id="cx"),
    ]
    pointers = {
        "sign": {"profile_attribute": "legal_name"},
        "fax": {"profile_attribute": "contact_phone"},
        "legal": {"profile_attribute": "trading_name"},
        "trading": {"profile_attribute": "trading_name"},
        "both": {"profile_attribute": "legal_name"},
    }
    marker = marker_value(("sign_vta", None), "VTA")
    got = await _answer(
        fields,
        FakeModel(pointers),
        values=[marker],
        summary=summary,
        sections=[Section(section_id="cx", title="Contractor details")],
    )
    assert got["sign"].status is Status.MANUFACTURER_DECISION and got["sign"].value is None
    assert got["sign_vta"].status is Status.VTA and got["sign_vta"].value is None
    assert got["fax"].status is Status.NOT_SPECIFIED
    assert got["legal"].status is Status.NOT_SPECIFIED
    assert (got["trading"].status, got["trading"].value) == (Status.PROFILE, "Fixture Valves")
    assert got["both"].status is Status.NOT_SPECIFIED
    # Under a Contractor heading the plain contact row is not the Manufacturer's to fill.
    assert got["person"].status is not Status.PROFILE


async def test_a_contractor_owned_contact_never_takes_profile_or_catalog_data() -> None:
    summary = TenderSummary(sdrl_items=[_item("Contact", "Contractor contact: Jane Doe", 1)])
    fields = [
        FieldDef(field_id="own", label="Contact person", location="Q!B1", section_id="cx"),
        FieldDef(field_id="plain", label="Customer contact person", location="Q!B2"),
        FieldDef(field_id="evidence", label="Customer contact person", location="Q!B3"),
        FieldDef(field_id="marked", label="Customer contact person", location="Q!B4"),
    ]
    probe = FakeModel()
    await _answer(fields, probe, summary=summary)
    contact = next(i["id"] for i in probe.payloads[0]["summary_items"] if i["label"] == "Contact")
    pointers = {
        "own": {"profile_attribute": "contact_name"},
        "plain": {"profile_attribute": "contact_name"},
        "evidence": {"summary_id": contact, "value": "Jane Doe"},
    }
    suggestions = [
        FieldValue(
            field_id=fid,
            value="Catalog name",
            status=Status.SUGGESTED,
            catalog_reference=CatalogReference(document="catalog.pdf", page=1),
        )
        for fid in ("own", "plain", "evidence", "marked")
    ]
    got = await _answer(
        fields,
        FakeModel(pointers),
        values=[marker_value(("marked", None), "VTC")],
        suggestions=suggestions,
        summary=summary,
        sections=[Section(section_id="cx", title="Contractor details")],
    )
    for key in ("own", "plain"):
        assert got[key].status is Status.NOT_SPECIFIED and got[key].value is None
        assert got[key].rejected_reasons == [RejectionReason.WRONG_PARTY]
    # The Contractor's own contact stays available as evidence; a marker takes no suggestion.
    assert (got["evidence"].status, got["evidence"].value) == (Status.EXTRACTED, "Jane Doe")
    assert got["marked"].status is Status.VTC and got["marked"].catalog_reference is None


async def test_contractor_contact_rejects_a_manufacturer_summary_value() -> None:
    summary = TenderSummary(sdrl_items=[_item("Contact", "Supplier contact: Person A", 1)])
    fields = [FieldDef(field_id="contact", label="Contractor contact person", location="Q!B1")]
    probe = FakeModel()
    await _answer(fields, probe, summary=summary)
    sid = _id_of(probe, "Contact")
    got = await _answer(
        fields, FakeModel({"contact": {"summary_id": sid, "value": "Person A"}}), summary=summary
    )
    assert got["contact"].status is Status.NOT_SPECIFIED
    assert got["contact"].rejected_reasons == [RejectionReason.WRONG_PARTY]


async def test_a_known_conflict_about_the_manufacturers_details_is_never_replaced() -> None:
    quote = "Supplier e-mail: a@example.invalid or b@example.invalid"
    item = _item("Contact", quote, 1)
    candidates = [
        Candidate(
            value="a@example.invalid",
            source_document=item.source_document,
            locator="paragraph:1",
            quote=quote,
        ),
        Candidate(
            value="b@example.invalid",
            source_document="other.docx",
            locator="p2",
            quote="Supplier e-mail: b@example.invalid",
        ),
    ]
    summary = TenderSummary(
        sdrl_items=[item], conflicts=[Conflict(label="Contact", candidates=candidates)]
    )
    fields = [
        FieldDef(field_id="mail", label="Contact email", location="Q!B1"),
        FieldDef(field_id="sig", label="Supplier signature", location="Q!B2"),
    ]
    probe = FakeModel()
    await _answer(fields, probe, summary=summary)
    sid = _id_of(probe, "Contact")
    pointers = {"mail": {"summary_id": sid, "profile_attribute": "contact_email"}}
    conflict = FieldValue(field_id="sig", status=Status.CONFLICT, candidates=candidates)
    got = await _answer(fields, FakeModel(pointers), summary=summary, values=[conflict])
    assert got["mail"].status is Status.CONFLICT and len(got["mail"].candidates) == 2
    assert got["mail"].value is None
    # A conflict already recorded for a signature stays reported, not replaced by a decision.
    assert got["sig"].status is Status.CONFLICT


async def test_bank_subfields_and_bare_labels_follow_the_party_policy() -> None:
    fields = [
        FieldDef(field_id="bank", label="Bank details", location="Q!B1"),
        FieldDef(field_id="iban", label="IBAN", location="Q!B2"),
        FieldDef(field_id="bank_addr", label="Bank address", location="Q!B3"),
        FieldDef(field_id="name", label="Name", location="Q!B4", section_id="sup"),
        FieldDef(field_id="cx_name", label="Name", location="Q!B5", section_id="cx"),
    ]
    pointers = {
        "bank": {"profile_attribute": "bank_details"},
        "iban": {"profile_attribute": "bank_details"},
        "bank_addr": {"profile_attribute": "registered_address"},
        "name": {"profile_attribute": "legal_name"},
        "cx_name": {"profile_attribute": "legal_name"},
    }
    got = await _answer(
        fields,
        FakeModel(pointers),
        sections=[
            Section(section_id="sup", title="Supplier details"),
            Section(section_id="cx", title="Contractor details"),
        ],
    )
    assert got["bank"].status is Status.MANUFACTURER_DECISION  # the whole block, as before
    assert got["bank"].rejected_reasons == []
    for key in ("iban", "bank_addr", "cx_name"):
        assert got[key].status is Status.NOT_SPECIFIED, key
        assert got[key].rejected_reasons == [RejectionReason.WRONG_PARTY], key
    assert got["name"].status is Status.PROFILE


async def test_a_signature_is_resolved_before_deviation_drafts_are_placed() -> None:
    fields = [
        FieldDef(field_id="sig", label="Signature for deviations", location="Q!B1"),
        FieldDef(field_id="sig_vta", label="Signature for exceptions", location="Q!B2"),
        FieldDef(field_id="dev", label="Deviations", location="Q!B3"),
    ]
    schema = FieldSchema(template_file_id="t", template_hash="h", fields=fields)
    answers = await answer_form(
        schema=schema,
        values=[marker_value(("sig_vta", None), "VTA")],
        summary=TenderSummary(),
        drafts=[_draft("deviation", 1)],
        profile=PROFILE,
        model=FakeModel(),
        settings=SETTINGS,
    )
    got = _by_id(answers)
    for key in ("sig", "sig_vta"):
        assert got[key].value is None
        assert not (got[key].notes or "").count("DRAFT")
    assert got["sig"].status is Status.MANUFACTURER_DECISION
    assert got["sig_vta"].status is Status.VTA
    assert got["dev"].value is not None and "[DRAFT" in got["dev"].value


def test_deviation_columns_are_recognised_by_header_words() -> None:
    draft = _draft("deviation", 1)
    row = row_segments(draft, 4, ["Deviation No.", "Clause", "Description", "Reason"])
    assert row is not None
    assert row[0] == "Draft 1" and row[1] == "4.2"
    assert row[2].startswith("[DRAFT - deviation]") and "paragraph:1" in row[3]


def test_deviation_row_needs_identified_columns() -> None:
    draft = _draft("deviation", 1)
    assert row_segments(draft, 4, None) is None
    assert row_segments(draft, 3, ["Item", "Clause", "Reference"]) is None
    # Only a justification column: the draft and its basis share that cell, clause stays put.
    only_basis = row_segments(draft, 3, ["Item", "Justification", "Clause"])
    assert only_basis is not None
    assert only_basis[2] == "4.2" and "[DRAFT" in only_basis[1] and "Quote:" in only_basis[1]
    remarks = row_segments(draft, 3, ["Item", "Clause", "Remarks"])
    assert remarks is not None and "Quote:" in remarks[2] and "[DRAFT" in remarks[2]


def test_drafts_only_go_to_rows_of_their_own_kind() -> None:
    rows = [
        FieldDef(
            field_id=f"{kind}_{n}", label=f"{label} row {n}", location=f"table{t}/row{n}/col1:2"
        )
        for t, (kind, label) in enumerate([("dev", "Deviations"), ("clar", "Clarifications")], 1)
        for n in (1, 2)
    ]
    headers = {f.field_id: ["Item", "Deviation"] for f in rows}
    drafts = [_draft("deviation", n) for n in (1, 2, 3)] + [_draft("clarification", 4)]
    placement = place_drafts(rows, drafts, headers)
    assert [d.title for d in placement.unplaced] == ["Draft 3"]
    assert (placement.values["clar_1"].value or "").startswith("Draft 4")
    assert placement.values["clar_2"].value is None
    assert "Draft 3" in (placement.values["clar_2"].notes or "")


def test_only_text_fields_asking_for_deviations_accept_drafts() -> None:
    def fd(label: str, kind: ExpectedType = ExpectedType.TEXT) -> FieldDef:
        return FieldDef(field_id="x", label=label, location="Quote!B1", expected_type=kind)

    assert is_deviation_field(fd("Deviations and alternatives"))
    assert not is_deviation_field(fd("Clarification due date", ExpectedType.DATE))
    assert not is_deviation_field(fd("Contact person for clarifications"))
    assert not is_deviation_field(fd("Any deviations?", ExpectedType.CHOICE))


def test_deviation_row_with_merged_cells_gets_one_segment_per_distinct_cell() -> None:
    from docx import Document

    doc = Document()
    doc.add_paragraph("Deviations")
    t = doc.add_table(rows=2, cols=4)
    for i, h in enumerate(("Item", "Clause", "Deviation", "Justification")):
        t.cell(0, i).text = h
    t.cell(1, 2).merge(t.cell(1, 3))
    buf = io.BytesIO()
    doc.save(buf)
    template = buf.getvalue()

    parse = parse_docx_form(template, "bid")
    headers = docx_row_headers(template, parse.schema)
    placement = place_drafts(parse.schema.fields, [_draft("deviation", 1)], headers)
    result = write_docx_form(template, parse, list(placement.values.values()))

    fid = parse.schema.fields[0].field_id
    assert result.written == [fid] and not result.withheld
    row = Document(io.BytesIO(result.content)).tables[0].rows[1].cells
    assert [c.text for c in row[:2]] == ["Draft 1", "4.2"]
    assert row[2].text.startswith("[DRAFT - deviation]") and "Quote:" in row[2].text
    assert row[2]._tc is row[3]._tc


def _place(build: Any) -> tuple[Any, Any, Any]:
    doc = Document()
    build(doc)
    buf = io.BytesIO()
    doc.save(buf)
    template = buf.getvalue()
    parse = parse_docx_form(template, "bid")
    headers = docx_row_headers(template, parse.schema)
    placement = place_drafts(parse.schema.fields, [_draft("deviation", 1)], headers)
    result = write_docx_form(template, parse, list(placement.values.values()))
    return parse, placement, Document(io.BytesIO(result.content)).tables[0]


def test_clause_and_deviation_merged_into_one_cell_still_get_the_draft() -> None:
    def build(doc: Any) -> None:
        doc.add_paragraph("Deviations")
        t = doc.add_table(rows=2, cols=3)
        for i, h in enumerate(("Item", "Clause", "Deviation")):
            t.cell(0, i).text = h
        t.cell(1, 1).merge(t.cell(1, 2))

    _, placement, table = _place(build)
    assert not placement.unplaced
    row = table.rows[1].cells
    assert row[0].text == "Draft 1"
    assert row[1].text.startswith("4.2; [DRAFT - deviation]") and row[1]._tc is row[2]._tc


def test_prefilled_item_number_is_kept_and_drafts_go_to_the_other_cells() -> None:
    def build(doc: Any) -> None:
        doc.add_paragraph("Deviations")
        t = doc.add_table(rows=2, cols=4)
        for i, h in enumerate(("No.", "Clause", "Deviation", "Justification")):
            t.cell(0, i).text = h
        t.cell(1, 0).text = "1"

    parse, placement, table = _place(build)
    assert [f.location for f in parse.schema.fields] == ["table1/row2/col2:4"]
    assert not placement.unplaced
    row = table.rows[1].cells
    assert row[0].text == "1" and row[1].text == "4.2"
    assert row[2].text.startswith("[DRAFT - deviation]") and "Quote:" in row[3].text


def test_alternative_price_column_is_never_a_draft_target() -> None:
    def build(doc: Any) -> None:
        doc.add_paragraph("Prices")
        t = doc.add_table(rows=2, cols=3)
        for i, h in enumerate(("Item", "Alternative", "Price")):
            t.cell(0, i).text = h

    parse, placement, _ = _place(build)
    assert len(parse.schema.fields) == 3
    assert not any(is_deviation_field(f) for f in parse.schema.fields)
    assert all(v.value is None for v in placement.values.values())
    assert [d.title for d in placement.unplaced] == ["Draft 1"]
