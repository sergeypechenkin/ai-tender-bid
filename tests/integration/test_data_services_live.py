"""Live checks for INF-03 isolation and negative RBAC. Human-run against a deployed dev environment.

Skipped unless DATA_LIVE_ENDPOINTS=1. Tokens come from the identity under test.
Never run in CI. See infra/modules/data/README.md ("Live validation").
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
from email.utils import formatdate

import pytest

from tools.search_bootstrap import bootstrap

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("DATA_LIVE_ENDPOINTS") != "1", reason="live Azure checks"),
]

SEARCH = os.environ.get("DATA_SEARCH_ENDPOINT", "").rstrip("/")
COSMOS = os.environ.get("DATA_COSMOS_ENDPOINT", "").rstrip("/")
DATABASE = os.environ.get("DATA_COSMOS_DATABASE", "tender")


def _search(method: str, path: str, token: str, body: object | None = None) -> tuple[int, str]:
    url = f"{SEARCH}{path}{'&' if '?' in path else '?'}api-version={bootstrap.API_VERSION}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    return bootstrap._http_transport(method, url, headers, data)


def test_package_filter_returns_only_that_package() -> None:
    token = os.environ["DATA_WORKER_SEARCH_TOKEN"]
    docs = [
        {
            "@search.action": "mergeOrUpload",
            "id": f"inf03-{p}",
            "package_id": p,
            "file_id": "f",
            "content": "synthetic relief valve text",
        }
        for p in ("inf03-pkg-a", "inf03-pkg-b")
    ]
    try:
        status, text = _search("POST", "/indexes/package-chunks/docs/index", token, {"value": docs})
        assert status in (200, 207), text
        results = json.loads(text)["value"]
        assert {r["key"] for r in results} == {d["id"] for d in docs}
        assert all(r["status"] for r in results), results
        query = {
            "search": "synthetic",
            "filter": "package_id eq 'inf03-pkg-a'",
            "select": "package_id",
        }
        hits: list[dict[str, str]] = []
        deadline = time.monotonic() + 60
        while not hits and time.monotonic() < deadline:
            status, text = _search("POST", "/indexes/package-chunks/docs/search", token, query)
            assert status == 200, text
            hits = json.loads(text)["value"]
            if not hits:
                time.sleep(3)
        assert hits, "indexed document not visible within 60 s"
        assert {h["package_id"] for h in hits} == {"inf03-pkg-a"}
    finally:
        cleanup = [{"@search.action": "delete", "id": d["id"]} for d in docs]
        _search("POST", "/indexes/package-chunks/docs/index", token, {"value": cleanup})


def test_web_identity_cannot_write_indexes() -> None:
    token = os.environ["DATA_WEB_SEARCH_TOKEN"]
    index = bootstrap.load_index("package-chunks")
    status, _ = _search(
        "POST",
        "/indexes/package-chunks/docs/search",
        token,
        {"search": "*", "top": 1, "select": "id"},
    )
    assert status == 200, f"positive control failed (token invalid or read missing): {status}"
    status, _ = _search("PUT", "/indexes/package-chunks", token, index)
    assert status == 403
    doc_id = "inf03-denied"
    doc = {"value": [{"@search.action": "mergeOrUpload", "id": doc_id, "package_id": "x"}]}
    status, text = _search("POST", "/indexes/package-chunks/docs/index", token, doc)
    try:
        assert status == 403, text
    finally:
        if status in (200, 201, 207):
            worker = os.environ["DATA_WORKER_SEARCH_TOKEN"]
            cleanup = {"value": [{"@search.action": "delete", "id": doc_id}]}
            _search("POST", "/indexes/package-chunks/docs/index", worker, cleanup)


def test_web_identity_cannot_read_results_container() -> None:
    token = os.environ["DATA_WEB_COSMOS_TOKEN"]
    auth = urllib.parse.quote(f"type=aad&ver=1.0&sig={token}", safe="")
    headers = {
        "Authorization": auth,
        "x-ms-date": formatdate(usegmt=True),
        "x-ms-version": "2018-12-31",
        "Content-Type": "application/query+json",
        "x-ms-documentdb-isquery": "true",
        "x-ms-documentdb-query-enablecrosspartition": "true",
    }
    url = f"{COSMOS}/dbs/{DATABASE}/colls/results/docs"
    query = json.dumps({"query": "SELECT TOP 1 c.id FROM c", "parameters": []}).encode()
    control = f"{COSMOS}/dbs/{DATABASE}/colls/packages/docs"
    status, text = bootstrap._http_transport("POST", control, headers, query)
    assert status == 200, f"positive control failed (token invalid or read missing): {status}"
    status, _ = bootstrap._http_transport("POST", url, headers, query)
    assert status == 403
