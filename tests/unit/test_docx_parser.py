import io
from pathlib import Path

import pytest
from docx import Document

from src.shared.schemas import ExpectedType
from src.templates.docx_parser import DocxFormError, parse_docx_form, resolve_location

FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "package_b_docx_form" / "template" / "bid_form.docx"
)


@pytest.fixture(scope="module")
def parsed():
    return parse_docx_form(FIXTURE, "tpl-1")


def test_fixture_locations_match_expected_convention(parsed):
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
    assert by_label["Deviations"].location == "table4/row2:3/col1:4"


def test_every_question_and_row_is_addressable(parsed):
    doc = Document(FIXTURE)
    fields = parsed.schema.fields
    assert len(fields) == 4 + 5 + 3 + 1
    assert len({f.field_id for f in fields}) == len(fields)
    for f in fields:
        assert resolve_location(doc, f.location)


def test_sections_and_markers(parsed):
    titles = [s.title for s in parsed.schema.sections]
    assert titles[1:] == ["Questionnaire", "Delivery schedule", "Deviations"]
    assert [(m.text, m.location) for m in parsed.markers] == [("VTA", "table2/row5/col4")]


def test_parse_is_read_only_and_hashes_bytes(parsed):
    import hashlib

    assert parsed.schema.template_hash == hashlib.sha256(FIXTURE.read_bytes()).hexdigest()


def _build(fn) -> bytes:
    doc = Document()
    fn(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_dynamic_row_count_and_free_text_block():
    def build(doc):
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


def test_rejects_invalid_and_empty_documents():
    with pytest.raises(DocxFormError):
        parse_docx_form(b"not a docx", "t")
    with pytest.raises(DocxFormError):
        parse_docx_form(_build(lambda d: d.add_paragraph("Just text.")), "t")
