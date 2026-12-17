"""Offline checks for web app packaging (INF-07): allow-list, remote-build requirements, imports."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest

from tools.package_web import ROOT, build_package

DIST_FILES = {"index.html": "<html></html>", "assets/app.js": "console.log(1);"}


def _dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    for name, content in DIST_FILES.items():
        target = dist / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return dist


def _package(tmp_path: Path) -> Path:
    archive = tmp_path / "web.zip"
    build_package(archive, _dist(tmp_path))
    return archive


def _allowed(name: str) -> bool:
    if name in {"requirements.txt", "src/__init__.py", "src/prompts/chat_answer.md"}:
        return True
    area, _, rest = name.removeprefix("src/").partition("/")
    if not name.startswith("src/") or area not in {"shared", "webapp"}:
        return False
    return rest.startswith("frontend/dist/") if "/" in rest else rest.endswith(".py")


def test_package_contains_only_the_api_prompt_and_built_frontend(tmp_path: Path) -> None:
    with ZipFile(_package(tmp_path)) as archive:
        names = set(archive.namelist())
    assert {
        "requirements.txt",
        "src/__init__.py",
        "src/webapp/main.py",
        "src/webapp/app.py",
        "src/shared/config.py",
        "src/prompts/chat_answer.md",
        "src/webapp/frontend/dist/index.html",
        "src/webapp/frontend/dist/assets/app.js",
    } <= names
    assert [name for name in names if not _allowed(name)] == []
    # Worker code, pipeline prompts, infrastructure, tests, settings and frontend sources stay out.
    for forbidden in (
        "src/functions",
        "src/ingestion",
        "src/writers",
        "src/prompts/field_extraction.md",
        "infra/",
        "tests/",
        "node_modules",
        "frontend/src/",
        ".env",
        "local.settings",
        ".azure",
        "pyproject.toml",
    ):
        assert not any(forbidden in name for name in names), forbidden


def test_package_requires_a_built_frontend(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="npm run build"):
        build_package(tmp_path / "web.zip", tmp_path / "missing")


def test_remote_build_requirements_are_project_dependencies() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = (ROOT / "src" / "webapp" / "requirements.txt").read_text().splitlines()
    requirements = [line.strip() for line in lines if line.strip()]
    assert requirements and set(requirements) <= set(project)
    # The web app must not pull in document parsing or the worker runtime.
    for line in requirements:
        assert not line.startswith(("pymupdf", "python-docx", "openpyxl", "azure-functions"))


def test_package_imports_api_and_backends_from_its_own_files(tmp_path: Path) -> None:
    root = tmp_path / "site"
    with ZipFile(_package(tmp_path)) as archive:
        archive.extractall(root)
    # azure_backends is imported lazily by the app lifespan, so import it explicitly.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import src.webapp.main as m, src.webapp.azure_backends as b\n"
            "print(m.__file__, b.__file__)",
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=root,
    )
    assert all(Path(p).is_relative_to(root.resolve()) for p in result.stdout.split())
