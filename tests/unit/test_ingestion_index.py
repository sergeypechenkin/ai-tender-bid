"""Search indexing with fake embeddings and an in-memory index (no live Azure)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.ingestion.extract import (
    Block,
    ExtractionOutcome,
    LayoutPage,
    extract_file,
    output_path,
)
from src.ingestion.index import (
    AzureSearchChunkIndex,
    Embeddings,
    FoundryEmbedder,
    IndexOutcome,
    chunk_blocks,
    chunk_id,
    file_filter,
    index_file,
    package_filter,
    search_package,
    split_text,
)
from src.shared.config import Settings
from src.shared.schemas import PackageFile

FIX = Path(__file__).parent.parent / "fixtures"
A_SRC = FIX / "package_a_xlsx_quote" / "sources"
B_SRC = FIX / "package_b_docx_form" / "sources"
DIMS = 8
SETTINGS = Settings(embedding_dimensions=DIMS, index_chunk_max_chars=300)


class FakeStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def read(self, path: str) -> bytes | None:
        return self.blobs.get(path)

    async def write(self, path: str, data: bytes) -> None:
        self.blobs[path] = data


class NoLayout:
    async def analyze(self, data: bytes) -> list[LayoutPage]:
        raise AssertionError("layout is not used for DOCX/XLSX")


class HashEmbedder:
    """Deterministic bag-of-words vectors so similar text scores higher."""

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: Sequence[str]) -> Embeddings:
        self.calls += 1
        return Embeddings([vectorise(t) for t in texts], input_tokens=len(texts))


def vectorise(text: str) -> list[float]:
    vector = [0.0] * DIMS
    for word in re.findall(r"\w+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIMS] += 1.0
    return vector


class FakeIndex:
    """In-memory ``package-chunks``: key-addressed documents and an OData ``eq``/``and`` filter."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.filters: list[str] = []

    def _match(self, filter: str) -> list[dict[str, Any]]:
        self.filters.append(filter)
        terms = dict(re.findall(r"(\w+) eq '([^']*)'", filter))
        return [d for d in self.docs.values() if all(d[k] == v for k, v in terms.items())]

    async def upsert(self, documents: Sequence[dict[str, Any]]) -> None:
        for doc in documents:
            self.docs[doc["id"]] = dict(doc)

    async def list_ids(self, filter: str) -> list[str]:
        return [d["id"] for d in self._match(filter)]

    async def delete(self, ids: Sequence[str]) -> None:
        for doc_id in ids:
            self.docs.pop(doc_id, None)

    async def search(
        self, *, text: str, vector: list[float], filter: str, top: int
    ) -> list[dict[str, Any]]:
        hits = self._match(filter)
        hits.sort(key=lambda d: -sum(a * b for a, b in zip(d["vector"], vector, strict=True)))
        return [{k: v for k, v in d.items() if k != "vector"} for d in hits[:top]]


def pf(name: str, data: bytes, fid: str, **kw: Any) -> PackageFile:
    return PackageFile(
        id=fid, name=name, sha256=hashlib.sha256(data).hexdigest(), mime_type="x", **kw
    )


async def extracted(
    store: FakeStore, package_id: str, path: Path, fid: str, **kw: Any
) -> PackageFile:
    data = path.read_bytes()
    file = pf(path.name, data, fid, **kw)
    outcome: ExtractionOutcome = await extract_file(
        package_id=package_id,
        file=file,
        data=data,
        store=store,
        layout=NoLayout(),
        vision=None,
        settings=SETTINGS,
    )
    assert outcome.status == "extracted"
    return file


async def index(
    store: FakeStore, idx: FakeIndex, package_id: str, file: PackageFile
) -> IndexOutcome:
    return await index_file(
        package_id=package_id,
        file=file,
        outputs=store,
        embedder=HashEmbedder(),
        index=idx,
        settings=SETTINGS,
    )


# --------------------------------------------------------------------------------------
# Chunking
# --------------------------------------------------------------------------------------


def test_split_text_keeps_lines_and_respects_limit() -> None:
    text = "\n".join(f"| row {i} | value {i} |" for i in range(30))
    pieces = split_text(text, 100)
    assert len(pieces) > 1
    assert all(len(p) <= 100 for p in pieces)
    assert "\n".join(pieces) == text


