"""Package normalisation: safe ZIP extraction, SHA-256 deduplication, PDF page images and
legacy Office conversion.

Pure, storage-agnostic functions: the activity layer owns Blob I/O and Job records. Problems are
returned as explicit `Issue` records (never silently dropped); messages never contain file content.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import pymupdf

from src.shared.schemas import PackageFile

SUPPORTED_MIME = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".txt": "text/plain",
    ".csv": "text/csv",
}
LEGACY_TARGET = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}

MAX_ENTRIES = 2000
MAX_TOTAL_BYTES = 2 * 1024**3
MAX_ENTRY_BYTES = 500 * 1024**2
MAX_RATIO = 200
MAX_DEPTH = 3
DEFAULT_DPI = 150


class ConversionUnavailable(RuntimeError):
    """No legacy Office converter is available in this environment."""


Converter = Callable[[str, bytes, str], bytes]


@dataclass(frozen=True)
class InputFile:
    path: str
    data: bytes


@dataclass(frozen=True)
class Issue:
    path: str
    code: str
    message: str


@dataclass
class NormalisedFile:
    path: str
    data: bytes
    sha256: str
    mime_type: str
    file_id: str
    duplicate_of: str | None = None
    converted_from: str | None = None
    page_count: int | None = None

    def to_package_file(self) -> PackageFile:
        return PackageFile(
            id=self.file_id,
            name=self.path,
            sha256=self.sha256,
            mime_type=self.mime_type,
            duplicate_of=self.duplicate_of,
        )


@dataclass
class NormalisationResult:
    files: list[NormalisedFile] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


def safe_relative_path(name: str) -> str:
    """Return a normalised relative POSIX path or raise ValueError (path traversal etc.)."""
    if not name or "\x00" in name:
        raise ValueError("empty or NUL path")
    candidate = name.replace("\\", "/")
    if candidate.startswith("/") or (len(candidate) > 1 and candidate[1] == ":"):
        raise ValueError("absolute path")
    parts = [p for p in PurePosixPath(candidate).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError("path traversal")
    return "/".join(parts)


def libreoffice_converter(name: str, data: bytes, target_ext: str) -> bytes:
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if exe is None:
        raise ConversionUnavailable("LibreOffice (soffice) is not installed")
    src_ext = PurePosixPath(name).suffix.lower()
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"input{src_ext}"
        src.write_bytes(data)
        subprocess.run(  # noqa: S603
            [exe, "--headless", "--convert-to", target_ext.lstrip("."), "--outdir", tmp, str(src)],
            check=True,
            capture_output=True,
            timeout=120,
        )
        out = Path(tmp) / f"input{target_ext}"
        if not out.exists():
            raise RuntimeError("conversion produced no output")
        return out.read_bytes()


class _Budget:
    def __init__(self, max_bytes: int = MAX_TOTAL_BYTES) -> None:
        self.entries = 0
        self.bytes = 0
        self.max_bytes = max_bytes


def _extract_zip(
    zpath: str, data: bytes, depth: int, budget: _Budget, issues: list[Issue]
) -> list[InputFile]:
    out: list[InputFile] = []
    if depth > MAX_DEPTH:
        issues.append(Issue(zpath, "zip_too_deep", "Nested archive depth limit exceeded"))
        return out
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        issues.append(Issue(zpath, "zip_corrupt", "Archive is corrupt or not a ZIP file"))
        return out
    with zf:
        for info in zf.infolist():
            budget.entries += 1
            if budget.entries > MAX_ENTRIES:
                issues.append(Issue(zpath, "zip_too_many_entries", "Entry count limit exceeded"))
                break
            if info.is_dir():
                continue
            label = f"{zpath}!{info.filename}"
            try:
                rel = safe_relative_path(info.filename)
            except ValueError as exc:
                issues.append(Issue(label, "zip_unsafe_path", f"Unsafe archive entry: {exc}"))
                continue
            if info.flag_bits & 0x1:
                issues.append(Issue(label, "zip_encrypted", "Encrypted entries are not supported"))
                continue
            unix_type = (info.external_attr >> 16) & 0o170000 if info.create_system == 3 else 0
            if unix_type == 0o120000:
                issues.append(Issue(label, "zip_symlink", "Symbolic links are not supported"))
                continue
            if unix_type not in (0, 0o100000):
                issues.append(
                    Issue(label, "zip_special_entry", "Non-regular entries are not supported")
                )
                continue
            if info.file_size > MAX_ENTRY_BYTES or (
                info.compress_size and info.file_size / info.compress_size > MAX_RATIO
            ):
                issues.append(Issue(label, "zip_bomb", "Entry exceeds size or ratio limits"))
                continue
            budget.bytes += info.file_size
            if budget.bytes > budget.max_bytes:
                issues.append(Issue(zpath, "zip_too_large", "Total size limit exceeded"))
                break
            try:
                with zf.open(info) as fh:
                    # Read at most declared size + 1 so lying headers cannot exhaust memory.
                    payload = fh.read(info.file_size + 1)
            except (
                zipfile.BadZipFile,
                zlib.error,
                EOFError,
                ValueError,  # corrupt local-header offset
                RuntimeError,
                NotImplementedError,
            ):
                issues.append(Issue(label, "zip_entry_unreadable", "Entry could not be read"))
                continue
            if len(payload) != info.file_size:
                issues.append(Issue(label, "zip_size_mismatch", "Entry size header is wrong"))
                continue
            prefix = PurePosixPath(zpath).with_suffix("").as_posix() if depth > 1 else ""
            out.append(InputFile(f"{prefix}/{rel}" if prefix else rel, payload))
    return out


def _page_count(path: str, data: bytes, issues: list[Issue]) -> int | None:
    try:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                issues.append(Issue(path, "pdf_encrypted", "Password-protected PDF"))
                return None
            return int(doc.page_count)
    except Exception:  # noqa: BLE001 - pymupdf raises various types for corrupt input
        issues.append(Issue(path, "pdf_corrupt", "PDF could not be opened"))
        return None


def normalise_package(
    inputs: list[InputFile],
    converter: Converter | None = libreoffice_converter,
    max_expanded_bytes: int = MAX_TOTAL_BYTES,
) -> NormalisationResult:
    """Expand ZIPs, validate types, convert legacy Office files and mark SHA-256 duplicates."""
    result = NormalisationResult()
    budget = _Budget(max_expanded_bytes)
    queue: list[tuple[InputFile, int]] = []
    for item in inputs:
        try:
            queue.append((InputFile(safe_relative_path(item.path), item.data), 0))
        except ValueError as exc:
            result.issues.append(Issue(item.path, "unsafe_path", f"Unsafe file path: {exc}"))

    flat: list[tuple[str, bytes, str | None]] = []
    while queue:
        item, depth = queue.pop(0)
        ext = PurePosixPath(item.path).suffix.lower()
        if ext == ".zip":
            for child in _extract_zip(item.path, item.data, depth + 1, budget, result.issues):
                queue.append((child, depth + 1))
        elif ext in LEGACY_TARGET:
            target = LEGACY_TARGET[ext]
            try:
                if converter is None:
                    raise ConversionUnavailable("No converter configured")
                converted = converter(item.path, item.data, target)
            except ConversionUnavailable as exc:
                result.issues.append(
                    Issue(item.path, "legacy_conversion_unavailable", f"Not converted: {exc}")
                )
                continue
            except Exception:  # noqa: BLE001
                result.issues.append(
                    Issue(item.path, "legacy_conversion_failed", "Legacy conversion failed")
                )
                continue
            new_path = str(PurePosixPath(item.path).with_suffix(target))
            flat.append((new_path, converted, item.path))
        elif ext in SUPPORTED_MIME:
            flat.append((item.path, item.data, None))
        else:
            result.issues.append(
                Issue(item.path, "unsupported_type", f"Unsupported file type '{ext or 'none'}'")
            )

    first_by_hash: dict[str, str] = {}
    seen_paths: set[str] = set()
    for index, (path, data, origin) in enumerate(sorted(flat, key=lambda f: f[0]), start=1):
        if path in seen_paths:
            result.issues.append(Issue(path, "path_collision", "Another file has the same path"))
            continue
        seen_paths.add(path)
        digest = hashlib.sha256(data).hexdigest()
        ext = PurePosixPath(path).suffix.lower()
        pages = None
        if ext == ".pdf":
            pages = _page_count(path, data, result.issues)
            if pages is None:
                continue
        file_id = f"f{index:03d}-{digest[:8]}"
        dup = first_by_hash.setdefault(digest, file_id)
        result.files.append(
            NormalisedFile(
                path=path,
                data=data,
                sha256=digest,
                mime_type=SUPPORTED_MIME[ext],
                file_id=file_id,
                duplicate_of=None if dup == file_id else dup,
                converted_from=origin,
                page_count=pages,
            )
        )
    return result


def render_pdf_pages(data: bytes, dpi: int = DEFAULT_DPI, max_pages: int = 500) -> list[bytes]:
    """Render each PDF page to PNG bytes. Raises ValueError for encrypted/corrupt/oversized."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:  # noqa: BLE001
        raise ValueError("PDF could not be opened") from None
    with doc:
        if doc.needs_pass:
            raise ValueError("Password-protected PDF")
        if doc.page_count > max_pages:
            raise ValueError("PDF exceeds page limit")
        return [doc[i].get_pixmap(dpi=dpi).tobytes("png") for i in range(doc.page_count)]
