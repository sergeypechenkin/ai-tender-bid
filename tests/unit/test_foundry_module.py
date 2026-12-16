"""Offline tests for the Foundry infrastructure module and its helper scripts."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "infra" / "modules" / "foundry"
SCRIPTS = ROOT / "scripts" / "foundry"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


availability = _load("check_model_availability")
smoke = _load("smoke_test")
validation = _load("validate_models")


def _build(file: Path) -> dict[str, Any]:
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    result = subprocess.run(
        [az, "bicep", "build", "--file", str(file), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"Bicep failed to build: {result.stderr[-200:]}")
    template: dict[str, Any] = json.loads(result.stdout)
    return template


def _flatten(node: Any) -> list[dict[str, Any]]:
    """Collect all resources, including those of nested module templates."""
    found: list[dict[str, Any]] = []
    resources = node.get("resources", {})
    items = resources.values() if isinstance(resources, dict) else resources
    for resource in items:
        found.append(resource)
        nested = resource.get("properties", {}).get("template")
        if nested:
            found.extend(_flatten(nested))
    return found


def _source() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in MODULE.glob("*.bicep"))


def test_source_has_no_unsafe_sample_settings() -> None:
    source = _source()
    assert "disableLocalAuth: false" not in source
    assert "listKeys" not in source
    assert "Microsoft.Insights/components" not in source
    assert "networkInjections" not in source
    assert "'Trace'" not in source


def test_diagnostics_enable_metrics_only() -> None:
    resources = _flatten(_build(MODULE / "main.bicep"))
    setting = next(r for r in resources if r["type"] == "Microsoft.Insights/diagnosticSettings")
    assert setting["properties"]["logs"] == []
    assert [m["category"] for m in setting["properties"]["metrics"]] == ["AllMetrics"]


def test_account_compiles_with_identity_only_access() -> None:
    resources = _flatten(_build(MODULE / "main.bicep"))
    account = next(r for r in resources if r["type"] == "Microsoft.CognitiveServices/accounts")
    assert account["properties"]["disableLocalAuth"] is True


def test_deployments_are_serial_and_only_text_models_get_guardrails() -> None:
    resources = _flatten(_build(MODULE / "main.bicep"))
    deployment = next(
        r for r in resources if r["type"] == "Microsoft.CognitiveServices/accounts/deployments"
    )
    assert deployment["copy"]["mode"] == "serial" and deployment["copy"]["batchSize"] == 1
    assert deployment["properties"]["versionUpgradeOption"] == "NoAutoUpgrade"
    account_module = next(r for r in resources if r.get("name") == "foundry-account")["properties"][
        "template"
    ]
    flags = [item["textGuardrails"] for item in account_module["variables"]["deployments"]]
    assert flags == [True, True, False]
    assert "skuName: 'DataZoneStandard'" in (MODULE / "account.bicep").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["public", "private"])
def test_fixture_parameters_compile(mode: str) -> None:
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    result = subprocess.run(
        [
            az,
            "bicep",
            "build-params",
            "--file",
            str(MODULE / "params" / f"{mode}.fixture.bicepparam"),
            "--stdout",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"Bicep parameter build failed: {result.stderr[-200:]}")
    parameters = json.loads(result.stdout)["parametersJson"]
    assert json.loads(parameters)["parameters"]["networkMode"]["value"] == mode


def test_private_endpoint_is_conditional_on_private_mode() -> None:
    resources = _flatten(_build(MODULE / "main.bicep"))
    private = next(r for r in resources if r.get("name") == "foundry-private-access")
    assert private["condition"] == "[variables('isPrivate')]"
    account = next(r for r in resources if r["type"] == "Microsoft.CognitiveServices/accounts")
    assert "isPrivate" in account["properties"]["publicNetworkAccess"]


def test_availability_reports_missing_and_quota_problems() -> None:
    models = [
        {"model": {"name": "m", "version": "1", "skus": [{"name": "DataZoneStandard"}]}},
        {"model": {"name": "g", "version": "1", "skus": [{"name": "GlobalStandard"}]}},
    ]
    usages = [{"name": {"value": "OpenAI.DataZoneStandard.m"}, "limit": 100, "currentValue": 70}]
    ok = availability.Requested("m", "1", 30)
    assert availability.evaluate(ok, models, usages) == []
    assert availability.evaluate(availability.Requested("m", "1", 31), models, usages)
    assert availability.evaluate(availability.Requested("x", "1", 1), models, usages)
    assert any(
        "DataZoneStandard" in p
        for p in availability.evaluate(availability.Requested("g", "1", 1), models, usages)
    )


def test_parse_requested_validates_format() -> None:
    assert availability.parse_requested("a:2:10") == availability.Requested("a", "2", 10)
    with pytest.raises(Exception, match="expected"):
        availability.parse_requested("bad")


def _account(**overrides: Any) -> dict[str, Any]:
    props: dict[str, Any] = {"disableLocalAuth": True, "publicNetworkAccess": "Enabled"}
    props.update(overrides)
    return {"properties": props}


def _deployments() -> list[dict[str, Any]]:
    return [
        {
            "name": "reasoning",
            "sku": {"name": "DataZoneStandard"},
            "properties": {"raiPolicyName": "p"},
        },
        {"name": "embedding", "sku": {"name": "DataZoneStandard"}, "properties": {}},
    ]


def test_control_plane_accepts_compliant_configuration() -> None:
    result = smoke.evaluate_control_plane(_account(), _deployments(), [], "public", "embedding")
    assert result == []


def test_control_plane_flags_violations() -> None:
    bad = _deployments()
    bad[0]["properties"] = {}
    bad[1]["properties"] = {"raiPolicyName": "p"}
    bad[1]["sku"] = {"name": "GlobalStandard"}
    problems = smoke.evaluate_control_plane(
        _account(disableLocalAuth=False), bad, ["Trace"], "private", "embedding"
    )
    joined = " | ".join(problems)
    for expected in (
        "key",
        "Disabled",
        "guardrail",
        "non-default policy",
        "GlobalStandard",
        "Trace",
    ):
        assert expected in joined


def test_synthetic_png_is_valid() -> None:
    png = smoke._png(2, 2, (255, 0, 0))
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and png.endswith(b"IEND\xaeB`\x82")


def _jwt(claims: dict[str, Any]) -> str:
    import base64

    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def test_identity_check_separates_managed_identity_from_developer() -> None:
    developer = smoke.token_claims(_jwt({"oid": "u1", "idtyp": "user"}))
    workload = smoke.token_claims(_jwt({"oid": "m1", "idtyp": "app", "xms_mirid": "/x"}))
    assert smoke.evaluate_identity(developer, False, None) == []
    assert smoke.evaluate_identity(developer, True, None)
    assert smoke.evaluate_identity(workload, True, "m1") == []
    assert smoke.evaluate_identity(workload, True, "other")
    assert smoke.token_claims("not-a-jwt") == {}


def test_account_state_checks_region_and_provisioning() -> None:
    good = {"location": "Sweden Central", "properties": {"provisioningState": "Succeeded"}}
    assert smoke.evaluate_account_state(good, "swedencentral") == []
    bad = {"location": "westeurope", "properties": {"provisioningState": "Failed"}}
    assert len(smoke.evaluate_account_state(bad, "swedencentral")) == 2


def test_describe_deployments_emits_metadata_only() -> None:
    line = smoke.describe_deployments(
        [
            {
                "name": "reasoning",
                "sku": {"name": "DataZoneStandard", "capacity": 50},
                "properties": {
                    "model": {"name": "m", "version": "1"},
                    "provisioningState": "Succeeded",
                },
            }
        ]
    )[0]
    assert "m 1 DataZoneStandard capacity=50 state=Succeeded" in line


def test_embedding_service_default_policy_is_not_a_violation() -> None:
    deployments = _deployments()
    deployments[1]["properties"] = {"raiPolicyName": "Microsoft.DefaultV2"}
    assert smoke.evaluate_control_plane(_account(), deployments, [], "public", "embedding") == []
    deployments[1]["properties"] = {"raiPolicyName": "custom"}
    assert smoke.evaluate_control_plane(_account(), deployments, [], "public", "embedding")


def test_default_embedding_policy_is_reported_unverified() -> None:
    deployments = _deployments()
    deployments[1]["properties"] = {"raiPolicyName": "Microsoft.DefaultV2"}
    notes = smoke.unverified_notes(deployments, "embedding", "Microsoft.DefaultV2")
    assert len(notes) == 1 and "NOT verified" in notes[0]
    assert smoke.unverified_notes(_deployments(), "embedding", "Microsoft.DefaultV2") == []


def _candidates() -> dict[str, dict[str, Any]]:
    return {
        "reasoning": {
            "name": "reasoning",
            "modelName": "m",
            "modelVersion": "1",
            "skuName": "DataZoneStandard",
            "capacity": 50,
        }
    }


def _deployed(**overrides: Any) -> list[dict[str, Any]]:
    deployment: dict[str, Any] = {
        "name": "reasoning",
        "sku": {"name": "DataZoneStandard", "capacity": 50},
        "properties": {"model": {"name": "m", "version": "1"}, "provisioningState": "Succeeded"},
    }
    deployment.update(overrides)
    return [deployment]


def test_validation_candidates_match_the_bicep_defaults_and_stay_data_zone() -> None:
    candidates = validation.load_candidates()
    assert set(candidates) == {"reasoning", "classifier", "embeddings"}
    assert validation.evaluate_candidates(candidates) == []
    candidates["reasoning"]["skuName"] = "GlobalStandard"
    assert "GlobalStandard" in validation.evaluate_candidates(candidates)[0]


def test_validation_flags_deployed_combination_drift() -> None:
    assert validation.evaluate_deployments(_candidates(), _deployed()) == []
    assert validation.evaluate_deployments(_candidates(), [])
    drift = _deployed(sku={"name": "DataZoneStandard", "capacity": 10})
    assert "differs" in validation.evaluate_deployments(_candidates(), drift)[0]
    failed = _deployed(properties={"model": {"name": "m", "version": "1"}})
    assert "provisioningState" in validation.evaluate_deployments(_candidates(), failed)[0]


def test_validation_listing_records_quota_and_capabilities() -> None:
    models = [
        {
            "model": {
                "name": "m",
                "version": "1",
                "skus": [{"name": "DataZoneStandard"}],
                "capabilities": {"chatCompletion": "true", "fineTune": "false"},
            }
        }
    ]
    usages = [{"name": {"value": "OpenAI.DataZoneStandard.m"}, "limit": 100, "currentValue": 70}]
    listing = validation.describe_listing(availability.Requested("m", "1", 30), models, usages)
    assert listing["quotaRemainingKTpm"] == 30 and listing["capabilities"] == ["chatCompletion"]
    assert listing["problems"] == []
    missing = validation.describe_listing(availability.Requested("x", "1", 1), models, usages)
    assert missing["listed"] is False and missing["problems"]


def test_private_resolution_detects_public_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolver(address: str) -> Any:
        return lambda *_args, **_kwargs: [(0, 0, 0, "", (address, 443))]

    monkeypatch.setattr(validation.socket, "getaddrinfo", resolver("10.1.2.3"))
    assert validation.check_private_resolution("h")[1] is True
    monkeypatch.setattr(validation.socket, "getaddrinfo", resolver("20.1.2.3"))
    assert validation.check_private_resolution("h")[1] is False


def test_validation_markdown_has_no_free_text_beyond_metadata() -> None:
    record = {
        "generatedAtUtc": "2026-01-01 00:00",
        "location": "swedencentral",
        "networkMode": "private",
        "identity": {"idtyp": "user", "managedIdentity": False},
        "combinations": [
            {
                "role": "reasoning",
                "deployment": "reasoning",
                "model": "m",
                "version": "1",
                "capacityKTpm": 50,
                "state": "Succeeded",
                "quotaRemainingKTpm": 30.0,
            }
        ],
        "checks": [{"step": "embeddings (e)", "status": "PASS", "detail": "dimensions=3"}],
        "unverified": ["embeddings policy"],
    }
    text = validation.render_markdown(record)
    assert "| reasoning | reasoning | m | 1 | 50 | Succeeded | 30.0 |" in text
    assert "| embeddings (e) | PASS | dimensions=3 |" in text
    assert "UNVERIFIED: embeddings policy" in text


def test_failed_data_zone_or_control_plane_blocks_inference() -> None:
    passed = {"step": "deployed combinations and control plane", "status": "PASS", "detail": ""}
    assert validation.blocking_failures([passed]) == []
    failed = {**passed, "status": "FAIL", "detail": "deployment x is GlobalStandard"}
    dns = {"step": "endpoint resolves to a private address", "status": "FAIL", "detail": ""}
    listing = {"step": "listing and quota (reasoning: m 1)", "status": "FAIL", "detail": ""}
    assert validation.blocking_failures([failed, dns, listing]) == [failed["step"], dns["step"]]


def _args(**values: Any) -> Any:
    import argparse

    base = {"subscription_id": None, "resource_group": "rg-tender-dev", "account_name": None}
    return argparse.Namespace(**{**base, **values})


def test_discovery_fills_omitted_target_and_keeps_explicit_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_list(url: str, token: str) -> list[dict[str, Any]]:
        if "/subscriptions?" in url:
            return [
                {"subscriptionId": "sub-1", "state": "Enabled"},
                {"subscriptionId": "sub-2", "state": "Disabled"},
            ]
        return [{"name": "ais-x", "kind": "AIServices"}, {"name": "di-x", "kind": "FormRecognizer"}]

    monkeypatch.setattr(validation, "_arm_list", fake_list)
    discovered = _args()
    assert validation.discover_target(discovered, "t") == []
    assert (discovered.subscription_id, discovered.account_name) == ("sub-1", "ais-x")
    explicit = _args(subscription_id="s", account_name="a")
    assert validation.discover_target(explicit, "t") == []
    assert (explicit.subscription_id, explicit.account_name) == ("s", "a")


def test_discovery_reports_ambiguity_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        validation,
        "_arm_list",
        lambda url, token: [
            {"subscriptionId": "a", "state": "Enabled"},
            {"subscriptionId": "b", "state": "Enabled"},
        ],
    )
    assert "2 enabled subscriptions" in validation.discover_target(_args(), "t")[0]
    monkeypatch.setattr(validation, "_arm_list", lambda url, token: [])
    problem = validation.discover_target(_args(subscription_id="s"), "t")[0]
    assert "0 AIServices accounts" in problem