def test_split_text_hard_splits_long_lines_and_drops_blank() -> None:
    assert split_text("  \n\n", 50) == []
    long = "word " * 100
    pieces = split_text(long, 50)
    assert all(len(p) <= 50 for p in pieces)
    assert " ".join(pieces).split() == long.split()
    assert split_text("x" * 120, 50) == ["x" * 50, "x" * 50, "x" * 20]


def test_chunks_carry_location_metadata_and_stable_ids() -> None:
    blocks = [
        Block("page one text", "layout", page=1),
        Block("table text", "native", locator="table 2", section="Pricing"),
        Block("y" * 250 + "\n" + "z" * 250, "native", locator="paragraph 4", section="Scope"),
    ]
    chunks = chunk_blocks("pkg", "f1", blocks, 300)
    assert [(c.page, c.locator, c.section) for c in chunks] == [
        (1, None, None),
        (None, "table 2", "Pricing"),
        (None, "paragraph 4", "Scope"),
        (None, "paragraph 4", "Scope"),
    ]
    assert [c.ordinal for c in chunks] == [0, 1, 2, 3]
    assert len({c.id for c in chunks}) == 4
    assert chunks == chunk_blocks("pkg", "f1", blocks, 300)
    assert chunk_id("pkg", "f1", 0) != chunk_id("other", "f1", 0)


# --------------------------------------------------------------------------------------
# Idempotent indexing on fixtures
# --------------------------------------------------------------------------------------


async def test_reindexing_fixtures_creates_no_duplicates() -> None:
    store, idx = FakeStore(), FakeIndex()
    files = [
        await extracted(
            store, "pkg-a", A_SRC / "general_notes.docx", "f1", doc_type="form", revision="B"
        ),
        await extracted(store, "pkg-a", B_SRC / "scope_of_supply.xlsx", "f2"),
    ]
    first = [await index(store, idx, "pkg-a", f) for f in files]
    snapshot = json.dumps(idx.docs, sort_keys=True)
    assert all(o.chunk_count > 0 and o.deleted_count == 0 and o.complete for o in first)
    assert len(idx.docs) == sum(o.chunk_count for o in first)

    second = [await index(store, idx, "pkg-a", f) for f in files]
    assert [o.chunk_count for o in second] == [o.chunk_count for o in first]
    assert all(o.deleted_count == 0 for o in second)
    assert json.dumps(idx.docs, sort_keys=True) == snapshot

    docs = [d for d in idx.docs.values() if d["file_id"] == "f1"]
    assert {(d["doc_type"], d["revision"]) for d in docs} == {("form", "B")}
    assert all(len(d["vector"]) == DIMS and d["content"].strip() for d in docs)
    assert any(d["locator"] for d in idx.docs.values())


async def test_reindex_removes_entries_that_are_no_longer_produced() -> None:
    store, idx = FakeStore(), FakeIndex()
    file = await extracted(store, "pkg-a", B_SRC / "tender_conditions_rev1.docx", "f2")
    first = await index(store, idx, "pkg-a", file)
    assert first.chunk_count > 1
    path = output_path(SETTINGS, "pkg-a", "f2")
    doc = json.loads(store.blobs[path])
    doc["blocks"] = doc["blocks"][:1]
    store.blobs[path] = json.dumps(doc).encode()

    second = await index(store, idx, "pkg-a", file)
    assert second.deleted_count == first.chunk_count - second.chunk_count > 0
    assert len(idx.docs) == second.chunk_count


