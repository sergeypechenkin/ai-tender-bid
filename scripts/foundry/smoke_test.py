"""Human-run smoke test for the Foundry account (INF-02 acceptance). Never run by CI.

Verifies with Entra ID credentials only (no keys exist on the account):
  * control plane: local auth disabled, network mode, Data Zone Standard deployments, text guardrail
    policy on text models and none on embeddings, metrics-only diagnostics (no log category);
  * data plane: structured output, image input and embeddings, using synthetic inputs.

Output contains statuses, token counts and vector sizes only, never prompts or completions.
Requires `azure-identity` (installed with the project's Azure client dependencies). In private mode
run it from a VNet-integrated worker or application host, not from a CI runner.

Usage:
    python scripts/foundry/smoke_test.py --subscription-id <id> --resource-group <rg> \
        --account-name <ais-...> --network-mode public
"""

from __future__ import annotations

import argparse
import base64
import json
import struct
import sys
import urllib.error
import urllib.request
import zlib
from typing import Any

ARM = "https://management.azure.com"
ARM_API = "2025-06-01"
DATA_SCOPE = "https://cognitiveservices.azure.com/.default"
ARM_SCOPE = "https://management.azure.com/.default"


def evaluate_control_plane(
    account: dict[str, Any],
    deployments: list[dict[str, Any]],
    diagnostic_categories: list[str],
    network_mode: str,
    embedding_name: str,
) -> list[str]:
    """Pure check of ARM responses; returns problems, empty when compliant."""
    problems: list[str] = []
    props = account.get("properties", {})
    if props.get("disableLocalAuth") is not True:
        problems.append("local (key) authentication is not disabled")
    expected_access = "Disabled" if network_mode == "private" else "Enabled"
    if props.get("publicNetworkAccess") != expected_access:
        problems.append(f"publicNetworkAccess is not {expected_access}")
    if not deployments:
        problems.append("no model deployments found")
    for deployment in deployments:
        name = deployment.get("name", "?")
        sku = deployment.get("sku", {}).get("name")
        if sku != "DataZoneStandard":
            problems.append(f"deployment {name} is {sku}, expected DataZoneStandard")
        policy = deployment.get("properties", {}).get("raiPolicyName")
        if name == embedding_name and policy:
            problems.append(f"embedding deployment {name} has a text content filter ({policy})")
        if name != embedding_name and not policy:
            problems.append(f"text deployment {name} has no guardrail policy")
    if diagnostic_categories:
        problems.append(
            "resource-log categories enabled without a documented metadata-only guarantee: "
            + ", ".join(sorted(diagnostic_categories))
        )
    return problems


def _png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _request(
    url: str, token: str, body: dict[str, Any] | None = None, method: str = "GET"
) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 - fixed https endpoints
        url,
        data=data,
        method=method if data is None else "POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310
        parsed: dict[str, Any] = json.loads(response.read())
    return parsed


def _chat(
    base: str, token: str, deployment: str, messages: list[dict[str, Any]], **extra: Any
) -> dict[str, Any]:
    body = {"model": deployment, "messages": messages, "max_completion_tokens": 400, **extra}
    return _request(f"{base}openai/v1/chat/completions", token, body)


def _report(step: str, ok: bool, detail: str) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}: {step} ({detail})")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subscription-id", required=True)
    parser.add_argument("--resource-group", required=True)
    parser.add_argument("--account-name", required=True)
    parser.add_argument("--network-mode", choices=["public", "private"], default="public")
    parser.add_argument("--reasoning-deployment", default="reasoning")
    parser.add_argument("--small-deployment", default="classifier")
    parser.add_argument("--embedding-deployment", default="embeddings")
    args = parser.parse_args()

    try:
        from azure.identity import DefaultAzureCredential
    except ImportError:
        print("azure-identity is required: install the project's Azure client dependencies.")
        return 2

    credential = DefaultAzureCredential()
    arm_token = credential.get_token(ARM_SCOPE).token
    data_token = credential.get_token(DATA_SCOPE).token
    scope = (
        f"{ARM}/subscriptions/{args.subscription_id}/resourceGroups/{args.resource_group}"
        f"/providers/Microsoft.CognitiveServices/accounts/{args.account_name}"
    )
    account = _request(f"{scope}?api-version={ARM_API}", arm_token)
    deployments = _request(f"{scope}/deployments?api-version={ARM_API}", arm_token).get("value", [])
    diag = _request(
        f"{scope}/providers/Microsoft.Insights/diagnosticSettings?api-version=2021-05-01-preview",
        arm_token,
    ).get("value", [])
    categories = [
        log["category"]
        for setting in diag
        for log in setting.get("properties", {}).get("logs", [])
        if log.get("enabled") and log.get("category")
    ]
    problems = evaluate_control_plane(
        account, deployments, categories, args.network_mode, args.embedding_deployment
    )
    ok = _report("control plane configuration", not problems, "; ".join(problems) or "compliant")

    base = f"https://{args.account_name}.openai.azure.com/"
    schema = {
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
    try:
        result = _chat(
            base,
            data_token,
            args.reasoning_deployment,
            [{"role": "user", "content": "Return the sum of 2 and 3 as JSON."}],
            response_format=schema,
        )
        parsed = json.loads(result["choices"][0]["message"]["content"])
        ok &= _report(
            "structured output (reasoning)",
            parsed.get("answer") == 5,
            f"tokens={result.get('usage', {}).get('total_tokens')}",
        )

        image = base64.b64encode(_png(64, 64, (255, 0, 0))).decode()
        result = _chat(
            base,
            data_token,
            args.small_deployment,
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Reply with the single word for this image's colour.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{image}"},
                        },
                    ],
                }
            ],
        )
        text = result["choices"][0]["message"]["content"].lower()
        ok &= _report(
            "image input (small)",
            "red" in text,
            f"tokens={result.get('usage', {}).get('total_tokens')}",
        )

        embedding = _request(
            f"{base}openai/v1/embeddings",
            data_token,
            {"model": args.embedding_deployment, "input": "synthetic smoke test sentence"},
        )
        vector = embedding["data"][0]["embedding"]
        ok &= _report("embeddings", len(vector) > 0, f"dimensions={len(vector)}")
    except urllib.error.HTTPError as error:
        ok = _report("data plane call", False, f"HTTP {error.code}")
    print("Manual follow-up: confirm no prompt or completion text appears in Log Analytics.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
