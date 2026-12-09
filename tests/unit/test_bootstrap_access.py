"""Offline regression tests for the dev bootstrap role-assignment delegation condition."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
ACCESS = ROOT / "infra" / "bootstrap" / "access.bicep"

KEY_VAULT_SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
WORKLOAD_ROLES = {
    "ba92f5b4-2d11-453d-a403-e96b0029c9fe",
    "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1",
    "974c5e8b-45b9-4653-ba55-5f855dd0fb88",
    "c6a89b2d-59bc-44d0-9896-0f6e12d7b80a",
    "1407120a-92aa-4202-b7e9-c0e197c71c8f",
    "8ebe5a00-799e-43f5-93ac-243d3dce84a7",
    "a97b65f3-24c7-4388-baec-2e87135dc908",
    "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd",
}
PRINCIPALS = {"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"}
RBAC_ADMINISTRATOR = "f58310d9-a9f6-439a-9e8d-f62e7b41a168"


def _snapshot(extra_params: str) -> list[dict[str, Any]]:
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        param_file = Path(tmp) / "access.bicepparam"
        relative = ACCESS.relative_to(ROOT).as_posix()
        param_file.write_text(
            f"using '../{relative}'\n"
            "param principalId = '11111111-1111-1111-1111-111111111111'\n"
            f"{extra_params}\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                az,
                "bicep",
                "snapshot",
                "--file",
                str(param_file),
                "--subscription-id",
                "00000000-0000-0000-0000-000000000000",
                "--resource-group",
                "rg-tender-dev",
                "--location",
                "swedencentral",
                "--mode",
                "overwrite",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.fail(f"Bicep snapshot failed: {result.stderr[-300:]}")
        snapshot = json.loads(param_file.with_suffix(".snapshot.json").read_text(encoding="utf-8"))
    resources: list[dict[str, Any]] = snapshot["predictedResources"]
    return resources


def _assigner(resources: list[dict[str, Any]]) -> dict[str, Any]:
    (assigner,) = [
        r for r in resources if r["properties"]["roleDefinitionId"].endswith(RBAC_ADMINISTRATOR)
    ]
    return assigner


def _clauses(condition: str, scope: str) -> tuple[set[str], set[str], set[str]]:
    """Return role IDs, principal types and principal IDs allowed for @Request or @Resource."""

    def values(attribute: str) -> list[str]:
        pattern = (
            rf"@{scope}\[Microsoft\.Authorization/roleAssignments:{attribute}\] \S+ \{{([^}}]*)\}}"
        )
        return [v.strip().strip("'") for m in re.findall(pattern, condition) for v in m.split(",")]

    return set(values("RoleDefinitionId")), set(values("PrincipalType")), set(values("PrincipalId"))


def test_default_bootstrap_stays_key_vault_only() -> None:
    condition = _assigner(_snapshot(""))["properties"]["condition"]
    for scope in ("Request", "Resource"):
        roles, types, principals = _clauses(condition, scope)
        assert roles == {KEY_VAULT_SECRETS_USER}
        assert types == {"ServicePrincipal"}
        assert not principals


def test_opt_in_allows_exactly_nine_roles_and_supplied_principals_for_write_and_delete() -> None:
    ids = ", ".join(f"'{p}'" for p in sorted(PRINCIPALS))
    condition = _assigner(_snapshot(f"param workloadPrincipalIds = [{ids}]"))["properties"][
        "condition"
    ]
    create = _clauses(condition, "Request")
    delete = _clauses(condition, "Resource")
    assert create == delete
    assert create == ({KEY_VAULT_SECRETS_USER} | WORKLOAD_ROLES, {"ServicePrincipal"}, PRINCIPALS)
    assert len(create[0]) == 9


def test_rejected_input_fails_instead_of_expanding_delegation() -> None:
    ids = ", ".join(f"'{p}'" for p in sorted(PRINCIPALS))
    params = f"param workloadPrincipalIds = [{ids}]\nparam workloadPrincipalIdsCheck = 0"
    with pytest.raises(pytest.fail.Exception, match="minimum allowable value"):
        _snapshot(params)


def test_assignment_names_are_stable_between_modes() -> None:
    ids = ", ".join(f"'{p}'" for p in sorted(PRINCIPALS))
    default = {r["name"] for r in _snapshot("")}
    expanded = {r["name"] for r in _snapshot(f"param workloadPrincipalIds = [{ids}]")}
    assert default == expanded