async def test_duplicates_missing_and_mismatched_outputs() -> None:
    store, idx = FakeStore(), FakeIndex()
    file = await extracted(store, "pkg-a", A_SRC / "general_notes.docx", "f1")
    dup = file.model_copy(update={"id": "f9", "duplicate_of": "f1"})
    assert (await index(store, idx, "pkg-a", dup)).status == "skipped_duplicate"
    assert not idx.docs
    with pytest.raises(ValueError, match="not found"):
        await index(store, idx, "pkg-a", file.model_copy(update={"id": "f3"}))
    with pytest.raises(ValueError, match="does not match"):
        await index(store, idx, "pkg-a", file.model_copy(update={"sha256": "0" * 64}))
    with pytest.raises(ValueError, match="does not match"):
        # An output copied under another package must not be indexed into it.
        store.blobs[output_path(SETTINGS, "pkg-b", "f1")] = store.blobs[
            output_path(SETTINGS, "pkg-a", "f1")
        ]
        await index(store, idx, "pkg-b", file)


async def test_incomplete_extraction_is_indexed_and_flagged() -> None:
    store, idx = FakeStore(), FakeIndex()
    file = await extracted(store, "pkg-a", A_SRC / "general_notes.docx", "f1")
    path = output_path(SETTINGS, "pkg-a", "f1")
    doc = json.loads(store.blobs[path])
    doc["complete"] = False
    store.blobs[path] = json.dumps(doc).encode()
    outcome = await index(store, idx, "pkg-a", file)
    assert outcome.complete is False and outcome.chunk_count > 0


async def test_embedding_dimension_mismatch_fails_before_writing() -> None:
    store, idx = FakeStore(), FakeIndex()
    file = await extracted(store, "pkg-a", A_SRC / "general_notes.docx", "f1")
    with pytest.raises(ValueError, match="dimensions"):
        await index_file(
            package_id="pkg-a",
            file=file,
            outputs=store,
            embedder=HashEmbedder(),
            index=idx,
            settings=Settings(embedding_dimensions=DIMS + 1),
        )
    assert not idx.docs


