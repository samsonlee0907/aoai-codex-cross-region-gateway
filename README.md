# Azure OpenAI Cross-Region Sanitizing Gateway for Codex CLI

A lightweight, **short-term gateway workaround** for teams hitting HTTP 400 `invalid_encrypted_content` when switching models mid-session in **Codex CLI** across different Azure OpenAI / Microsoft Foundry regions.

> **Positioning:** Single-region co-location of all models remains the preferred long-term architecture (zero gateway mutation, full reasoning continuity, and unbroken prompt caching). This repository provides an immediate, verified **short-term bridge** when a newly released model (for example `gpt-6.1-terra`) is not yet deployed in your primary Azure region and you must route that model to a secondary region behind a shared AI gateway.

---

## 1. Issue & Findings

### Why switching models across Azure regions fails in Codex CLI

Codex CLI communicates with Azure OpenAI via the stateless **Responses API** (`/openai/v1/responses`) with:

- `store: false`
- `include: ["reasoning.encrypted_content"]`
- `reasoning: { "effort": "...", "context": "all_turns" }`

When a reasoning model produces reasoning tokens (`reasoning_tokens > 0`), Azure OpenAI returns an opaque encrypted item (`type: "reasoning"`, `id: "rs_..."`, `encrypted_content: "<ciphertext>"`). Codex CLI persists that item in its local session rollout JSONL and replays it in `input[]` on subsequent turns.

**Core finding:** The `encrypted_content` ciphertext is bound to the **issuing Azure region's encryption key boundary**. When a mid-session model switch routes the next turn to a different Azure region (for example `eastus2` → `swedencentral` or `eastus2` → `japaneast`), the destination region cannot decrypt the prior region's `rs_*` blob and rejects the request with HTTP 400 `invalid_encrypted_content`.

### Working Example (Same Region — Succeeds Natively)

Switching mid-session between two models in the **same Azure region** (`eastus2`: `gpt-6.1-sol` → `gpt-6-luna`) through a passthrough gateway:

```text
Turn 1: codex exec -m gpt-6.1-sol        -> eastus2 (HTTP 200)
        emits rs_01... (encrypted_content: ~2.8 KB, reasoning_tokens: 122)

Turn 2: codex exec resume <id> -m gpt-6-luna -> eastus2 (HTTP 200)
        replays rs_01... verbatim -> decrypted natively by eastus2 key boundary
        response: "CEDAR-19: 23^2 + 100 = 629."
```

*(Empirical note: Same-region switching also succeeds across **two different Foundry resources** within the same Azure region and subscription — confirming the decryption boundary is regional, not per-deployment.)*

### Non-Working Example (Cross Region — Fails with HTTP 400)

Switching mid-session from `eastus2` (`gpt-6.1-sol`) to `swedencentral` (`gpt-6.1-terra`) through a passthrough gateway:

```text
Turn 1: codex exec -m gpt-6.1-sol           -> eastus2 (HTTP 200)
        emits rs_0a4ee9e8... (reasoning_tokens: 154)

Turn 2: codex exec resume <id> -m gpt-6.1-terra -> swedencentral (HTTP 400 in 344 ms)
        replays eastus2's rs_0a4ee9e8... verbatim -> swedencentral cannot decrypt
```

Exact error surfaced by `codex-cli 0.174.0`:

```json
{
  "error": {
    "message": "The encrypted content for item rs_0a4ee9e8... could not be verified. Reason: Encrypted content could not be decrypted or parsed.",
    "type": "invalid_request_error",
    "param": null,
    "code": "invalid_encrypted_content"
  }
}
```

Switching back to `gpt-6.1-sol` (`eastus2`) on Turn 3 immediately recovers the session (`HTTP 200`, prefix cache hit), and the failure is **100% symmetric** (`swedencentral` → `eastus2` fails identically).

### Key Subtlety Discovered During Testing

