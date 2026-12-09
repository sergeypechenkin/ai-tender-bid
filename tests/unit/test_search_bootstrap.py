import json
from typing import Any

import pytest

from tools.search_bootstrap import bootstrap

PACKAGE_FIELDS = {
    "package_id", "file_id", "doc_type", "document_number", "revision",
    "page", "line_item_keys", "content", "vector",
}
CATALOG_FIELDS = {
    "product_line", "model", "materials", "sizes", "ratings",
    "certifications", "page", "content", "vector",
}


def _fields(name: str) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in bootstrap.load_index(name)["fields"]}


def test_package_index_has_all_required_fields_and_filterable_package_id() -> None:
    fields = _fields("package-chunks")
    assert PACKAGE_FIELDS <= set(fields)
    assert fields["package_id"]["filterable"] is True


def test_catalog_index_has_all_required_fields() -> None:
    assert CATALOG_FIELDS <= set(_fields("catalog-chunks"))


@pytest.mark.parametrize("name", bootstrap.INDEX_NAMES)
def test_indexes_have_semantic_config_and_vector_profile(name: str) -> None:
    index = bootstrap.load_index(name)
    assert index["semantic"]["defaultConfiguration"] == "default"
    profiles = {p["name"] for p in index["vectorSearch"]["profiles"]}
    assert _fields(name)["vector"]["vectorSearchProfile"] in profiles


def test_vector_dimensions_override_does_not_mutate_defaults() -> None:
    assert _fields("package-chunks")["vector"]["dimensions"] == 1536
    assert bootstrap.load_index("package-chunks", 3072)["fields"][-1]["dimensions"] == 3072


def test_ensure_indexes_is_idempotent_and_uses_put() -> None:
    calls: list[tuple[str, str, bytes | None]] = []

    def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, str]:
        assert headers["Authorization"] == "Bearer t"
        calls.append((method, url, body))
        return 204, ""

    first = bootstrap.ensure_indexes("https://s.search.windows.net/", "t", transport=transport)
    second = bootstrap.ensure_indexes("https://s.search.windows.net", "t", transport=transport)
    assert first == second == list(bootstrap.INDEX_NAMES)
    assert {c[0] for c in calls} == {"PUT"}
    assert calls[:2] == calls[2:]
    assert json.loads(calls[0][2] or b"")["name"] == "package-chunks"


def test_ensure_indexes_fails_on_error_status() -> None:
    def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, str]:
        return 403, "forbidden"

    with pytest.raises(RuntimeError, match="HTTP 403"):
        bootstrap.ensure_indexes("https://s.search.windows.net", "t", transport=transport)
