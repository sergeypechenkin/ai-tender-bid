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


def test_rejects_malformed_documents_but_static_only_form_is_an_empty_schema() -> None:
    with pytest.raises(DocxFormError):
        parse_docx_form(b"not a docx", "t")
    result = parse_docx_form(_build(_add_text), "t")
    assert result.schema.fields == [] and result.skipped == []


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
    assert locs == {"Team: Role": "table2/row2/col1"}
    assert [s.location for s in result.skipped] == ["table1/row2/col1:3", "table2/row2/col2:3"]
    assert "not distinct" in result.skipped[0].reason
    assert "different labels" in result.skipped[1].reason


def test_merged_span_with_one_effective_label_stays_a_field_and_conflict_spares_neighbours() -> (
    None
):
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Team")
        t = doc.add_table(rows=2, cols=4)
        for i, h in enumerate(("Role", "Name", "Name", "Phone")):
            t.cell(0, i).text = h
        t.cell(1, 1).merge(t.cell(1, 2))
        doc.add_paragraph("Contacts")
        u = doc.add_table(rows=3, cols=4)
        for i, h in enumerate(("Role", "Name", "Phone", "Email")):
            u.cell(0, i).text = h
        u.cell(1, 0).text = "Manager"
        u.cell(1, 1).merge(u.cell(1, 2))
        u.cell(2, 0).text = "Lead"
        u.cell(2, 1).merge(u.cell(2, 2))

    result = parse_docx_form(_build(build), "t")
    locs = {f.label: f.location for f in result.schema.fields}
    assert locs == {
        "Team: Role": "table1/row2/col1",
        "Team: Name": "table1/row2/col2:3",
        "Team: Phone": "table1/row2/col4",
        "Manager - Email": "table2/row2/col4",
        "Lead - Email": "table2/row3/col4",
    }
    assert [(s.location, s.label) for s in result.skipped] == [
        ("table2/row2/col2:3", "Manager"),
        ("table2/row3/col2:3", "Lead"),
    ]
    assert all("different labels" in s.reason for s in result.skipped)


def test_header_is_recognised_from_a_later_blank_row() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Registered office")
        t = doc.add_table(rows=3, cols=3)
        for i, h in enumerate(("Company", "Address", "Contact")):
            t.cell(0, i).text = h
        for i, v in enumerate(("Acme", "1 Main Street", "Jo")):
            t.cell(1, i).text = v
        doc.add_paragraph("Ambiguous")
        u = doc.add_table(rows=3, cols=3)
        for r, row in enumerate((("Topic", "Answer", "Answer"), ("a", "b", "c"))):
            for i, v in enumerate(row):
                u.cell(r, i).text = v

    result = parse_docx_form(_build(build), "t")
    assert [(f.label, f.location) for f in result.schema.fields] == [
        ("Registered office row 2: Company", "table1/row3/col1"),
        ("Registered office row 2: Address", "table1/row3/col2"),
        ("Registered office row 2: Contact", "table1/row3/col3"),
    ]
    # the prefilled row is reported untouched; the second table repeats a label, so its first
    # row is not trusted as a heading and nothing in it becomes a target
    assert [s.location for s in result.skipped] == [
        "table1/row2/col1:3",
        "table2/row1/col1:3",
        "table2/row2/col1:3",
        "table2/row3/col1:3",
    ]


def _header_table(doc: DocxDocument, title: str, headers: tuple[str, ...], rows: int) -> None:
    doc.add_paragraph(title)
    t = doc.add_table(rows=rows + 1, cols=len(headers))
    for i, h in enumerate(headers):
        t.cell(0, i).text = h


def test_form_with_only_ambiguous_rows_is_an_empty_schema_with_skipped_reasons() -> None:
    result = parse_docx_form(
        _build(lambda d: _header_table(d, "Notes", ("Topic", "Answer", "Answer"), 1)), "t"
    )
    assert result.schema.fields == []
    assert [s.location for s in result.skipped] == ["table1/row2/col1:3"]
    assert "not distinct" in result.skipped[0].reason


