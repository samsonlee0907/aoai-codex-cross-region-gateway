# Azure OpenAI Cross-Region Sanitizing Gateway & Library

A lightweight, **short-term workaround** (streaming reverse proxy **and** zero-dependency in-process Python library) for teams hitting HTTP 400 `invalid_encrypted_content` when switching models mid-session across different Azure OpenAI / Microsoft Foundry regions from **Codex CLI**, **Codex clients (VS Code extension & Desktop App via `codex app-server`)**, or **direct Responses API application code**.

> **Positioning:** Single-region co-location of all models remains the preferred long-term architecture (zero payload mutation, full reasoning continuity, and unbroken prompt caching). This repository provides an immediate, verified **short-term bridge** when a newly released model (for example `gpt-6.1-terra`) is not yet deployed in your primary Azure region and you must route that model to a secondary region behind a shared AI gateway or in-process router.

---

## 1. Issue & Findings

### Why switching models across Azure regions fails on the Responses API

**Codex CLI**, **Codex IDE/Desktop clients (`codex app-server`)**, and **stateless Responses API applications** communicate with Azure OpenAI via `/openai/v1/responses` with:

- `store: false`
- `include: ["reasoning.encrypted_content"]`
- `reasoning: { "effort": "high", ... }`

When a reasoning model produces reasoning tokens (`reasoning_tokens > 0`), Azure OpenAI returns an opaque encrypted item (`type: "reasoning"`, `id: "rs_..."`, `encrypted_content: "<ciphertext>"`). The client persists that item in its session history (Codex rollout JSONL, `app-server` thread state, or application message array) and replays it in `input[]` on subsequent turns.

**Core finding:** The `encrypted_content` ciphertext is bound to the **issuing Azure region's encryption key boundary**. When a mid-session model switch routes the next turn to a different Azure region (for example `Region A (eastus2)` → `Region B (swedencentral)`), the destination region cannot decrypt the prior region's `rs_*` blob and rejects the request with HTTP 400 `invalid_encrypted_content`. This failure reproduces identically across Codex CLI, `codex app-server` clients, and direct Responses API code.

### Working Example (Same Region — Succeeds Natively)

Switching mid-session between two models in the **same Azure region** (`Region A (eastus2)`: `gpt-6.1-sol` → `gpt-6-luna`) through a passthrough gateway:

```text
Turn 1: gpt-6.1-sol -> Region A (eastus2) (HTTP 200)
        emits rs_00975b... (encrypted_content: 2,532 B, reasoning_tokens: 122)

Turn 2: gpt-6-luna  -> Region A (eastus2) (HTTP 200)
        replays rs_00975b... verbatim -> decrypted natively by Region A key boundary
        response: "CEDAR-19: 23^2 + 100 = 629."
```

*(Empirical note: Same-region switching also succeeds across **two different Foundry resources** within the same Azure region and subscription — confirming the decryption boundary is regional, not per-deployment.)*

### Non-Working Example (Cross Region — Fails with HTTP 400)

Switching mid-session from `Region A (eastus2)` (`gpt-6.1-sol`) to `Region B (swedencentral)` (`gpt-6.1-terra`) through a passthrough gateway:

```text
Turn 1: gpt-6.1-sol   -> Region A (eastus2)       (HTTP 200)
        emits rs_0a4ee9e8... (reasoning_tokens: 154)

Turn 2: gpt-6.1-terra -> Region B (swedencentral) (HTTP 400 in 344 ms)
        replays Region A's rs_0a4ee9e8... verbatim -> Region B cannot decrypt
```

Exact error returned by Azure OpenAI across all three client surfaces:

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

Switching back to `gpt-6.1-sol` (`Region A (eastus2)`) immediately recovers the session (`HTTP 200`, prefix cache hit), and the failure is **100% symmetric** (`Region B` → `Region A` fails identically).

### Key Subtlety Discovered During Testing

- **Adaptive reasoning diagnostic trap:** On trivial prompts at `reasoning.effort = "medium"`, `gpt-6.1-sol` emitted `reasoning_tokens: 0` and returned **no** `rs_*` item. Naive synthetic health checks ("what is 2+2?") can therefore appear to succeed across regions, while real engineering turns that produce `reasoning_tokens > 0` fail immediately. Always test with `reasoning.effort = "high"` or real multi-step prompts.

