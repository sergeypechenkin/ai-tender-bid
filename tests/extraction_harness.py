"""Offline harness for EXT-01: a synthetic package indexed in memory, no Azure calls.

Real extraction code turns the fixture sources into blocks and chunks (DOCX, XLSX, PDF text
layers via ``pypdf``; the scanned page uses its labelled OCR text). The in-memory index ranks by
word overlap, so retrieval is deterministic. The live check reuses it and swaps in the real model.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from src.extraction.fields import FieldKey, docx_markers, xlsx_markers
from src.ingestion.extract import Block, extract_docx, extract_xlsx
from src.ingestion.index import Embeddings, chunk_blocks, to_document
from src.shared.config import Settings
from src.shared.schemas import FieldSchema, PackageFile
from src.templates.docx_parser import parse_docx_form
from src.templates.xlsx_parser import parse_xlsx_template

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE_ID = "pkg-1"
DIMS = 8
SETTINGS = Settings(embedding_dimensions=DIMS)


class ZeroEmbedder:
    async def embed(self, texts: Sequence[str]) -> Embeddings:
        return Embeddings([[0.0] * DIMS for _ in texts], input_tokens=len(texts))


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


class OverlapIndex:
    """In-memory ``package-chunks``: ``package_id`` filter and word-overlap ranking."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.filters: list[str] = []
        self.page_filters: list[str] = []

    async def upsert(self, documents: Sequence[dict[str, Any]]) -> None:
        for doc in documents:
            self.docs[doc["id"]] = dict(doc)

    async def delete(self, ids: Sequence[str]) -> None:
        for doc_id in ids:
            self.docs.pop(doc_id, None)

    async def list_page_chunks(self, *, filter: str, top: int) -> list[dict[str, Any]]:
        self.page_filters.append(filter)
        terms = dict(re.findall(r"(\w+) eq '([^']*)'", filter))
        page = int(filter.rsplit(" and page eq ", 1)[1])
        return [
            d
            for d in self.docs.values()
            if d["page"] == page and all(d[k] == v for k, v in terms.items())
        ][:top]

    async def search(
        self, *, text: str, vector: list[float], filter: str, top: int
    ) -> list[dict[str, Any]]:
        self.filters.append(filter)
        terms = dict(re.findall(r"(\w+) eq '([^']*)'", filter))
        query = _words(text)
        hits = [d for d in self.docs.values() if all(d[k] == v for k, v in terms.items())]
        hits = [d for d in hits if query & _words(d["content"])]
        hits.sort(key=lambda d: -len(query & _words(d["content"])))
        return [{k: v for k, v in d.items() if k != "vector"} for d in hits[:top]]


def _blocks(path: Path, scanned: dict[str, str]) -> list[Block]:
    if path.suffix == ".pdf":
        if path.name in scanned:
            return [Block(scanned[path.name], "vision", page=1)]
        pages = PdfReader(path).pages
        return [Block(p.extract_text(), "layout", page=n) for n, p in enumerate(pages, 1)]
    if path.suffix == ".docx":
        return extract_docx(path.read_bytes())
    return extract_xlsx(path.read_bytes())


@dataclass
class FixturePackage:
    name: str
    expected: dict[str, Any]
    files: list[PackageFile]
    index: OverlapIndex
    schema: FieldSchema
    markers: dict[FieldKey, str]
    # Label field_id -> field ids produced by the template parser, matched by location.
    field_ids: dict[str, list[str]] = field(default_factory=dict)


def build_package(
    name: str, package_id: str = PACKAGE_ID, index: OverlapIndex | None = None
) -> FixturePackage:
    """``package_id`` and a shared ``index`` let several packages live in one index."""
    root = FIXTURES / name
    expected: dict[str, Any] = json.loads((root / "expected.json").read_text("utf-8"))
    # The OCR text of the scanned page, shaped like the vision transcription: its printed title
    # (tools/build_fixtures.py), the labelled value and the other printed line, one paragraph per
    # line. Only the title names the line item.
    scanned = {
        Path(s["file"]).name: "\n\n".join(
            [
                "Datasheet addendum for PSV-103",
                s["ocr_expected_text"],
                "Operating temperature: 180 C",
            ]
        )
        for s in expected.get("adversarial", {}).get("scanned_pages", [])
    }
    files: list[PackageFile] = []
    index = index if index is not None else OverlapIndex()
    for n, entry in enumerate(e for e in expected["files"] if e["role"] == "source"):
        path = root / entry["path"]
        data = path.read_bytes()
        file = PackageFile(
            id=f"f{n}",
            name=entry["path"],
            sha256=hashlib.sha256(data).hexdigest(),
            mime_type="application/octet-stream",
            doc_type=entry.get("doc_type"),
            document_number=entry.get("document_number"),
            revision=entry.get("revision"),
            duplicate_of=entry.get("duplicate_of"),
        )
        files.append(file)
        if file.duplicate_of:  # duplicates are not indexed (ING-03)
            continue
        for chunk in chunk_blocks(package_id, file.id, _blocks(path, scanned), 2000):
            index.docs[chunk.id] = to_document(chunk, file, [0.0] * DIMS)

    template = root / expected["template"]
    if template.suffix == ".xlsx":
        parsed = parse_xlsx_template(template, "template")
        schema, markers = parsed.schema, xlsx_markers(parsed, template.read_bytes())
    else:
        form = parse_docx_form(template, "template")
        schema, markers = form.schema, docx_markers(form)
    by_location = {f.location: f.field_id for f in schema.fields}
    field_ids = {
        f["field_id"]: _parsed_ids(f["location"], by_location)
        for f in expected["field_schema"]["fields"]
    }
    return FixturePackage(name, expected, files, index, schema, markers, field_ids)


def _parsed_ids(location: str, by_location: dict[str, str]) -> list[str]:
    """Parsed field ids for a label location; a row range (``table4/row2:3/...``) is one per row.

    Raises when the template parse has no matching field, so a label is never dropped silently.
    """
    if location in by_location:
        return [by_location[location]]
    match = re.fullmatch(r"(table\d+)/row(\d+):(\d+)/(col[\d:]+)", location)
    if match:
        table, first, last, cols = match.groups()
        rows = [f"{table}/row{r}/{cols}" for r in range(int(first), int(last) + 1)]
        if all(r in by_location for r in rows):
            return [by_location[r] for r in rows]
    raise ValueError(f"template parse has no field for label location {location}")
