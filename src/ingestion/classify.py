"""Deterministic document classification and revision detection for prepared files."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence

from src.shared.schemas import PackageFile

_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "commercial_instructions",
        (
            "commercial instruction",
            "commercial condition",
            "instruction to bidder",
            "instructions to bidder",
            "invitation to tender",
            "request for quotation",
            "request for tender",
            "tender instruction",
        ),
    ),
    (
        "terms",
        (
            "terms and conditions",
            "general conditions",
            "conditions of purchase",
            "terms of purchase",
        ),
    ),
    (
        "sdrl",
        ("sdrl", "supplier document requirements list", "supplier data requirements list"),
    ),
    ("drawing", ("drawing", "p&id", "general arrangement", "schematic")),
    ("standard", ("standard", "iso ", "asme ", "api ")),
    ("datasheet", ("datasheet", "data sheet")),
    ("form", ("form", "questionnaire", "bid submission", "quotation template")),
)
_DOCUMENT_NUMBER_LABEL = re.compile(
    r"(?im)^\s*(?:document|doc|drawing|dwg)\s*"
    r"(?:number|no\.?|id|#)\s*[:#-]?\s*([A-Z0-9][A-Z0-9._/-]{0,63})"
)
_FILENAME_NUMBER = re.compile(
    r"(?i)\b(?:RFQ|ITT|ITB|TND)"
    r"(?:[-_](?!REV(?:ISION)?(?:[_-]|$))[A-Z0-9]+)?(?=[_-]|$)"
    r"|\b[A-Z]{1,8}[-_ ]?\d{2,}"
    r"(?:[-_](?!REV(?:ISION)?(?:[_-]|$)|DATASHEET(?:[_-]|$))[A-Z0-9]+)*(?=[_-]|$)"
)
# A revision is a short code such as 0, B, B1 or C01, not a word: "Rev" must be a whole word
# (so REVIEW, REVISION and REVIEWED are not read as "Rev IEW"), and the code is one or two
# letters with optional digits, or digits with an optional letter, never a common word.
_REVISION = re.compile(
    r"(?<![A-Z0-9])(?:revision|rev)(?![A-Z])\.?[\s._-]*(?:(?:number|no\.?)[\s._-]*)?"
    r"[:=#]?[\s._-]*(?!status\b)(?!(?:OF|IN|TO|BY|AS|ON|AT|IS|OR|NO)(?![A-Z0-9]))"
    r"([A-Z]{1,2}\d{0,3}|\d{1,3}[A-Z]?)(?![A-Z0-9])",
    re.IGNORECASE,
)
_REVISION_STATUS_LABEL = re.compile(
    r"\b(?:revision\s+status|status)\s*[:#-]\s*([A-Z][A-Z0-9 _/-]{0,31})",
    re.IGNORECASE,
)
_STATUS_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("for_construction", re.compile(r"\b(?:issued\s+)?for\s+construction\b", re.IGNORECASE)),
    ("for_approval", re.compile(r"\b(?:issued\s+)?for\s+approval\b", re.IGNORECASE)),
    ("for_review", re.compile(r"\b(?:issued\s+)?for\s+review\b", re.IGNORECASE)),
    ("for_information", re.compile(r"\b(?:issued\s+)?for\s+information\b", re.IGNORECASE)),
    ("approved", re.compile(r"\bapproved\b", re.IGNORECASE)),
    ("draft", re.compile(r"\bdraft\b", re.IGNORECASE)),
    ("preliminary", re.compile(r"\bpreliminary\b", re.IGNORECASE)),
    ("as_built", re.compile(r"\bas[\s-]+built\b", re.IGNORECASE)),
)
_REVISION_FLAGS = ("superseded", "conflicting")
_TITLE_CHARS = 2000


def _normalised(value: str) -> str:
    return re.sub(r"[\s_\u00a0\u2010-\u2015-]+", " ", value.casefold())


def _first_category(haystack: str) -> str | None:
    for category, terms in _CATEGORY_RULES:
        for term in terms:
            if re.search(rf"(?<![a-z0-9]){re.escape(term.strip())}s?(?![a-z0-9])", haystack):
                return category
    return None


def _document_type(name: str, text: str) -> str:
    # The title decides, not incidental body words (a contract mentions "drawing" often).
    filename = _normalised(name.rsplit("/", 1)[-1])
    title = _normalised(text[:_TITLE_CHARS])
    return _first_category(filename) or _first_category(title) or "other"


def _document_number(name: str, text: str) -> str | None:
    match = _DOCUMENT_NUMBER_LABEL.search(text)
    if match is not None:
        return match.group(1).rstrip(".,;:").upper()
    filename = name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    match = _FILENAME_NUMBER.search(filename)
    return match.group(0).replace(" ", "").upper() if match is not None else None


def _revision(name: str, text: str) -> str | None:
    match = _REVISION.search(text)
    if match is None:
        match = _REVISION.search(name.rsplit("/", 1)[-1])
    return match.group(1).upper() if match is not None else None


def _revision_status(text: str) -> str | None:
    label = _REVISION_STATUS_LABEL.search(text)
    if label is not None:
        value = label.group(1).strip(" .,:;")
        if re.search(r"\bsuperseded\b", value, re.IGNORECASE):
            return "superseded"
        for status, pattern in _STATUS_RULES:
            if pattern.search(value):
                return status
        return re.sub(r"[^A-Z0-9]+", "_", value).strip("_").casefold() or None
    for status, pattern in _STATUS_RULES:
        if pattern.search(text):
            return status
    return None


def _sort_key(file: PackageFile) -> tuple[str, str, str, str, str]:
    return (file.name.casefold(), file.name, file.sha256, file.id, file.role.value)


def classify_prepared_files(
    files: Sequence[PackageFile],
    extracted_text: Mapping[str, str] | None = None,
) -> list[PackageFile]:
    """Return stable, enriched file records using filenames and extracted text only.

    Text is data: it is inspected by fixed keyword and label rules and is never executed, logged,
    or sent to a model. Revisions are never ordered. A file is superseded only when its source
    explicitly says so; distinct active files for one document number are retained and flagged as
    competing.
    """
    text_by_id = extracted_text or {}
    classified = [
        file.model_copy(
            update={
                "doc_type": (
                    file.doc_type
                    if file.doc_type is not None
                    else _document_type(file.name, text_by_id.get(file.id, ""))
                ),
                "document_number": (
                    file.document_number
                    if file.document_number is not None
                    else _document_number(file.name, text_by_id.get(file.id, ""))
                ),
                "revision": (
                    file.revision
                    if file.revision is not None
                    else _revision(file.name, text_by_id.get(file.id, ""))
                ),
                "revision_status": (
                    file.revision_status
                    if file.revision_status is not None
                    else _revision_status(text_by_id.get(file.id, ""))
                ),
            }
        )
        for file in files
    ]

    by_document_number: dict[str, list[int]] = defaultdict(list)
    for index, file in enumerate(classified):
        if file.document_number:
            by_document_number[file.document_number.casefold()].append(index)

    for indexes in by_document_number.values():
        candidates = [index for index in indexes if classified[index].duplicate_of is None]
        explicitly_superseded = {
            index
            for index in candidates
            if (classified[index].revision_status or "").casefold() == "superseded"
        }
        flags: dict[int, set[str]] = defaultdict(set)
        for index, file in enumerate(classified):
            flags[index].update(file.revision_flags)
        for index in explicitly_superseded:
            flags[index].add("superseded")

        active = [index for index in candidates if index not in explicitly_superseded]
        if len({classified[index].sha256 for index in active}) > 1:
            for index in active:
                flags[index].add("conflicting")

        for index, values in flags.items():
            classified[index] = classified[index].model_copy(
                update={"revision_flags": [flag for flag in _REVISION_FLAGS if flag in values]}
            )

    return sorted(classified, key=_sort_key)
