"""Offline compile checks: Search network posture and content-free diagnostics."""

from __future__ import annotations

from typing import Any

from tests.unit.test_worker_infra import _build, _resources


def _search(template: dict[str, Any]) -> dict[str, Any]:
    return next(r for r in _resources(template) if r["type"] == "Microsoft.Search/searchServices")


def test_search_public_access_follows_network_mode_and_local_auth_is_off() -> None:
    props = _search(_build("infra/modules/data/search.bicep"))["properties"]
    assert props["disableLocalAuth"] is True
    assert props["publicNetworkAccess"] == "[if(parameters('isPrivate'), 'disabled', 'enabled')]"


def test_search_private_endpoint_only_in_private_mode() -> None:
    template = _build("infra/modules/data/search.bicep")
    endpoint = next(r for r in _resources(template) if r["name"] == "pe-search")
    assert endpoint["condition"] == "[parameters('isPrivate')]"
    assert "'searchService'" in str(endpoint) or "searchService" in str(endpoint)


def test_search_diagnostics_export_metrics_only_never_operation_logs() -> None:
    # OperationLogs is the only Search log category; its Query_s property records
    # query strings (content) and the table has no ingestion-time transformation.
    template = _build("infra/modules/data/search.bicep")
    setting = next(
        r for r in _resources(template) if r["type"] == "Microsoft.Insights/diagnosticSettings"
    )
    props = setting["properties"]
    assert props["metrics"] == [{"category": "AllMetrics", "enabled": True}]
    assert not props.get("logs")
    assert "OperationLogs" not in str(setting)
    assert "categoryGroup" not in str(setting)
