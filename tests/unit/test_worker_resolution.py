"""Offline behavioral checks for deployment output and SCM policy validation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.resolve_worker import require_disabled_basic_auth, worker_name

NAME = "func-worker-synthetic123"


@pytest.mark.parametrize("key", ["WORKER_APP_NAME", "workeR_APP_NAME", "worker_app_name"])
def test_worker_name_accepts_arm_output_casing(key: str) -> None:
    assert worker_name({key: {"type": "String", "value": NAME}}) == NAME


@pytest.mark.parametrize(
    "outputs",
    [
        None,
        {},
        {"another_output": {"value": NAME}},
        {"WORKER_APP_NAME": {"value": NAME}, "workeR_APP_NAME": {"value": NAME}},
        {"WORKER_APP_NAME": None},
        {"WORKER_APP_NAME": {"value": None}},
        {"WORKER_APP_NAME": {"value": 123}},
        {"WORKER_APP_NAME": {"value": "other-app"}},
        {"WORKER_APP_NAME": {"value": f"{NAME}\n"}},
        {"WORKER_APP_NAME": {"value": f"{NAME}/scm"}},
    ],
)
def test_worker_name_rejects_missing_ambiguous_or_invalid_outputs(outputs: object) -> None:
    with pytest.raises(ValueError):
        worker_name(outputs)


def test_scm_policy_requires_json_false() -> None:
    require_disabled_basic_auth({"properties": {"allow": False}})


@pytest.mark.parametrize(
    "policy",
    [
        None,
        {},
        {"properties": None},
        {"properties": {}},
        *({"properties": {"allow": value}} for value in (True, "false", "False", 0, None)),
    ],
)
def test_scm_policy_rejects_enabled_missing_or_non_boolean_false(policy: object) -> None:
    with pytest.raises(ValueError, match="must be explicitly disabled"):
        require_disabled_basic_auth(policy)


@pytest.mark.parametrize(
    ("check", "payload", "success", "stdout"),
    [
        ("name", {"workeR_APP_NAME": {"value": NAME}}, True, f"{NAME}\n"),
        ("name", {}, False, ""),
        ("policy", {"properties": {"allow": False}}, True, ""),
        ("policy", {"properties": {"allow": "false"}}, False, ""),
    ],
)
def test_workflow_cli_fails_closed(check: str, payload: object, success: bool, stdout: str) -> None:
    script = Path(__file__).resolve().parents[2] / "tools" / "resolve_worker.py"
    result = subprocess.run(
        [sys.executable, str(script), check],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is success
    assert result.stdout == stdout
