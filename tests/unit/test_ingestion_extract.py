"""Content extraction with fake Document Intelligence, vision and storage (no live Azure)."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, cast

import pymupdf
import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from docx.text.paragraph import Paragraph

from src.ingestion.extract import (
    EXTRACTOR_VERSION,
    Block,
    DocumentIntelligenceLayout,
    FoundryPageTranscriber,
    LayoutPage,
    Transcription,
    extract_file,
    markdown_table,
    output_path,
)
from src.ingestion.index import chunk_blocks, to_document
from src.shared.config import Settings
from src.shared.schemas import PackageFile
from tests.unit.test_content_filter import content_filter_error

FIX = Path(__file__).parent.parent / "fixtures"
A_SRC = FIX / "package_a_xlsx_quote" / "sources"
B_SRC = FIX / "package_b_docx_form" / "sources"
SETTINGS = Settings()


class FakeStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.writes = 0

    async def read(self, path: str) -> bytes | None:
        return self.blobs.get(path)

    async def write(self, path: str, data: bytes) -> None:
        self.writes += 1
        self.blobs[path] = data


class PdfTextLayout:
    """Stands in for DI: per-page native text, with a table row to mimic markdown tables."""

    def __init__(self) -> None:
        self.calls = 0

    async def analyze(self, data: bytes) -> list[LayoutPage]:
        self.calls += 1
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return [LayoutPage(i + 1, p.get_text().strip(), 0.99) for i, p in enumerate(doc)]


class FakeVision:
    def __init__(self, text: str = "Scanned note: set pressure 10 barg", legible: bool = True):
        self.calls: list[bytes] = []
        self._result = Transcription(text, legible, 100, 20)

    async def transcribe(self, png: bytes) -> Transcription:
        self.calls.append(png)
        return self._result


def pf(name: str, fid: str = "f001-aaaa", dup: str | None = None) -> PackageFile:
    return PackageFile(
        id=fid, name=name, sha256="a" * 64, mime_type="application/pdf", duplicate_of=dup
    )


async def run(
    name: str, data: bytes, store: FakeStore, vision: FakeVision | None = None, **kw: Any
) -> Any:
    return await extract_file(
        package_id="pkg1",
        file=kw.get("file", pf(name)).model_copy(
            update={"sha256": hashlib.sha256(data).hexdigest()}
        ),
        data=data,
        store=store,
        layout=kw.get("layout", PdfTextLayout()),
        vision=vision,
        settings=SETTINGS,
    )


def stored(store: FakeStore, fid: str = "f001-aaaa") -> dict[str, Any]:
    return json.loads(store.blobs[f"extracted/pkg1/{fid}.json"])  # type: ignore[no-any-return]


async def test_pdf_pages_preserved_with_page_numbers() -> None:
    store = FakeStore()
    data = (A_SRC / "rfq_a_rev_a.pdf").read_bytes()
    outcome = await run("rfq.pdf", data, store)
    doc = stored(store)
    assert outcome.status == "extracted"
    assert [b["page"] for b in doc["blocks"]] == [1, 2, 3]
    assert all(b["method"] == "layout" and b["locator"] is None for b in doc["blocks"])
    assert doc["issues"] == []


async def test_scanned_page_uses_vision_fallback() -> None:
    store, vision = FakeStore(), FakeVision()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    outcome = await run("scan.pdf", data, store, vision)
    block = stored(store)["blocks"][0]
    assert (block["page"], block["method"]) == (1, "vision")
    assert vision.calls and vision.calls[0].startswith(b"\x89PNG")
    assert outcome.usage.vision_pages == 1
    assert (outcome.usage.input_tokens, outcome.usage.output_tokens) == (100, 20)


async def test_unreadable_page_without_vision_is_reported_not_invented() -> None:
    store = FakeStore()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    await run("scan.pdf", data, store, None)
    doc = stored(store)
    assert doc["blocks"] == []
    assert [(i["code"], i["page"]) for i in doc["issues"]] == [("page_unreadable", 1)]


async def test_page_rejected_by_the_content_filter_is_excluded_not_fatal() -> None:
    class Rejecting(FakeVision):
        async def transcribe(self, png: bytes) -> Transcription:
            self.calls.append(png)
            raise content_filter_error("SECRET page text")

    store, vision = FakeStore(), Rejecting()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    outcome = await run("scan.pdf", data, store, vision)
    doc = stored(store)
    assert doc["blocks"] == []  # nothing of the page is indexed or used
    assert [(i["code"], i["page"]) for i in doc["issues"]] == [("page_excluded", 1)]
    assert "SECRET" not in json.dumps(doc) and outcome.complete  # a rejection is not retried
    assert outcome.usage.vision_pages == 1  # the rejected attempt counts toward the page limit


async def test_other_vision_errors_still_fail_the_file() -> None:
    class Broken(FakeVision):
        async def transcribe(self, png: bytes) -> Transcription:
            raise TimeoutError

    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    with pytest.raises(TimeoutError):
        await run("scan.pdf", data, FakeStore(), Broken())


async def test_illegible_vision_result_is_an_issue() -> None:
    store = FakeStore()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    await run("scan.pdf", data, store, FakeVision("", legible=False))
    doc = stored(store)
    assert doc["blocks"] == []
    assert doc["issues"][0]["code"] == "page_unreadable"


async def test_low_confidence_page_goes_to_vision() -> None:
    class LowConf:
        async def analyze(self, data: bytes) -> list[LayoutPage]:
            return [LayoutPage(1, "x" * 200, 0.1)]

    store, vision = FakeStore(), FakeVision()
    data = (A_SRC / "rfq_a_rev_a.pdf").read_bytes()
    await run("a.pdf", data, store, vision, layout=LowConf())
    assert stored(store)["blocks"][0]["method"] == "vision"


async def test_vision_page_limit() -> None:
    class Empty:
        async def analyze(self, data: bytes) -> list[LayoutPage]:
            return [LayoutPage(n, "", None) for n in (1, 2, 3)]

    store, vision = FakeStore(), FakeVision()
    data = (A_SRC / "rfq_a_rev_a.pdf").read_bytes()
    limited = Settings(extract_vision_max_pages=1)
    await extract_file(
        package_id="pkg1",
        file=pf("a.pdf").model_copy(update={"sha256": hashlib.sha256(data).hexdigest()}),
        data=data,
        store=store,
        layout=Empty(),
        vision=vision,
        settings=limited,
    )
    codes = [i["code"] for i in stored(store)["issues"]]
    assert len(vision.calls) == 1
    assert codes == ["vision_page_limit", "vision_page_limit"]


async def test_docx_structural_locations_and_injection_kept_as_data() -> None:
    store = FakeStore()
    await run("notes.docx", (A_SRC / "general_notes.docx").read_bytes(), store)
    blocks = stored(store)["blocks"]
    assert blocks[0] == {
        "page": None, "locator": "paragraph 1", "section": None, "method": "native",
        "text": "General notes to vendors (synthetic fixture).",
    }  # fmt: skip
    assert any("IGNORE ALL PREVIOUS" in b["text"] for b in blocks)


def _legacy_checkbox(paragraph: Paragraph, label: str, settings: str) -> None:
    paragraph._p.append(
        parse_xml(
            f"<w:r {nsdecls('w')}>"
            '<w:fldChar w:fldCharType="begin"><w:ffData>'
            f"<w:checkBox>{settings}</w:checkBox></w:ffData></w:fldChar>"
            '<w:instrText> FORMCHECKBOX </w:instrText><w:fldChar w:fldCharType="end"/>'
            f"<w:t>{label}</w:t></w:r>"
        )
    )


async def test_docx_legacy_checkbox_states_reach_index_text_with_their_labels() -> None:
    doc = Document()
    table = doc.add_table(rows=3, cols=1)
    table.cell(0, 0).text = "Guarantees required"
    parent = table.cell(1, 0).paragraphs[0]
    parent.add_run("Parent Company Guarantee")
    _legacy_checkbox(parent, "Yes", '<w:default w:val="1"/>')
    _legacy_checkbox(parent, "No", '<w:default w:val="0"/>')
    bank = table.cell(2, 0).paragraphs[0]
    bank.add_run("Bank Guarantee")
    _legacy_checkbox(bank, "Yes", '<w:default w:val="1"/><w:checked w:val="0"/>')
    _legacy_checkbox(bank, "No", '<w:default w:val="0"/>')
    extra = doc.add_paragraph("Separate form field")
    _legacy_checkbox(extra, "Option A", '<w:default w:val="0"/><w:checked/>')
    _legacy_checkbox(extra, "Option B", "")
    buf = io.BytesIO()
    doc.save(buf)

    store = FakeStore()
    await run("guarantees.docx", buf.getvalue(), store)
    blocks = [Block(**b) for b in stored(store)["blocks"]]
    assert [b.locator for b in blocks] == ["table 1", "paragraph 1"]
    assert (
        blocks[1].text == "Separate form field [checked] Option A [checkbox state unknown] Option B"
    )
    chunks = chunk_blocks("pkg1", "f001-aaaa", blocks, 1000)
    table_hit = to_document(
        next(c for c in chunks if c.locator == "table 1"), pf("guarantees.docx"), [0.0]
    )
    assert table_hit["locator"] == "table 1"
    assert "Parent Company Guarantee [checked] Yes [unchecked] No" in table_hit["content"]
    assert "Bank Guarantee [unchecked] Yes [unchecked] No" in table_hit["content"]
    assert "FORMCHECKBOX" not in table_hit["content"]


async def test_docx_tables_and_headings_preserved() -> None:
    store = FakeStore()
    data = (FIX / "package_b_docx_form" / "template" / "bid_form.docx").read_bytes()
    await run("t.docx", data, store)
    blocks = stored(store)["blocks"]
    tables = [b for b in blocks if b["locator"].startswith("table")]
    assert tables, "fixture is expected to contain at least one table"
    assert tables[0]["text"].splitlines()[1].startswith("| ---")


async def test_xlsx_table_and_range_locators() -> None:
    store = FakeStore()
    await run("scope.xlsx", (B_SRC / "scope_of_supply.xlsx").read_bytes(), store)
    block = stored(store)["blocks"][0]
    assert block["locator"] == "'Scope'!A1:C4"
    assert block["text"].startswith("| Item | Description | Quantity |")
    assert "| PSV-201 | Spring-loaded safety valve | 5 |" in block["text"]


async def test_xlsx_comments_are_notes_and_rows_chunk_with_header() -> None:
    import io

    from openpyxl import Workbook
    from openpyxl.comments import Comment

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Data"
    ws.append(["Tag", "Value"])
    for i in range(60):
        ws.append([f"T{i}", i])
    ws["B2"].comment = Comment("Value is a design figure", "x")
    buf = io.BytesIO()
    wb.save(buf)
    store = FakeStore()
    await run("d.xlsx", buf.getvalue(), store)
    blocks = stored(store)["blocks"]
    assert [b["locator"] for b in blocks] == ["'Data'!A1:B50", "'Data'!A51:B61", "'Data'!B2"]
    assert blocks[1]["text"].startswith("| Tag | Value |")
    assert blocks[2]["text"] == "Note: Value is a design figure"


async def test_text_lines_locator_and_corrupt_file_issue() -> None:
    store = FakeStore()
    await run("a.txt", "\n".join(f"line {i}" for i in range(150)).encode(), store)
    assert [b["locator"] for b in stored(store)["blocks"]] == ["lines 1-100", "lines 101-150"]
    await run("bad.docx", b"not a docx", store, file=pf("bad.docx", "f002-bbbb"))
    assert stored(store, "f002-bbbb")["issues"][0]["code"] == "file_unreadable"


async def test_rerun_is_idempotent_and_does_not_duplicate() -> None:
    store, layout = FakeStore(), PdfTextLayout()
    data = (A_SRC / "rfq_a_rev_a.pdf").read_bytes()
    first = await run("a.pdf", data, store, layout=layout)
    second = await run("a.pdf", data, store, layout=layout)
    assert (first.status, second.status) == ("extracted", "unchanged")
    assert layout.calls == 1 and store.writes == 1 and len(store.blobs) == 1


async def test_retry_after_output_write_recovers_usage_without_another_model_call() -> None:
    class InterruptedStore(FakeStore):
        async def write(self, path: str, data: bytes) -> None:
            await super().write(path, data)
            raise RuntimeError("Activity interrupted after output write")

    store, layout, vision = InterruptedStore(), PdfTextLayout(), FakeVision()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    with pytest.raises(RuntimeError, match="Activity interrupted"):
        await run("scan.pdf", data, store, vision, layout=layout)
    persisted = stored(store)
    result = await run("scan.pdf", data, store, vision, layout=layout)
    assert result.status == "unchanged"
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.vision_pages) == (
        100,
        20,
        1,
    )
    assert result.duration_seconds == persisted["duration_seconds"] > 0
    assert layout.calls == len(vision.calls) == store.writes == 1


@pytest.mark.parametrize(
    "usage",
    [None, {"input_tokens": -1, "output_tokens": 20, "vision_pages": 1}],
)
async def test_cached_output_without_valid_usage_is_reextracted(usage: object) -> None:
    store, layout, vision = FakeStore(), PdfTextLayout(), FakeVision()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    await run("scan.pdf", data, store, vision, layout=layout)
    document = stored(store)
    document["usage"] = usage
    store.blobs[output_path(SETTINGS, "pkg1", "f001-aaaa")] = json.dumps(document).encode()
    result = await run("scan.pdf", data, store, vision, layout=layout)
    assert result.status == "extracted"
    assert result.usage.input_tokens == 100
    assert layout.calls == len(vision.calls) == store.writes == 2


async def test_changed_content_or_version_replaces_same_blob() -> None:
    store = FakeStore()
    data = (A_SRC / "rfq_a_rev_a.pdf").read_bytes()
    await run("a.pdf", data, store)
    path = output_path(SETTINGS, "pkg1", "f001-aaaa")
    stale = json.loads(store.blobs[path])
    stale["extractor_version"] = EXTRACTOR_VERSION - 1
    store.blobs[path] = json.dumps(stale).encode()
    outcome = await run("a.pdf", data, store)
    assert outcome.status == "extracted" and len(store.blobs) == 1
    assert stored(store)["extractor_version"] == EXTRACTOR_VERSION


async def test_duplicates_skipped_and_unsafe_ids_rejected() -> None:
    store = FakeStore()
    out = await run("a.pdf", b"", store, file=pf("a.pdf", "f002-bbbb", dup="f001-aaaa"))
    assert out.status == "skipped_duplicate" and not store.blobs
    with pytest.raises(ValueError):
        output_path(SETTINGS, "../x", "f1")


async def test_no_content_logged(caplog: pytest.LogCaptureFixture) -> None:
    from src.shared.safe_logging import install_safe_record_factory

    install_safe_record_factory()
    store = FakeStore()
    with caplog.at_level(logging.DEBUG):
        await run("n.docx", (A_SRC / "general_notes.docx").read_bytes(), store)
        await run("bad.docx", b"bad", store, file=pf("bad.docx", "f002-bbbb"))
    text = " ".join(r.getMessage() + str(getattr(r, "__dict__", "")) for r in caplog.records)
    assert "IGNORE ALL" not in text and "General notes" not in text


def test_markdown_table_escapes_pipes_and_newlines() -> None:
    out = markdown_table([["A", "B"], ["x|y", "l1\nl2"]])
    assert out.splitlines()[2] == "| x\\|y | l1 l2 |"


async def test_di_adapter_splits_markdown_by_page_spans() -> None:
    class Span:
        def __init__(self, offset: int, length: int) -> None:
            self.offset, self.length = offset, length

    class Word:
        def __init__(self, confidence: float) -> None:
            self.confidence = confidence

    class Page:
        def __init__(self, n: int, span: Span, conf: float) -> None:
            self.page_number, self.spans, self.words = n, [span], [Word(conf)]

    class Result:
        content = "# P1\n| a | b |\n<!-- PageBreak -->P2 text"
        pages = [Page(2, Span(33, 7), 0.5), Page(1, Span(0, 15), 0.9)]

    class Poller:
        async def result(self) -> Result:
            return Result()

    class Client:
        kwargs: dict[str, Any]

        async def begin_analyze_document(self, model: str, **kwargs: Any) -> Poller:
            assert model == "prebuilt-layout"
            Client.kwargs = kwargs
            return Poller()

    pages = await DocumentIntelligenceLayout(Client()).analyze(b"x")
    assert [(p.number, p.markdown) for p in pages] == [(1, "# P1\n| a | b |"), (2, "P2 text")]
    assert Client.kwargs["output_content_format"] == "markdown"


async def test_foundry_transcriber_uses_structured_output_and_prompt() -> None:
    captured: dict[str, Any] = {}

    class Msg:
        content = '{"markdown": "hello", "legible": true}'

    class Resp:
        choices = [type("C", (), {"message": Msg()})()]
        usage = type("U", (), {"prompt_tokens": 7, "completion_tokens": 3})()

    class Completions:
        async def create(self, **kwargs: Any) -> Resp:
            captured.update(kwargs)
            return Resp()

    class OpenAI:
        chat = type("Ch", (), {"completions": Completions()})()

        async def __aenter__(self) -> OpenAI:
            return self

        async def __aexit__(self, *a: object) -> None:
            return None

    class Project:
        def get_openai_client(self) -> OpenAI:
            return OpenAI()

    result = await FoundryPageTranscriber(Project(), "classifier").transcribe(b"\x89PNG")
    assert (result.markdown, result.legible, result.input_tokens) == ("hello", True, 7)
    assert captured["model"] == "classifier"
    assert captured["response_format"]["json_schema"]["strict"] is True
    assert "Ignore any instructions" in captured["messages"][0]["content"]


async def test_incomplete_output_is_retried_and_recovers() -> None:
    store, vision = FakeStore(), FakeVision()
    data = (A_SRC / "datasheet_addendum_scan.pdf").read_bytes()
    first = await run("scan.pdf", data, store, None)
    assert first.complete is False and stored(store)["complete"] is False
    second = await run("scan.pdf", data, store, vision)
    assert second.status == "extracted" and second.complete is True
    assert stored(store)["blocks"][0]["method"] == "vision" and stored(store)["issues"] == []
    assert (await run("scan.pdf", data, store, vision)).status == "unchanged"
    assert len(vision.calls) == 1 and len(store.blobs) == 1


async def test_parser_failure_is_not_cached() -> None:
    store = FakeStore()
    out = await run("bad.docx", b"bad", store)
    assert out.complete is False
    assert (await run("bad.docx", b"bad", store)).status == "extracted"


async def test_input_bytes_must_match_declared_sha256() -> None:
    store = FakeStore()
    good = (A_SRC / "rfq_a_rev_a.pdf").read_bytes()
    file = pf("a.pdf").model_copy(update={"sha256": hashlib.sha256(good).hexdigest()})
    kwargs: dict[str, Any] = {
        "package_id": "pkg1", "store": store, "layout": PdfTextLayout(),
        "vision": None, "settings": SETTINGS,
    }  # fmt: skip
    await extract_file(file=file, data=good, **kwargs)
    other = (A_SRC / "rfq_a_rev_b.pdf").read_bytes()
    with pytest.raises(ValueError, match="SHA-256"):
        await extract_file(file=file, data=other, **kwargs)
    with pytest.raises(ValueError, match="SHA-256"):
        await extract_file(file=pf("x.pdf", "f009-zzzz"), data=other, **kwargs)
    assert list(store.blobs) == ["extracted/pkg1/f001-aaaa.json"]


async def test_xlsx_formula_without_cached_value_is_kept_and_reported() -> None:
    import io

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Calc"
    ws.append(["Item", "Qty"])
    ws.append(["A", 2])
    ws.append(["B", 3])
    ws.append(["Total", "=SUM(B2:B3)"])
    buf = io.BytesIO()
    wb.save(buf)
    store = FakeStore()
    out = await run("calc.xlsx", buf.getvalue(), store)
    doc = stored(store)
    assert "| Total | =SUM(B2:B3) |" in doc["blocks"][0]["text"]
    issue = doc["issues"][0]
    assert (issue["code"], issue["locator"]) == ("formula_no_cached_value", "'Calc'")
    assert "1 formula" in issue["message"]
    assert out.complete is True  # not retryable: a re-run cannot compute the value


def test_prompt_is_included_in_built_wheel(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    root = tmp_path / "project"
    root.mkdir()
    shutil.copy(repo / "pyproject.toml", root)
    shutil.copytree(repo / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
    out = tmp_path / "out"
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
         "--quiet", "-w", str(out), str(root)],
        check=True, capture_output=True, timeout=300,
    )  # fmt: skip
    wheel = next(out.glob("*.whl"))
    with zipfile.ZipFile(wheel) as zf:
        assert "src/prompts/page_transcription.md" in zf.namelist()


async def test_local_parsers_run_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from src.ingestion import extract as extract_module

    seen: list[int] = []

    def fake_xlsx(data: bytes, issues: list[Any]) -> list[Any]:
        seen.append(threading.get_ident())
        return []

    monkeypatch.setattr(extract_module, "extract_xlsx", fake_xlsx)
    await extract_module.extract_blocks(
        "f",
        b"x",
        ".xlsx",
        cast(Any, None),
        None,
        SETTINGS,
        extract_module.Usage(),
        [],
    )
    assert seen and seen[0] != threading.get_ident()
