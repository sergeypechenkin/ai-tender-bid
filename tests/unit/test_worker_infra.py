"""Offline compilation assertions for worker resources and both network modes."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@lru_cache
def _build(relative: str) -> dict[str, Any]:
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    result = subprocess.run(
        [az, "bicep", "build", "--file", str(ROOT / relative), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    template: dict[str, Any] = json.loads(result.stdout)
    return template


def _resources(template: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    resources = template["resources"]
    for resource in resources.values() if isinstance(resources, dict) else resources:
        result.append(resource)
        nested = resource.get("properties", {}).get("template")
        if nested:
            result.extend(_resources(nested))
    return result


def test_host_is_flex_with_existing_worker_only_and_keyless_configuration() -> None:
    template = _build("infra/modules/worker/main.bicep")
    resources = _resources(template)
    plan = next(r for r in resources if r["type"] == "Microsoft.Web/serverfarms")
    app = next(r for r in resources if r["type"] == "Microsoft.Web/sites")
    assert plan["sku"] == {"name": "FC1", "tier": "FlexConsumption"}
    assert plan["properties"]["reserved"] is True
    assert app["identity"]["type"] == "UserAssigned"
    (identity,) = app["identity"]["userAssignedIdentities"]
    assert "parameters('workerIdentityId')" in identity
    config = app["properties"]["functionAppConfig"]
    assert config["runtime"] == {"name": "python", "version": "3.12"}
    assert config["scaleAndConcurrency"] == {
        "maximumInstanceCount": 100,
        "instanceMemoryMB": 2048,
        "alwaysReady": [],
    }
    assert config["deployment"]["storage"]["authentication"] == {
        "type": "UserAssignedIdentity",
        "userAssignedIdentityResourceId": "[parameters('workerIdentityId')]",
    }
    settings = {
        setting["name"]: setting["value"]
        for setting in app["properties"]["siteConfig"]["appSettings"]
    }
    for connection in ("AzureWebJobsStorage", "PackageJobs"):
        assert settings[f"{connection}__credential"] == "managedidentity"
        assert settings[f"{connection}__clientId"] == "[parameters('workerClientId')]"
    assert "parameters('storageQueueEndpoint')" in settings["PackageJobs__queueServiceUri"]
    for setting, parameter in {
        "TRA_STORAGE_BLOB_ENDPOINT": "storageBlobEndpoint",
        "TRA_COSMOS_ENDPOINT": "cosmosEndpoint",
        "TRA_SEARCH_ENDPOINT": "searchEndpoint",
        "TRA_DOCUMENT_INTELLIGENCE_ENDPOINT": "documentIntelligenceEndpoint",
        "TRA_FOUNDRY_PROJECT_ENDPOINT": "foundryProjectEndpoint",
        "TRA_CLASSIFIER_DEPLOYMENT": "classifierDeployment",
        "TRA_REASONING_DEPLOYMENT": "reasoningDeployment",
        "TRA_EMBEDDINGS_DEPLOYMENT": "embeddingsDeployment",
    }.items():
        assert settings[setting] == f"[parameters('{parameter}')]"
    assert settings["AzureWebJobs.package_job_starter.Disabled"] == "true"
    assert settings["TRA_RETENTION_DAYS"] == "[string(parameters('retentionDays'))]"
    assert settings["TRA_CATALOG_REFRESH_SCHEDULE"] == "[parameters('catalogRefreshSchedule')]"
    assert template["parameters"]["catalogRefreshSchedule"]["defaultValue"] == "0 */30 * * * *"
    assert (
        "Authentication=ManagedIdentity;ClientID="
        in settings["DURABLE_TASK_SCHEDULER_CONNECTION_STRING"]
    )
    assert "reference(" in settings["DURABLE_TASK_SCHEDULER_CONNECTION_STRING"]
    assert all(
        r["properties"]["allow"] is False
        for r in resources
        if r["type"] == "Microsoft.Web/sites/basicPublishingCredentialsPolicies"
    )
    assert not any(
        r["type"] == "Microsoft.ManagedIdentity/userAssignedIdentities" for r in resources
    )


def test_exact_runtime_roles_and_content_safe_diagnostics() -> None:
    resources = _resources(_build("infra/modules/worker/main.bicep"))
    role_ids: set[str] = set()
    for relative in ("host-storage.bicep", "scheduler.bicep", "main.bicep"):
        template = _build(f"infra/modules/worker/{relative}")
        role_ids.update(template["variables"].get("hostRoleIds", []))
        for name in ("contributorRoleId", "metricsPublisherRoleId"):
            if name in template.get("variables", {}):
                role_ids.add(template["variables"][name])
    assert role_ids == {
        "b7e6dc6d-f1e8-4753-8033-0f276bb0955b",
        "974c5e8b-45b9-4653-ba55-5f855dd0fb88",
        "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3",
        "3913510d-42f4-4e42-8a64-420c390055eb",
        "0ad04412-c4d5-4796-b79c-f76d14c8d402",
    }
    for assignment in resources:
        if assignment["type"] == "Microsoft.Authorization/roleAssignments":
            assert assignment["properties"]["principalId"] == "[parameters('workerPrincipalId')]"
            assert assignment["properties"]["principalType"] == "ServicePrincipal"
        if assignment["type"] == "Microsoft.Insights/diagnosticSettings":
            assert not assignment["properties"].get("logs")
    account = next(r for r in resources if r["type"] == "Microsoft.Storage/storageAccounts")
    assert account["sku"]["name"] == "Standard_LRS"
    assert account["properties"]["allowSharedKeyAccess"] is False


@pytest.mark.parametrize("mode", ["public", "private"])
def test_network_fixtures_compile_with_private_dns_and_endpoint_conditions(mode: str) -> None:
    fixture = _build(f"infra/modules/worker/fixtures/{mode}.bicep")
    parameters = fixture["resources"][0]["properties"]["parameters"]
    assert parameters.get("networkMode", {"value": "public"})["value"] == mode
    resources = _resources(fixture)
    app = next(r for r in resources if r["type"] == "Microsoft.Web/sites")
    assert "workerEgressSubnetId" in app["properties"]["virtualNetworkSubnetId"]
    assert "isPrivate" in app["properties"]["publicNetworkAccess"]
    scheduler = next(r for r in resources if r["type"] == "Microsoft.DurableTask/schedulers")
    assert scheduler["properties"]["sku"]["name"] == "Consumption"
    assert "isPrivate" in scheduler["properties"]["publicNetworkAccess"]
    endpoint_modules = [
        r
        for r in resources
        if r["type"] == "Microsoft.Resources/deployments" and "pe-" in r["name"]
    ]
    assert len(endpoint_modules) == 3  # host storage loop, scheduler and Function app
    assert all("isPrivate" in r["condition"] for r in endpoint_modules)
    app_endpoint = next(r for r in endpoint_modules if r["name"] == "pe-worker-app")
    assert app_endpoint["condition"] == "[variables('isPrivate')]"
    app_params = app_endpoint["properties"]["parameters"]
    assert app_params["groupId"] == {"value": "sites"}
    assert "privateEndpointSubnetId" in app_params["subnetId"]["value"]
    assert app_params["privateDnsZoneId"] == (
        "[if(variables('isPrivate'), "
        "createObject('value', parameters('privateDnsZoneIds')['privatelink.azurewebsites.net']), "
        "createObject('value', ''))]"
    )
    assert all(
        r["properties"]["allow"] is False
        for r in resources
        if r["type"] == "Microsoft.Web/sites/basicPublishingCredentialsPolicies"
    )
    if mode == "private":
        zones = parameters["privateDnsZoneIds"]["value"]
        assert len(zones) == 5
        assert {"privatelink.durabletask.io", "privatelink.azurewebsites.net"} <= set(zones)
        for service in ("blob", "queue", "table"):
            (zone,) = (key for key in zones if f"privatelink.{service}." in key)
            assert "environment().suffixes.storage" in zone
        assert "snet-worker-egress" in parameters["workerEgressSubnetId"]["value"]


def test_root_wires_existing_identities_monitoring_and_returned_endpoints() -> None:
    template = _build("infra/platform.bicep")
    worker = next(r for r in _resources(template) if r["name"] == "worker")
    parameters = worker["properties"]["parameters"]
    assert "workerPrincipalId" in parameters["workerPrincipalId"]["value"]
    assert "workerId" in parameters["workerIdentityId"]["value"]
    assert "appInsightsName" in parameters["appInsightsName"]["value"]
    assert "STORAGE_QUEUE_ENDPOINT" in parameters["storageQueueEndpoint"]["value"]
    for parameter, output in {
        "storageBlobEndpoint": "STORAGE_BLOB_ENDPOINT",
        "cosmosEndpoint": "COSMOS_ENDPOINT",
        "searchEndpoint": "SEARCH_ENDPOINT",
        "documentIntelligenceEndpoint": "DOCUMENT_INTELLIGENCE_ENDPOINT",
        "foundryProjectEndpoint": "projectEndpoint",
    }.items():
        assert output in parameters[parameter]["value"]
    assert "smallDeployment" in parameters["classifierDeployment"]["value"]
    assert "reasoningDeployment" in parameters["reasoningDeployment"]["value"]
    assert "embeddingDeployment" in parameters["embeddingsDeployment"]["value"]
    assert "workerEgressSubnetId" in str(parameters["workerEgressSubnetId"])
    assert "schedulerEndpoint" in template["outputs"]["DURABLE_TASK_SCHEDULER_ENDPOINT"]["value"]
    assert "catalogRefreshSchedule" in parameters["catalogRefreshSchedule"]["value"]


def test_poison_queue_has_its_own_worker_grant_not_account_access() -> None:
    template = _build("infra/modules/data/storage.bicep")
    resources = _resources(template)
    queue = next(
        r
        for r in resources
        if r["type"] == "Microsoft.Storage/storageAccounts/queueServices/queues"
        and "package-jobs-poison" in r["name"]
    )
    assert queue
    poison_assignments = [
        r
        for r in resources
        if r["type"] == "Microsoft.Authorization/roleAssignments"
        and "package-jobs-poison" in r.get("scope", "")
    ]
    assert len(poison_assignments) == 1
    assert poison_assignments[0]["properties"]["principalId"] == "[parameters('workerPrincipalId')]"
    assert "queueContributorRoleId" in poison_assignments[0]["properties"]["roleDefinitionId"]


def test_worker_only_root_references_backends_without_deploying_them() -> None:
    template = _build("infra/worker.bicep")
    resources = _resources(template)
    assert template["parameters"]["environmentName"]["allowedValues"] == ["dev"]
    assert template["parameters"]["networkMode"]["allowedValues"] == ["public"]
    assert {r["type"] for r in resources} <= {
        "Microsoft.Resources/deployments",
        "Microsoft.Web/serverfarms",
        "Microsoft.Web/sites",
        "Microsoft.Web/sites/basicPublishingCredentialsPolicies",
        "Microsoft.Storage/storageAccounts",
        "Microsoft.Storage/storageAccounts/blobServices",
        "Microsoft.Storage/storageAccounts/blobServices/containers",
        "Microsoft.Storage/storageAccounts/queueServices",
        "Microsoft.Storage/storageAccounts/tableServices",
        "Microsoft.Storage/storageAccounts/queueServices/queues",
        "Microsoft.DurableTask/schedulers",
        "Microsoft.DurableTask/schedulers/taskHubs",
        "Microsoft.Authorization/roleAssignments",
        "Microsoft.Insights/diagnosticSettings",
        "Microsoft.Network/privateEndpoints",
        "Microsoft.Network/privateEndpoints/privateDnsZoneGroups",
    }
    accounts = [r for r in resources if r["type"] == "Microsoft.Storage/storageAccounts"]
    assert len(accounts) == 1 and "sthost" in accounts[0]["name"]
    containers = [r for r in resources if r["type"].endswith("/blobServices/containers")]
    assert len(containers) == 1 and "deploymentpackage" in containers[0]["name"]
    queues = [r for r in resources if r["type"].endswith("/queueServices/queues")]
    assert len(queues) == 1 and "package-jobs-poison" in queues[0]["name"]
    modules = template["resources"]
    worker = next(r for r in modules if r["name"] == "worker")
    params = worker["properties"]["parameters"]
    assert params["networkMode"]["value"] == "[parameters('networkMode')]"
    assert "id-worker-" in params["workerPrincipalId"]["value"]
    assert "id-worker-" in params["workerClientId"]["value"]
    assert "appi-" in params["appInsightsName"]["value"]
    assert "log-" in params["logAnalyticsWorkspaceId"]["value"]
    assert "primaryEndpoints.queue" in params["storageQueueEndpoint"]["value"]
    assert "primaryEndpoints.blob" in params["storageBlobEndpoint"]["value"]
    assert "documentEndpoint" in params["cosmosEndpoint"]["value"]
    assert "srch-" in params["searchEndpoint"]["value"]
    assert "di-" in params["documentIntelligenceEndpoint"]["value"]
    assert "foundryProjectName" in params["foundryProjectEndpoint"]["value"]
    for name in ("classifierDeployment", "reasoningDeployment", "embeddingsDeployment"):
        assert params[name]["value"] == f"[parameters('{name}')]"
    assignments = [r for r in resources if r["type"] == "Microsoft.Authorization/roleAssignments"]
    # Host storage has a three-role loop; the remaining three grants are individual.
    assert len(assignments) == 4
    loop = next(r for r in assignments if "copy" in r)
    assert loop["copy"]["count"] == "[length(variables('hostRoleIds'))]"
    assert len(_build("infra/modules/worker/host-storage.bicep")["variables"]["hostRoleIds"]) == 3
    assert all(
        r["properties"]["principalId"] == "[parameters('workerPrincipalId')]" for r in assignments
    )


def test_workflow_scope_is_bound_across_plan_deployment_and_package() -> None:
    infra_source = (ROOT / ".github" / "workflows" / "deploy-dev.yml").read_text()
    package_source = (ROOT / ".github" / "workflows" / "deploy-worker.yml").read_text()
    for source in (infra_source, package_source):
        workflow = yaml.safe_load(source)
        triggers = workflow.get("on", workflow.get(True))
        assert set(triggers) == {"workflow_dispatch"}
        scope = triggers["workflow_dispatch"]["inputs"]["scope"]
        assert scope["default"] == "platform"
        assert scope["options"] == ["platform", "worker"]
        (job,) = workflow["jobs"].values()
        assert job["if"] == "github.ref == 'refs/heads/main'"
        assert job["env"]["DEPLOYMENT_SCOPE"] == "${{ inputs.scope }}"
        assert re.search(r"platform\) template=infra/platform\.bicep ?;", source)
        assert re.search(r"template=infra/worker\.bicep ?;", source) or "worker) echo" in source
        assert ".scope == $scope and .template == $template" in source
        assert "--arg scope" in source and "--arg template" in source
        assert ".head_branch" in source and ".head_sha == $sha" in source
    assert infra_source.count('--template-file "$TEMPLATE_FILE"') == 2
    # The infrastructure workflow deploys the private topology and rejects the public worker slice.
    assert infra_source.count("networkMode=private") == 2
    assert "networkMode=public" not in infra_source
    # The pipeline identity has no rights on networks outside rg-tender-dev, so the peering and
    # extra DNS-zone links are a human step and never workflow parameters.
    assert "peerVirtualNetworkId" not in infra_source
    assert "dnsLinkedVirtualNetworks" not in infra_source
    assert 'az bicep build --file "$TEMPLATE_FILE"' in infra_source
    assert "scope: $scope, template: $template" in infra_source
    assert "plan_run: $plan_run, infrastructure_run: $infrastructure_run" in infra_source
    assert "name: deployment-review" in infra_source
    assert "--name deployment-review --dir deployed-review" in package_source
    assert ".plan_run == $plan_run and .infrastructure_run == $infrastructure_run" in package_source
    assert "(del(.plan_run, .infrastructure_run) == $plan[0])" in package_source


def test_deployment_is_manual_main_only_reviewed_commit_and_oidc_without_secret_fallback() -> None:
    source = (ROOT / ".github" / "workflows" / "deploy-worker.yml").read_text()
    workflow = yaml.safe_load(source)
    # PyYAML's YAML 1.1 parser reads the unquoted Actions key "on" as True.
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    job = workflow["jobs"]["worker"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["environment"] == "azure-dev"
    assert job["permissions"]["id-token"] == "write"
    deploy = job["steps"][-1]
    assert deploy["uses"] == "Azure/functions-action@c5060b3b8bb1ebbcb531abd00c822ecbaa8ea656"
    assert deploy["with"]["remote-build"] is True
    assert "publish-profile" not in source
    assert "--query properties.outputs -o json" in source
    assert "python tools/resolve_worker.py name" in source
    assert "python tools/resolve_worker.py policy" in source
    assert "Microsoft.Web/sites/$name/basicPublishingCredentialsPolicies/scm?" in source
    assert "az rest --method get" in source
    assert ".head_sha == $sha" in source
    assert '"Deploy reviewed commit" and .conclusion == "success"' in source
    assert ".cost_review == $cost" in source
