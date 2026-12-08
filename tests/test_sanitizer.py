"""Focused unit & local integration tests for region-aware sanitization and SSE gateway."""
from __future__ import annotations

import http.server
import json
import socketserver
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from src.auth import EntraTokenProvider
from src.gateway import GatewayState, ThreadingHTTPServer, make_handler
from src.sanitizer import (
    ProvenanceStore,
    extract_encrypted_items_from_sse_event,
    sanitize_responses_input,
)


class SanitizerUnitTests(unittest.TestCase):
    def test_selective_round_trip_keeps_native_and_drops_foreign(self) -> None:
        prov = ProvenanceStore()
        prov.record("rs_eus2_turn1", "eastus2")
        prov.record("rs_swc_turn2", "swedencentral")

        body = {
            "model": "gpt-6.1-sol",
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "input": [
                {"type": "message", "role": "user", "content": "Turn 1"},
                {"type": "reasoning", "id": "rs_eus2_turn1", "encrypted_content": "CIPHER_A"},
                {"type": "message", "role": "assistant", "content": "Answer 1"},
                {"type": "message", "role": "user", "content": "Turn 2"},
                {"type": "reasoning", "id": "rs_swc_turn2", "encrypted_content": "CIPHER_B"},
                {"type": "message", "role": "assistant", "content": "Answer 2"},
                {"type": "message", "role": "user", "content": "Turn 3"},
            ],
        }

        res = sanitize_responses_input(body, target_region="eastus2", provenance=prov, sanitize=True)
        self.assertEqual(len(res.incoming_encrypted), 2)
        self.assertEqual([r.item_id for r in res.kept_encrypted], ["rs_eus2_turn1"])
        self.assertEqual([r.item_id for r in res.stripped_items], ["rs_swc_turn2"])

        remaining_ids = [i.get("id") for i in res.body["input"] if i.get("type") == "reasoning"]
        self.assertEqual(remaining_ids, ["rs_eus2_turn1"])
        # Ensure all conversation messages remain intact
        messages = [i for i in res.body["input"] if i.get("type") == "message"]
        self.assertEqual(len(messages), 5)

    def test_unknown_provenance_fails_safe_as_foreign(self) -> None:
        prov = ProvenanceStore()  # cold/restarted gateway
        body = {
            "model": "gpt-6.1-terra",
            "input": [
                {"type": "reasoning", "id": "rs_unseen", "encrypted_content": "CIPHER_X"},
                {"type": "message", "role": "user", "content": "Continue"},
            ],
        }
        res = sanitize_responses_input(body, target_region="swedencentral", provenance=prov, sanitize=True)
        self.assertEqual(len(res.stripped_items), 1)
        self.assertEqual(res.stripped_items[0].issuing_region, "unknown")
        self.assertEqual(len(res.body["input"]), 1)

    def test_compaction_policies(self) -> None:
        prov = ProvenanceStore()
        prov.record("cmp_eus2_1", "eastus2")
        body = {
            "model": "gpt-6.1-terra",
            "input": [
                {"type": "compaction", "id": "cmp_eus2_1", "encrypted_content": "COMPACT_BLOB"},
                {"type": "message", "role": "user", "content": "Next step"},
            ],
        }

        res_warn = sanitize_responses_input(
            body, target_region="swedencentral", provenance=prov, compaction_policy="drop_with_warning"
        )
        self.assertIsNone(res_warn.rejected_reason)
        self.assertEqual(len(res_warn.stripped_items), 1)
        self.assertEqual(len(res_warn.warnings), 1)

        res_reject = sanitize_responses_input(
            body, target_region="swedencentral", provenance=prov, compaction_policy="reject"
        )
        self.assertIsNotNone(res_reject.rejected_reason)
        self.assertIn("cmp_eus2_1", res_reject.rejected_reason or "")

    def test_sse_event_extraction(self) -> None:
        ev = {
            "type": "response.output_item.done",
            "item": {
                "id": "rs_abc123",
                "type": "reasoning",
                "encrypted_content": "gAAAAAB...",
            },
        }
        items, rid, usage, err = extract_encrypted_items_from_sse_event(ev)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].item_id, "rs_abc123")
        self.assertIsNone(rid)
        self.assertIsNone(usage)
        self.assertIsNone(err)


