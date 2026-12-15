"""Catalog ingestion with fake blobs, index, layout and embeddings (no live Azure)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest

from src.ingestion.extract import LayoutPage
from src.shared.config import Settings
from src.suggestions.catalog import (
    CatalogResult,
    Embeddings,
    FoundryEmbedder,
    IndexedChunk,
    SearchCatalogIndex,
    build_documents,
    chunk_blocks,
    chunk_id,
    derive_facets,
    ingest_catalog,
    split_text,
)

CATALOG = Path(__file__).parent.parent / "fixtures" / "catalog"
SETTINGS = Settings()


class FakeBlobs:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    async def list_names(self) -> list[str]:
        return list(self.files)

    async def read(self, name: str) -> bytes:
        return self.files[name]


class FakeIndex:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.upserts = 0
        self.deletes = 0

    async def existing(self) -> list[IndexedChunk]:
        return [IndexedChunk(i, d["chunk_count"]) for i, d in self.docs.items()]

    async def upsert(self, documents: list[dict[str, Any]]) -> None:
        self.upserts += 1
        for document in documents:
            self.docs[document["id"]] = dict(document)

    async def delete(self, ids: list[str]) -> None:
        self.deletes += 1
        for doc_id in ids:
            del self.docs[doc_id]


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls = 0
        self.texts = 0

    async def embed(self, texts: list[str]) -> Embeddings:
        self.calls += 1
        self.texts += len(texts)
        return Embeddings([[0.5, 0.25] for _ in texts], input_tokens=len(texts))


class PdfTextLayout:
    async def analyze(self, data: bytes) -> list[LayoutPage]:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return [LayoutPage(i + 1, p.get_text().strip(), 0.99) for i, p in enumerate(doc)]


class BlankLayout:
    async def analyze(self, data: bytes) -> list[LayoutPage]:
        return [LayoutPage(1, "", None)]


def fixture_files() -> dict[str, bytes]:
    return {
        "u1/product_catalog.pdf": (CATALOG / "product_catalog.pdf").read_bytes(),
        "u2/product_catalog.xlsx": (CATALOG / "product_catalog.xlsx").read_bytes(),
    }


async def run(
    blobs: FakeBlobs, index: FakeIndex, embedder: FakeEmbedder, layout: Any = None
) -> CatalogResult:
    return await ingest_catalog(
        blobs=blobs,
        index=index,
        layout=layout or PdfTextLayout(),
        vision=None,
        embedder=embedder,
        settings=SETTINGS,
    )


def test_split_text_keeps_table_header_on_every_piece() -> None:
    rows = [f"| SV-{n} | A216 WCB |" for n in range(40)]
    table = "\n".join(["| Model | Body |", "| --- | --- |", *rows])
    pieces = split_text(table, 300)
    assert len(pieces) > 1
    assert all(p.startswith("| Model | Body |\n| --- | --- |\n") for p in pieces)
    assert all(len(p) <= 300 for p in pieces)
    assert sum(p.count("A216 WCB") for p in pieces) == 40


def test_split_text_hard_splits_long_lines_and_ignores_blank() -> None:
    assert split_text("   ") == []
    pieces = split_text("x" * 450, 200)
    assert [len(p) for p in pieces] == [200, 200, 50]


def test_facets_are_derived_from_text_and_model_must_be_unambiguous() -> None:
    text = (
        "SV-100-J inlet 3 inch, max set pressure 40 barg, body A216 WCB, "
        "ISO 9001:2015, ASME Section VIII Division 1"
    )
    facets = derive_facets(text, "SV-100")
    assert facets["model"] == "SV-100-J"
    assert facets["product_line"] == "SV-100"
    assert facets["materials"] == ["A216 WCB"]
    assert facets["sizes"] == ["3 inch"]
    assert facets["ratings"] == ["40 barg"]
    assert facets["certifications"] == ["ASME Section VIII Division 1", "ISO 9001:2015"]
    assert derive_facets("SV-100-J and SV-100-L", None)["model"] is None


def test_documents_carry_source_page_locator_and_stable_ids() -> None:
    from src.ingestion.extract import Block

    blocks = [
        Block("SV-100 Series valves", "layout", page=1),
        Block("| a |\n| --- |\n| b |", "native", locator="'Products'!A1:A2"),
    ]
    docs = build_documents("cat.pdf", "ab" * 32, chunk_blocks(blocks), complete=True)
    assert [d["id"] for d in docs] == [chunk_id("ab" * 32, 0), chunk_id("ab" * 32, 1)]
    assert docs[0]["source_document"] == "cat.pdf" and docs[0]["page"] == 1
    assert docs[1]["locator"] == "'Products'!A1:A2" and docs[1]["page"] is None
    assert docs[1]["product_line"] == "SV-100"
    assert all(d["chunk_count"] == 2 for d in docs)
    assert {
        d["chunk_count"] for d in build_documents("c", "ab" * 32, chunk_blocks(blocks), False)
    } == {0}


async def test_ingests_fixture_catalog_with_references() -> None:
    index, embedder = FakeIndex(), FakeEmbedder()
    result = await run(FakeBlobs(fixture_files()), index, embedder)
    assert (result.sources, result.ingested, result.unchanged) == (2, 2, 0)
    assert result.chunks_indexed == len(index.docs) == embedder.texts > 0
    names = {d["source_document"] for d in index.docs.values()}
    assert names == {"product_catalog.pdf", "product_catalog.xlsx"}
    pdf = [d for d in index.docs.values() if d["source_document"].endswith(".pdf")]
    assert {d["page"] for d in pdf} == {1, 2}
    assert all(d["vector"] == [0.5, 0.25] for d in index.docs.values())
    xlsx = [d for d in index.docs.values() if d["source_document"].endswith(".xlsx")]
    assert all(d["locator"] and d["page"] is None for d in xlsx)
    assert any(d["model"] == "SV-100-J" or "SV-100-J" in d["content"] for d in xlsx)
    assert any(d["product_line"] == "SV-100" for d in pdf)


async def test_reingestion_is_idempotent_and_skips_unchanged_sources() -> None:
    blobs, index, embedder = FakeBlobs(fixture_files()), FakeIndex(), FakeEmbedder()
    await run(blobs, index, embedder)
    snapshot = {k: dict(v) for k, v in index.docs.items()}
    calls, upserts = embedder.calls, index.upserts

    again = await run(blobs, index, embedder)

    assert index.docs == snapshot
    assert (again.ingested, again.unchanged, again.chunks_indexed, again.chunks_deleted) == (
        0,
        2,
        0,
        0,
    )
    assert (embedder.calls, index.upserts, index.deletes) == (calls, upserts, 0)


async def test_same_content_uploaded_twice_is_indexed_once() -> None:
    files = fixture_files()
    files["u3/renamed_copy.pdf"] = files["u1/product_catalog.pdf"]
    index = FakeIndex()
    result = await run(FakeBlobs(files), index, FakeEmbedder())
    assert result.sources == 2
    assert "renamed_copy.pdf" not in {d["source_document"] for d in index.docs.values()}


async def test_removed_and_replaced_files_lose_their_chunks() -> None:
    files = fixture_files()
    index, embedder = FakeIndex(), FakeEmbedder()
    await run(FakeBlobs(files), index, embedder)
    del files["u2/product_catalog.xlsx"]
    files["u1/product_catalog.pdf"] = files["u1/product_catalog.pdf"] + b"\n%changed"
    result = await run(FakeBlobs(files), index, embedder)
    assert result.chunks_deleted > 0
    assert {d["source_document"] for d in index.docs.values()} == {"product_catalog.pdf"}
    ids = list(index.docs)
    assert len(ids) == len(set(ids)) == result.chunks_indexed


async def test_empty_catalog_is_supported_without_errors() -> None:
    index, embedder = FakeIndex(), FakeEmbedder()
    result = await run(FakeBlobs({}), index, embedder)
    assert (result.sources, result.chunks_indexed, result.chunks_deleted) == (0, 0, 0)
    assert result.issues == [] and embedder.calls == 0 and index.docs == {}

    await run(FakeBlobs(fixture_files()), index, embedder)
    assert index.docs
    cleared = await run(FakeBlobs({}), index, embedder)
    assert index.docs == {} and cleared.chunks_deleted > 0


async def test_unsupported_files_are_reported_not_dropped_silently() -> None:
    files = {**fixture_files(), "u9/notes.txt": b"hello", "u9/legacy.xls": b"x"}
    result = await run(FakeBlobs(files), FakeIndex(), FakeEmbedder())
    assert sorted((i.code, i.blob_name) for i in result.issues) == [
        ("unsupported_type", "u9/legacy.xls"),
        ("unsupported_type", "u9/notes.txt"),
    ]
    assert result.sources == 2


async def test_incomplete_extraction_is_reported_and_retried_next_run() -> None:
    blobs = FakeBlobs({"u1/scan.pdf": (CATALOG / "product_catalog.pdf").read_bytes()})
    index, embedder = FakeIndex(), FakeEmbedder()
    first = await run(blobs, index, embedder, BlankLayout())
    assert first.incomplete == 1
    assert any(i.code == "page_unreadable" for i in first.issues)
    second = await run(blobs, index, embedder, PdfTextLayout())
    assert (second.ingested, second.unchanged) == (1, 0)
    assert {d["chunk_count"] for d in index.docs.values()} == {len(index.docs)}


async def test_catalog_content_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    from src.shared.safe_logging import install_safe_record_factory

    install_safe_record_factory()
    with caplog.at_level(logging.DEBUG):
        await run(FakeBlobs(fixture_files()), FakeIndex(), FakeEmbedder())
    output = " ".join(str(r.__dict__) for r in caplog.records)
    assert "A216" not in output and "product_catalog" not in output


async def test_foundry_embedder_orders_vectors_and_reports_tokens() -> None:
    class Openai:
        async def __aenter__(self) -> Openai:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        class embeddings:  # noqa: N801
            @staticmethod
            async def create(model: str, input: list[str]) -> Any:
                assert model == "emb"
                data = [
                    SimpleNamespace(index=1, embedding=[2.0]),
                    SimpleNamespace(index=0, embedding=[1.0]),
                ]
                return SimpleNamespace(data=data, usage=SimpleNamespace(prompt_tokens=7))

    project = SimpleNamespace(get_openai_client=lambda: Openai())
    embedded = await FoundryEmbedder(project, "emb").embed(["a", "b"])
    assert embedded.vectors == [[1.0], [2.0]] and embedded.input_tokens == 7


async def test_search_adapter_fails_visibly_when_a_chunk_is_rejected() -> None:
    class Client:
        async def merge_or_upload_documents(self, documents: list[dict[str, Any]]) -> list[Any]:
            return [SimpleNamespace(succeeded=True), SimpleNamespace(succeeded=False)]

    with pytest.raises(RuntimeError):
        await SearchCatalogIndex(Client()).upsert([{"id": "a"}, {"id": "b"}])
