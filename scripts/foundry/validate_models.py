"""Human-run model validation for the Foundry deployments (INF-06). Never run by CI or an agent.

Validates the candidates in `infra/model-deployments.json` in one pass and prints a content-free
record (Markdown plus optional JSON) to paste into the issue:
  * listing, Data Zone Standard SKU and quota in the region (`az cognitiveservices`, read-only);
  * the deployed model/version/SKU/capacity/state per deployment (ARM, read-only) compared with the
    candidates, plus the INF-02 control-plane rules (keys off, network mode, guardrails);
  * data-plane smoke tests with synthetic inputs: structured output on the reasoning and classifier
    deployments, image input on the classifier deployment and embeddings.
Tested capacity means the deployed capacity (K TPM) reached `Succeeded` and the calls were not
throttled; listing and quota alone are not a capacity guarantee.

Uses Entra ID only and no Azure CLI: it signs in with `DefaultAzureCredential` (on an Azure VM the
VM's managed identity works; elsewhere `az login`) and discovers the subscription, resource group
`rg-tender-dev` and the Foundry account unless you pass them. The account is private (public
access disabled), so run this from a machine on the peered network that resolves the private
endpoint (a pre-flight DNS check reports this).
Output holds statuses, token counts and vector sizes only, never prompts or completions.

Usage (from the repo root; needs `pip install azure-identity`):
    python scripts/foundry/validate_models.py [--also-check gpt-5.4-nano:2026-03-17:50] \
        [--output <path>]
Override only if needed: --subscription-id, --resource-group, --account-name.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import ipaddress
import json
import os
import socket
import sys
import urllib.error
from pathlib import Path
from typing import Any

import check_model_availability as availability
import smoke_test as smoke

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "infra" / "model-deployments.json"
SKU = "DataZoneStandard"
# Timeouts and malformed or empty responses must fail only their own step.
DATA_ERRORS = (OSError, ValueError, LookupError, TypeError, AttributeError)
STRUCTURED_OUTPUT = {
    "type": "json_schema",
    "json_schema": {
        "name": "smoke",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"answer": {"type": "integer"}},
            "required": ["answer"],
            "additionalProperties": False,
        },
    },
}


def load_candidates(path: Path = CONFIG) -> dict[str, dict[str, Any]]:
    """Read the candidate deployments (reasoning, classifier, embeddings) used by the Bicep."""
    data: dict[str, dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
    return data


def evaluate_candidates(candidates: dict[str, dict[str, Any]]) -> list[str]:
    """Pure check that every candidate is a Data Zone Standard deployment."""
    return [
        f"{role}: skuName is {item.get('skuName')}, expected {SKU}"
        for role, item in candidates.items()
        if item.get("skuName") != SKU
    ]


GATING_STEPS = ("candidates are", "endpoint resolves", "deployed combinations")


def blocking_failures(checks: list[dict[str, str]]) -> list[str]:
    """Failed Data Zone, DNS or control-plane steps that must stop all inference requests."""
    return [
        c["step"] for c in checks if c["status"] == "FAIL" and c["step"].startswith(GATING_STEPS)
    ]


def describe_listing(
    requested: availability.Requested, models: list[dict[str, Any]], usages: list[dict[str, Any]]
) -> dict[str, Any]:
    """Listing, SKU, quota and capability metadata for one model/version (no content)."""
    match = [
        item["model"]
        for item in models
        if item.get("model", {}).get("name") == requested.name
        and item["model"].get("version") == requested.version
    ]
    usage = next(
        (u for u in usages if u.get("name", {}).get("value") == f"OpenAI.{SKU}.{requested.name}"),
        None,
    )
    capabilities = sorted(
        {
            key
            for model in match
            for key, value in (model.get("capabilities") or {}).items()
            if str(value).lower() == "true"
        }
    )
    remaining = float(usage["limit"]) - float(usage["currentValue"]) if usage else None
    return {
        "listed": bool(match),
        "skus": sorted({s.get("name") for m in match for s in m.get("skus", []) if s.get("name")}),
        "quotaRemainingKTpm": remaining,
        "capabilities": capabilities,
        "problems": availability.evaluate(requested, models, usages),
    }


def evaluate_deployments(
    candidates: dict[str, dict[str, Any]], deployments: list[dict[str, Any]]
) -> list[str]:
    """Pure check that the deployed combinations equal the candidates, at tested capacity."""
    problems: list[str] = []
    by_name = {d.get("name"): d for d in deployments}
    for role, wanted in candidates.items():
        deployed = by_name.get(wanted["name"])
        if deployed is None:
            problems.append(f"{role}: deployment {wanted['name']} not found")
            continue
        model = deployed.get("properties", {}).get("model", {})
        sku = deployed.get("sku", {})
        actual = (model.get("name"), model.get("version"), sku.get("name"), sku.get("capacity"))
        expected = (
            wanted["modelName"],
            wanted["modelVersion"],
            wanted["skuName"],
            wanted["capacity"],
        )
        if actual != expected:
            problems.append(f"{role}: deployed {actual} differs from candidate {expected}")
        state = deployed.get("properties", {}).get("provisioningState")
        if state != "Succeeded":
            problems.append(f"{role}: provisioningState is {state}")
    return problems


def check_private_resolution(host: str) -> tuple[list[str], bool]:
    """Resolve the endpoint; True when every address is private (the expected private path)."""
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, 443)})
    except socket.gaierror:
        return [], False
    return addresses, all(ipaddress.ip_address(a).is_private for a in addresses)


def render_markdown(record: dict[str, Any]) -> str:
    """Content-free Markdown summary for the issue."""
    lines = [
        f"### Model validation ({record['generatedAtUtc']})",
        "",
        f"Region `{record['location']}`, SKU `{SKU}`, network mode `{record['networkMode']}`, "
        f"principal idtyp=`{record['identity'].get('idtyp')}` "
        f"managedIdentity={record['identity'].get('managedIdentity')}.",
        "",
        "| Role | Deployment | Model | Version | Capacity (K TPM) | State | Quota left (K TPM) |",
        "|---|---|---|---|---|---|---|",
    ]
    for item in record["combinations"]:
        lines.append(
            f"| {item['role']} | {item['deployment']} | {item['model']} | {item['version']} "
            f"| {item['capacityKTpm']} | {item['state']} | {item['quotaRemainingKTpm']} |"
        )
    lines += ["", "| Step | Result | Detail |", "|---|---|---|"]
    lines += [f"| {c['step']} | {c['status']} | {c['detail']} |" for c in record["checks"]]
    if record["unverified"]:
        lines += ["", *(f"- UNVERIFIED: {note}" for note in record["unverified"])]
    return "\n".join(lines)


class Recorder:
    def __init__(self) -> None:
        self.checks: list[dict[str, str]] = []

    def add(self, step: str, ok: bool, detail: str) -> bool:
        self.checks.append({"step": step, "status": "PASS" if ok else "FAIL", "detail": detail})
        smoke._report(step, ok, detail)
        return ok


def _tokens(result: dict[str, Any]) -> str:
    return f"tokens={result.get('usage', {}).get('total_tokens')}"


def _failure(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        hint = " (throttled: capacity/quota)" if error.code == 429 else ""
        return f"HTTP {error.code}{hint}"
    return type(error).__name__


def run_data_plane(
    recorder: Recorder, base: str, token: str, candidates: dict[str, dict[str, Any]]
) -> None:
    reasoning = candidates["reasoning"]["name"]
    classifier = candidates["classifier"]["name"]
    embeddings = candidates["embeddings"]["name"]
    prompt = [{"role": "user", "content": "Return the sum of 2 and 3 as JSON."}]
    image = base64.b64encode(smoke._png(64, 64, (255, 0, 0))).decode()
    vision = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Reply with the single word for this image's colour."},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
            ],
        }
    ]

    def structured(name: str) -> None:
        step = f"structured output ({name})"
        try:
            result = smoke._chat(
                base,
                token,
                name,
                prompt,
                response_format=STRUCTURED_OUTPUT,
                max_completion_tokens=1000,
            )
            parsed = json.loads(result["choices"][0]["message"]["content"])
            recorder.add(step, parsed == {"answer": 5}, _tokens(result))
        except DATA_ERRORS as error:
            recorder.add(step, False, _failure(error))

    structured(reasoning)
    structured(classifier)
    try:
        result = smoke._chat(base, token, classifier, vision, max_completion_tokens=1000)
        text = result["choices"][0]["message"]["content"].lower()
        recorder.add(
            f"image input ({classifier})", text.strip().rstrip(".!") == "red", _tokens(result)
        )
    except DATA_ERRORS as error:
        recorder.add(f"image input ({classifier})", False, _failure(error))
    try:
        data = smoke._request(
            f"{base}openai/v1/embeddings",
            token,
            {"model": embeddings, "input": "synthetic smoke test sentence"},
        )
        size = len(data["data"][0]["embedding"])
        recorder.add(f"embeddings ({embeddings})", size > 0, f"dimensions={size}")
    except DATA_ERRORS as error:
        recorder.add(f"embeddings ({embeddings})", False, _failure(error))


DEFAULT_RESOURCE_GROUP = "rg-tender-dev"


def _arm_list(url: str, token: str) -> list[dict[str, Any]]:
    """Read every page of an ARM list response (read-only)."""
    items: list[dict[str, Any]] = []
    next_url: str | None = url
    while next_url:
        page = smoke._request(next_url, token)
        items.extend(page.get("value", []))
        next_url = page.get("nextLink")
    return items


def discover_target(args: argparse.Namespace, token: str) -> list[str]:
    """Fill in subscription, resource group and account name from the signed-in identity.

    Returns problems; explicit arguments always win, discovery only fills what was omitted.
    """
    if not args.subscription_id:
        subscriptions = [
            s
            for s in _arm_list(f"{smoke.ARM}/subscriptions?api-version=2022-12-01", token)
            if s.get("state") == "Enabled"
        ]
        if len(subscriptions) != 1:
            return [
                f"found {len(subscriptions)} enabled subscriptions; pass --subscription-id "
                "(or set AZURE_SUBSCRIPTION_ID)"
            ]
        args.subscription_id = subscriptions[0]["subscriptionId"]
    if not args.account_name:
        accounts = [
            a
            for a in _arm_list(
                f"{smoke.ARM}/subscriptions/{args.subscription_id}/resourceGroups/"
                f"{args.resource_group}/providers/Microsoft.CognitiveServices/accounts"
                "?api-version=" + smoke.ARM_API,
                token,
            )
            if a.get("kind") == "AIServices"
        ]
        if len(accounts) != 1:
            return [
                f"found {len(accounts)} AIServices accounts in {args.resource_group}; "
                "pass --account-name"
            ]
        args.account_name = accounts[0]["name"]
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subscription-id", default=os.environ.get("AZURE_SUBSCRIPTION_ID"))
    parser.add_argument("--resource-group", default=DEFAULT_RESOURCE_GROUP)
    parser.add_argument("--account-name", help="Foundry account; discovered if omitted")
    parser.add_argument("--location", choices=["swedencentral"], default="swedencentral")
    parser.add_argument("--network-mode", choices=["public", "private"], default="private")
    parser.add_argument("--default-policy", default="Microsoft.DefaultV2")
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument(
        "--also-check",
        action="append",
        type=availability.parse_requested,
        default=[],
        metavar="NAME:VERSION:CAPACITY_IN_K_TPM",
        help="alternative model to list and quota-check only (nothing is deployed or called)",
    )
    parser.add_argument("--output", type=Path, help="write the JSON record here (outside the repo)")
    args = parser.parse_args()

    try:
        from azure.identity import DefaultAzureCredential
    except ImportError:
        print("azure-identity is required: pip install azure-identity")
        return 2

    credential = DefaultAzureCredential()
    try:
        discovery = discover_target(args, credential.get_token(smoke.ARM_SCOPE).token)
    except Exception as error:  # noqa: BLE001 - credential and network errors vary
        print(f"Could not sign in or discover the target: {_failure(error)}")
        return 2
    if discovery:
        print("; ".join(discovery))
        return 2
    print(f"Target: subscription {args.subscription_id}, {args.resource_group}/{args.account_name}")

    candidates = load_candidates(args.config)
    recorder = Recorder()
    unverified: list[str] = []
    problems = evaluate_candidates(candidates)
    recorder.add("candidates are Data Zone Standard", not problems, "; ".join(problems) or "ok")

    host = f"{args.account_name}.openai.azure.com"
    _, private = check_private_resolution(host)
    if args.network_mode == "private":
        recorder.add(
            "endpoint resolves to a private address",
            private,
            "private" if private else "not private or unresolved: run from the peered network",
        )

    combinations: list[dict[str, Any]] = []
    try:
        regional = (
            f"{smoke.ARM}/subscriptions/{args.subscription_id}/providers/Microsoft.CognitiveServices"
            f"/locations/{args.location}"
        )
        arm_token = credential.get_token(smoke.ARM_SCOPE).token
        models = _arm_list(f"{regional}/models?api-version={smoke.ARM_API}", arm_token)
        usages = _arm_list(f"{regional}/usages?api-version={smoke.ARM_API}", arm_token)
    except DATA_ERRORS as error:
        recorder.add("model listing and quota", False, _failure(error))
        models, usages = [], []
    listings: dict[str, dict[str, Any]] = {}
    for role, item in candidates.items():
        # Existing allocations are validated by the deployment check below.
        requested = availability.Requested(item["modelName"], item["modelVersion"], 0)
        listings[role] = describe_listing(requested, models, usages)
        recorder.add(
            f"listing and quota ({role}: {requested.name} {requested.version})",
            not listings[role]["problems"],
            "; ".join(listings[role]["problems"])
            or f"skus={','.join(listings[role]['skus'])} "
            f"quota left {listings[role]['quotaRemainingKTpm']}K TPM",
        )
    for requested in args.also_check:
        extra = describe_listing(requested, models, usages)
        recorder.add(
            f"alternative listing and quota ({requested.name} {requested.version})",
            not extra["problems"],
            "; ".join(extra["problems"]) or f"quota left {extra['quotaRemainingKTpm']}K TPM",
        )

    identity: dict[str, Any] = {}
    try:
        arm_token = credential.get_token(smoke.ARM_SCOPE).token
        scope = (
            f"{smoke.ARM}/subscriptions/{args.subscription_id}/resourceGroups/{args.resource_group}"
            f"/providers/Microsoft.CognitiveServices/accounts/{args.account_name}"
        )
        account = smoke._request(f"{scope}?api-version={smoke.ARM_API}", arm_token)
        deployments = smoke._request(
            f"{scope}/deployments?api-version={smoke.ARM_API}", arm_token
        ).get("value", [])
        diag = smoke._request(
            f"{scope}/providers/Microsoft.Insights/diagnosticSettings"
            "?api-version=2021-05-01-preview",
            arm_token,
        ).get("value", [])
        categories = [
            str(log.get("category") or log.get("categoryGroup") or "unknown enabled log")
            for setting in diag
            for log in setting.get("properties", {}).get("logs", [])
            if log.get("enabled")
        ]
        # Resource-log categories are reported separately and do not gate the smoke tests: they use
        # synthetic inputs only, and governance policy may add log settings this repo cannot remove.
        log_sources = sorted(
            {
                f"{setting.get('name')}: {log.get('category') or log.get('categoryGroup')}"
                for setting in diag
                for log in setting.get("properties", {}).get("logs", [])
                if log.get("enabled")
            }
        )
        control = (
            smoke.evaluate_control_plane(
                account,
                deployments,
                [],
                args.network_mode,
                candidates["embeddings"]["name"],
                args.default_policy,
            )
            + smoke.evaluate_account_state(account, args.location)
            + evaluate_deployments(candidates, deployments)
        )
        recorder.add(
            "resource-log categories (does not block smoke tests)",
            not categories,
            "none enabled"
            if not categories
            else "enabled without a documented metadata-only guarantee: "
            + "; ".join(log_sources)
            + ". Settings named setByPolicy-* come from governance policy. Verify no prompt or "
            "completion text reaches Log Analytics before real tender data is processed",
        )
        if not any(
            setting.get("properties", {}).get("workspaceId")
            and any(
                metric.get("category") == "AllMetrics" and metric.get("enabled")
                for metric in setting.get("properties", {}).get("metrics", [])
            )
            for setting in diag
        ):
            control.append("no diagnostic setting exports AllMetrics to Log Analytics")
        recorder.add(
            "deployed combinations and control plane",
            not control,
            "; ".join(control) or "deployed model/version/SKU/capacity match, state Succeeded",
        )
        unverified = smoke.unverified_notes(
            deployments, candidates["embeddings"]["name"], args.default_policy
        )
        unverified.extend(
            f"text deployment {item['name']}: effective guardrail filters are NOT verified; "
            "confirm the intended policy and enabled filters in the Foundry portal"
            for role, item in candidates.items()
            if role != "embeddings"
        )
        by_name = {d.get("name"): d for d in deployments}
        for role, item in candidates.items():
            deployed = by_name.get(item["name"], {})
            model = deployed.get("properties", {}).get("model", {})
            combinations.append(
                {
                    "role": role,
                    "deployment": item["name"],
                    "model": model.get("name"),
                    "version": model.get("version"),
                    "sku": deployed.get("sku", {}).get("name"),
                    "capacityKTpm": deployed.get("sku", {}).get("capacity"),
                    "state": deployed.get("properties", {}).get("provisioningState"),
                    "quotaRemainingKTpm": listings[role]["quotaRemainingKTpm"],
                    "capabilities": listings[role]["capabilities"],
                }
            )
    except Exception as error:  # noqa: BLE001 - credential and parse errors vary by environment
        recorder.add("deployed combinations and control plane", False, _failure(error))

    # Never send inference requests unless the Data Zone, DNS and control-plane checks passed.
    gate = blocking_failures(recorder.checks)
    if gate:
        recorder.add("data-plane smoke tests", False, "skipped, failed: " + "; ".join(gate))
    else:
        try:
            data_token = credential.get_token(smoke.DATA_SCOPE).token
            claims = smoke.token_claims(data_token)
            identity = {
                "idtyp": claims.get("idtyp"),
                "managedIdentity": bool(claims.get("xms_mirid")),
            }
            run_data_plane(recorder, f"https://{host}/", data_token, candidates)
        except Exception as error:  # noqa: BLE001 - credential errors vary by environment
            recorder.add("data-plane credential", False, type(error).__name__)

    record = {
        "generatedAtUtc": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M"),
        "location": args.location,
        "networkMode": args.network_mode,
        "identity": identity,
        "combinations": combinations,
        "checks": recorder.checks,
        "unverified": unverified,
    }
    print()
    print(render_markdown(record))
    print("\nManual follow-up: confirm no prompt or completion text appears in Log Analytics.")
    if args.output:
        args.output.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return 0 if all(c["status"] == "PASS" for c in recorder.checks) else 1


if __name__ == "__main__":
    sys.exit(main())
