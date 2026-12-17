import hashlib
import io
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import cast
from xml.etree import ElementTree as etree

import pytest
from docx import Document
from docx.document import Document as DocxDocument
from docx.table import _Cell

from src.shared.schemas import STATUS_COLOURS, Candidate, CatalogReference, FieldValue, Status
from src.templates.docx_parser import DocxFormParse, parse_docx_form, resolve_location
from src.writers.docx_writer import APPENDIX_TITLE, DocxWriteError, write_docx_form

FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "package_b_docx_form" / "template" / "bid_form.docx"
)
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@pytest.fixture(scope="module")
def parsed() -> DocxFormParse:
    return parse_docx_form(FIXTURE, "tpl-1")


def _id(parsed: DocxFormParse, location: str) -> str:
    return next(f.field_id for f in parsed.schema.fields if f.location == location)


def _extracted(fid: str, value: str) -> FieldValue:
    return FieldValue(
        field_id=fid,
        value=value,
        status=Status.EXTRACTED,
        source_document="rfq.pdf",
        page=3,
        quote=f"quote {value}",
        quote_verified=True,
    )


def _fill(parsed: DocxFormParse, values: list[FieldValue]) -> tuple[bytes, DocxDocument]:
    result = write_docx_form(FIXTURE, parsed, values)
    return result.content, Document(io.BytesIO(result.content))


def cells(doc: DocxDocument, location: str) -> list[_Cell]:
    return cast(list[_Cell], resolve_location(doc, location))


def _shading(cell: _Cell) -> str | None:
    shd = cell._tc.tcPr.find(f"{W}shd") if cell._tc.tcPr is not None else None
    return None if shd is None else shd.get(f"{W}fill")


def test_round_trip_preserves_structure_and_labels(parsed: DocxFormParse) -> None:
    values = [
        _extracted(_id(parsed, "table1/row1/col2"), "Acme Valves"),
        _extracted(_id(parsed, "table3/row2/col2"), "12"),
    ]
    content, out = _fill(parsed, values)
    orig = Document(str(FIXTURE))
    assert len(out.tables) == len(orig.tables) + 3  # legend, sources and issues appendix tables
    for t_o, t_n in zip(orig.tables, out.tables, strict=False):
        assert [r.cells[0].text for r in t_o.rows] == [r.cells[0].text for r in t_n.rows][
            : len(t_o.rows)
        ]
        assert len(t_n.rows) == len(t_o.rows) and len(t_n.columns) == len(t_o.columns)
    assert [p.text for p in orig.paragraphs] == [
        p.text for p in out.paragraphs[: len(orig.paragraphs)]
    ]
    assert cells(out, "table1/row1/col2")[0].text == "Acme Valves"
    assert cells(out, "table3/row2/col2")[0].text == "12"
    # second reader: raw XML parts are well-formed and the original body order is kept
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        assert z.testzip() is None
        body = etree.fromstring(z.read("word/document.xml")).find(f"{W}body")
        assert body is not None
        tags = [el.tag.removeprefix(W) for el in body][:8]
        assert tags == ["p", "tbl", "p", "tbl", "p", "tbl", "p", "tbl"]
        assert b"w:comment " in z.read("word/comments.xml")


def test_status_colours_comments_and_appendix(parsed: DocxFormParse) -> None:
    name = _id(parsed, "table1/row1/col2")
    email = _id(parsed, "table1/row3/col2")
    delivery = _id(parsed, "table3/row3/col2")
    values = [
        _extracted(name, "Acme Valves"),
        FieldValue(
            field_id=email,
            value="sales@example.test",
            status=Status.PROFILE,
            profile_reference="profile.contact_email",
        ),
        FieldValue(field_id=delivery, status=Status.NOT_SPECIFIED),
    ]
    _, out = _fill(parsed, values)
    assert _shading(cells(out, "table1/row1/col2")[0]) == STATUS_COLOURS[Status.EXTRACTED]
    assert _shading(cells(out, "table1/row3/col2")[0]) == STATUS_COLOURS[Status.PROFILE]
    assert cells(out, "table3/row3/col2")[0].text == "[Not specified]"
    texts = [c.text for c in out.comments]
    assert any('Quote: "quote Acme Valves"' in t and "page 3" in t for t in texts)
    assert any("profile.contact_email" in t for t in texts)
    last_tables = out.tables[-3:]
    assert any(p.text == APPENDIX_TITLE for p in out.paragraphs)
    assert any("profile.contact_email" in c.text for r in last_tables[1].rows for c in r.cells)
    assert any("no value supplied" in c.text for r in last_tables[2].rows for c in r.cells)