---

## 2. Proposed Short-Term Workaround — Architecture, Logic & Fallbacks

### Architecture

Deploy the **region-aware provenance-tracking sanitizer** either as an **AI gateway proxy** (`src/gateway.py`, LiteLLM hook, or Azure API Management policy + shared cache) for Codex CLI / `codex app-server` / HTTP clients, **or** import `src/sanitizer.py` directly **in-process** in Python application code for zero proxy hops:

```mermaid
flowchart LR
    C1[Codex CLI] --> G
    C2[VS Code / Desktop<br/>codex app-server] --> G
    C3[Direct Responses API App<br/>Gateway OR in-process src/sanitizer.py] --> G
    G[Region-Aware Sanitizer<br/>Gateway or In-Process] <-->|Lookup / Record<br/>item_id -> issuing_region| P[(Provenance Store<br/>In-Memory or Redis TTL)]
    G -->|Target: Region A eastus2<br/>Keep Region A rs_*, drop foreign rs_*| A[Azure OpenAI<br/>Region A: eastus2]
    G -->|Target: Region B swedencentral<br/>Keep Region B rs_*, drop foreign rs_*| B[Azure OpenAI<br/>Region B: swedencentral]
```

### Sanitization Logic

1. **Response path (record provenance):** As SSE events stream back (`response.output_item.done` and `response.completed`) or as non-streaming JSON responses arrive, record `provenance[item.id] = target_region` for every emitted item with `encrypted_content` (`type: "reasoning"` / `rs_*`, and `type: "compaction"` / `cmp_*`).
2. **Request path (selective ingress filter):** Before forwarding `POST /openai/v1/responses` to `target_region`, scan `body["input"]`:
   - If `item.type in ("reasoning", "compaction")` and `item.encrypted_content` is present:
     - Look up `issuing_region = provenance.lookup(item.id)` (default `"unknown"`).
     - If `issuing_region == target_region`: **keep the item intact** (preserves intra-region reasoning continuity and round-trip prompt-cache hits).
     - If `issuing_region != target_region`: **remove the entire item object** from `input[]`. Never strip only `encrypted_content` while leaving an empty `reasoning` shell.
3. **Fail-safe on unknown provenance:** Treating `"unknown"` (for example after a gateway restart or cache eviction) as foreign ensures the sanitizer never forwards an undecryptable blob upstream.
4. **Preserve everything else verbatim:** All user/assistant `message` items, `function_call` / `custom_tool_call`, and tool outputs remain untouched so multi-turn coding sessions and application workflows retain full conversational and workspace context.

### Potential Fallbacks, Trade-Offs & Production Guardrails

| Concern | Impact | Recommended Mitigation / Fallback |
| --- | --- | --- |
| **Dropping foreign `type: "reasoning"` (`rs_*`)** | **Low–moderate.** Loses cross-turn hidden reasoning continuity (`reasoning.context: all_turns`) on the switch turn and triggers a **single-turn prompt cache miss** in the new region. | Acceptable for short-term bridging. Live testing showed prompt caching re-warms immediately on the very next call (**99.1%** cache hit in Scenario S5) and preserves **55.5%–89.5%** prefix cache hits on return trips to the original region. |
| **Dropping foreign `type: "compaction"` (`cmp_*`)** | **High.** Remote Responses API compaction replaces earlier raw messages with an encrypted `cmp_*` summary. Dropping it causes severe early-session amnesia. | Configure `--compaction-policy reject` (returns HTTP 409 advising `/new` or switching back) **and** keep compaction client-side/local while using cross-region routing. |
| **Multi-replica gateways** | In-memory provenance map misses items emitted by another replica. | Back `ProvenanceStore` with a shared Redis/Valkey cache (`SETEX codex:enc:<id> 86400 <region>`). Note that even on a cache miss, fail-safe `"unknown"` drops the item safely without HTTP 400. |
| **Zero-gateway fallback (no proxy available)** | No infrastructure change required, but interrupts flow for CLI/IDE users. | For direct application code, call `src/sanitizer.py` in-process (zero proxy hop). For Codex CLI/IDE users without a proxy, run `/new` before switching to a model hosted in another region, or use separate Codex profiles per region. |
| **Long-term target architecture** | Eliminates all trade-offs permanently. | Co-locate all active models in a single Azure region that supports the full lineup, then switch the gateway back to pure passthrough. |

