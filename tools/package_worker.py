"""Build an allow-listed worker source ZIP for a Linux remote build; never deploys."""

from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
# The chat prompt belongs to the web app; the worker ships only the pipeline prompts.
WORKER_PROMPTS = (
    "page_transcription.md",
    "field_extraction.md",
    "catalog_suggestion.md",
    "tender_extraction.md",
    "tender_risks.md",
    "form_answering.md",
)
WORKER_PACKAGES = (
    "functions",
    "shared",
    "ingestion",
    "templates",
    "extraction",
    "suggestions",
    "commercial",
    "response",
    "writers",
)


def build_package(destination: Path) -> None:
    """Include the host at ZIP root and only the source needed by the worker."""
    files = {
        ROOT / "src" / "functions" / name: name
        for name in ("function_app.py", "host.json", "requirements.txt")
    }
    files[ROOT / "pyproject.toml"] = "pyproject.toml"
    files[ROOT / "infra" / "modules" / "worker" / "LICENSE.txt"] = "THIRD_PARTY_NOTICES.txt"
    files[ROOT / "src" / "__init__.py"] = "src/__init__.py"
    for package in WORKER_PACKAGES:
        for path in sorted((ROOT / "src" / package).glob("*.py")):
            if path.name == "function_app.py":
                continue
            files[path] = path.relative_to(ROOT).as_posix()
    for prompt in WORKER_PROMPTS:
        files[ROOT / "src" / "prompts" / prompt] = f"src/prompts/{prompt}"
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for path, name in files.items():
            archive.write(path, name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build_package(args.output)


if __name__ == "__main__":
    main()
