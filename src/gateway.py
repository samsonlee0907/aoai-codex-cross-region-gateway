#!/usr/bin/env python3
"""Zero-dependency streaming SSE AI Gateway for Azure OpenAI Responses API.

Routes Codex CLI, Codex clients (VS Code extension / Desktop App via `codex app-server`),
and direct Responses API application traffic to regional Azure OpenAI / Foundry backends
using Entra ID authentication, with side-by-side route prefixes for testing and rollout:
  - /mode/passthrough/v1/responses  (verbatim forwarding; reproduces cross-region HTTP 400)
  - /mode/sanitize/v1/responses     (selective region-aware sanitization workaround)
  - /mode/colocated/v1/responses    (optional single-region baseline route)

Usage:
  python3 -m src.gateway --config config/routes.example.json --auth-mode imds --port 8787
"""
from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import socketserver
import ssl
import threading
import time
import urllib.parse
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.auth import EntraTokenProvider
from src.sanitizer import (
    ProvenanceStore,
    extract_encrypted_items_from_response,
    extract_encrypted_items_from_sse_event,
    sanitize_responses_input,
)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class GatewayState:
    def __init__(
        self,
        config: dict[str, Any],
        token_provider: EntraTokenProvider,
        log_path: Path | None,
        compaction_policy: str = "drop_with_warning",
    ) -> None:
        self.backends: dict[str, dict[str, str]] = config["backends"]
        self.routes: dict[str, dict[str, list[str]]] = config["routes"]
        self.token_provider = token_provider
        self.log_path = log_path
        self.compaction_policy = compaction_policy
        self.provenance = ProvenanceStore()
        self.lock = threading.Lock()
        self.context: dict[str, Any] = {"scenario": "interactive", "turn": 0}
        self.call_seq = 0

    def next_call(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self.call_seq += 1
            return self.call_seq, dict(self.context)

    def append_log(self, entry: dict[str, Any]) -> None:
        if not self.log_path:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def make_handler(state: GatewayState) -> type[http.server.BaseHTTPRequestHandler]:
    class GatewayHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "provenance_entries": len(state.provenance),
                        "modes": sorted(state.routes.keys()),
                        "compaction_policy": state.compaction_policy,
                    },
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            clen = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(clen) if clen > 0 else b"{}"

            if self.path == "/_control/context":
                data = json.loads(raw_body.decode("utf-8"))
                with state.lock:
                    state.context["scenario"] = data.get("scenario", "interactive")
                    state.context["turn"] = data.get("turn", 0)
                self._send_json(200, {"ok": True, "ctx": state.context})
                return

            parts = [p for p in urllib.parse.urlsplit(self.path).path.split("/") if p]
            if len(parts) < 4 or parts[0] != "mode" or parts[1] not in state.routes or parts[-1] != "responses":
                self._send_json(404, {"error": f"unhandled path: {self.path}"})
                return

            mode = parts[1]
            t0 = time.monotonic()
            call_id, ctx = state.next_call()

            try:
                body = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": {"message": f"Invalid JSON body: {exc}"}})
                return

            req_model = body.get("model", "")
            route = state.routes[mode].get(req_model)
            if not route:
                self._send_json(
                    400,
                    {"error": {"message": f"Model '{req_model}' is not configured for mode '{mode}'"}},
                )
                return

            target_region, upstream_model = route[0], route[1]
            backend = state.backends[target_region]
            body["model"] = upstream_model

            san = sanitize_responses_input(
                body,
                target_region=target_region,
                provenance=state.provenance,
                sanitize=(mode == "sanitize"),
                compaction_policy=state.compaction_policy,
            )
            if san.rejected_reason:
                self._send_json(
                    409,
                    {
                        "error": {
                            "type": "cross_region_compaction_conflict",
                            "code": "foreign_compaction_item",
                            "message": san.rejected_reason,
                        }
                    },
                )
                return

            outbound_bytes = json.dumps(san.body).encode("utf-8")
            token = state.token_provider.get_token()

            scheme = backend.get("scheme", "https")
            host = backend["host"]
            port = int(backend.get("port", 443 if scheme == "https" else 80))
            upstream_path = backend.get("responses_path", "/openai/v1/responses")

            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    host, port, context=ssl.create_default_context(), timeout=180
                )
            else:
                conn = http.client.HTTPConnection(host, port, timeout=180)

            upstream_headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": self.headers.get("Accept", "text/event-stream"),
                # Keep upstream responses uncompressed so SSE data lines can be inspected live
                "Accept-Encoding": "identity",
            }
            conn.request("POST", upstream_path, body=outbound_bytes, headers=upstream_headers)
            up_resp = conn.getresponse()
            status = up_resp.status
            ctype = up_resp.getheader("Content-Type", "application/json")

            output_encrypted: list[dict[str, Any]] = []
            usage: dict[str, Any] = {}
            error_obj: Any = None
            response_id: str | None = None

            if status != 200 or "text/event-stream" not in ctype.lower():
                resp_bytes = up_resp.read()
                conn.close()
                try:
                    parsed = json.loads(resp_bytes.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict):
                        error_obj = parsed.get("error")
                        response_id = parsed.get("id")
                        usage = parsed.get("usage") or {}
                        if response_id:
                            state.provenance.record(response_id, target_region)
                        for rec in extract_encrypted_items_from_response(parsed):
                            state.provenance.record(rec.item_id, target_region)
                            output_encrypted.append(asdict(rec))
                except Exception:
                    error_obj = {"raw": resp_bytes.decode("utf-8", errors="replace")[:500]}

                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)
                self.wfile.flush()
            else:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                buf = b""
                seen_out_ids: set[str | None] = set()
                while True:
                    chunk = up_resp.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()

                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == b"[DONE]":
                            continue
                        try:
                            ev = json.loads(payload.decode("utf-8", errors="replace"))
                        except Exception:
                            continue
                        items, rid, u_obj, err = extract_encrypted_items_from_sse_event(ev)
                        if rid:
                            response_id = rid
                            state.provenance.record(rid, target_region)
                        if u_obj:
                            usage = u_obj
                        if err:
                            error_obj = err
                        for rec in items:
                            if rec.item_id not in seen_out_ids:
                                seen_out_ids.add(rec.item_id)
                                state.provenance.record(rec.item_id, target_region)
                                output_encrypted.append(asdict(rec))

                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                conn.close()

            latency_ms = round((time.monotonic() - t0) * 1000, 1)
            state.append_log(
                {
                    "call_id": call_id,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "scenario": ctx["scenario"],
                    "turn": ctx["turn"],
                    "mode": mode,
                    "requested_model": req_model,
                    "upstream_model": upstream_model,
                    "upstream_region": target_region,
                    "store": body.get("store"),
                    "include": body.get("include"),
                    "reasoning": body.get("reasoning"),
                    "incoming_encrypted": [asdict(r) for r in san.incoming_encrypted],
                    "stripped_items": [asdict(r) for r in san.stripped_items],
                    "kept_encrypted": [asdict(r) for r in san.kept_encrypted],
                    "warnings": san.warnings,
                    "http_status": status,
                    "latency_ms": latency_ms,
                    "response_id": response_id,
                    "output_encrypted": output_encrypted,
                    "usage": usage,
                    "error": error_obj,
                }
            )

    return GatewayHandler


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Region-aware sanitizing gateway for Codex CLI, Codex app-server clients, and direct Responses API apps on Azure OpenAI"
    )
    parser.add_argument("--config", required=True, help="Path to routes JSON config (see config/routes.example.json)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    parser.add_argument(
        "--auth-mode",
        choices=("imds", "az_cli", "env"),
        default=os.environ.get("GATEWAY_AUTH_MODE", "imds"),
        help="Entra ID token source (default: imds)",
    )
    parser.add_argument("--tenant-id", default=os.environ.get("AZURE_TENANT_ID"), help="Optional Entra tenant ID for az_cli")
    parser.add_argument(
        "--compaction-policy",
        choices=("drop_with_warning", "reject", "preserve"),
        default="drop_with_warning",
        help="How to handle foreign-region encrypted compaction (cmp_*) items",
    )
    parser.add_argument("--log-path", default="logs/wire_log.jsonl", help="Path to JSONL wire telemetry log")
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    token_provider = EntraTokenProvider(mode=args.auth_mode, tenant_id=args.tenant_id)
    state = GatewayState(
        config=config,
        token_provider=token_provider,
        log_path=Path(args.log_path) if args.log_path else None,
        compaction_policy=args.compaction_policy,
    )

    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(f"Gateway listening on http://{args.host}:{args.port} (auth={args.auth_mode})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