- **Adaptive reasoning diagnostic trap:** On trivial prompts at `model_reasoning_effort = "medium"`, `gpt-6.1-sol` emitted `reasoning_tokens: 0` and returned **no** `rs_*` item. Naive synthetic health checks ("what is 2+2?") can therefore appear to succeed across regions, while real engineering turns that produce `reasoning_tokens > 0` fail immediately. Always test with `reasoning_effort = "high"` or real multi-step prompts.

---

## 2. Proposed Short-Term Workaround — Architecture, Logic & Fallbacks

### Architecture

Place a **region-aware provenance-tracking sanitization step** in your AI gateway (custom Python/Node proxy, LiteLLM hook, or Azure API Management policy + shared cache) between Codex CLI and your regional Azure OpenAI endpoints:

```mermaid
flowchart LR
    C[Codex CLI<br/>wire_api = responses<br/>store = false] -->|POST /v1/responses<br/>input with rs_* blobs| G[Region-Aware Sanitizing Gateway]
    G <-->|Lookup / Record<br/>item_id -> issuing_region| P[(Provenance Store<br/>In-Memory or Redis TTL)]
    G -->|Target: eastus2<br/>Keep eastus2 rs_*, drop foreign rs_*| A[Azure OpenAI<br/>Region A: eastus2]
    G -->|Target: swedencentral<br/>Keep swc rs_*, drop foreign rs_*| B[Azure OpenAI<br/>Region B: swedencentral]
```

### Sanitization Logic

1. **Response path (record provenance):** As SSE events stream back (`response.output_item.done` and `response.completed`), record `provenance[item.id] = target_region` for every emitted item with `encrypted_content` (`type: "reasoning"` / `rs_*`, and `type: "compaction"` / `cmp_*`).
2. **Request path (selective ingress filter):** Before forwarding `POST /openai/v1/responses` to `target_region`, scan `body["input"]`:
   - If `item.type in ("reasoning", "compaction")` and `item.encrypted_content` is present:
     - Look up `issuing_region = provenance.lookup(item.id)` (default `"unknown"`).
     - If `issuing_region == target_region`: **keep the item intact** (preserves intra-region reasoning continuity and round-trip prompt-cache hits).
     - If `issuing_region != target_region`: **remove the entire item object** from `input[]`. Never strip only `encrypted_content` while leaving an empty `reasoning` shell.
3. **Fail-safe on unknown provenance:** Treating `"unknown"` (for example after a gateway restart or cache eviction) as foreign ensures the gateway never passes an undecryptable blob upstream.
4. **Preserve everything else verbatim:** All user/assistant `message` items, `function_call` / `custom_tool_call`, and tool outputs remain untouched so multi-turn coding sessions retain full conversational and workspace context.

### Potential Fallbacks, Trade-Offs & Production Guardrails

| Concern | Impact | Recommended Mitigation / Fallback |
| --- | --- | --- |
| **Dropping foreign `type: "reasoning"` (`rs_*`)** | **Low–moderate.** Loses cross-turn hidden reasoning continuity (`reasoning.context: all_turns`) on the switch turn and triggers a **single-turn prompt cache miss** in the new region. | Acceptable for short-term bridging. Live testing showed prompt caching re-warms immediately on the very next call (**99.1%** cache hit in Scenario S5). |
| **Dropping foreign `type: "compaction"` (`cmp_*`)** | **High.** Remote Responses API compaction replaces earlier raw messages with an encrypted `cmp_*` summary. Dropping it causes severe early-session amnesia. | Configure `--compaction-policy reject` (returns HTTP 409 advising `/new` or switching back) **and** keep compaction client-side/local while using cross-region routing. |
| **Multi-replica gateways** | In-memory provenance map misses items emitted by another replica. | Back `ProvenanceStore` with a shared Redis/Valkey cache (`SETEX codex:enc:<id> 86400 <region>`). Note that even on a cache miss, fail-safe `"unknown"` drops the item safely without HTTP 400. |
| **Zero-gateway fallback (no proxy available)** | No infrastructure change required, but interrupts flow. | Instruct users to run `/new` before switching to a model hosted in a different region, or use separate Codex profiles per region. |
| **Long-term target architecture** | Eliminates all trade-offs permanently. | Co-locate all active Codex models in a single Azure region that supports the full lineup (for example `eastus`, `centralus`, `northcentralus`, `southcentralus`, `westus`, `westus3`, `swedencentral`, or `japaneast`), then switch the gateway back to pure passthrough. |