class MockRegionalBackendTests(unittest.TestCase):
    """End-to-end streaming SSE gateway test against a mock enforcing regional decryption."""

    def setUp(self) -> None:
        class MockAOAIHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                clen = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(clen).decode("utf-8"))
                region = "eastus2" if self.path == "/eus2/responses" else "swedencentral"

                for item in body.get("input", []):
                    if isinstance(item, dict) and item.get("encrypted_content"):
                        if not item["encrypted_content"].startswith(f"KEY_{region}:"):
                            err = {
                                "error": {
                                    "code": "invalid_encrypted_content",
                                    "type": "invalid_request_error",
                                    "message": f"Encrypted content for item {item.get('id')} could not be decrypted.",
                                }
                            }
                            raw = json.dumps(err).encode("utf-8")
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(raw)))
                            self.end_headers()
                            self.wfile.write(raw)
                            return

                out_id = f"rs_{region}_001"
                sse_lines = [
                    f"data: {json.dumps({'type': 'response.output_item.done', 'item': {'id': out_id, 'type': 'reasoning', 'encrypted_content': f'KEY_{region}:opaque'}})}\n\n",
                    f"data: {json.dumps({'type': 'response.completed', 'response': {'id': f'resp_{region}', 'output': [{'id': out_id, 'type': 'reasoning', 'encrypted_content': f'KEY_{region}:opaque'}], 'usage': {'input_tokens': 100, 'output_tokens': 20}}})}\n\n",
                ]
                payload = "".join(sse_lines).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.mock_server = socketserver.TCPServer(("127.0.0.1", 0), MockAOAIHandler)
        self.mock_port = self.mock_server.server_address[1]
        threading.Thread(target=self.mock_server.serve_forever, daemon=True).start()

        self.tmpdir = TemporaryDirectory()
        self.log_path = Path(self.tmpdir.name) / "wire.jsonl"
        cfg = {
            "backends": {
                "eastus2": {"scheme": "http", "host": "127.0.0.1", "port": self.mock_port, "responses_path": "/eus2/responses"},
                "swedencentral": {"scheme": "http", "host": "127.0.0.1", "port": self.mock_port, "responses_path": "/swc/responses"},
            },
            "routes": {
                "passthrough": {
                    "gpt-6.1-sol": ["eastus2", "gpt-6.1-sol"],
                    "gpt-6.1-terra": ["swedencentral", "gpt-6.1-terra"],
                },
                "sanitize": {
                    "gpt-6.1-sol": ["eastus2", "gpt-6.1-sol"],
                    "gpt-6.1-terra": ["swedencentral", "gpt-6.1-terra"],
                },
            },
        }
        import os

        os.environ["AZURE_OPENAI_BEARER_TOKEN"] = "test-token"
        state = GatewayState(cfg, EntraTokenProvider(mode="env"), log_path=self.log_path)
        self.gw_server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        self.gw_port = self.gw_server.server_address[1]
        threading.Thread(target=self.gw_server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.gw_server.shutdown()
        self.gw_server.server_close()
        self.mock_server.shutdown()
        self.mock_server.server_close()
        self.tmpdir.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, str]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.gw_port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_passthrough_fails_and_sanitize_recovers(self) -> None:
        # Turn 1 on eastus2 via sanitize (records provenance rs_eastus2_001 -> eastus2)
        st1, body1 = self._post(
            "/mode/sanitize/v1/responses",
            {"model": "gpt-6.1-sol", "store": False, "input": [{"type": "message", "role": "user", "content": "hi"}]},
        )
        self.assertEqual(st1, 200)
        self.assertIn("rs_eastus2_001", body1)

        # Turn 2 replay to swedencentral via passthrough -> HTTP 400 invalid_encrypted_content
        t2_payload = {
            "model": "gpt-6.1-terra",
            "store": False,
            "input": [
                {"type": "reasoning", "id": "rs_eastus2_001", "encrypted_content": "KEY_eastus2:opaque"},
                {"type": "message", "role": "user", "content": "switch"},
            ],
        }
        st2_fail, err2 = self._post("/mode/passthrough/v1/responses", t2_payload)
        self.assertEqual(st2_fail, 400)
        self.assertIn("invalid_encrypted_content", err2)

        # Turn 2 replay to swedencentral via sanitize -> HTTP 200!
        st2_ok, body2 = self._post("/mode/sanitize/v1/responses", t2_payload)
        self.assertEqual(st2_ok, 200)
        self.assertIn("rs_swedencentral_001", body2)


if __name__ == "__main__":
    unittest.main()
