"""Generate JSON Schemas from the contracts.

``python -m src.shared.schema_export`` writes ``src/shared/json_schemas/*.json``;
``--check`` exits non-zero if the checked-in files differ from the models (used in CI).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from src.shared.schemas import ALL_CONTRACTS

SCHEMA_DIR = Path(__file__).parent / "json_schemas"


def render_schemas() -> dict[str, str]:
    return {
        f"{model.__name__}.json": json.dumps(model.model_json_schema(), indent=2, sort_keys=True)
        + "\n"
        for model in ALL_CONTRACTS
    }


def _read(path: Path) -> str | None:
    return path.read_bytes().decode().replace("\r\n", "\n") if path.exists() else None


def check(schema_dir: Path = SCHEMA_DIR) -> list[str]:
    """Return names of missing, stale or unexpected schema files."""
    expected = render_schemas()
    problems = [name for name, text in expected.items() if _read(schema_dir / name) != text]
    if schema_dir.exists():
        problems += [p.name for p in schema_dir.glob("*.json") if p.name not in expected]
    return sorted(problems)


def write(schema_dir: Path = SCHEMA_DIR) -> None:
    schema_dir.mkdir(parents=True, exist_ok=True)
    for stale in schema_dir.glob("*.json"):
        stale.unlink()
    for name, text in render_schemas().items():
        (schema_dir / name).write_bytes(text.encode())


def main(argv: list[str]) -> int:
    if "--check" in argv:
        problems = check()
        if problems:
            print("JSON schemas out of date: " + ", ".join(problems))
            print("Run: python -m src.shared.schema_export")
            return 1
        return 0
    write()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