def test_dropped_finding_reason_codes_are_listed_in_the_appendix(parsed: DocxFormParse) -> None:
    delivery = _id(parsed, "table3/row3/col2")
    dropped = FieldValue(
        field_id=delivery,
        status=Status.NOT_SPECIFIED,
        rejected_reasons=["quote_not_in_source"],  # type: ignore[list-item]
    )
    _, out = _fill(parsed, [dropped])
    issues = out.tables[-1]
    assert any(
        "Dropped finding(s): quote_not_in_source" in c.text for r in issues.rows for c in r.cells
    )


def test_marker_withholds_suggested_choice(parsed: DocxFormParse) -> None:
    fid = _id(parsed, "table2/row5/col2:3")
    suggestion = FieldValue(
        field_id=fid,
        value="Yes",
        status=Status.SUGGESTED,
        catalog_reference=CatalogReference(document="catalog.xlsx", locator="Sheet1!B4"),
    )
    result = write_docx_form(FIXTURE, parsed, [suggestion])
    out = Document(io.BytesIO(result.content))
    assert [c.text for c in cells(out, "table2/row5/col2:3")] == ["", ""]
    marker = cells(out, "table2/row5/col4")[0]
    assert marker.text == "VTA"
    assert _shading(marker) == STATUS_COLOURS[Status.VTA]
    assert any("catalog.xlsx" in c.text and "proposed choice" in c.text for c in out.comments)
    assert any("proposed choice 'Yes'" in i.message for i in result.issues)
    assert fid not in result.written


def _modified(
    parsed: DocxFormParse, edit: Callable[[DocxDocument], None]
) -> tuple[bytes, DocxFormParse]:
    doc = Document(str(FIXTURE))
    edit(doc)
    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    schema = parsed.schema.model_copy(update={"template_hash": hashlib.sha256(data).hexdigest()})
    return data, DocxFormParse(schema=schema, markers=parsed.markers, skipped=parsed.skipped)


def test_existing_choice_answer_refuses_whole_field(parsed: DocxFormParse) -> None:
    data, p = _modified(parsed, lambda d: d.tables[1].cell(1, 2).paragraphs[0].add_run("X"))
    fid = _id(p, "table2/row2/col2:3")
    value = _extracted(fid, "Yes")
    result = write_docx_form(data, p, [value])
    out = Document(io.BytesIO(result.content))
    assert [c.text for c in cells(out, "table2/row2/col2:3")] == ["", "X"]
    assert all(_shading(c) is None for c in cells(out, "table2/row2/col2:3"))
    assert not list(out.comments)
    assert any("already contain an answer" in i.message for i in result.issues)


def test_row_with_prefilled_cell_is_written_atomically(parsed: DocxFormParse) -> None:
    data, p = _modified(parsed, lambda d: d.tables[3].cell(1, 2).paragraphs[0].add_run("Pre"))
    fid = _id(p, "table4/row2/col1:4")
    result = write_docx_form(data, p, [_extracted(fid, "1\t2\t3\t4")])
    out = Document(io.BytesIO(result.content))
    assert [c.text for c in out.tables[3].rows[1].cells] == ["", "", "Pre", ""]
    assert all(_shading(c) is None for c in out.tables[3].rows[1].cells)
    assert not list(out.comments)
    assert fid not in result.written
    assert any("whole row not written" in i.message for i in result.issues)


