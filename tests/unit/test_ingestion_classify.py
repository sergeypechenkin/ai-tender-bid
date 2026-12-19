from __future__ import annotations

from src.ingestion.classify import classify_prepared_files
from src.shared.schemas import FileRole, PackageFile


def _file(
    file_id: str,
    name: str,
    digest: str,
    *,
    duplicate_of: str | None = None,
    role: FileRole = FileRole.SOURCE,
) -> PackageFile:
    return PackageFile(
        id=file_id,
        name=name,
        sha256=digest * 64,
        mime_type="application/pdf",
        role=role,
        duplicate_of=duplicate_of,
    )


def test_classifies_prepared_files_and_extracts_identifiers() -> None:
    files = [
        _file("f1", "commercial_instructions.pdf", "1"),
        _file("f2", "bid_form.docx", "2", role=FileRole.TEMPLATE_TO_FILL),
        _file("f3", "datasheet.pdf", "3"),
        _file("f4", "layout.pdf", "4"),
        _file("f5", "reference.pdf", "5"),
        _file("f6", "sdrl.xlsx", "6"),
        _file("f7", "miscellaneous.txt", "7"),
    ]
    text = {
        "f1": "Document No.: RFQ-100\nRevision: 0\nRevision Status: Approved",
        "f2": "Supplier questionnaire form",
        "f3": "Equipment data sheet",
        "f4": "Drawing No: DWG-200\nRev B\nFor Construction",
        "f5": "Standard ISO 9001",
        "f6": "Supplier document requirements list",
    }

    classified = classify_prepared_files(files, text)
    by_id = {file.id: file for file in classified}

    assert {file.id: file.doc_type for file in classified} == {
        "f1": "commercial_instructions",
        "f2": "form",
        "f3": "datasheet",
        "f4": "drawing",
        "f5": "standard",
        "f6": "sdrl",
        "f7": "other",
    }
    assert (by_id["f1"].document_number, by_id["f1"].revision) == ("RFQ-100", "0")
    assert by_id["f1"].revision_status == "approved"
    assert (by_id["f4"].document_number, by_id["f4"].revision) == ("DWG-200", "B")
    assert by_id["f4"].revision_status == "for_construction"
    assert by_id["f2"].role is FileRole.TEMPLATE_TO_FILL
    assert all(not file.revision_flags for file in classified)


def test_uses_filename_for_document_number_and_revision_fallback() -> None:
    classified = classify_prepared_files([_file("f1", "D-200_Rev_B_datasheet.pdf", "a")])

    assert (classified[0].document_number, classified[0].revision) == ("D-200", "B")
    assert classified[0].doc_type == "datasheet"


def test_title_decides_the_type_not_incidental_words_in_the_body() -> None:
    contract_body = "GENERAL TERMS AND CONDITIONS FOR PURCHASE\n" + (
        "See drawing and standard. " * 40
    )
    texts = {
        "f1": contract_body,
        "f2": "GENERAL\u00a0TERMS\u2011AND CONDITIONS",
        "f3": "Notes\n" + "x" * 2500 + " drawing standard",
        "f4": "Procedure for information and performance",
    }
    files = [_file(f"f{i}", f"doc{i}.pdf", str(i)) for i in (1, 2, 3, 4)]

    types = {f.id: f.doc_type for f in classify_prepared_files(files, texts)}

    assert types == {"f1": "terms", "f2": "terms", "f3": "other", "f4": "other"}


def test_words_starting_with_rev_are_not_read_as_revisions() -> None:
    texts = {
        "f1": "Issued for REVIEW. Revision history follows. REVISION OF this standard. Rev B1",
        "f2": "Under REVIEWED status; REVISION; Revision of the form; Rev. C01 (approved)",
        "f3": "Reviewed and revised. Revision history table only.",
    }
    files = [_file(f"f{i}", f"doc{i}.pdf", str(i)) for i in (1, 2, 3)]

    by_id = {f.id: f.revision for f in classify_prepared_files(files, texts)}

    assert by_id == {"f1": "B1", "f2": "C01", "f3": None}


def test_preserves_existing_source_metadata_over_extracted_text() -> None:
    file = _file("f1", "datasheet.pdf", "a").model_copy(
        update={
            "doc_type": "form",
            "document_number": "SRC-100",
            "revision": "R9",
            "revision_status": "for_review",
            "revision_flags": ["conflicting"],
        }
    )

    classified = classify_prepared_files(
        [file],
        {
            "f1": "Document No: D-200\nRevision: B\nRevision Status: Approved",
        },
    )[0]

    assert (
        classified.doc_type,
        classified.document_number,
        classified.revision,
        classified.revision_status,
    ) == ("form", "SRC-100", "R9", "for_review")
    assert classified.revision_flags == ["conflicting"]


def test_flags_superseded_and_same_revision_conflicts_but_not_duplicates() -> None:
    files = [
        _file("rev0", "older.pdf", "a").model_copy(update={"revision_flags": ["conflicting"]}),
        _file("rev1", "current.pdf", "b"),
        _file("rev1-conflict", "conflict.pdf", "c"),
        _file("rev1-copy", "copy.pdf", "b", duplicate_of="rev1"),
    ]
    text = {
        "rev0": "Document No: D-900\nRevision: 0\nRevision Status: Superseded",
        "rev1": "Document No: D-900\nRevision: 1\nRevision Status: Approved",
        "rev1-conflict": "Document No: D-900\nRevision: 1\nRevision Status: Approved",
        "rev1-copy": "Document No: D-900\nRevision: 1\nRevision Status: Approved",
    }

    classified = classify_prepared_files(files, text)
    flags = {file.id: file.revision_flags for file in classified}

    assert flags == {
        "rev0": ["superseded", "conflicting"],
        "rev1": ["conflicting"],
        "rev1-conflict": ["conflicting"],
        "rev1-copy": [],
    }


def test_result_is_deterministic_for_input_order_and_preserves_input() -> None:
    files = [_file("f2", "z.pdf", "b"), _file("f1", "a.pdf", "a")]
    original = [file.model_dump() for file in files]
    text = {"f1": "Drawing No: DWG-1 Rev A", "f2": "Drawing No: DWG-1 Rev B"}

    first = classify_prepared_files(files, text)
    second = classify_prepared_files(list(reversed(files)), text)

    assert [file.model_dump() for file in first] == [file.model_dump() for file in second]
    assert [file.id for file in first] == ["f1", "f2"]
    assert [file.model_dump() for file in files] == original
    assert {file.id: file.revision_flags for file in first} == {
        "f1": ["conflicting"],
        "f2": ["conflicting"],
    }


def test_numeric_and_alphabetic_revisions_are_competing_not_ordered() -> None:
    files = [_file("numeric", "rev-1.pdf", "a"), _file("alpha", "rev-a.pdf", "b")]
    text = {
        "numeric": "Document No: D-777\nRevision: 1",
        "alpha": "Document No: D-777\nRevision: A",
    }

    classified = classify_prepared_files(files, text)

    assert {file.id: file.revision_flags for file in classified} == {
        "numeric": ["conflicting"],
        "alpha": ["conflicting"],
    }
