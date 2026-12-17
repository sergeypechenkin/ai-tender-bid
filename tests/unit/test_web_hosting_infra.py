"""Offline compile checks for the web app host (INF-07)."""

from __future__ import annotations

import re
from typing import Any

import yaml

from src.shared.config import Settings
from tests.unit.test_worker_infra import ROOT, _build, _resources

WEB = "infra/modules/web/main.bicep"


def _web_resources() -> list[dict[str, Any]]:
    return _resources(_build(WEB))


def _site() -> dict[str, Any]:
    return next(r for r in _web_resources() if r["type"] == "Microsoft.Web/sites")


def _settings() -> dict[str, str]:
    assert _site()["properties"]["siteConfig"]["appSettings"] == "[variables('appSettings')]"
    return {s["name"]: s["value"] for s in _build(WEB)["variables"]["appSettings"]}


def test_plan_is_basic_linux_and_site_uses_the_existing_web_identity() -> None:
    plan = next(r for r in _web_resources() if r["type"] == "Microsoft.Web/serverfarms")
    assert plan["sku"] == {"name": "B1", "tier": "Basic"}
    assert plan["kind"] == "linux" and plan["properties"]["reserved"] is True
    site = _site()
    assert site["identity"]["type"] == "UserAssigned"
    (identity,) = site["identity"]["userAssignedIdentities"]
    assert "parameters('webIdentityId')" in identity
    assert site["properties"]["siteConfig"]["linuxFxVersion"] == "PYTHON|3.12"


def test_https_tls_no_ftp_no_basic_auth_and_auth_stays_in_the_app() -> None:
    resources = _web_resources()
    props = _site()["properties"]
    assert props["httpsOnly"] is True
    assert props["siteConfig"]["minTlsVersion"] == "1.2"
    assert props["siteConfig"]["scmMinTlsVersion"] == "1.2"
    assert props["siteConfig"]["ftpsState"] == "Disabled"
    policies = {
        re.findall(r"'(scm|ftp)'\)\]$", r["name"])[0]: r["properties"]["allow"]
        for r in resources
        if r["type"] == "Microsoft.Web/sites/basicPublishingCredentialsPolicies"
    }
    assert policies == {"scm": False, "ftp": False}
    # Public ingress, and no Easy Auth: src/webapp/auth.py validates the Entra token itself.
    assert props["publicNetworkAccess"] == "Enabled"
    assert not any("authsettings" in r["type"].lower() for r in resources)


def test_vnet_integration_uses_the_app_egress_subnet_without_route_all() -> None:
    props = _site()["properties"]
    assert "appEgressSubnetId" in props["virtualNetworkSubnetId"]
    assert "empty(parameters('appEgressSubnetId'))" in props["virtualNetworkSubnetId"]
    assert props["vnetRouteAllEnabled"] is False


def test_settings_are_identifiers_only_and_match_application_settings() -> None:
    settings = _settings()
    known = {f"TRA_{name.upper()}" for name in Settings.model_fields}
    platform = {"WEBSITES_PORT", "SCM_DO_BUILD_DURING_DEPLOYMENT", "ENABLE_ORYX_BUILD"}
    assert {name for name in settings if name not in platform} <= known
    for setting, parameter in {
        "TRA_MANAGED_IDENTITY_CLIENT_ID": "webClientId",
        "TRA_ENTRA_TENANT_ID": "entraTenantId",
        "TRA_ENTRA_AUDIENCE": "entraAudience",
        "TRA_ALLOWED_GROUP_ID": "allowedGroupId",
        "TRA_STORAGE_BLOB_ENDPOINT": "storageBlobEndpoint",
        "TRA_STORAGE_QUEUE_ENDPOINT": "storageQueueEndpoint",
        "TRA_COSMOS_ENDPOINT": "cosmosEndpoint",
        "TRA_SEARCH_ENDPOINT": "searchEndpoint",
        "TRA_FOUNDRY_PROJECT_ENDPOINT": "foundryProjectEndpoint",
        "TRA_REASONING_DEPLOYMENT": "reasoningDeployment",
        "TRA_EMBEDDINGS_DEPLOYMENT": "embeddingsDeployment",
    }.items():
        assert settings[setting] == f"[parameters('{parameter}')]"
    assert settings["TRA_RETENTION_DAYS"] == "[string(parameters('retentionDays'))]"
    for name, value in settings.items():
        assert not re.search(r"KEY|SECRET|PASSWORD|TOKEN|SAS|CONNECTION|CREDENTIAL", name), name
        assert "list" not in value.lower() and "reference(" not in value, name
    assert "APPLICATIONINSIGHTS_CONNECTION_STRING" not in settings