def test_unit_mismatch_is_not_written_or_converted(parsed: DocxFormParse) -> None:
    fid = _id(parsed, "table3/row2/col2")
    result = write_docx_form(
        FIXTURE, parsed, [_extracted(fid, "84").model_copy(update={"unit": "days"})]
    )
    out = Document(io.BytesIO(result.content))
    assert cells(out, "table3/row2/col2")[0].text == ""
    assert any("unit mismatch" in i.message and "84 days" in i.message for i in result.issues)
    matching = _extracted(fid, "12").model_copy(update={"unit": "weeks"})
    out = Document(io.BytesIO(write_docx_form(FIXTURE, parsed, [matching]).content))
    assert cells(out, "table3/row2/col2")[0].text == "12"


def test_vtc_marker_withholds_choice_and_is_reported_as_vtc(parsed: DocxFormParse) -> None:
    def to_vtc(d: DocxDocument) -> None:
        cell = d.tables[1].cell(4, 3)
        cell.paragraphs[0].runs[0].text = "VTC"

    data, p = _modified(parsed, to_vtc)
    fid = _id(p, "table2/row5/col2:3")
    result = write_docx_form(data, p, [_extracted(fid, "Yes")])
    out = Document(io.BytesIO(result.content))
    marker = cells(out, "table2/row5/col4")[0]
    assert marker.text == "VTC"
    assert _shading(marker) == STATUS_COLOURS[Status.VTC]
    assert [c.text for c in cells(out, "table2/row5/col2:3")] == ["", ""]
    assert any("original VTC marker" in i.message for i in result.issues)
    assert not any("VTA" in i.message for i in result.issues)


def test_marker_with_extra_text_is_prefilled_content(parsed: DocxFormParse) -> None:
    def prefill(d: DocxDocument) -> None:
        d.tables[1].cell(4, 3).paragraphs[0].runs[0].text = "VTA REF-123"

    data, p = _modified(parsed, prefill)
    fid = _id(p, "table2/row5/col2:3")
    summary = FieldValue(field_id=fid, status=Status.NOT_SPECIFIED, value="n/a")
    result = write_docx_form(data, p, [summary])
    out = Document(io.BytesIO(result.content))
    assert cells(out, "table2/row5/col4")[0].text == "VTA REF-123"
    assert _shading(cells(out, "table2/row5/col4")[0]) is None
    assert not list(out.comments)
    assert any("prefilled" in i.message for i in result.issues)


def test_unit_ms_is_not_m(parsed: DocxFormParse) -> None:
    fid = _id(parsed, "table3/row2/col2")
    p = parsed.schema.model_copy(deep=True)
    for f in p.fields:
        if f.field_id == fid:
            f.unit_hint = "m"
    patched = DocxFormParse(schema=p, markers=parsed.markers, skipped=parsed.skipped)
    value = _extracted(fid, "5").model_copy(update={"unit": "ms"})
    result = write_docx_form(FIXTURE, patched, [value])
    out = Document(io.BytesIO(result.content))
    assert cells(out, "table3/row2/col2")[0].text == ""
    assert any("unit mismatch" in i.message for i in result.issues)


def _marked_cell(parsed: DocxFormParse, marker: str) -> tuple[bytes, DocxFormParse, str]:
    def put(d: DocxDocument) -> None:
        d.tables[0].cell(0, 1).paragraphs[0].add_run(marker)

    data, p = _modified(parsed, put)
    return data, p, _id(p, "table1/row1/col2")