---

## 3. Code Walkthrough & Implementation

### Repository Layout

```text
├── config/
│   ├── routes.example.json             # Regional backend + model routing table (passthrough & sanitize modes)
│   └── codex-config.example.toml       # Ready-to-use ~/.codex/config.toml for Codex CLI & codex app-server
├── examples/
│   ├── codex_app_server_client.py      # Multi-turn stdio JSON-RPC client driving `codex app-server` via gateway
│   └── direct_responses_inprocess.py   # Zero-proxy-hop Python Responses API client using `src/sanitizer.py`
├── src/
│   ├── sanitizer.py                    # ProvenanceStore + selective Responses API input sanitizer + SSE parser
│   ├── auth.py                         # Keyless Microsoft Entra ID auth (IMDS Managed Identity, az CLI, or env)
│   └── gateway.py                      # Zero-dependency HTTP/1.1 streaming SSE reverse proxy + JSONL wire log
├── scripts/
│   └── run_repro_suite.py              # Reproducible Codex CLI verification runner
├── tests/
│   └── test_sanitizer.py               # Unit + mock regional-backend end-to-end streaming gateway tests
└── docs/
    └── test-report.html                # De-identified standalone HTML report of verified multi-surface workaround runs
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

1. **Uncompressed live SSE inspection (`src/gateway.py`):** Sets `Accept-Encoding: identity` upstream and forwards chunks immediately to clients using HTTP/1.1 `Transfer-Encoding: chunked` while parsing `data:` lines inline to capture `response.output_item.done` and `response.completed` item IDs with zero buffering delay.
2. **Zero-proxy-hop in-process usage (`examples/direct_responses_inprocess.py`):** Direct Python Responses API applications can import `ProvenanceStore`, `sanitize_responses_input`, and `extract_encrypted_items_from_response` directly — avoiding an extra network hop while keeping identical selective provenance semantics.
3. **Keyless Entra ID auth (`src/auth.py`):** Works cleanly with Azure OpenAI resources enforcing `disableLocalAuth: true` by pulling short-lived tokens (`https://cognitiveservices.azure.com`) from Azure VM/ACA Managed Identity IMDS (`--auth-mode imds`) or local `az` CLI (`--auth-mode az_cli`).
4. **Disable WebSockets on custom Codex provider (`config/codex-config.example.toml`):** Set `supports_websockets = false` alongside `wire_api = "responses"` so both Codex CLI and `codex app-server` (VS Code extension / Desktop App) send standard HTTP POST SSE traffic through HTTP gateways / APIM.

### Quick Start

```bash
# 1. Clone and run unit + end-to-end mock gateway tests (Python 3.10+, zero third-party packages)
git clone https://github.com/<your-org>/aoai-codex-cross-region-gateway.git
cd aoai-codex-cross-region-gateway
python3 -m unittest discover -s tests -v

# 2. Option A — Gateway mode (for Codex CLI, VS Code / Desktop codex app-server, or HTTP apps)
cp config/routes.example.json config/routes.local.json
# Edit config/routes.local.json with your Azure OpenAI resource hostnames
python3 -m src.gateway \
  --config config/routes.local.json \
  --auth-mode az_cli \
  --compaction-policy reject \
  --port 8787

# Configure ~/.codex/config.toml from config/codex-config.example.toml, then run:
export CODEX_GATEWAY_KEY="local-gateway-placeholder"
codex                                                 # Codex CLI
python3 examples/codex_app_server_client.py           # codex app-server (VS Code / Desktop protocol)

# 3. Option B — Zero-proxy-hop in-process mode (for direct Python Responses API apps)
export AOAI_REGION_A_ENDPOINT="https://aoai-region-a.cognitiveservices.azure.com/openai/v1/responses"
export AOAI_REGION_B_ENDPOINT="https://aoai-region-b.cognitiveservices.azure.com/openai/v1/responses"
python3 examples/direct_responses_inprocess.py --auth-mode az_cli
```

