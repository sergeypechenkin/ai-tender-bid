"""Read-only check of model availability and quota for the Foundry model deployments.

Uses only `az cognitiveservices model list` and `az cognitiveservices usage list` (control plane,
no model calls, no deployments). Candidate models are not a capacity guarantee: this reports what
the subscription lists, not whether a deployment will succeed.

Usage:
    python scripts/foundry/check_model_availability.py --location swedencentral \
        --model gpt-5.4:2026-03-05:50 --model gpt-5.4-mini:2026-03-17:50 \
        --model text-embedding-3-small:1:50
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

SKU = "DataZoneStandard"


@dataclass(frozen=True)
class Requested:
    name: str
    version: str
    capacity: int


def parse_requested(value: str) -> Requested:
    parts = value.split(":")
    if len(parts) != 3 or not all(parts) or not parts[2].isdigit():
        raise argparse.ArgumentTypeError("expected NAME:VERSION:CAPACITY_IN_K_TPM")
    return Requested(parts[0], parts[1], int(parts[2]))


def evaluate(
    requested: Requested, models: list[dict[str, Any]], usages: list[dict[str, Any]]
) -> list[str]:
    """Return a list of problems; an empty list means listed, supported and within quota."""
    problems: list[str] = []
    match = [
        item["model"]
        for item in models
        if item.get("model", {}).get("name") == requested.name
        and item["model"].get("version") == requested.version
    ]
    if not match:
        return [f"{requested.name} {requested.version} is not listed in this region"]
    skus = {sku.get("name") for model in match for sku in model.get("skus", [])}
    if SKU not in skus:
        problems.append(f"{requested.name} {requested.version} has no {SKU} SKU")
    usage_name = f"OpenAI.{SKU}.{requested.name}"
    usage = next((u for u in usages if u.get("name", {}).get("value") == usage_name), None)
    if usage is None:
        problems.append(f"no quota entry named {usage_name}")
    else:
        remaining = float(usage["limit"]) - float(usage["currentValue"])
        if remaining < requested.capacity:
            problems.append(
                f"quota remaining {remaining:g}K TPM is below requested {requested.capacity}K TPM"
            )
    return problems


def _az_json(args: list[str]) -> list[dict[str, Any]]:
    az = shutil.which("az")
    if az is None:
        raise SystemExit("Azure CLI (az) is required")
    result = subprocess.run(
        [az, *args, "-o", "json"], capture_output=True, text=True, check=True, shell=False
    )
    data: list[dict[str, Any]] = json.loads(result.stdout)
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", default="swedencentral")
    parser.add_argument("--model", action="append", type=parse_requested, required=True)
    args = parser.parse_args()

    models = _az_json(["cognitiveservices", "model", "list", "-l", args.location])
    usages = _az_json(["cognitiveservices", "usage", "list", "-l", args.location])
    failed = False
    for requested in args.model:
        problems = evaluate(requested, models, usages)
        status = "OK" if not problems else "PROBLEM"
        print(f"{status}: {requested.name} {requested.version} ({SKU}, {requested.capacity}K TPM)")
        for problem in problems:
            print(f"  - {problem}")
        failed = failed or bool(problems)
    print("Listing and quota only; deployable capacity is confirmed by an actual deployment.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