def test_each_row_of_a_mixed_table_is_mapped_on_its_own() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Company", ("Company", "Address", "Contact"), 3)
        t = doc.tables[0]
        t.cell(1, 0).text = "Manufacturer"  # label row: both empty cells are separate responses
        t.cell(2, 1).text = "Prefilled address"  # no label, one prefilled cell
        # row 3 is fully blank

    result = parse_docx_form(_build(build), "t")
    locs = {f.label: f.location for f in result.schema.fields}
    assert locs == {
        "Manufacturer - Address": "table1/row2/col2",
        "Manufacturer - Contact": "table1/row2/col3",
        "Company row 2: Company": "table1/row3/col1",
        "Company row 2: Contact": "table1/row3/col3",
        "Company row 3: Company": "table1/row4/col1",
        "Company row 3: Address": "table1/row4/col2",
        "Company row 3: Contact": "table1/row4/col3",
    }
    assert result.skipped == []


def test_grouped_entry_table_is_recognised_from_its_columns_without_a_heading() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Section 7", ("Item", "Clause", "Deviation", "Justification"), 2)

    result = parse_docx_form(_build(build), "t")
    assert [f.location for f in result.schema.fields] == [
        "table1/row2/col1:4",
        "table1/row3/col1:4",
    ]
    assert all("deviation" in f.label.lower() for f in result.schema.fields)
    # a pricing-style table that merely has an "Alternative" column stays per cell
    plain = parse_docx_form(
        _build(lambda d: _header_table(d, "Prices", ("Item", "Alternative", "Price"), 1)), "t"
    )
    assert len(plain.schema.fields) == 3


def test_vertically_merged_response_cell_is_reported_not_written_per_row() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Team", ("Role", "Name", "Phone"), 2)
        t = doc.tables[0]
        t.cell(1, 0).text = "Lead"
        t.cell(2, 0).text = "Deputy"
        t.cell(1, 1).merge(t.cell(2, 1))

    result = parse_docx_form(_build(build), "t")
    assert {f.label: f.location for f in result.schema.fields} == {
        "Lead - Phone": "table1/row2/col3",
        "Deputy - Phone": "table1/row3/col3",
    }
    assert [(s.location, s.label) for s in result.skipped] == [
        ("table1/row2/col2", "Lead"),
        ("table1/row3/col2", "Deputy"),
    ]
    assert all("several rows" in s.reason for s in result.skipped)


def test_marker_in_first_cell_does_not_hide_the_company_response() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Company", ("Company", "Address", "Contact"), 1)
        t = doc.tables[0]
        t.cell(1, 0).text = "VTA"
        t.cell(1, 1).text = "Prefilled address"

    result = parse_docx_form(_build(build), "t")
    assert [(f.label, f.location) for f in result.schema.fields] == [
        ("Company: Company", "table1/row2/col1"),
        ("Company: Contact", "table1/row2/col3"),
    ]
    assert [(m.field_id, m.location, m.text) for m in result.markers] == [
        ("cell_company_company", "table1/row2/col1", "VTA")
    ]
    assert result.skipped == []


def test_numbered_entry_rows_stay_grouped_and_keep_the_prefilled_number() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Section 7", ("Item", "Clause", "Deviation", "Justification"), 3)
        t = doc.tables[0]
        t.cell(1, 0).text = "1"
        t.cell(2, 0).text = "2"
        t.cell(2, 2).text = "4.1"  # prefilled cell inside the writable range: reported
        t.cell(3, 0).text = "3"

    result = parse_docx_form(_build(build), "t")
    assert [f.location for f in result.schema.fields] == [
        "table1/row2/col2:4",
        "table1/row4/col2:4",
    ]
    assert [(s.location, s.label) for s in result.skipped] == [
        ("table1/row3/col1:4", "Section 7 - deviation row 2")
    ]