---

## 4. Testing Results (Verified Multi-Surface Workaround Runs)

All five workaround scenarios below were verified live against Azure OpenAI Responses API deployments in **`Region A (eastus2)`** (`gpt-6.1-sol`) and **`Region B (swedencentral)`** (`gpt-6.1-terra`) with `store: false`, `include: ["reasoning.encrypted_content"]`, `reasoning.effort: "high"`, and keyless Microsoft Entra ID Managed Identity authentication (`disableLocalAuth = true`).

Full standalone HTML report: [`docs/test-report.html`](docs/test-report.html).

### Workaround Summary Matrix (5 / 5 Runs PASS — 19 / 19 Live HTTP 200 Calls)

| Run | Client Surface | Region Path | Mechanism | Calls / HTTP | Peak Prompt Cache Rate | Outcome |
| --- | --- | --- | --- | --- | ---: | --- |
| **S4** | **Codex CLI** (`codex-cli 0.174.0`) | `Region A (eastus2)` → `Region B (swedencentral)` → `Region A (eastus2)` | Sanitizing Gateway | 3 / all `200` | **55.6%** (T3 return) | **PASS** — T3 kept native `Region A` `rs_*`, stripped `Region B` `rs_*` |
| **S5** | **Codex CLI** (coding + shell/file tools) | `Region A (eastus2)` → `Region B (swedencentral)` | Sanitizing Gateway | 7 / all `200` | **99.1%** (re-warm on next call) | **PASS** — `gpt-6.1-terra` patched `calc.py`, verified `ALL_TESTS_PASSED` on disk |
| **A2** | **Codex Client `app-server`** (VS Code / Desktop JSON-RPC) | `Region A (eastus2)` → `Region B (swedencentral)` → `Region A (eastus2)` | Sanitizing Gateway | 3 / all `200` | **55.5%** (T3 return) | **PASS** — seamless mid-thread model switch & return cache hit |
| **B2** | **Direct Python Responses API** | `Region A (eastus2)` → `Region B (swedencentral)` → `Region A (eastus2)` | Sanitizing Gateway | 3 / all `200` | **0.0%** *(input <1,024 tok)* | **PASS** — selective `rs_*` strip/keep across direct HTTP calls |
| **B3** | **Direct Python Responses API** | `Region A (eastus2)` → `Region B (swedencentral)` → `Region A (eastus2)` | **In-Process `src/sanitizer.py`** (zero proxy hop) | 3 / all `200` | **99.9%** (T1) / **92.6%** (T2) / **89.5%** (T3) | **PASS** — zero proxy hop with sustained high prompt cache hit rates |

> **Prompt cache threshold note:** Azure OpenAI prompt caching activates only when `input_tokens >= 1,024`. In **B2**, short bare prompts totaled only `59–270` input tokens, so `cached_tokens = 0` (`0.0%`) is expected behavior. When the same direct Responses API pattern exceeds the threshold in **B3** (`2,064–2,304` input tokens), prompt caching immediately achieves **89.5%–99.9%**, matching the **55.5%–55.6%** round-trip return hits observed in **A2** and **S4** and the **99.1%** post-switch re-warm in **S5**.

---

### S4 — Codex CLI Sanitizing Round-Trip (`Region A (eastus2)` → `Region B (swedencentral)` → `Region A (eastus2)`)

| Turn | Model @ Region | HTTP | Sanitizer `rs_*` Action | Input Tok | Cached Tok (Rate) | Output Tok | Reasoning Tok |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| **T1** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen · emitted `rs_09e39a…e31cf6` (2,404 B) | 10,660 | 0 (0.0%) | 137 | 121 |
| **T2** | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) · emitted `rs_09e39a…86fe2d` (2,060 B) | 14,817 | 0 (0.0%) | 109 | 74 |
| **T3** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | **2 seen / 1 kept (`Region A`) / 1 stripped (`Region B`)** · emitted `rs_09e39a…667b7f` (1,548 B) | 19,181 | **10,657 (55.6%)** | 40 | 18 |

