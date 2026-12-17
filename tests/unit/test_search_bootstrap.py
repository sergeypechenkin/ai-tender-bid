import json
import sys
import types
from typing import Any

import pytest

from tools.search_bootstrap import bootstrap

PACKAGE_FIELDS = {
    "package_id",
    "file_id",
    "doc_type",
    "document_number",
    "revision",
    "page",
    "locator",
    "section",
    "line_item_keys",
    "content",
    "vector",
}
CATALOG_FIELDS = {
    "source_document",
    "source_hash",
    "chunk_count",
    "locator",
    "product_line",
    "model",
    "materials",
    "sizes",
    "ratings",
    "certifications",
    "page",
    "content",
    "vector",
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


@pytest.mark.parametrize("name", bootstrap.INDEX_NAMES)
def test_semantic_fields_use_the_api_2024_07_01_property_names(name: str) -> None:
    # The service rejects `contentFields`/`keywordsFields` with "Cannot find nested property".
    prioritized = bootstrap.load_index(name)["semantic"]["configurations"][0]["prioritizedFields"]
    assert set(prioritized) <= {
        "titleField",
        "prioritizedContentFields",
        "prioritizedKeywordsFields",
    }
    assert prioritized["prioritizedContentFields"] == [{"fieldName": "content"}]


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


def test_token_requires_managed_identity_client_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AZURE_CLIENT_ID", raising=False)
    with pytest.raises(RuntimeError, match="client ID required"):
        bootstrap.default_token()


def test_token_reports_missing_azure_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "azure.identity", None)
    with pytest.raises(RuntimeError, match="azure-identity is required"):
        bootstrap.default_token("client-1")


def test_token_uses_only_the_managed_identity_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class FakeCredential:
        def __init__(self, client_id: str) -> None:
            seen["client_id"] = client_id

        def get_token(self, scope: str) -> Any:
            seen["scope"] = scope
            return types.SimpleNamespace(token="tok")

    fake = types.ModuleType("azure.identity")
    fake.ManagedIdentityCredential = FakeCredential  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "azure.identity", fake)
    monkeypatch.setenv("AZURE_CLIENT_ID", "env-client")
    assert bootstrap.default_token() == "tok"
    assert seen == {"client_id": "env-client", "scope": bootstrap.SEARCH_SCOPE}
    assert bootstrap.default_token("arg-client") == "tok"
    assert seen["client_id"] == "arg-client"


def test_ensure_indexes_fails_on_error_status() -> None:
    def transport(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, str]:
        return 403, "forbidden"

    with pytest.raises(RuntimeError, match="HTTP 403"):
        bootstrap.ensure_indexes("https://s.search.windows.net", "t", transport=transport)
