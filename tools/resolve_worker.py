"""Validate ARM worker outputs and SCM policy JSON without accepting ambiguous values."""

from __future__ import annotations

import argparse
import json
import re
import sys


def worker_name(outputs: object) -> str:
    if not isinstance(outputs, dict):
        raise ValueError("Worker deployment outputs must be an object")
    matches = [value for key, value in outputs.items() if key.casefold() == "worker_app_name"]
    if len(matches) != 1:
        raise ValueError("Expected exactly one worker app output")
    output = matches[0]
    name = output.get("value") if isinstance(output, dict) else None
    if not isinstance(name, str) or re.fullmatch(r"func-worker-[a-z0-9]+", name) is None:
        raise ValueError("Invalid worker app name")
    return name


def require_disabled_basic_auth(policy: object) -> None:
    properties = policy.get("properties") if isinstance(policy, dict) else None
    if not isinstance(properties, dict) or properties.get("allow") is not False:
        raise ValueError("Worker SCM basic authentication must be explicitly disabled")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("name", "policy"))
    args = parser.parse_args()
    payload = json.load(sys.stdin)
    if args.check == "name":
        print(worker_name(payload))
    else:
        require_disabled_basic_auth(payload)


if __name__ == "__main__":
    main()