async def test_embeddings_are_requested_in_batches() -> None:
    store, idx, embedder = FakeStore(), FakeIndex(), HashEmbedder()
    file = await extracted(store, "pkg-a", B_SRC / "tender_conditions_rev1.docx", "f2")
    settings = Settings(
        embedding_dimensions=DIMS, index_chunk_max_chars=100, index_embedding_batch_size=2
    )
    outcome = await index_file(
        package_id="pkg-a",
        file=file,
        outputs=store,
        embedder=embedder,
        index=idx,
        settings=settings,
    )
    assert outcome.chunk_count > 2
    assert embedder.calls == -(-outcome.chunk_count // 2)
    assert outcome.input_tokens == outcome.chunk_count


# --------------------------------------------------------------------------------------
# Package isolation
# --------------------------------------------------------------------------------------


async def test_retrieval_for_one_package_never_returns_another_package() -> None:
    store, idx = FakeStore(), FakeIndex()
    for package_id in ("pkg-a", "pkg-b"):
        # Same file bytes and ids in both packages: only package_id tells them apart.
        file = await extracted(store, package_id, A_SRC / "general_notes.docx", "f1")
        await index(store, idx, package_id, file)
    other = await extracted(store, "pkg-b", B_SRC / "scope_of_supply.xlsx", "f2")
    await index(store, idx, "pkg-b", other)
    assert {d["package_id"] for d in idx.docs.values()} == {"pkg-a", "pkg-b"}

    for package_id in ("pkg-a", "pkg-b"):
        hits = await search_package(
            index=idx,
            embedder=HashEmbedder(),
            settings=SETTINGS,
            package_id=package_id,
            query="notes scope supply",
            top=1000,
        )
        assert hits and {h["package_id"] for h in hits} == {package_id}
        assert idx.filters[-1] == package_filter(package_id)
    only_a = await search_package(
        index=idx,
        embedder=HashEmbedder(),
        settings=SETTINGS,
        package_id="pkg-a",
        query="x",
        top=1000,
    )
    assert {h["file_id"] for h in only_a} == {"f1"}


async def test_search_drops_hits_from_other_packages() -> None:
    class LeakyIndex(FakeIndex):
        async def search(
            self, *, text: str, vector: list[float], filter: str, top: int
        ) -> list[dict[str, Any]]:
            return [
                {"package_id": "pkg-a", "content": "ok"},
                {"package_id": "pkg-b", "content": "no"},
            ]

    hits = await search_package(
        index=LeakyIndex(),
        embedder=HashEmbedder(),
        settings=SETTINGS,
        package_id="pkg-a",
        query="q",
    )
    assert hits == [{"package_id": "pkg-a", "content": "ok"}]


@pytest.mark.parametrize("bad", ["", "a'b", "x' or package_id ne 'x", "a b", "a" * 129])
def test_filters_reject_unsafe_identifiers(bad: str) -> None:
    with pytest.raises(ValueError, match="Unsafe identifier"):
        package_filter(bad)
    with pytest.raises(ValueError, match="Unsafe identifier"):
        file_filter("pkg", bad)


def test_filters_are_scoped_to_the_package() -> None:
    assert package_filter("pkg-1") == "package_id eq 'pkg-1'"
    assert file_filter("pkg-1", "f.1") == "package_id eq 'pkg-1' and file_id eq 'f.1'"


# --------------------------------------------------------------------------------------
# Azure adapters (fakes for the SDK clients)
# --------------------------------------------------------------------------------------


class _Paged:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def __aiter__(self) -> _Paged:
        self._iter = iter(self._items)
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class FakeSearchClient:
    def __init__(self, succeeded: bool = True) -> None:
        self.succeeded = succeeded
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def merge_or_upload_documents(self, **kw: Any) -> list[Any]:
        self.calls.append(("merge", kw))
        return [SimpleNamespace(succeeded=self.succeeded) for _ in kw["documents"]]

    async def delete_documents(self, **kw: Any) -> list[Any]:
        self.calls.append(("delete", kw))
        return []

    async def search(self, **kw: Any) -> _Paged:
        self.calls.append(("search", kw))
        return _Paged([{"id": "a"}, {"id": "b"}])


async def test_search_adapter_uses_merge_filter_and_prefilter() -> None:
    client = FakeSearchClient()
    adapter = AzureSearchChunkIndex(client)
    await adapter.upsert([{"id": "a"}])
    assert await adapter.list_ids("package_id eq 'p'") == ["a", "b"]
    await adapter.delete([])
    await adapter.delete(["a"])
    hits = await adapter.search(text="q", vector=[0.1], filter="package_id eq 'p'", top=3)
    assert hits == [{"id": "a"}, {"id": "b"}]
    names = [name for name, _ in client.calls]
    assert names == ["merge", "search", "delete", "search"]
    query = client.calls[-1][1]
    assert query["filter"] == "package_id eq 'p'"
    assert query["vector_filter_mode"] == "preFilter"
    assert query["vector_queries"][0].fields == "vector"
    assert "vector" not in query["select"]


async def test_search_adapter_fails_when_documents_are_rejected() -> None:
    with pytest.raises(RuntimeError, match="rejected 1"):
        await AzureSearchChunkIndex(FakeSearchClient(succeeded=False)).upsert([{"id": "a"}])


class _OpenAI:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.embeddings = SimpleNamespace(create=self._create)

    async def __aenter__(self) -> _OpenAI:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def _create(self, **kw: Any) -> Any:
        self.kwargs = kw
        data = [
            SimpleNamespace(index=1, embedding=[2, 2]),
            SimpleNamespace(index=0, embedding=[1, 1]),
        ]
        return SimpleNamespace(data=data, usage=SimpleNamespace(prompt_tokens=7))


async def test_foundry_embedder_orders_results_and_reports_tokens() -> None:
    openai = _OpenAI()
    project = SimpleNamespace(get_openai_client=lambda: openai)
    result = await FoundryEmbedder(project, "embeddings").embed(["a", "b"])
    assert result == Embeddings([[1.0, 1.0], [2.0, 2.0]], 7)
    assert openai.kwargs == {"model": "embeddings", "input": ["a", "b"]}


async def test_no_content_logged(caplog: pytest.LogCaptureFixture) -> None:
    store, idx = FakeStore(), FakeIndex()
    file = await extracted(store, "pkg-a", A_SRC / "general_notes.docx", "f1")
    with caplog.at_level(logging.DEBUG):
        await index(store, idx, "pkg-a", file)
    text = " ".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert "index.done" in text
    sample = next(iter(idx.docs.values()))["content"].split()[0]
    assert len(sample) > 3 and sample not in text
