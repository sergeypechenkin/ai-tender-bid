"""Offline checks for mixed-dev private backends and peering."""

from __future__ import annotations

from typing import Any

import yaml

from tests.unit.test_worker_infra import ROOT, _build, _resources


def _named(template: dict[str, Any], name: str) -> dict[str, Any]:
    return next(
        resource
        for resource in _resources(template)
        if resource.get("name") == name and resource["type"] == "Microsoft.Resources/deployments"
    )


def test_core_private_wiring_keeps_other_services_on_network_mode() -> None:
    main = _build("infra/main.bicep")
    root_params = _named(main, "platform")["properties"]["parameters"]
    for name in ("devPrivateBackends", "peerVirtualNetworkId"):
        assert root_params[name]["value"] == f"[parameters('{name}')]"

    platform = _build("infra/platform.bicep")
    assert platform["parameters"]["devPrivateBackends"]["defaultValue"] is False
    assert platform["variables"]["corePrivate"] == (
        "[or(equals(parameters('networkMode'), 'private'), parameters('devPrivateBackends'))]"
    )
    network = _named(platform, "network")
    assert network["condition"] == "[variables('corePrivate')]"
    assert (
        "fail('peerVirtualNetworkId is required"
        in platform["variables"]["validatedPeerVirtualNetworkId"]
    )
    assert network["properties"]["parameters"]["peerVirtualNetworkId"]["value"] == (
        "[variables('validatedPeerVirtualNetworkId')]"
    )
    assert network["properties"]["parameters"]["fullPrivate"]["value"] == (
        "[equals(parameters('networkMode'), 'private')]"
    )
    for name in ("keyvault", "data-services", "worker"):
        params = _named(platform, name)["properties"]["parameters"]
        assert params["devPrivateBackends"]["value"] == "[parameters('devPrivateBackends')]"
    assert "devPrivateBackends" not in _named(platform, "foundry")["properties"]["parameters"]

    data = _build("infra/modules/data/main.bicep")
    for name in ("data-storage", "data-cosmos", "data-search"):
        assert _named(data, name)["properties"]["parameters"]["isPrivate"]["value"] == (
            "[variables('corePrivate')]"
        )
    assert _named(data, "data-docintel")["properties"]["parameters"]["isPrivate"]["value"] == (
        "[variables('isPrivate')]"
    )
    worker = _build("infra/modules/worker/main.bicep")
    assert (
        _named(worker, "worker-host-storage")["properties"]["parameters"]["isPrivate"]["value"]
        == "[variables('corePrivate')]"
    )
    assert _named(worker, "worker-scheduler")["properties"]["parameters"]["isPrivate"]["value"] == (
        "[variables('isPrivate')]"
    )
    app = next(r for r in _resources(worker) if r["type"] == "Microsoft.Web/sites")
    assert "variables('corePrivate')" in app["properties"]["virtualNetworkSubnetId"]
    assert "variables('isPrivate')" in app["properties"]["publicNetworkAccess"]


def test_mixed_network_peering_and_dns_do_not_enable_other_private_services() -> None:
    network = _build("infra/modules/network.bicep")
    peer = next(
        r
        for r in _resources(network)
        if r["type"] == "Microsoft.Network/virtualNetworks/virtualNetworkPeerings"
    )
    assert peer["condition"] == "[not(empty(parameters('peerVirtualNetworkId')))]"
    assert (
        peer["properties"]["remoteVirtualNetwork"]["id"] == "[parameters('peerVirtualNetworkId')]"
    )
    assert peer["properties"]["allowVirtualNetworkAccess"] is True
    assert peer["properties"]["allowForwardedTraffic"] is False
    assert peer["properties"]["allowGatewayTransit"] is False
    assert peer["properties"]["useRemoteGateways"] is False
    variables = network["variables"]
    core = str(variables["coreBackendZoneNames"])
    for service in ("blob", "queue", "table", "documents", "search"):
        assert f"privatelink.{service}." in core
    for service in ("durabletask", "cognitiveservices", "openai", "services.ai", "azurewebsites"):
        assert f"privatelink.{service}" not in core
        assert f"privatelink.{service}" in str(variables["otherBackendZoneNames"])
    assert "parameters('fullPrivate')" in variables["backendZoneNames"]
    for kind in ("Microsoft.Network/natGateways", "Microsoft.Network/publicIPAddresses"):
        resource = next(r for r in _resources(network) if r["type"] == kind)
        assert "condition" not in resource
    diagnostics = next(
        r for r in _resources(network) if r["type"] == "Microsoft.Insights/diagnosticSettings"
    )
    assert "workerPublicIp" in str(diagnostics["scope"]) or "publicIPAddresses" in str(
        diagnostics["scope"]
    )
    assert diagnostics["properties"]["workspaceId"] == "[parameters('logAnalyticsWorkspaceId')]"
    vnet = next(r for r in _resources(network) if r["type"] == "Microsoft.Network/virtualNetworks")
    worker_subnet = next(
        s for s in vnet["properties"]["subnets"] if s["name"] == "snet-worker-egress"
    )
    assert worker_subnet["properties"]["defaultOutboundAccess"] is False
    assert "natGateway" in worker_subnet["properties"]


