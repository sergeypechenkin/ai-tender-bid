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
MAIN = ROOT / "infra" / "bootstrap" / "main.bicep"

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


class SnapshotError(Exception):
    pass


def _snapshot(
    principal_ids: list[str] | None = None, worker_principal_id: str | None = None
) -> list[dict[str, Any]]:
    """Evaluate the root bootstrap template offline with synthetic inputs."""
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    ids = (
        ""
        if principal_ids is None
        else "param workloadPrincipalIds = ["
        + ", ".join(f"\x27{p}\x27" for p in principal_ids)
        + "]"
    )
    template = MAIN if worker_principal_id is None else MAIN.with_name("access.bicep")
    extra = (
        "param githubSubjectPrefix = 'repository_owner:synthetic'\n"
        if worker_principal_id is None
        else "param principalId = 'cccccccc-cccc-cccc-cccc-cccccccccccc'\n"
        f"param workerPrincipalId = '{worker_principal_id}'\n"
    )
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        param_file = Path(tmp) / "main.bicepparam"
        param_file.write_text(
            f"using '../{template.relative_to(ROOT).as_posix()}'\n{extra}{ids}\n",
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
            raise SnapshotError(result.stderr)
        snapshot = json.loads(param_file.with_suffix(".snapshot.json").read_text(encoding="utf-8"))
    resources: list[dict[str, Any]] = snapshot["predictedResources"]
    return resources


def _assigner(resources: list[dict[str, Any]]) -> dict[str, Any]:
    (assigner,) = (
        r
        for r in resources
        if r.get("properties", {}).get("roleDefinitionId", "").endswith(RBAC_ADMINISTRATOR)
    )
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
    condition = _assigner(_snapshot())["properties"]["condition"]
    for scope in ("Request", "Resource"):
        roles, types, principals = _clauses(condition, scope)
        assert roles == {KEY_VAULT_SECRETS_USER}
        assert types == {"ServicePrincipal"}
        assert not principals
    assert _snapshot([]) == _snapshot()


def test_opt_in_allows_exactly_nine_roles_and_supplied_principals_for_write_and_delete() -> None:
    condition = _assigner(_snapshot(sorted(PRINCIPALS)))["properties"]["condition"]
    create = _clauses(condition, "Request")
    delete = _clauses(condition, "Resource")
    assert create == delete
    assert create == ({KEY_VAULT_SECRETS_USER} | WORKLOAD_ROLES, {"ServicePrincipal"}, PRINCIPALS)
    assert len(create[0]) == 9


@pytest.mark.parametrize(
    "ids",
    [
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"],
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"] * 2,
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"],
        sorted(PRINCIPALS) + ["cccccccc-cccc-cccc-cccc-cccccccccccc"],
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "not-a-guid"],
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "-" * 36],
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbbb-bbb-bbbb-bbbb-bbbbbbbbbbbb"],
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbg"],
        ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb}"],
    ],
)
def test_incomplete_or_malformed_principals_fail_closed(ids: list[str]) -> None:
    with pytest.raises(SnapshotError, match="workloadPrincipalIdsCheck"):
        _snapshot(ids)


def test_assignment_names_are_stable_between_modes() -> None:
    default = {r["name"] for r in _snapshot()}
    expanded = {r["name"] for r in _snapshot(sorted(PRINCIPALS))}
    assert default == expanded


def test_worker_opt_in_adds_only_four_roles_for_worker_for_both_actions() -> None:
    worker = sorted(PRINCIPALS)[1]
    condition = _assigner(_snapshot(sorted(PRINCIPALS), worker))["properties"]["condition"]
    expected_worker_roles = {
        "b7e6dc6d-f1e8-4753-8033-0f276bb0955b",
        "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3",
        "3913510d-42f4-4e42-8a64-420c390055eb",
        "0ad04412-c4d5-4796-b79c-f76d14c8d402",
    }
    branches = []
    for scope in ("Request", "Resource"):
        parts = re.findall(
            rf"\(@{scope}\[Microsoft\.Authorization/roleAssignments:RoleDefinitionId\][^)]+\)",
            condition,
        )
        base, worker_only = (_clauses(part, scope) for part in parts)
        assert base == ({KEY_VAULT_SECRETS_USER} | WORKLOAD_ROLES, {"ServicePrincipal"}, PRINCIPALS)
        assert worker_only == (expected_worker_roles, {"ServicePrincipal"}, {worker})
        branches.append((base, worker_only))
    assert branches[0] == branches[1]


def test_worker_delegation_is_off_by_default_and_resolves_existing_worker() -> None:
    az = shutil.which("az")
    if az is None:
        pytest.skip("Azure CLI not installed")
    result = subprocess.run(
        [az, "bicep", "build", "--file", str(MAIN), "--stdout"],
        capture_output=True,
        text=True,
        check=True,
    )
    template = json.loads(result.stdout)
    assert template["parameters"]["enableWorkerRoleDelegation"]["defaultValue"] is False
    resources = template["resources"]
    if isinstance(resources, dict):
        resources = list(resources.values())
    access = next(resource for resource in resources if resource.get("name") == "deployment-access")
    principal = str(access["properties"]["parameters"]["workerPrincipalId"])
    assert "enableWorkerRoleDelegation" in principal
    assert "principalId" in principal
    assert "workerIdentity" in principal or "id-worker-" in principal
