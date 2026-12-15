"""Offline compile checks: Key Vault network posture per networkMode."""

from __future__ import annotations

from typing import Any

from tests.unit.test_worker_infra import _build, _resources


def _by_type(kind: str) -> list[dict[str, Any]]:
    return [r for r in _resources(_build("infra/modules/keyvault.bicep")) if r["type"] == kind]


def test_public_access_disabled_and_default_deny_only_in_private_mode() -> None:
    (vault,) = _by_type("Microsoft.KeyVault/vaults")
    props = vault["properties"]
    assert props["enableRbacAuthorization"] is True
    assert "variables('isPrivate')" in props["publicNetworkAccess"]
    assert "'Disabled'" in props["publicNetworkAccess"]
    assert "'Deny'" in props["networkAcls"]["defaultAction"]


def test_soft_delete_and_purge_protection_are_always_enabled() -> None:
    # Purge protection is irreversible; it can only be true, never explicitly false.
    template = _build("infra/modules/keyvault.bicep")
    (vault,) = _by_type("Microsoft.KeyVault/vaults")
    props = vault["properties"]
    assert props["enableSoftDelete"] is True
    assert props["enablePurgeProtection"] is True
    # Retention is immutable after creation: default to the 7-day minimum.
    param = template["parameters"]["softDeleteRetentionInDays"]
    assert (param["defaultValue"], param["minValue"], param["maxValue"]) == (7, 7, 90)


def test_private_endpoint_and_dns_group_are_private_mode_only() -> None:
    (endpoint,) = _by_type("Microsoft.Network/privateEndpoints")
    (dns,) = _by_type("Microsoft.Network/privateEndpoints/privateDnsZoneGroups")
    for resource in (endpoint, dns):
        assert "isPrivate" in str(resource["condition"])
    group_ids = endpoint["properties"]["privateLinkServiceConnections"][0]["properties"]["groupIds"]
    assert group_ids == ["vault"]
    assert "privateDnsZoneId" in str(dns["properties"]["privateDnsZoneConfigs"])