def test_network_preparation_is_isolated_and_matches_private_platform() -> None:
    preparation = _build("infra/private-network-preparation.bicep")
    platform = _build("infra/platform.bicep")
    assert preparation["parameters"]["peerVirtualNetworkId"]["minLength"] == 1
    assert preparation["variables"]["resourceToken"] == platform["variables"]["resourceToken"]
    assert len(preparation["resources"]) == 1
    assert all(
        r["type"].startswith(("Microsoft.Resources/", "Microsoft.Network/", "Microsoft.Insights/"))
        for r in _resources(preparation)
    )
    network = _named(preparation, "network")
    params = network["properties"]["parameters"]
    assert params["fullPrivate"]["value"] is True
    assert params["peerVirtualNetworkId"]["value"] == "[parameters('peerVirtualNetworkId')]"
    assert params["resourceToken"]["value"] == "[variables('resourceToken')]"


def test_endpoint_preparation_targets_existing_services_without_changing_them() -> None:
    preparation = _build("infra/private-endpoints-preparation.bicep")
    platform = _build("infra/platform.bicep")
    assert preparation["variables"]["resourceToken"] == platform["variables"]["resourceToken"]
    resources = _resources(preparation)
    assert all(
        r["type"].startswith(("Microsoft.Resources/", "Microsoft.Network/")) for r in resources
    )
    variables = preparation["variables"]
    core = variables["coreEndpoints"]
    assert [(e["group"], e["connection"]) for e in core] == [
        ("vault", "keyvault"),
        ("blob", "blob"),
        ("queue", "queue"),
    ]
    assert [e["group"] for e in variables["serviceEndpoints"]] == [
        "Sql",
        "searchService",
        "account",
        "scheduler",
        "sites",
    ]
    host = next(item for item in variables["copy"] if item["name"] == "hostEndpoints")
    assert "createArray('blob', 'queue', 'table')" in host["count"]
    foundry = _named(preparation, "foundry-private-access-preparation")
    assert foundry["properties"]["parameters"]["existingPrivateDnsZoneIds"]["value"] == (
        "[variables('foundryZoneIds')]"
    )
    assert len(variables["zoneNames"]) == 3
    helper = _build("infra/modules/data/private-endpoint.bicep")
    assert helper["parameters"]["connectionName"]["defaultValue"] == "[parameters('groupId')]"
    endpoint = next(
        r for r in _resources(helper) if r["type"] == "Microsoft.Network/privateEndpoints"
    )
    assert endpoint["properties"]["privateLinkServiceConnections"][0]["name"] == (
        "[parameters('connectionName')]"
    )


def test_private_backend_access_and_required_storage_subresources() -> None:
    vault = _build("infra/modules/keyvault.bicep")
    vault_resource = next(r for r in _resources(vault) if r["type"] == "Microsoft.KeyVault/vaults")
    assert "variables('isPrivate')" in vault_resource["properties"]["publicNetworkAccess"]
    assert vault_resource["properties"]["networkAcls"]["bypass"] == (
        "[if(variables('isPrivate'), 'None', 'AzureServices')]"
    )
    assert any(
        r["type"] == "Microsoft.Network/privateEndpoints"
        and "variables('isPrivate')" in r["condition"]
        for r in _resources(vault)
    )
    for path in ("infra/modules/data/storage.bicep", "infra/modules/worker/host-storage.bicep"):
        storage = _build(path)
        account = next(
            r for r in _resources(storage) if r["type"] == "Microsoft.Storage/storageAccounts"
        )
        assert account["properties"]["allowSharedKeyAccess"] is False
        assert "parameters('isPrivate')" in account["properties"]["publicNetworkAccess"]
        bypass = account["properties"]["networkAcls"]["bypass"]
        if path.endswith("data/storage.bicep"):
            assert bypass == "[if(parameters('isPrivate'), 'None', 'AzureServices')]"
        else:
            assert bypass == "None"
    storage = _build("infra/modules/data/storage.bicep")
    for service in ("blob", "queue"):
        endpoint = _named(storage, f"pe-storage-{service}")
        assert endpoint["condition"] == "[parameters('isPrivate')]"
        assert endpoint["properties"]["parameters"]["groupId"]["value"] == service
    host = _build("infra/modules/worker/host-storage.bicep")
    assert host["variables"]["services"] == ["blob", "queue", "table"]
    for service, group in (("cosmos", "Sql"), ("search", "searchService")):
        template = _build(f"infra/modules/data/{service}.bicep")
        endpoint = _named(template, f"pe-{service}")
        assert endpoint["condition"] == "[parameters('isPrivate')]"
        assert endpoint["properties"]["parameters"]["groupId"]["value"] == group


def test_fresh_private_deployment_binds_target_and_network_to_reviewed_plan() -> None:
    source = (ROOT / ".github" / "workflows" / "deploy-private-dev.yml").read_text()
    workflow = yaml.safe_load(source)
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    job = workflow["jobs"]["infrastructure"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["environment"] == "azure-dev"
    assert job["permissions"]["id-token"] == "write"
    assert '"$ENVIRONMENT_NAME" != dev && "$ENVIRONMENT_NAME" != demo' in source
    assert "az resource list --resource-group" in source
    assert source.count('devPrivateBackends=true peerVirtualNetworkId="$PEER_VNET_ID"') == 2
    assert ".head_sha == $sha" in source and ".workflow_id == $workflow" in source
    for field in ("environment", "resource_group", "peer_vnet_id", "network_mode"):
        assert f".{field} ==" in source
    assert ".subscription == $subscription and .tenant == $tenant" in source
    assert ".dev_private_backends == true" in source
    assert "private-deployment-plan" in source and "private-deployment-review" in source