def test_prefilled_clause_is_not_a_target_for_an_unrelated_draft() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Deviations", ("Item", "Clause", "Deviation", "Justification"), 2)
        t = doc.tables[0]
        t.cell(1, 0).text, t.cell(1, 1).text = "1", "4.1"
        t.cell(2, 0).text = "2"

    parsed = parse_docx_form(_build(build), "t")
    assert [f.location for f in parsed.schema.fields] == ["table1/row3/col2:4"]
    assert [s.location for s in parsed.skipped] == ["table1/row2/col1:4"]


def test_questionnaire_skips_choices_sharing_a_vertical_merge() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Questions", ("Question", "Yes", "No", "Comments"), 3)
        t = doc.tables[0]
        for r in range(1, 4):
            t.cell(r, 0).text = f"Question {r}?"
        t.cell(1, 1).merge(t.cell(2, 1))

    parsed = parse_docx_form(_build(build), "t")
    assert [f.location for f in parsed.schema.fields] == ["table1/row4/col2:3"]
    assert [s.location for s in parsed.skipped] == ["table1/row2/col2:3", "table1/row3/col2:3"]


def test_price_option_columns_are_per_cell_fields_not_deviation_entries() -> None:
    for title, headers in (
        ("Prices", ("Item", "Alternative reference", "Price")),
        ("Pricing alternatives", ("Item", "Alternative", "Price")),
        ("Prices", ("Item", "Alternative", "Price", "Remarks")),
    ):

        def build(doc: DocxDocument, heading: str = title, h: tuple[str, ...] = headers) -> None:
            _header_table(doc, heading, h, 1)

        result = parse_docx_form(_build(build), "t")
        assert [f.location for f in result.schema.fields[:3]] == [
            f"table1/row2/col{col}" for col in range(1, 4)
        ]
        assert all(f.field_id.startswith("cell_") for f in result.schema.fields)


def test_alternative_impacts_are_left_for_manufacturer_review() -> None:
    def build(doc: DocxDocument) -> None:
        headers = ("Alternative / Option", "Price Impact", "Delivery Impact")
        _header_table(doc, "Schedule", headers, 3)
        table = doc.tables[0]
        table.cell(2, 0).text = "Option A"
        table.cell(3, 2).text = "VTA"
        _header_table(doc, "Delivery", ("Item", "Delivery Period", "Remarks"), 1)

    result = parse_docx_form(_build(build), "t")
    assert [f.location for f in result.schema.fields] == [
        "table2/row2/col1",
        "table2/row2/col2",
        "table2/row2/col3",
    ]
    assert [s.location for s in result.skipped] == [
        "table1/row2/col1:3",
        "table1/row3/col1:3",
        "table1/row4/col1:3",
    ]
    assert all("Manufacturer" in s.reason for s in result.skipped)


def test_clarification_question_keeps_its_label_and_response_location() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Clarifications", ("Topic", "Response", "Remarks"), 1)
        doc.tables[0].cell(1, 0).text = "Delivery time"

    parsed = parse_docx_form(_build(build), "t")
    assert [(f.label, f.location) for f in parsed.schema.fields] == [
        ("Delivery time", "table1/row2/col2")
    ]


def test_blank_rows_without_any_header_are_reported() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Notes")
        doc.add_table(rows=2, cols=2)

    result = parse_docx_form(_build(build), "t")
    assert result.schema.fields == []
    assert [s.location for s in result.skipped] == ["table1/row1/col1:2", "table1/row2/col1:2"]
    assert all("no label" in s.reason for s in result.skipped)


def test_advice_marker_in_comment_column_belongs_to_every_response_in_the_row() -> None:
    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Data", ("Parameter", "Min", "Max", "Comments"), 1)
        t = doc.tables[0]
        t.cell(1, 0).text = "Set pressure"
        t.cell(1, 3).text = "VTA"

    result = parse_docx_form(_build(build), "t")
    assert [f.location for f in result.schema.fields] == ["table1/row2/col2", "table1/row2/col3"]
    assert sorted((m.field_id, m.location) for m in result.markers) == sorted(
        (f.field_id, "table1/row2/col4") for f in result.schema.fields
    )