def test_diagnostics_carry_no_http_or_console_logs() -> None:
    diagnostics = [
        r for r in _web_resources() if r["type"] == "Microsoft.Insights/diagnosticSettings"
    ]
    assert len(diagnostics) == 2
    categories = {
        entry["category"] for r in diagnostics for entry in r["properties"].get("logs", [])
    }
    assert categories == {"AppServicePlatformLogs", "AppServiceAuditLogs"}
    assert all("logAnalyticsWorkspaceId" in r["properties"]["workspaceId"] for r in diagnostics)


def test_module_is_additive_no_identity_roles_endpoints_or_network_changes() -> None:
    assert {r["type"] for r in _web_resources()} == {
        "Microsoft.Web/serverfarms",
        "Microsoft.Web/sites",
        "Microsoft.Web/sites/basicPublishingCredentialsPolicies",
        "Microsoft.Insights/diagnosticSettings",
    }


def test_platform_wires_existing_identity_endpoints_and_private_egress_subnet() -> None:
    template = _build("infra/platform.bicep")
    web = next(r for r in _resources(template) if r["name"] == "web")
    params = web["properties"]["parameters"]
    assert "webId" in params["webIdentityId"]["value"]
    assert "webClientId" in params["webClientId"]["value"]
    for parameter, output in {
        "storageBlobEndpoint": "STORAGE_BLOB_ENDPOINT",
        "storageQueueEndpoint": "STORAGE_QUEUE_ENDPOINT",
        "cosmosEndpoint": "COSMOS_ENDPOINT",
        "searchEndpoint": "SEARCH_ENDPOINT",
        "foundryProjectEndpoint": "projectEndpoint",
    }.items():
        assert output in params[parameter]["value"]
    assert params["allowedGroupId"]["value"] == "[parameters('allowedGroupObjectId')]"
    assert params["entraAudience"]["value"] == "[parameters('entraAudience')]"
    assert "corePrivate" in params["appEgressSubnetId"]
    assert "appEgressSubnetId" in params["appEgressSubnetId"]
    assert "WEB_APP_NAME" in template["outputs"]
    assert "WEB_APP_HOSTNAME" in template["outputs"]
    assert "WEB_APP_NAME" in _build("infra/main.bicep")["outputs"]["WEB_APP_NAME"]["value"]


def test_workflow_passes_entra_identifiers_and_ci_builds_the_module() -> None:
    source = (ROOT / ".github" / "workflows" / "deploy-dev.yml").read_text()
    assert source.count('"entraAudience=$TRA_ENTRA_AUDIENCE"') == 2
    assert source.count('"allowedGroupObjectId=$TRA_ALLOWED_GROUP_ID"') == 2
    (job,) = yaml.safe_load(source)["jobs"].values()
    # The reviewed plan records the access-control identifiers and the deploy run must match them.
    assert source.count('--arg audience "$TRA_ENTRA_AUDIENCE"') == 2
    assert ".entra_audience == $audience and .allowed_group == $group" in source
    assert "entra_audience: $audience, allowed_group: $group" in source
    assert job["env"]["TRA_ENTRA_AUDIENCE"] == "${{ vars.TRA_ENTRA_AUDIENCE }}"
    assert job["env"]["TRA_ALLOWED_GROUP_ID"] == "${{ vars.TRA_ALLOWED_GROUP_ID }}"
    assert (
        "infra/modules/web/main.bicep" in (ROOT / ".github" / "workflows" / "bicep.yml").read_text()
    )
