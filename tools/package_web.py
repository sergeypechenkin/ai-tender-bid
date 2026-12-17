"""Build an allow-listed web app ZIP (API and built frontend) for a Linux remote build."""

from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIST = ROOT / "src" / "webapp" / "frontend" / "dist"
# The web app owns the chat prompt only; pipeline prompts belong to the worker package.
WEB_PROMPTS = ("chat_answer.md",)
WEB_PACKAGES = ("shared", "webapp")


def build_package(destination: Path, frontend_dist: Path = FRONTEND_DIST) -> None:
    """Include requirements.txt at the ZIP root, the API source and the built frontend only."""
    if not (frontend_dist / "index.html").is_file():
        raise SystemExit(
            f"Built frontend not found in {frontend_dist}: "
            "run `npm ci && npm run build` in src/webapp/frontend first."
        )
    files = {ROOT / "src" / "webapp" / "requirements.txt": "requirements.txt"}
    files[ROOT / "src" / "__init__.py"] = "src/__init__.py"
    for package in WEB_PACKAGES:
        for path in sorted((ROOT / "src" / package).glob("*.py")):
            files[path] = path.relative_to(ROOT).as_posix()
    for prompt in WEB_PROMPTS:
        files[ROOT / "src" / "prompts" / prompt] = f"src/prompts/{prompt}"
    for path in sorted(p for p in frontend_dist.rglob("*") if p.is_file()):
        files[path] = f"src/webapp/frontend/dist/{path.relative_to(frontend_dist).as_posix()}"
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
