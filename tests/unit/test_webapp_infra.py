"""Offline compile checks: least-privilege web grants for the WEB-01 API."""

from __future__ import annotations

from typing import Any

from tests.unit.test_worker_infra import _build, _resources


def _roles(template: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [r for r in _resources(template) if r["type"].endswith(kind)]


def test_web_cosmos_replace_only_on_packages_and_never_delete_or_upsert() -> None:
    template = _build("infra/modules/data/cosmos.bicep")
    definitions = {
        r["properties"]["roleName"]: str(r["properties"]["permissions"])
        for r in _roles(template, "sqlRoleDefinitions")
    }
    assert "items/replace" in definitions["tender-web-package-write"]
    assert "items/replace" not in definitions["tender-web-create-read"]
    for name in ("tender-web-package-write", "tender-web-create-read"):
        assert "items/delete" not in definitions[name]
        assert "items/upsert" not in definitions[name]
        assert "items/*" not in definitions[name]
    assignments = " ".join(str(a) for a in _roles(template, "sqlRoleAssignments"))
    assert "web-package-write" in assignments and "web-create-read" in assignments
    assert "'results'" not in assignments.split("worker-items")[0]


def test_web_gets_container_scoped_catalog_write_but_no_account_scope() -> None:
    template = _build("infra/modules/data/storage.bicep")
    web = [
        r
        for r in _roles(template, "roleAssignments")
        if r["properties"]["principalId"] == "[parameters('webPrincipalId')]"
    ]
    scopes = sorted(str(r["scope"]) for r in web)
    assert any("'catalog'" in s for s in scopes)
    assert all("containers" in s or "queues" in s for s in scopes)