@pytest.mark.parametrize(
    ("original", "incoming", "issue_expected"),
    [
        ("VTC", Status.VTA, True),
        ("VTA", Status.VTC, True),
        ("VTA", Status.VTA, False),
        ("VTC", Status.VTC, False),
    ],
)
def test_single_cell_marker_stays_operative(
    parsed: DocxFormParse, original: str, incoming: Status, issue_expected: bool
) -> None:
    data, p, fid = _marked_cell(parsed, original)
    result = write_docx_form(data, p, [FieldValue(field_id=fid, status=incoming)])
    out = Document(io.BytesIO(result.content))
    cell = cells(out, "table1/row1/col2")[0]
    assert cell.text == original
    assert _shading(cell) == STATUS_COLOURS[Status(original.lower())]
    assert fid not in result.written
    flagged = [i for i in result.issues if i.field_id == fid and "marker stands" in i.message]
    assert bool(flagged) is issue_expected


def test_single_cell_marker_turns_values_into_proposals(parsed: DocxFormParse) -> None:
    data, p, fid = _marked_cell(parsed, "VTC")
    suggestion = FieldValue(
        field_id=fid,
        value="Acme Valves",
        status=Status.SUGGESTED,
        catalog_reference=CatalogReference(document="catalog.xlsx", locator="Sheet1!B4"),
    )
    result = write_docx_form(data, p, [suggestion])
    out = Document(io.BytesIO(result.content))
    assert cells(out, "table1/row1/col2")[0].text == "VTC"
    assert fid not in result.written
    assert any("original VTC marker stands" in i.message for i in result.issues)
    assert any("catalog.xlsx" in c.text and "proposed suggested" in c.text for c in out.comments)

    data, p, fid = _marked_cell(parsed, "VTA")
    result = write_docx_form(data, p, [_extracted(fid, "Acme Valves")])
    out = Document(io.BytesIO(result.content))
    assert cells(out, "table1/row1/col2")[0].text == "VTA"
    assert any("quote Acme Valves" in c.text for c in out.comments)


def test_marker_cell_text_is_appended_not_replaced(parsed: DocxFormParse) -> None:
    fid = _id(parsed, "table2/row5/col2:3")
    vta = FieldValue(field_id=fid, status=Status.VTA)
    _, out = _fill(parsed, [vta])
    assert cells(out, "table2/row5/col4")[0].text == "VTA"
    assert _shading(cells(out, "table2/row5/col4")[0]) == STATUS_COLOURS[Status.VTA]


def test_conflict_lists_all_candidates_and_blank_row_split(parsed: DocxFormParse) -> None:
    cand = [
        Candidate(value="10", source_document="rev0.docx", locator="s1", revision="0"),
        Candidate(value="12", source_document="rev1.docx", locator="s2", revision="1"),
    ]
    conflict = FieldValue(
        field_id=_id(parsed, "table3/row2/col2"), status=Status.CONFLICT, candidates=cand
    )
    row = _extracted(_id(parsed, "table4/row2/col1:4"), "1\t4.2\tNo fire-safe\tAs offered")
    bad = _extracted(_id(parsed, "table4/row3/col1:4"), "only one")
    result = write_docx_form(FIXTURE, parsed, [conflict, row, bad])
    out = Document(io.BytesIO(result.content))
    assert [c.text for c in out.tables[3].rows[1].cells] == [
        "1",
        "4.2",
        "No fire-safe",
        "As offered",
    ]
    assert [c.text for c in out.tables[3].rows[2].cells] == ["", "", "", ""]
    assert any("rev0.docx" in c.text and "rev1.docx" in c.text for c in out.comments)
    assert any("tab-separated" in i.message for i in result.issues)


def test_rejects_wrong_template_unknown_and_duplicate(parsed: DocxFormParse) -> None:
    fid = _id(parsed, "table1/row1/col2")
    with pytest.raises(DocxWriteError):
        write_docx_form(FIXTURE.read_bytes() + b"x", parsed, [])
    with pytest.raises(DocxWriteError):
        write_docx_form(FIXTURE, parsed, [_extracted("nope", "1")])
    with pytest.raises(DocxWriteError):
        write_docx_form(FIXTURE, parsed, [_extracted(fid, "1"), _extracted(fid, "2")])
