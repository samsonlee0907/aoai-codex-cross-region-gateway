#!/usr/bin/env python3
"""Zero-proxy-hop Python example: direct Azure OpenAI Responses API calls with
in-process region-aware encrypted reasoning sanitization (`src/sanitizer.py`).

Demonstrates a 3-turn round-trip across two Azure OpenAI regions
(Region A -> Region B -> Region A) with:
  - `store=False`
  - `include=["reasoning.encrypted_content"]`
  - `reasoning={"effort": "high"}`
  - Keyless Microsoft Entra ID auth (`EntraTokenProvider`)

Usage:
  export AOAI_REGION_A_ENDPOINT="https://aoai-region-a.cognitiveservices.azure.com/openai/v1/responses"
  export AOAI_REGION_B_ENDPOINT="https://aoai-region-b.cognitiveservices.azure.com/openai/v1/responses"
  python3 examples/direct_responses_inprocess.py --auth-mode az_cli
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Allow running directly as `python3 examples/direct_responses_inprocess.py` from repo root
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.auth import EntraTokenProvider
from src.sanitizer import (
    ProvenanceStore,
    extract_encrypted_items_from_response,
    sanitize_responses_input,
)


def extract_assistant_text(resp_obj: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in resp_obj.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                text = block.get("text", "")
                if text:
                    parts.append(text)
    return "\n".join(parts).strip()


def post_responses(endpoint: str, token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any], float]:
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw), round((time.monotonic() - t0) * 1000, 1)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"error": {"raw": raw[:500]}}
        return exc.code, body, round((time.monotonic() - t0) * 1000, 1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Direct Azure OpenAI Responses API round-trip with in-process sanitization"
    )
    parser.add_argument(
        "--region-a-endpoint",
        default=os.environ.get(
            "AOAI_REGION_A_ENDPOINT",
            "https://aoai-region-a.cognitiveservices.azure.com/openai/v1/responses",
        ),
        help="Region A Responses API URL",
    )
    parser.add_argument(
        "--region-b-endpoint",
        default=os.environ.get(
            "AOAI_REGION_B_ENDPOINT",
            "https://aoai-region-b.cognitiveservices.azure.com/openai/v1/responses",
        ),
        help="Region B Responses API URL",
    )
    parser.add_argument("--region-a-name", default=os.environ.get("AOAI_REGION_A_NAME", "eastus2"))
    parser.add_argument("--region-b-name", default=os.environ.get("AOAI_REGION_B_NAME", "swedencentral"))
    parser.add_argument("--model-a", default=os.environ.get("AOAI_REGION_A_MODEL", "gpt-6.1-sol"))
    parser.add_argument("--model-b", default=os.environ.get("AOAI_REGION_B_MODEL", "gpt-6.1-terra"))
    parser.add_argument(
        "--auth-mode",
        choices=("imds", "az_cli", "env"),
        default=os.environ.get("GATEWAY_AUTH_MODE", "az_cli"),
        help="Microsoft Entra ID token source",
    )
    parser.add_argument("--tenant-id", default=os.environ.get("AZURE_TENANT_ID"))
    parser.add_argument("--effort", default="high", choices=("low", "medium", "high"))
    args = parser.parse_args()

    token_provider = EntraTokenProvider(mode=args.auth_mode, tenant_id=args.tenant_id)
    provenance = ProvenanceStore()

    turns = [
        (
            args.region_a_name,
            args.region_a_endpoint,
            args.model_a,
            (
                "Remember codename TITAN-6712. Find the smallest positive integer n such that "
                "n mod 3 = 2, n mod 5 = 3, and n mod 7 = 2. Reply concisely with the codename and n."
            ),
        ),
        (
            args.region_b_name,
            args.region_b_endpoint,
            args.model_b,
            (
                "Using n from Turn 1, find the smallest integer m > n such that m mod 4 = 3, "
                "m mod 9 = 5, and m mod 11 = 7. Also repeat the Turn 1 codename TITAN-6712 and "
                "remember secondary tag LYRA-208. Reply concisely with the codename, tag, and m."
            ),
        ),
        (
            args.region_a_name,
            args.region_a_endpoint,
            args.model_a,
            (
                "Recall both the Turn 1 codename and the Turn 2 secondary tag, and compute m + n "
                "using m from Turn 2 and n from Turn 1. Reply concisely."
            ),
        ),
    ]

    conversation: list[dict[str, Any]] = []
    for idx, (target_region, endpoint, model, prompt) in enumerate(turns, start=1):
        conversation.append({"type": "message", "role": "user", "content": prompt})

        raw_request: dict[str, Any] = {
            "model": model,
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "reasoning": {"effort": args.effort},
            "input": list(conversation),
        }

        san = sanitize_responses_input(
            raw_request,
            target_region=target_region,
            provenance=provenance,
            sanitize=True,
            compaction_policy="reject",
        )
        if san.rejected_reason:
            raise RuntimeError(f"Turn {idx} rejected by compaction policy: {san.rejected_reason}")

        token = token_provider.get_token()
        status, resp_obj, latency_ms = post_responses(endpoint, token, san.body)

        usage = resp_obj.get("usage") or {}
        in_tok = usage.get("input_tokens", 0)
        cached_tok = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        r_tok = (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
        cache_pct = (cached_tok / in_tok * 100.0) if in_tok else 0.0

        print(
            f"[Turn {idx}] {model} @ {target_region} -> HTTP {status} ({latency_ms} ms) | "
            f"rs_* seen={len(san.incoming_encrypted)} kept={len(san.kept_encrypted)} "
            f"stripped={len(san.stripped_items)} | "
            f"in={in_tok} cached={cached_tok} ({cache_pct:.1f}%) out={out_tok} reasoning={r_tok}"
        )

        if status != 200:
            print("  ERROR:", json.dumps(resp_obj.get("error") or resp_obj, indent=2))
            sys.exit(1)

        # Record provenance for emitted encrypted items and append all output items to history
        for rec in extract_encrypted_items_from_response(resp_obj):
            provenance.record(rec.item_id, target_region)
        for out_item in resp_obj.get("output") or []:
            if isinstance(out_item, dict):
                conversation.append(out_item)

        print(f"  Response: {extract_assistant_text(resp_obj)}")


if __name__ == "__main__":
    main()
