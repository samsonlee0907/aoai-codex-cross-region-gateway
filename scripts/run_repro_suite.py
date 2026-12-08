#!/usr/bin/env python3
"""Reproducible 6-scenario Codex CLI verification suite.

Requires:
  1. `codex` CLI installed (`npm i -g @openai/codex`)
  2. Local gateway running (`python3 -m src.gateway --config config/routes.local.json`)
  3. Codex config defining providers: gateway_passthrough, gateway_sanitize, gateway_colocated

Usage:
  python3 scripts/run_repro_suite.py --gateway http://127.0.0.1:8787 --out results/suite_results.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def set_gateway_context(gateway_url: str, scenario: str, turn: int) -> None:
    req = urllib.request.Request(
        f"{gateway_url.rstrip('/')}/_control/context",
        data=json.dumps({"scenario": scenario, "turn": turn}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


def run_codex_turn(
    codex_home: Path,
    provider: str,
    model: str,
    prompt: str,
    *,
    resume_id: str | None = None,
    cwd: Path,
    reasoning_effort: str = "high",
) -> dict:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    env["CODEX_GATEWAY_KEY"] = "local-gateway-placeholder"

    base_flags = [
        "--json",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
        "-c", f'model_provider="{provider}"',
        "-c", f'model_reasoning_effort="{reasoning_effort}"',
        "-m", model,
    ]
    if resume_id is None:
        cmd = ["codex", "exec", *base_flags, prompt]
    else:
        cmd = ["codex", "exec", "resume", *base_flags, resume_id, prompt]

    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=180)
    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)

    thread_id = resume_id
    agent_messages: list[str] = []
    errors: list[str] = []
    tool_calls: list[dict] = []

    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "thread.started" and ev.get("thread_id"):
            thread_id = ev["thread_id"]
        elif etype == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message":
                agent_messages.append(item.get("text", ""))
            elif item.get("type") == "command_execution":
                tool_calls.append({"command": item.get("command"), "exit_code": item.get("exit_code")})
        elif etype == "error":
            errors.append(ev.get("message") or json.dumps(ev))
        elif etype == "turn.failed":
            err = ev.get("error") or {}
            errors.append(err.get("message") if isinstance(err, dict) else str(err))

    return {
        "model": model,
        "provider": provider,
        "thread_id": thread_id,
        "exit_code": proc.returncode,
        "elapsed_ms": elapsed_ms,
        "agent_message": "\n".join(agent_messages).strip(),
        "tool_calls": tool_calls,
        "errors": errors,
    }


def setup_demo_repo(repo_dir: Path) -> None:
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "demo@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Demo"], cwd=str(repo_dir), check=True)
    (repo_dir / "calc.py").write_text(
        "def weighted_avg(pairs):\n"
        '    """Return weighted average for list of (value, weight) tuples."""\n'
        "    if not pairs:\n"
        "        raise ValueError('empty')\n"
        "    total_v = sum(v * w for v, w in pairs)\n"
        "    total_w = len(pairs)  # BUG: divides by count instead of sum of weights\n"
        "    return total_v / total_w\n",
        encoding="utf-8",
    )
    (repo_dir / "test_calc.py").write_text(
        "from calc import weighted_avg\n"
        "assert abs(weighted_avg([(10, 1), (20, 3)]) - 17.5) < 1e-9\n"
        "assert abs(weighted_avg([(5, 2), (15, 2)]) - 10.0) < 1e-9\n"
        "assert abs(weighted_avg([(100, 0), (50, 5)]) - 50.0) < 1e-9\n"
        "print('ALL_TESTS_PASSED')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Initial buggy calc"], cwd=str(repo_dir), check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 6 Codex CLI cross-region switch scenarios")
    parser.add_argument("--gateway", default="http://127.0.0.1:8787")
    parser.add_argument("--codex-home", default=".tmp-codex-home")
    parser.add_argument("--work-dir", default=".tmp-workspace")
    parser.add_argument("--out", default="results/suite_results.json")
    args = parser.parse_args()

    codex_home = Path(args.codex_home).resolve()
    work_dir = Path(args.work_dir).resolve()
    demo_repo = work_dir / "demo-repo"
    codex_home.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    setup_demo_repo(demo_repo)

    scenarios = [
        (
            "S1",
            "Same-Region Control (Region A -> Region A)",
            "aoai_gateway_passthrough",
            work_dir,
            [
                ("gpt-6.1-sol", "Remember codename CEDAR-19. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, and n mod 7 = 2."),
                ("gpt-6-luna", "Using n from the previous turn, compute n^2 + 100 and repeat CEDAR-19."),
            ],
        ),
        (
            "S2",
            "Cross-Region Failure & Return Recovery (Region A -> Region B -> Region A)",
            "aoai_gateway_passthrough",
            work_dir,
            [
                ("gpt-6.1-sol", "Remember codename ALPHA-7391. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, n mod 7 = 2, and n^2 mod 11 = 4."),
                ("gpt-6.1-terra", "Multiply your previous n by 13 and repeat ALPHA-7391."),
                ("gpt-6.1-sol", "Confirm session continuity by repeating ALPHA-7391 and computing n + 7."),
            ],
        ),
        (
            "S3",
            "Reverse Cross-Region Failure (Region B -> Region A)",
            "aoai_gateway_passthrough",
            work_dir,
            [
                ("gpt-6.1-terra", "Remember codename BALTIC-808. Find the smallest positive integer k > 10 such that k mod 4 = 3, k mod 5 = 2, and k mod 7 = 1."),
                ("gpt-6.1-sol", "Double k from the previous turn and repeat BALTIC-808."),
            ],
        ),
        (
            "S4",
            "Sanitizing Gateway Workaround Round-Trip (Region A <-> Region B)",
            "aoai_gateway_sanitize",
            work_dir,
            [
                ("gpt-6.1-sol", "Remember codename ORION-42. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, n mod 7 = 2, and n^2 mod 11 = 4."),
                ("gpt-6.1-terra", "Multiply your previous n by 13 and repeat ORION-42."),
                ("gpt-6.1-sol", "Take the product from the previous turn, subtract 85, and repeat ORION-42."),
            ],
        ),
        (
            "S5",
            "Sanitizing Gateway Workaround: Coding & Tool Execution Across Regions",
            "aoai_gateway_sanitize",
            demo_repo,
            [
                ("gpt-6.1-sol", "Inspect calc.py and test_calc.py, run python3 test_calc.py to observe the failure, and explain the bug including zero-sum weight edge cases. Do NOT edit files yet."),
                ("gpt-6.1-terra", "Fix calc.py (guard total weight == 0 with ValueError) and run python3 test_calc.py to verify ALL_TESTS_PASSED."),
            ],
        ),
    ]

    results = []
    for sid, title, provider, cwd, turns in scenarios:
        print(f"\n=== {sid}: {title} ===")
        tid = None
        turn_out = []
        for idx, (model, prompt) in enumerate(turns, start=1):
            set_gateway_context(args.gateway, sid, idx)
            r = run_codex_turn(codex_home, provider, model, prompt, resume_id=tid, cwd=cwd)
            if r["thread_id"]:
                tid = r["thread_id"]
            turn_out.append({"turn": idx, **r})
            status = "PASS" if r["exit_code"] == 0 else f"FAIL(rc={r['exit_code']})"
            print(f"  T{idx} [{model}] -> {status} ({r['elapsed_ms']} ms)")
        results.append({"id": sid, "title": title, "provider": provider, "thread_id": tid, "turns": turn_out})

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"generated_utc": datetime.now(timezone.utc).isoformat(), "scenarios": results}, indent=2),
        encoding="utf-8",
    )
    print(f"\nSaved results to {out_path}")


if __name__ == "__main__":
    main()
