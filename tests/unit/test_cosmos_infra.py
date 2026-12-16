"""Offline compilation assertions for Cosmos DB network configuration."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _resources() -> list[dict[str, Any]]:
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    result = subprocess.run(
        [az, "bicep", "build", "--file", str(ROOT / "infra/modules/data/cosmos.bicep"), "--stdout"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    resources = json.loads(result.stdout)["resources"]
    return list(resources.values()) if isinstance(resources, dict) else resources


def test_public_access_is_disabled_in_private_mode_and_keys_are_off_in_all_modes() -> None:
    account = next(r for r in _resources() if r["type"] == "Microsoft.DocumentDB/databaseAccounts")
    props = account["properties"]
    assert props["publicNetworkAccess"] == "[if(parameters('isPrivate'), 'Disabled', 'Enabled')]"
    assert props["disableLocalAuth"] is True
    assert props["disableKeyBasedMetadataWriteAccess"] is True


def test_ttl_waits_one_day_after_retention_so_cleanup_can_remove_search_and_history() -> None:
    containers = [
        r
        for r in _resources()
        if r["type"] == "Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers"
    ]
    assert len(containers) == 1  # a copy loop over packages, jobs and results
    assert containers[0]["properties"]["resource"]["defaultTtl"] == "[variables('ttlSeconds')]"
    template = json.loads(
        subprocess.run(
            [
                shutil.which("az") or "az",
                "bicep",
                "build",
                "--file",
                str(ROOT / "infra/modules/data/cosmos.bicep"),
                "--stdout",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert template["variables"]["cleanupGraceDays"] == 1
    assert template["variables"]["ttlSeconds"] == (
        "[mul(add(parameters('retentionDays'), variables('cleanupGraceDays')), 86400)]"
    )


def test_private_endpoint_uses_sql_group_and_dns_zone_only_in_private_mode() -> None:
    endpoint = next(
        r
        for r in _resources()
        if r["type"] == "Microsoft.Resources/deployments" and r["name"] == "pe-cosmos"
    )
    assert endpoint["condition"] == "[parameters('isPrivate')]"
    params = endpoint["properties"]["parameters"]
    assert params["groupId"]["value"] == "Sql"
    assert params["privateDnsZoneId"]["value"] == "[parameters('cosmosDnsZoneId')]"
