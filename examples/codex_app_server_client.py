#!/usr/bin/env python3
"""Multi-turn stdio JSON-RPC client driving `codex app-server` across Azure regions.

Exercises the exact protocol used by the VS Code Codex extension and Codex Desktop App
(`initialize` -> `thread/start` -> `turn/start` with mid-thread model switches) through
the local region-aware sanitizing gateway (`aoai_gateway_sanitize`).

Prerequisites:
  1. `codex` installed (`npm i -g @openai/codex`)
  2. Sanitizing gateway running (`python3 -m src.gateway --config config/routes.local.json`)
  3. `~/.codex/config.toml` (or `--codex-home`) defining `aoai_gateway_sanitize`

Usage:
  export CODEX_GATEWAY_KEY="local-gateway-placeholder"
  python3 examples/codex_app_server_client.py --provider aoai_gateway_sanitize
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


class AppServerClient:
    """Minimal stdio JSON-RPC 2.0 client for `codex app-server`."""

    def __init__(self, codex_home: Path | None = None, gateway_key: str = "local-gateway-placeholder") -> None:
        env = os.environ.copy()
        if codex_home is not None:
            env["CODEX_HOME"] = str(codex_home.resolve())
        env.setdefault("CODEX_GATEWAY_KEY", gateway_key)

        self._proc = subprocess.Popen(
            ["codex", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        self._req_id = 0

    def _send(self, payload: dict[str, Any]) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._req_id += 1
        req_id = self._req_id
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        assert self._proc.stdout is not None
        while True:
            line = self._proc.stdout.readline()
            if not line:
                stderr_tail = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"codex app-server exited before responding to {method}: {stderr_tail[:500]}")
            msg = json.loads(line)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"JSON-RPC error on {method}: {msg['error']}")
                return msg.get("result") or {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def run_turn(self, thread_id: str, model: str, prompt: str, effort: str = "high") -> dict[str, Any]:
        t0 = time.monotonic()
        self.request(
            "turn/start",
            {
                "threadId": thread_id,
                "model": model,
                "effort": effort,
                "input": [{"type": "text", "text": prompt}],
            },
        )

        agent_messages: list[str] = []
        turn_status = "unknown"
        turn_error: Any = None

        assert self._proc.stdout is not None
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError("codex app-server stream closed before turn/completed")
            msg = json.loads(line)
            method = msg.get("method", "")
            params = msg.get("params") or {}

            if method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage":
                    text = item.get("text", "")
                    if text:
                        agent_messages.append(text)
            elif method == "error":
                turn_error = params.get("error") or params
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                turn_status = turn.get("status", "completed")
                if turn.get("error"):
                    turn_error = turn["error"]
                break

        return {
            "status": turn_status,
            "agent_message": "\n".join(agent_messages).strip(),
            "error": turn_error,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            self._proc.wait(timeout=5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-turn codex app-server cross-region round-trip example")
    parser.add_argument("--provider", default="aoai_gateway_sanitize", help="Model provider in config.toml")
    parser.add_argument("--model-a", default="gpt-6.1-sol", help="Region A model (Turn 1 & Turn 3)")
    parser.add_argument("--model-b", default="gpt-6.1-terra", help="Region B model (Turn 2)")
    parser.add_argument("--effort", default="high", choices=("low", "medium", "high"))
    parser.add_argument("--codex-home", type=Path, default=None, help="Optional custom CODEX_HOME directory")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="Workspace cwd passed to thread/start")
    args = parser.parse_args()

    client = AppServerClient(codex_home=args.codex_home)
    try:
        init = client.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "aoai-cross-region-example",
                    "title": "AOAI Cross-Region App-Server Example",
                    "version": "1.0.0",
                }
            },
        )
        client.notify("initialized")
        print(f"Connected to codex app-server: {init.get('userAgent', 'ok')}")

        thread_res = client.request(
            "thread/start",
            {
                "model": args.model_a,
                "modelProvider": args.provider,
                "cwd": str(args.cwd.resolve()),
                "approvalPolicy": "never",
                "sandbox": "read-only",
            },
        )
        thread_id = (thread_res.get("thread") or {}).get("id") or thread_res.get("threadId")
        if not thread_id:
            raise RuntimeError(f"thread/start did not return thread ID: {thread_res}")
        print(f"Started thread: {thread_id}\n")

        turns = [
            (
                args.model_a,
                (
                    "Remember codename HELIOS-8294. Find the smallest positive integer n such that "
                    "n mod 3 = 2, n mod 5 = 3, and n mod 7 = 2. Reply concisely with the codename and n."
                ),
            ),
            (
                args.model_b,
                (
                    "Using n from Turn 1, find the smallest integer m > n such that m mod 4 = 3, "
                    "m mod 9 = 5, and m mod 11 = 7. Also repeat the Turn 1 codename HELIOS-8294 and "
                    "remember secondary tag BOREAL-551. Reply concisely with the codename, tag, and m."
                ),
            ),
            (
                args.model_a,
                (
                    "Recall both the Turn 1 codename and the Turn 2 secondary tag, and compute m + n "
                    "using m from Turn 2 and n from Turn 1. Reply concisely."
                ),
            ),
        ]

        for idx, (model, prompt) in enumerate(turns, start=1):
            res = client.run_turn(thread_id, model=model, prompt=prompt, effort=args.effort)
            print(f"[Turn {idx}] model={model} | status={res['status']} ({res['elapsed_ms']} ms)")
            if res["error"]:
                print("  ERROR:", json.dumps(res["error"], indent=2))
                sys.exit(1)
            print(f"  Response: {res['agent_message']}")
    finally:
        client.close()


if __name__ == "__main__":
    main()
