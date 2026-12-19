import io
from collections.abc import Callable
from pathlib import Path

import pytest
from docx import Document
from docx.document import Document as DocxDocument

from src.shared.schemas import ExpectedType
from src.templates.docx_parser import (
    DocxFormError,
    DocxFormParse,
    parse_docx_form,
    resolve_location,
)

FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "package_b_docx_form" / "template" / "bid_form.docx"
)


@pytest.fixture(scope="module")
def parsed() -> DocxFormParse:
    return parse_docx_form(FIXTURE, "tpl-1")


def test_fixture_locations_match_expected_convention(parsed: DocxFormParse) -> None:
    by_label = {f.label: f for f in parsed.schema.fields}
    assert by_label["Company name"].location == "table1/row1/col2"
    assert by_label["Valves in scope"].location == "table1/row4/col2"
    q = by_label["Is the Manufacturer able to provide fire-safe certified valves?"]
    assert q.location == "table2/row5/col2:3"
    assert q.expected_type == ExpectedType.CHOICE
    drawings = by_label["Submission of drawings"]
    assert drawings.location == "table3/row2/col2"
    assert drawings.expected_type == ExpectedType.NUMBER
    assert drawings.unit_hint == "weeks"
    deviations = [f for f in parsed.schema.fields if f.location.startswith("table4/")]
    assert [f.location for f in deviations] == ["table4/row2/col1:4", "table4/row3/col1:4"]


def test_every_question_and_row_is_addressable(parsed: DocxFormParse) -> None:
    doc = Document(str(FIXTURE))
    fields = parsed.schema.fields
    assert len(fields) == 4 + 5 + 3 + 2
    assert len({f.field_id for f in fields}) == len(fields)
    for f in fields:
        assert resolve_location(doc, f.location)


def test_sections_and_markers(parsed: DocxFormParse) -> None:
    titles = [s.title for s in parsed.schema.sections]
    assert titles[1:] == ["Questionnaire", "Delivery schedule", "Deviations"]
    assert [(m.text, m.location) for m in parsed.markers] == [("VTA", "table2/row5/col4")]


def test_parse_is_read_only_and_hashes_bytes(parsed: DocxFormParse) -> None:
    import hashlib

    assert parsed.schema.template_hash == hashlib.sha256(FIXTURE.read_bytes()).hexdigest()