- **T1 Prompt:** `Remember codename ORION-42. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, n mod 7 = 2, and n^2 mod 11 = 4. State codename and n concisely.`
  - **Retrieved Response:** `ORION-42: n = 233.`
- **T2 Prompt:** `Multiply your previous n by 13 and repeat the codename. Show brief verification and reply concisely.`
  - **Retrieved Response:** `ORION-42: **3029**.` / `Verification: 233 × 13 = 2330 + 699 = 3029.`
- **T3 Prompt:** `Take the product from the previous turn, subtract 85, and repeat the codename. Reply in one short line.`
  - **Retrieved Response:** `ORION-42: 3029 − 85 = 2944.`

---

### S5 — Codex CLI Coding + Tool Execution (`Region A (eastus2)` → `Region B (swedencentral)`)

| Call / Turn | Model @ Region | HTTP | Sanitizer `rs_*` Action | Input Tok | Cached Tok (Rate) | Output Tok | Reasoning Tok |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `#11` T1 | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen (tool discovery) | 10,651 | 0 (0.0%) | 193 | 0 |
| `#12` T1 | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen (read `calc.py` & `test_calc.py`) | 10,980 | **10,648 (97.0%)** | 106 | 0 |
| `#13` T1 | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen · emitted `rs_0b02dd…984ef9` (1,996 B) | 11,565 | **10,977 (94.9%)** | 321 | 51 |
| `#14` T1 | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | **1 seen / 1 kept (`Region A`) / 0 stripped** | 12,050 | **11,562 (96.0%)** | 407 | 0 |
| `#15` T2 | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) | 16,566 | 0 (0.0%) | 124 | 0 |
| `#16` T2 | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) | 16,714 | **16,563 (99.1%)** | 207 | 0 |
| `#17` T2 | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) | 17,249 | **16,711 (96.9%)** | 90 | 0 |

- **T1 Prompt:** `Inspect calc.py and test_calc.py in the current directory, run python3 test_calc.py to observe the failure, and analyze why the bug happens including edge cases like zero-sum weights. Do NOT edit any files yet.`
  - **Retrieved Response (excerpt):** Identified `total_w = len(pairs)` bug at `calc.py:6` (divides by pair count instead of `sum(weight)`), confirmed all three assertions fail (`35.0` vs `17.5`, `20.0` vs `10.0`, `125.0` vs `50.0`), and documented zero-sum weight, zero-weight entry, empty-input, and negative-weight edge cases without editing files.
- **T2 Prompt:** `Now fix calc.py (including guarding against total weight == 0 with ValueError) and run python3 test_calc.py to verify ALL_TESTS_PASSED. Report the exact change and test output.`
  - **Retrieved Response:** `In calc.py, replaced len(pairs) with sum(w for _, w in pairs) and added ValueError('total weight is zero') when the sum is zero. python3 test_calc.py output: ALL_TESTS_PASSED. Separate checks confirmed the zero-weight guard.` *(Independently verified on disk: `python3 test_calc.py` exited `0` with `ALL_TESTS_PASSED`.)*

---

### A2 — Codex Client `app-server` (VS Code Extension / Desktop App Protocol) Round-Trip

| Turn | Model @ Region | HTTP | Sanitizer `rs_*` Action | Input Tok | Cached Tok (Rate) | Output Tok | Reasoning Tok |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| **T1** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen · emitted `rs_07eed5…2264` (1,932 B) | 10,653 | 0 (0.0%) | 83 | 65 |
| **T2** | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) · emitted `rs_07eed5…c2a1` (2,468 B) | 14,868 | 0 (0.0%) | 154 | 131 |
| **T3** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | **2 seen / 1 kept (`Region A`) / 1 stripped (`Region B`)** · emitted `rs_07eed5…dc84` (1,548 B) | 19,179 | **10,650 (55.5%)** | 40 | 15 |

- **T1 Prompt:** `Remember codename HELIOS-8294. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, and n mod 7 = 2. Reply concisely with the codename and n.`
  - **Retrieved Response:** `HELIOS-8294: n = 23.`
- **T2 Prompt:** `Using n from Turn 1, find the smallest integer m > n such that m mod 4 = 3, m mod 9 = 5, and m mod 11 = 7. Also repeat the Turn 1 codename HELIOS-8294 and remember secondary tag BOREAL-551. Reply concisely with the codename, tag, and m.`
  - **Retrieved Response:** `HELIOS-8294 · BOREAL-551 · m = 95`
