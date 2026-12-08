"""Region-aware provenance tracking and selective Responses API input sanitization.

Solves HTTP 400 `invalid_encrypted_content` when Codex CLI, Codex clients
(VS Code extension / Desktop App via `codex app-server`), or direct Responses API
applications (`store: false` and `include: ["reasoning.encrypted_content"]`)
switch mid-session across Azure OpenAI / Microsoft Foundry regions.

Design principles:
  1. Track the issuing Azure region for every emitted encrypted item (`rs_*`, `cmp_*`).
  2. On outbound requests to `target_region`, preserve same-region encrypted items intact
     (retaining reasoning continuity and prompt-cache hits on round-trips) and remove the
     ENTIRE foreign-region encrypted item object (never emit an empty/broken reasoning shell).
  3. Treat unknown/untracked provenance fail-safe as foreign so restarts or cold replicas
     never trigger HTTP 400.
  4. Handle `type: "compaction"` (`cmp_*`) explicitly via configurable `compaction_policy`
     because dropping remote compaction summaries can cause early-session context loss.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any


ENCRYPTED_ITEM_TYPES = ("reasoning", "compaction")


@dataclass(frozen=True)
class EncryptedItemRecord:
    item_id: str | None
    item_type: str
    encrypted_len: int
    issuing_region: str
    target_region: str | None = None


@dataclass
class SanitizeResult:
    body: dict[str, Any]
    incoming_encrypted: list[EncryptedItemRecord] = field(default_factory=list)
    kept_encrypted: list[EncryptedItemRecord] = field(default_factory=list)
    stripped_items: list[EncryptedItemRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rejected_reason: str | None = None


class ProvenanceStore:
    """Thread-safe bounded TTL map of encrypted item ID -> issuing Azure region.

    For multi-replica gateways (e.g., behind Azure APIM or Kubernetes Ingress),
    replace this in-memory store with a shared Redis key-value store:
        SETEX codex:enc:<item_id> <ttl_seconds> <issuing_region>
    """

    def __init__(self, ttl_seconds: int = 86400, max_entries: int = 100_000) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def record(self, item_id: str | None, region: str) -> None:
        if not item_id:
            return
        expires_at = time.monotonic() + self._ttl_seconds
        with self._lock:
            self._store[item_id] = (region, expires_at)
            self._store.move_to_end(item_id)
            self._evict_locked()

    def lookup(self, item_id: str | None) -> str:
        if not item_id:
            return "unknown"
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(item_id)
            if not entry:
                return "unknown"
            region, expires_at = entry
            if now >= expires_at:
                del self._store[item_id]
                return "unknown"
            self._store.move_to_end(item_id)
            return region

    def _evict_locked(self) -> None:
        now = time.monotonic()
        while self._store:
            oldest_key, (_, exp) = next(iter(self._store.items()))
            if len(self._store) > self._max_entries or now >= exp:
                self._store.popitem(last=False)
            else:
                break

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


def sanitize_responses_input(
    body: dict[str, Any],
    target_region: str,
    provenance: ProvenanceStore,
    *,
    sanitize: bool = True,
    compaction_policy: str = "drop_with_warning",
) -> SanitizeResult:
    """Inspect (and optionally selectively sanitize) a `/responses` request payload.

    Args:
        body: Parsed JSON request body sent by Codex CLI / Responses API client.
        target_region: Destination Azure region (e.g., "eastus2", "swedencentral").
        provenance: Store mapping encrypted item IDs (`rs_*`, `cmp_*`) to issuing region.
        sanitize: When False, runs in passthrough/audit mode (records incoming encrypted
            items without mutating `body`).
        compaction_policy: Action when a foreign-region `type: "compaction"` item is seen:
            - "drop_with_warning" (default): drop the item and emit a warning so the turn
              does not hard-fail, noting potential early-session context loss.
            - "reject": refuse the request with a descriptive error advising `/new` or
              client-side compaction rather than silently risking context amnesia.
            - "preserve": forward as-is (will trigger Azure HTTP 400 across regions).
    """
    if compaction_policy not in ("drop_with_warning", "reject", "preserve"):
        raise ValueError(f"Unsupported compaction_policy: {compaction_policy}")

    result = SanitizeResult(body=dict(body))
    inp = body.get("input")
    if not isinstance(inp, list):
        return result

    new_input: list[Any] = []
    for item in inp:
        if not isinstance(item, dict):
            new_input.append(item)
            continue

        item_type = item.get("type", "")
        enc = item.get("encrypted_content")
        item_id = item.get("id")

        if enc and item_type in ENCRYPTED_ITEM_TYPES:
            issuing_region = provenance.lookup(item_id)
            rec = EncryptedItemRecord(
                item_id=item_id,
                item_type=item_type,
                encrypted_len=len(enc),
                issuing_region=issuing_region,
                target_region=target_region,
            )
            result.incoming_encrypted.append(rec)

            is_foreign = issuing_region != target_region
            if sanitize and is_foreign:
                if item_type == "compaction":
                    if compaction_policy == "reject":
                        result.rejected_reason = (
                            f"Foreign encrypted compaction item {item_id} "
                            f"(issued by {issuing_region}, target {target_region}) cannot be "
                            f"safely dropped without losing compacted session history. "
                            f"Start a new session (/new), switch back to {issuing_region}, "
                            f"or disable remote compaction."
                        )
                        return result
                    if compaction_policy == "preserve":
                        result.kept_encrypted.append(rec)
                        new_input.append(item)
                        continue
                    result.warnings.append(
                        f"Dropped foreign compaction item {item_id} "
                        f"({issuing_region} -> {target_region}); earlier compacted turns may be lost."
                    )
                result.stripped_items.append(rec)
                # Drop the ENTIRE item object cleanly rather than stripping only `encrypted_content`.
                continue

            result.kept_encrypted.append(rec)

        new_input.append(item)

    if sanitize:
        result.body["input"] = new_input
        # Guard against cross-region stateful chaining if a client ever sends previous_response_id
        # alongside stateless input items.
        prev_id = result.body.get("previous_response_id")
        if prev_id and provenance.lookup(prev_id) not in (target_region, "unknown"):
            result.warnings.append(
                f"Removed cross-region previous_response_id {prev_id} before routing to {target_region}."
            )
            result.body.pop("previous_response_id", None)

    return result


def extract_encrypted_items_from_response(resp_obj: dict[str, Any]) -> list[EncryptedItemRecord]:
    """Extract emitted `rs_*` / `cmp_*` encrypted items from a non-streaming response payload."""
    found: list[EncryptedItemRecord] = []
    seen: set[str | None] = set()
    for out_item in resp_obj.get("output") or []:
        if not isinstance(out_item, dict):
            continue
        enc = out_item.get("encrypted_content")
        otype = out_item.get("type", "")
        oid = out_item.get("id")
        if enc and otype in ENCRYPTED_ITEM_TYPES and oid not in seen:
            seen.add(oid)
            found.append(
                EncryptedItemRecord(
                    item_id=oid,
                    item_type=otype,
                    encrypted_len=len(enc),
                    issuing_region="",
                )
            )
    return found


def extract_encrypted_items_from_sse_event(
    event: dict[str, Any],
) -> tuple[list[EncryptedItemRecord], str | None, dict[str, Any] | None, Any]:
    """Parse one Responses API SSE JSON event for encrypted items, response ID, usage, or error."""
    ev_type = event.get("type", "")
    items: list[EncryptedItemRecord] = []
    response_id: str | None = None
    usage: dict[str, Any] | None = None
    error_obj: Any = None

    if ev_type == "response.output_item.done":
        item = event.get("item") or {}
        if isinstance(item, dict) and item.get("encrypted_content") and item.get("type") in ENCRYPTED_ITEM_TYPES:
            items.append(
                EncryptedItemRecord(
                    item_id=item.get("id"),
                    item_type=item["type"],
                    encrypted_len=len(item["encrypted_content"]),
                    issuing_region="",
                )
            )
    elif ev_type == "response.completed":
        resp = event.get("response") or {}
        if isinstance(resp, dict):
            response_id = resp.get("id")
            usage = resp.get("usage")
            items.extend(extract_encrypted_items_from_response(resp))
    elif ev_type in ("response.failed", "error"):
        error_obj = event.get("error") or (event.get("response") or {}).get("error")

    return items, response_id, usage, error_obj
