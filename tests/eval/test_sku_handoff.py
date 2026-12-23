"""Synthetic evidence for the engineer-led SKU handoff; no candidate is selected by code."""

from __future__ import annotations

from collections.abc import Sequence
from io import BytesIO

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from src.extraction.quotes import quote_in_text
from src.ingestion.extract import extract_docx
from src.shared.schemas import FieldValue, Status
from src.templates.xlsx_parser import parse_xlsx_template
from src.writers.xlsx_writer import SOURCES_SHEET, write_xlsx
from tests.unit.test_catalog_ingestion import FakeBlobs, FakeEmbedder, FakeIndex, run
from tests.unit.test_catalog_suggestions import OverlapCatalog

TAG = "PSV-901"
RFQ = "rfq_rev_a.docx"
CATALOG = "catalog/synthetic_catalog.xlsx"
REQUIREMENTS = (
    ("Inlet size (inch)", "4", "inch", "PSV-901 requires a 4 inch inlet."),
    ("Body material", "A216 WCB", None, "PSV-901 requires body material A216 WCB."),
)


def _xlsx(title: str, rows: Sequence[tuple[str | int | None, ...]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = title
    for row in rows:
        sheet.append(row)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_phase_2_worksheet_keeps_the_tag_and_cited_requirements() -> None:
    source = Document()
    source.add_paragraph("Synthetic RFQ, revision A")
    for _, _, _, quote in REQUIREMENTS:
        source.add_paragraph(quote)
    rfq_bytes = BytesIO()
    source.save(rfq_bytes)
    passages = {block.locator: block.text for block in extract_docx(rfq_bytes.getvalue())}

    blank = _xlsx("Requirements", [("Parameter", TAG), *((r[0], None) for r in REQUIREMENTS)])
    parsed = parse_xlsx_template(blank, "synthetic-worksheet")
    (item,) = parsed.schema.line_items
    assert item.label == TAG
    fields = {field.label: field.field_id for field in parsed.schema.fields}
    values = [
        FieldValue(
            field_id=fields[label],
            line_item_key=item.key,
            value=value,
            unit=unit,
            status=Status.EXTRACTED,
            source_document=RFQ,
            locator=f"paragraph {n}",
            quote=quote,
            quote_verified=quote_in_text(quote, passages[f"paragraph {n}"]),
        )
        for n, (label, value, unit, quote) in enumerate(REQUIREMENTS, start=2)
    ]
    filled = write_xlsx(blank, parsed, values)
    assert not filled.issues
    workbook = load_workbook(BytesIO(filled.content))
    assert workbook.sheetnames == ["Requirements", SOURCES_SHEET]
    assert list(workbook["Requirements"].values) == [
        ("Parameter", TAG),
        ("Inlet size (inch)", 4),
        ("Body material", "A216 WCB"),
    ]
    rows = iter(workbook[SOURCES_SHEET].values)
    columns = next(row for row in rows if row[0] == "Location")
    evidence = [dict(zip(columns, row, strict=True)) for row in rows]
    assert len(evidence) == 2
    for row_number, (record, (_, value, unit, quote)) in enumerate(
        zip(evidence, REQUIREMENTS, strict=True), start=2
    ):
        cell = f"B{row_number}"
        assert record["Location"] == f"Requirements!{cell}"
        assert record["Line item"] == item.key
        assert record["Status"] == "extracted"
        assert (record["Value"], record["Unit"]) == (value, unit)
        assert (record["Source document"], record["Locator"]) == (RFQ, f"paragraph {row_number}")
        assert record["Quote"] == quote and record["Quote verified"] is True
        comment = workbook["Requirements"][cell].comment
        assert comment is not None and all(
            text in comment.text for text in (RFQ, f"paragraph {row_number}", quote)
        )
        assert record["Catalog reference"] is None


@pytest.fixture
async def ingested_catalog() -> OverlapCatalog:
    catalog = _xlsx(
        "Products",
        [
            ("SKU", "Revision", "Inlet size (inch)", "Body material"),
            ("DEMO-901-A", "B", 4, "A216 WCB"),
            ("DEMO-901-B", "B", 2, "A216 WCB"),
            ("DEMO-901-C", "B", 4, None),
        ],
    )
    index = FakeIndex()
    result = await run(FakeBlobs({CATALOG: catalog}), index, FakeEmbedder())
    assert result.ingested == result.chunks_indexed == 1 and not result.issues
    return OverlapCatalog(list(index.docs.values()))


@pytest.mark.parametrize(
    ("sku", "expected_row"),
    [
        pytest.param("DEMO-901-A", "| DEMO-901-A | B | 4 | A216 WCB |", id="supported"),
        pytest.param("DEMO-901-B", "| DEMO-901-B | B | 2 | A216 WCB |", id="mismatch"),
        pytest.param("DEMO-901-C", "| DEMO-901-C | B | 4 |  |", id="missing-evidence"),
    ],
)
async def test_phase_2_lookup_returns_the_evidence_for_the_named_sku(
    ingested_catalog: OverlapCatalog, sku: str, expected_row: str
) -> None:
    # The engineer supplies the SKU; the lookup does not derive it from requirements.
    (hit,) = await ingested_catalog.search(text=sku, vector=[0.5, 0.25], top=1)
    assert (hit["source_document"], hit["page"], hit["locator"]) == (
        CATALOG,
        None,
        "'Products'!A1:D4",
    )
    header, _, *rows = hit["content"].splitlines()
    assert header == "| SKU | Revision | Inlet size (inch) | Body material |"
    assert [row for row in rows if row.startswith(f"| {sku} |")] == [expected_row]