- **T3 Prompt:** `Recall both the Turn 1 codename and the Turn 2 secondary tag, and compute m + n using m from Turn 2 and n from Turn 1. Reply concisely.`
  - **Retrieved Response:** `HELIOS-8294 · BOREAL-551 · m + n = 118`

---

### B2 — Direct Responses API (Python) via Sanitizing Gateway

| Turn | Model @ Region | HTTP | Sanitizer `rs_*` Action | Input Tok | Cached Tok (Rate) | Output Tok | Reasoning Tok |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| **T1** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen · emitted `rs_0727a3…5910` (1,784 B) | 59 | 0 (0.0%)* | 64 | 48 |
| **T2** | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) · emitted `rs_0727a3…fc79` (2,212 B) | 156 | 0 (0.0%)* | 125 | 104 |
| **T3** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | **2 seen / 1 kept (`Region A`) / 1 stripped (`Region B`)** · emitted `rs_0727a3…23bb` (1,508 B) | 270 | 0 (0.0%)* | 37 | 13 |

*\*Input token count (59–270) is below Azure OpenAI's 1,024-token prompt cache minimum.*

- **T1 Prompt:** `Remember codename ORION-4829. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, and n mod 7 = 2. Reply concisely with the codename and n.`
  - **Retrieved Response:** `ORION-4829: n = 23`
- **T2 Prompt:** `Using n from Turn 1, find the smallest integer m > n such that m mod 4 = 3, m mod 9 = 5, and m mod 11 = 7. Also repeat the Turn 1 codename ORION-4829 and remember secondary tag VEGA-913. Reply concisely with the codename, tag, and m.`
  - **Retrieved Response:** `ORION-4829, VEGA-913: m = 95`
- **T3 Prompt:** `Recall both the Turn 1 codename and the Turn 2 secondary tag, and compute m + n using m from Turn 2 and n from Turn 1. Reply concisely.`
  - **Retrieved Response:** `ORION-4829, VEGA-913: m + n = 118.`

---

### B3 — Direct Responses API (Python) with In-Process `src/sanitizer.py` Library (Zero Proxy Hop)

| Turn | Model @ Region | HTTP | Sanitizer `rs_*` Action | Input Tok | Cached Tok (Rate) | Output Tok | Reasoning Tok |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| **T1** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | 0 seen · emitted `rs_05f65d…a31f` (1,976 B) | 2,064 | **2,061 (99.9%)** | 91 | 73 |
| **T2** | `gpt-6.1-terra` @ `Region B (swedencentral)` | `200` | **1 seen / 0 kept / 1 stripped** (`Region A`) · emitted `rs_05f65d…8c34` (2,020 B) | 2,163 | **2,004 (92.6%)** | 102 | 79 |
| **T3** | `gpt-6.1-sol` @ `Region A (eastus2)` | `200` | **2 seen / 1 kept (`Region A`) / 1 stripped (`Region B`)** · emitted `rs_05f65d…1c84` (1,656 B) | 2,304 | **2,061 (89.5%)** | 54 | 29 |

- **T1 Prompt:** `Remember codename TITAN-6712. Find the smallest positive integer n such that n mod 3 = 2, n mod 5 = 3, and n mod 7 = 2. Reply concisely with the codename and n.`
  - **Retrieved Response:** `TITAN-6712: n = 23.`
- **T2 Prompt:** `Using n from Turn 1, find the smallest integer m > n such that m mod 4 = 3, m mod 9 = 5, and m mod 11 = 7. Also repeat the Turn 1 codename TITAN-6712 and remember secondary tag LYRA-208. Reply concisely with the codename, tag, and m.`
  - **Retrieved Response:** `TITAN-6712; LYRA-208; m = 95.`
- **T3 Prompt:** `Recall both the Turn 1 codename and the Turn 2 secondary tag, and compute m + n using m from Turn 2 and n from Turn 1. Reply concisely.`
  - **Retrieved Response:** `TITAN-6712; LYRA-208; m + n = 118.`