def _build(fn: Callable[[DocxDocument], None]) -> bytes:
    doc = Document()
    fn(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_dynamic_row_count_and_free_text_block() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Scope")
        t = doc.add_table(rows=8, cols=2)
        for i in range(8):
            t.cell(i, 0).text = f"Item {i + 1}"
        doc.add_paragraph("Describe your quality plan:")
        doc.add_paragraph("")

    result = parse_docx_form(_build(build), "t")
    locs = [f.location for f in result.schema.fields]
    assert len(locs) == 9
    assert locs[0] == "table1/row1/col2"
    assert locs[-1].startswith("paragraph")
    assert result.schema.fields[-1].label == "Describe your quality plan"


def _add_text(doc: DocxDocument) -> None:
    doc.add_paragraph("Just text.")


def test_rejects_invalid_and_empty_documents() -> None:
    with pytest.raises(DocxFormError):
        parse_docx_form(b"not a docx", "t")
    with pytest.raises(DocxFormError):
        parse_docx_form(_build(_add_text), "t")


def test_marker_cell_stays_the_write_target_and_is_preserved() -> None:
    def build(doc: DocxDocument) -> None:
        t = doc.add_table(rows=3, cols=2)
        t.cell(0, 0).text, t.cell(0, 1).text = "Fire standard", "VTA"
        t.cell(1, 0).text, t.cell(1, 1).text = "Contact", ""
        t.cell(2, 0).text, t.cell(2, 1).text = "Contractor ref", "REF-123"

    result = parse_docx_form(_build(build), "t")
    by_label = {f.label: f for f in result.schema.fields}
    assert by_label["Fire standard"].location == "table1/row1/col2"
    assert [(m.field_id, m.location, m.text) for m in result.markers] == [
        (by_label["Fire standard"].field_id, "table1/row1/col2", "VTA")
    ]
    # Prefilled source text is not a writable target.
    assert "Contractor ref" not in by_label


def test_blank_rows_get_unique_stable_locations_without_touching_the_table() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Deviations")
        t = doc.add_table(rows=5, cols=3)
        for i, h in enumerate(("Item", "Clause", "Deviation")):
            t.cell(0, i).text = h
        t.cell(3, 2).text = "VTC"

    data = _build(build)
    first = parse_docx_form(data, "t")
    second = parse_docx_form(data, "t")
    locs = [f.location for f in first.schema.fields]
    assert locs == [f"table1/row{r}/col1:3" for r in (2, 3, 4, 5)]
    assert locs == [f.location for f in second.schema.fields]
    assert len({f.field_id for f in first.schema.fields}) == 4
    assert [(m.location, m.text) for m in first.markers] == [("table1/row4/col1:3", "VTC")]
    assert len(Document(io.BytesIO(data)).tables[0].rows) == 5


def _expand(location: str) -> set[str]:
    """Expand a fixture range location into the per-row locations the parser emits."""
    import re

    m = re.fullmatch(r"table(\d+)/row(\d+):(\d+)/col(.+)", location)
    assert m
    return {f"table{m[1]}/row{r}/col{m[4]}" for r in range(int(m[2]), int(m[3]) + 1)}


def test_fixture_expected_locations_are_all_represented(parsed: DocxFormParse) -> None:
    import json

    expected = json.loads((FIXTURE.parents[1] / "expected.json").read_text("utf-8"))
    want: set[str] = set()
    for f in expected["field_schema"]["fields"]:
        loc = f["location"]
        want |= _expand(loc) if ":" in loc.split("/")[1] else {loc}
    assert want == {f.location for f in parsed.schema.fields}


def test_prefilled_rows_are_reported_not_silently_dropped() -> None:
    def build(doc: DocxDocument) -> None:
        t = doc.add_table(rows=2, cols=2)
        t.cell(0, 0).text, t.cell(0, 1).text = "Contractor ref", "REF-123"
        t.cell(1, 0).text, t.cell(1, 1).text = "Contact", ""

    result = parse_docx_form(_build(build), "t")
    assert [f.label for f in result.schema.fields] == ["Contact"]
    assert [(s.location, s.label) for s in result.skipped] == [
        ("table1/row1/col1:2", "Contractor ref")
    ]
    assert "prefilled" in result.skipped[0].reason


def test_ambiguous_unheaded_row_is_skipped_not_assigned_to_blank_neighbour() -> None:
    def build(doc: DocxDocument) -> None:
        t = doc.add_table(rows=2, cols=3)
        t.cell(0, 0).text, t.cell(0, 1).text = "Contractor ref", "REF-123"
        t.cell(1, 0).text = "Contact"
        t2 = doc.add_table(rows=1, cols=2)
        t2.cell(0, 0).text = "Phone"

    result = parse_docx_form(_build(build), "t")
    assert [f.label for f in result.schema.fields] == ["Phone"]
    assert [
        (s.label, "no target guessed" in s.reason or "prefilled" in s.reason)
        for s in result.skipped
    ] == [
        ("Contractor ref", True),
        ("Contact", True),
    ]
    assert "no distinct column labels" in result.skipped[1].reason


def _labelled_form(doc: DocxDocument) -> None:
    doc.add_paragraph("Manufacturer details")
    t = doc.add_table(rows=2, cols=4)
    for i, h in enumerate(("Company", "Address", "Contact person", "E-mail")):
        t.cell(0, i).text = h
    t.cell(1, 3).text = "VTA"
    doc.add_paragraph("Pricing")
    p = doc.add_table(rows=3, cols=3)
    for i, h in enumerate(("Parameter", "Min", "Max")):
        p.cell(0, i).text = h
    p.cell(1, 0).text = "Set pressure"
    p.cell(2, 0).text, p.cell(2, 1).text = "Temperature", "-10"


def test_separately_labelled_blank_row_cells_are_separate_fields() -> None:
    result = parse_docx_form(_build(_labelled_form), "t")
    by_label = {f.label: f for f in result.schema.fields}
    assert by_label["Manufacturer details: Company"].location == "table1/row2/col1"
    assert by_label["Manufacturer details: Contact person"].location == "table1/row2/col3"
    assert by_label["Manufacturer details: E-mail"].location == "table1/row2/col4"
    assert by_label["Manufacturer details: Address"].location == "table1/row2/col2"
    assert [(m.location, m.text) for m in result.markers] == [("table1/row2/col4", "VTA")]


def test_labelled_value_row_gets_one_field_per_empty_labelled_column() -> None:
    result = parse_docx_form(_build(_labelled_form), "t")
    by_label = {f.label: f for f in result.schema.fields}
    assert by_label["Set pressure - Min"].location == "table2/row2/col2"
    assert by_label["Set pressure - Max"].location == "table2/row2/col3"
    # a prefilled neighbour under distinct labels is kept and not a target
    assert "Temperature - Min" not in by_label
    assert by_label["Temperature - Max"].location == "table2/row3/col3"


def test_merged_cells_stay_one_field_and_duplicate_labels_are_not_guessed() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Open points")
        u = doc.add_table(rows=2, cols=3)
        for i, h in enumerate(("Topic", "Answer", "Answer")):
            u.cell(0, i).text = h
        doc.add_paragraph("Team")
        v = doc.add_table(rows=2, cols=3)
        for i, h in enumerate(("Role", "Name", "Phone")):
            v.cell(0, i).text = h
        v.cell(1, 1).merge(v.cell(1, 2))

    result = parse_docx_form(_build(build), "t")
    locs = {f.label: f.location for f in result.schema.fields}
    assert locs == {"Team: Role": "table2/row2/col1", "Team: Name": "table2/row2/col2:3"}
    assert [s.location for s in result.skipped] == ["table1/row2/col1:3"]
    assert "not distinct" in result.skipped[0].reason