---

## 3. Code Walkthrough & Implementation

### Repository Layout

```text
├── config/
│   ├── routes.example.json        # Regional backend + model routing table (passthrough & sanitize modes)
│   └── codex-config.example.toml  # Ready-to-use ~/.codex/config.toml pointing Codex CLI at the gateway
├── src/
│   ├── sanitizer.py               # ProvenanceStore + selective Responses API input sanitizer + SSE parser
│   ├── auth.py                    # Keyless Microsoft Entra ID auth (IMDS Managed Identity, az CLI, or env)
│   └── gateway.py                 # Zero-dependency HTTP/1.1 streaming SSE reverse proxy + JSONL wire log
├── scripts/
│   └── run_repro_suite.py         # Reproducible Codex CLI verification runner
├── tests/
│   └── test_sanitizer.py          # Unit + mock regional-backend end-to-end streaming gateway tests
└── docs/
    └── test-report.html           # De-identified standalone HTML report from live Codex CLI verification
```

### Core Sanitization Code (`src/sanitizer.py`)

```python
for item in inp:
    item_type = item.get("type", "")
    enc = item.get("encrypted_content")
    item_id = item.get("id")

    if enc and item_type in ("reasoning", "compaction"):
        issuing_region = provenance.lookup(item_id)  # returns "unknown" if unseen
        if sanitize and issuing_region != target_region:
            # Handle compaction policy ("drop_with_warning" | "reject" | "preserve")
            # Drop the ENTIRE foreign encrypted item cleanly
            continue
    new_input.append(item)
```

### Key Implementation Details

1. **Uncompressed live SSE inspection (`src/gateway.py`):** Sets `Accept-Encoding: identity` upstream and forwards chunks immediately to Codex CLI using HTTP/1.1 `Transfer-Encoding: chunked` while parsing `data:` lines inline to capture `response.output_item.done` and `response.completed` item IDs with zero buffering delay.
2. **Keyless Entra ID auth (`src/auth.py`):** Works cleanly with Azure OpenAI resources that enforce `disableLocalAuth: true` by pulling short-lived tokens (`https://cognitiveservices.azure.com`) from Azure VM/ACA Managed Identity IMDS (`--auth-mode imds`) or local `az` CLI (`--auth-mode az_cli`).
3. **Disable WebSockets on custom Codex provider (`config/codex-config.example.toml`):** Set `supports_websockets = false` alongside `wire_api = "responses"` so Codex CLI sends standard HTTP POST SSE traffic through HTTP gateways / APIM.

### Quick Start

```bash
# 1. Run unit & end-to-end mock gateway tests (Python 3.10+, zero third-party packages)
python3 -m unittest discover -s tests -v

# 2. Copy and customize your regional backends
cp config/routes.example.json config/routes.local.json
# Edit config/routes.local.json with your Azure OpenAI resource hostnames

# 3. Start the local gateway (use --auth-mode az_cli locally, or --auth-mode imds on an Azure VM)
python3 -m src.gateway \
  --config config/routes.local.json \
  --auth-mode az_cli \
  --compaction-policy reject \
  --port 8787

# 4. Configure ~/.codex/config.toml from config/codex-config.example.toml and run Codex CLI
export CODEX_GATEWAY_KEY="local-gateway-placeholder"
codex
```

---

## 4. Testing Results

Verified live with **`codex-cli 0.174.0`** (Node `v22.23.5`, `model_reasoning_effort = "high"`, `store: false`, `include: ["reasoning.encrypted_content"]`) running inside an isolated Ubuntu 24.04 Azure VM authenticating via Managed Identity (`disableLocalAuth = true`) against real Azure OpenAI deployments in `eastus2` (Region A) and `swedencentral` (Region B).

Full interactive/printable breakdown: [`docs/test-report.html`](docs/test-report.html).