def test_table_with_omitted_grid_cells_is_reported_not_crashed() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Contacts")
        t = doc.add_table(rows=3, cols=4)
        for i, h in enumerate(("Role", "Name", "Phone", "Email")):
            t.cell(0, i).text = h
        t.cell(1, 0).text = "Lead"
        tr = t.rows[0]._tr
        tr.remove(tr.tc_lst[3])
        doc.add_paragraph("Team")
        _header_table(doc, "Team", ("Role", "Name", "Phone"), 1)

    result = parse_docx_form(_build(build), "t")
    assert [s.location for s in result.skipped] == ["table1/row1/col1:4"]
    assert "omit grid cells" in result.skipped[0].reason
    assert [(f.label, f.location) for f in result.schema.fields] == [
        ("Team: Role", "table2/row2/col1"),
        ("Team: Name", "table2/row2/col2"),
        ("Team: Phone", "table2/row2/col3"),
    ]


def test_table_rows_must_match_declared_grid_but_zero_omission_is_valid() -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    def build(doc: DocxDocument) -> None:
        _header_table(doc, "Contacts", ("Role", "Name", "Phone", "Email"), 1)
        _header_table(doc, "Team", ("Role", "Name", "Phone"), 1)
        for row in doc.tables[0].rows:
            row._tr.remove(row._tr.tc_lst[-1])
        for row in doc.tables[1].rows:
            for name in ("gridBefore", "gridAfter"):
                omission = OxmlElement(f"w:{name}")
                omission.set(qn("w:val"), "0")
                row._tr.get_or_add_trPr().append(omission)

    parsed = parse_docx_form(_build(build), "t")
    assert [s.location for s in parsed.skipped] == ["table1/row1/col1:3"]
    assert [f.location for f in parsed.schema.fields] == [
        "table2/row2/col1",
        "table2/row2/col2",
        "table2/row2/col3",
    ]


def test_rejected_response_spans_do_not_promote_the_comments_cell() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("Limits")
        t = doc.add_table(rows=3, cols=4)
        for i, h in enumerate(("Parameter", "Min", "Max", "Comments")):
            t.cell(0, i).text = h
        t.cell(1, 0).text = "Pressure"
        t.cell(1, 1).merge(t.cell(1, 2))
        t.cell(2, 1).merge(t.cell(2, 2))
        t.cell(2, 0).text = "VTA"

    result = parse_docx_form(_build(build), "t")
    assert [(f.label, f.location) for f in result.schema.fields] == [
        ("Limits row 2: Parameter", "table1/row3/col1")
    ]
    assert [(s.location, s.label) for s in result.skipped] == [
        ("table1/row2/col2:3", "Pressure"),
        ("table1/row3/col2:3", "Limits row 2"),
        ("table1/row3/col4", "Limits row 2"),
    ]
    assert "different labels" in result.skipped[0].reason
    assert "comment cell" in result.skipped[2].reason


def test_populated_data_rows_are_not_promoted_to_a_header() -> None:
    def build(doc: DocxDocument) -> None:
        doc.add_paragraph("People")
        t = doc.add_table(rows=3, cols=3)
        for r, row in enumerate((("Acme", "1 Main Street", "Jo"), ("Beta", "2 High Road", "Al"))):
            for i, v in enumerate(row):
                t.cell(r, i).text = v
        t.cell(2, 0).text = "Contact"

    result = parse_docx_form(_build(build), "t")
    assert result.schema.fields == []
    assert [s.location for s in result.skipped] == [
        "table1/row1/col1:3",
        "table1/row2/col1:3",
        "table1/row3/col1:3",
    ]
