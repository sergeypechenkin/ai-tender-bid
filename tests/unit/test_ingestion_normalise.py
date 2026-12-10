from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pymupdf
import pytest

from src.ingestion.normalise import (
    MAX_ENTRIES,
    ConversionUnavailable,
    InputFile,
    normalise_package,
    render_pdf_pages,
    safe_relative_path,
)

PKG = Path(__file__).parents[1] / "fixtures" / "package_a_xlsx_quote"


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _codes(result) -> set[str]:  # type: ignore[no-untyped-def]
    return {i.code for i in result.issues}


def test_fixture_duplicate_in_other_folder_detected() -> None:
    entries = {
        str(p.relative_to(PKG)).replace("\\", "/"): p.read_bytes()
        for p in PKG.rglob("*")
        if p.is_file() and p.suffix in {".pdf", ".docx", ".xlsx"}
    }
    result = normalise_package([InputFile("package.zip", _zip(entries))])
    by_name = {f.path: f for f in result.files}
    copy = by_name["archive/rfq_a_rev_a_copy.pdf"]
    orig = by_name["sources/rfq_a_rev_a.pdf"]
    assert copy.duplicate_of == orig.file_id or orig.duplicate_of == copy.file_id
    assert sum(f.duplicate_of is not None for f in result.files) == 1
    assert by_name["sources/rfq_a_rev_a.pdf"].page_count and not result.issues


@pytest.mark.parametrize("name", ["../evil.pdf", "/abs.pdf", "a/../../b.pdf", "C:/x.pdf"])
def test_unsafe_zip_paths_fail_visibly(name: str) -> None:
    result = normalise_package([InputFile("p.zip", _zip({name: b"x"}))])
    assert "zip_unsafe_path" in _codes(result) and not result.files


def _unix_zip(entries: list[tuple[str, int, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, mode, data in entries:
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = mode << 16
            zf.writestr(info, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        (0o120777, "zip_symlink"),
        (0o010644, "zip_special_entry"),  # named pipe
        (0o140644, "zip_special_entry"),  # socket
        (0o060644, "zip_special_entry"),  # block device
        (0o020644, "zip_special_entry"),  # character device
        (0o170000, "zip_special_entry"),  # unknown type
    ],
)
def test_non_regular_unix_entries_rejected(mode: int, code: str) -> None:
    result = normalise_package([InputFile("p.zip", _unix_zip([("x.txt", mode, b"data")]))])
    assert _codes(result) == {code} and not result.files


def test_regular_and_untyped_entries_and_directories_accepted() -> None:
    data = _unix_zip(
        [
            ("d/", 0o040755, b""),
            ("d/reg.txt", 0o100644, b"a"),
            ("plain.txt", 0, b"b"),
        ]
    )
    result = normalise_package([InputFile("p.zip", data)])
    assert not result.issues and [f.path for f in result.files] == ["d/reg.txt", "plain.txt"]


def test_many_directory_entries_hit_entry_limit() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(MAX_ENTRIES + 1):
            zf.writestr(f"d{i}/", b"")
    result = normalise_package([InputFile("p.zip", buf.getvalue())])
    assert _codes(result) == {"zip_too_many_entries"}


def test_corrupt_compressed_payload_is_visible_and_does_not_abort_package() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bad.txt", b"hello world " * 100)
        zf.writestr("good.txt", b"fine")
    raw = bytearray(buf.getvalue())
    start = raw.index(b"bad.txt") + len(b"bad.txt")
    for i in range(start + 2, start + 12):
        raw[i] ^= 0xFF
    result = normalise_package([InputFile("p.zip", bytes(raw))])
    assert [f.path for f in result.files] == ["good.txt"]
    assert _codes(result) & {"zip_entry_unreadable", "zip_size_mismatch"}


def test_truncated_payload_is_visible() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bad.txt", b"hello world " * 100)
    raw = bytearray(buf.getvalue())
    start = raw.index(b"bad.txt") + len(b"bad.txt")
    raw[start + 5 : start + 12] = b""
    result = normalise_package([InputFile("p.zip", bytes(raw))])
    assert not result.files and result.issues


def test_safe_relative_path_normalises_backslashes() -> None:
    assert safe_relative_path("a\\b/./c.pdf") == "a/b/c.pdf"
    with pytest.raises(ValueError):
        safe_relative_path("a\\..\\b")


def test_unsupported_entry_and_corrupt_zip_reported() -> None:
    result = normalise_package(
        [InputFile("p.zip", _zip({"run.exe": b"x"})), InputFile("bad.zip", b"nope")]
    )
    assert _codes(result) == {"unsupported_type", "zip_corrupt"}


def test_zip_bomb_ratio_rejected() -> None:
    result = normalise_package([InputFile("p.zip", _zip({"big.txt": b"0" * 5_000_000}))])
    assert "zip_bomb" in _codes(result) and not result.files


def test_nested_zip_is_prefixed_and_depth_limited() -> None:
    inner = _zip({"n.txt": b"hello"})
    result = normalise_package([InputFile("o.zip", _zip({"in.zip": inner}))])
    assert [f.path for f in result.files] == ["in/n.txt"]
    deep = b"x"
    for i in range(5):
        deep = _zip({f"z{i}.zip": deep})
    assert "zip_too_deep" in _codes(normalise_package([InputFile("d.zip", deep)]))


def test_legacy_office_conversion_unavailable_is_explicit() -> None:
    def missing(name: str, data: bytes, ext: str) -> bytes:
        raise ConversionUnavailable("no converter")

    result = normalise_package([InputFile("old.doc", b"x")], converter=missing)
    assert _codes(result) == {"legacy_conversion_unavailable"} and not result.files


def test_legacy_office_conversion_success_and_failure() -> None:
    ok = normalise_package([InputFile("old.xls", b"x")], converter=lambda n, d, e: b"converted")
    assert ok.files[0].path == "old.xlsx" and ok.files[0].converted_from == "old.xls"

    def boom(name: str, data: bytes, ext: str) -> bytes:
        raise RuntimeError("secret content")

    bad = normalise_package([InputFile("old.ppt", b"x")], converter=boom)
    assert _codes(bad) == {"legacy_conversion_failed"}
    assert all("secret" not in i.message for i in bad.issues)


def test_corrupt_pdf_reported_and_package_file_contract() -> None:
    result = normalise_package([InputFile("a.pdf", b"not pdf"), InputFile("b.txt", b"hi")])
    assert _codes(result) == {"pdf_corrupt"}
    pf = result.files[0].to_package_file()
    assert pf.name == "b.txt" and pf.mime_type == "text/plain" and pf.duplicate_of is None


def test_render_pdf_pages() -> None:
    doc = pymupdf.open()
    doc.new_page()
    doc.new_page()
    data = doc.tobytes()
    pages = render_pdf_pages(data, dpi=50)
    assert len(pages) == 2 and pages[0].startswith(b"\x89PNG")
    with pytest.raises(ValueError):
        render_pdf_pages(data, max_pages=1)
    with pytest.raises(ValueError):
        render_pdf_pages(b"junk")