### Scenario Summary (6 Scenarios, 20 Live Responses API Calls)

| ID | Scenario | Region Path | Gateway Mode | HTTP Statuses | Encrypted Items | Result |
| --- | --- | --- | --- | --- | --- | --- |
| **S1** | Same-region control (`gpt-6.1-sol` → `gpt-6-luna`) | `eastus2` → `eastus2` | Passthrough | `200, 200` | 1 seen / 1 kept / **0 stripped** | **PASS** |
| **S2** | Cross-region failure & return recovery (`gpt-6.1-sol` → `gpt-6.1-terra` → `gpt-6.1-sol`) | `eastus2` → `swedencentral` → `eastus2` | Passthrough | `200, 400, 200` | 2 seen / 2 kept / 0 stripped | **REPRODUCED** `invalid_encrypted_content` on T2 (344 ms); T3 recovered on `eastus2` (`cached=10,658`) |
| **S3** | Reverse cross-region failure (`gpt-6.1-terra` → `gpt-6.1-sol`) | `swedencentral` → `eastus2` | Passthrough | `200, 400` | 1 seen / 1 kept / 0 stripped | **REPRODUCED** `invalid_encrypted_content` on T2 (943 ms, symmetric) |
| **S4** | **Gateway workaround round-trip** (`gpt-6.1-sol` → `gpt-6.1-terra` → `gpt-6.1-sol`) | `eastus2` → `swedencentral` → `eastus2` | **Sanitize** | `200, 200, 200` | T2: 1 stripped; T3: **1 kept + 1 stripped** | **PASS** — T3 preserved native `eastus2` `rs_*` and achieved a **10,657-token** prefix cache hit |
| **S5** | **Gateway workaround under coding + tool use** (`gpt-6.1-sol` → `gpt-6.1-terra`) | `eastus2` → `swedencentral` | **Sanitize** | 7 calls, all `200` | T1: 1 kept; T2: 3 stripped | **PASS** — `gpt-6.1-terra` inherited 4 `eastus2` tool calls, patched `calc.py`, hit **99.1%** cache on call #16, and verified `ALL_TESTS_PASSED` on disk |
| **S6** | Long-term Option 1 baseline (`gpt-5.4` → `gpt-6.1-terra` → `gpt-6-astra`) | `swedencentral` (3 models) | Passthrough | `200, 200, 200` | 3 seen / 3 kept / **0 stripped** | **PASS** — native multi-model switching with zero mutation |

### Wire-Level Highlights (S4 Selective Round-Trip & S5 Tool-Use Cache Recovery)

| Call | Scenario / Turn | Model @ Region | HTTP | Gateway Action | Input Tokens | Cached Tokens | Reasoning Tokens | Latency |
| ---: | --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `#08` | S4 T1 | `gpt-6.1-sol` @ `eastus2` | `200` | Recorded `rs_eus2` | 10,660 | 0 | 121 | 5,384 ms |
| `#09` | S4 T2 | `gpt-6.1-terra` @ `swedencentral` | `200` | **Stripped 1** (`eastus2` → `swc`), recorded `rs_swc` | 14,817 | 0 | 74 | 2,059 ms |
| `#10` | S4 T3 | `gpt-6.1-sol` @ `eastus2` | `200` | **Kept 1 (`eastus2`), stripped 1 (`swc`)** | 19,181 | **10,657 (56%)** | 18 | 2,765 ms |
| `#15` | S5 T2 (switch) | `gpt-6.1-terra` @ `swedencentral` | `200` | **Stripped 1** (`eastus2` → `swc`) | 16,566 | 0 | 0 | 2,144 ms |
| `#16` | S5 T2 (tool call) | `gpt-6.1-terra` @ `swedencentral` | `200` | **Stripped 1** (`eastus2` → `swc`) | 16,714 | **16,563 (99%)** | 0 | 2,016 ms |
| `#17` | S5 T2 (verify) | `gpt-6.1-terra` @ `swedencentral` | `200` | **Stripped 1** (`eastus2` → `swc`) | 17,249 | **16,711 (97%)** | 0 | 1,918 ms |
