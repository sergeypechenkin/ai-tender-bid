"""The web app must never import parsing, OCR, indexing, extraction or file-writing code."""

from __future__ import annotations

import subprocess
import sys

FORBIDDEN = (
    "src.ingestion",
    "src.extraction",
    "src.templates",
    "src.writers",
    "src.suggestions",
    "src.commercial",
    "src.response",
    "src.functions",
    "openpyxl",
    "docx",
    "pypdf",
    "reportlab",
    "fitz",
    "pdfminer",
    "azure.ai.documentintelligence",
    "azure.search.documents",
)

PROBE = """
import sys
import src.webapp.main, src.webapp.azure_backends
bad = sorted(m for m in sys.modules for f in {forbidden!r} if m == f or m.startswith(f + "."))
print("\\n".join(bad))
"""


def test_webapp_imports_no_processing_modules() -> None:
    result = subprocess.run(
        [sys.executable, "-c", PROBE.format(forbidden=FORBIDDEN)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == ""
