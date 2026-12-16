"""Build an allow-listed worker source ZIP for a Linux remote build; never deploys."""

from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def build_package(destination: Path) -> None:
    """Include the host at ZIP root and only the source needed by the worker."""
    files = {
        ROOT / "src" / "functions" / name: name
        for name in ("function_app.py", "host.json", "requirements.txt")
    }
    files[ROOT / "pyproject.toml"] = "pyproject.toml"
    files[ROOT / "infra" / "modules" / "worker" / "LICENSE.txt"] = "THIRD_PARTY_NOTICES.txt"
    files[ROOT / "src" / "__init__.py"] = "src/__init__.py"
    for package in ("functions", "shared", "ingestion"):
        for path in sorted((ROOT / "src" / package).glob("*.py")):
            if path.name == "function_app.py":
                continue
            files[path] = path.relative_to(ROOT).as_posix()
    files[ROOT / "src" / "prompts" / "page_transcription.md"] = "src/prompts/page_transcription.md"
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
