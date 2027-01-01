# MahaRainRisk — MCP Systems Design Document

**Component:** Model Context Protocol (MCP) Server & Universal `/mcp` Gateway  
**Production Endpoint:** `https://rainrisk-vcra.onrender.com/mcp`  
**SDK Version:** `mcp==2.3.0` (`MCPServer` from `mcp.server.mcpserver`)  
**Target Runtime:** Render Free Tier (512 MB RAM, 0.1 vCPU, 1 uvicorn worker, 0 Redis)  
**Deployed Commit Baseline:** `df2ce2f` (`main`)

---

## 1. Design Goals & Non-Goals

### Goals
- Expose Maharashtra's drought diagnostics, 30-day forecasts, TreeSHAP explanations, bilingual (EN/MR) university advisories, spatial neighbors, district rollups, taluka comparisons, and major reservoir snapshots to external AI clients (`Claude Web/Desktop`, `ChatGPT Web`, `Gemini Web`, `Cursor`, MCP Inspector).
- Support public **Auth: None** read-only connectors while keeping CPU/RAM bounded and preventing common web/protocol attacks (DNS rebinding, wildcard CORS, XFF spoofing, unbounded bodies/sessions, raw error reflection, uncached TreeSHAP DoS).
- Guarantee pure JSON-RPC 2.0 framing over local `stdio` transport on Windows and Linux.
- Fit comfortably inside Render's 512 MB RAM single-worker ceiling with zero external dependencies (no Redis, no IdP).

### Non-Goals (Intentional Trade-offs)
- **No OAuth 2.1 / mandatory API-key auth** on `/mcp` — keeping public web connectors working out of the box is prioritized over per-user authentication.
- **No distributed state (Redis)** — rate limits, session state, and TreeSHAP caches live in process memory and reset on deploy/restart.
- **No write/mutation tools** — all 8 tools are strictly read-only and idempotent.

---

## 2. High-Level Architecture

```mermaid
flowchart TB
    subgraph Clients["External AI Clients & CLIs"]
        Web["Claude / ChatGPT / Gemini Web<br/>Streamable HTTP (/mcp)"]
        IDE["Claude Desktop / Cursor<br/>SSE (/mcp/sse) or stdio"]
    end

    subgraph Gateway["Outer ASGI Gateway (backend/main.py — MCPGatewayMiddleware)"]
        Host["1. Host Guard (BEFORE OPTIONS & GET)<br/>Exact allowlist + RENDER_EXTERNAL_HOSTNAME<br/>Tunnel rewrite gated by !prod && ALLOW_DEV_TUNNELS"]
        CORS["2. Dedicated /mcp CORS<br/>Exact origins • MCP-Protocol-Version<br/>No '*' • No *.pages.dev / *.vercel.app"]
        RL["3. Flat In-Memory Limiter<br/>TTLCache + RLock (60 req/min)<br/>Right-to-left X-Forwarded-For"]
        SubApps["4. MCP 2.3.0 Apps (Single lifespan init)<br/>streamable_http_app (1 MB, max 50 sess, 300s idle)<br/>sse_app (1 MB, no session_idle_timeout)"]
    end

    subgraph Server["MCP 2.3.0 Server (backend/mcp_server.py)"]
        Stdio["stdio isolation: os.dup(1) -> stdio_server(stdout)<br/>os.dup2(2, 1) blocks Python & C stdout noise"]
        MW["AuditAndSanitizeMiddleware (tools/call)<br/>Sanitizes ValidationError & exceptions -> isError=True<br/>Structured JSON audit log -> stderr"]
        Lim["LazyServiceManager (threading.Lock)<br/>anyio.CapacityLimiter(2) • XAI Limiter(1)"]
        Surf["8 Read-Only Tools (ToolAnnotations)<br/>2 Static Resources"]
    end

    subgraph Core["Shared Single-Instance Core"]
        Loc["backend/location_resolver.py<br/>Separate TALUKA_ALIASES / DISTRICT_ALIASES<br/>NFC • TALUKA_QUERY_PATTERN • SequenceMatcher"]
        Svc["backend/services.py<br/>1 shared master_df • Singleflight TreeSHAP cache<br/>Global uncached XAI cap (20/min)"]
        ML["ml/predict.py + ml/xai_engine.py<br/>1 shared diag_model • 64 KB chunked SHA-256<br/>allow_fallback=False • threading.Lock() on SHAP"]
    end

    Web --> Host
    IDE -->|HTTP/SSE| Host
    Host --> CORS --> RL --> SubApps --> MW --> Lim --> Surf
    IDE -.->|stdio| Stdio --> MW
    Surf --> Loc --> Svc --> ML
```

---

## 3. Transport & Routing Design

### 3.1 HTTP Unified Gateway (`/mcp`)
`MCPGatewayMiddleware` is registered at **index 0** (outermost middleware) in `backend/main.py` so requests for `/mcp` and `/mcp/*` bypass Starlette's `CORSMiddleware`, `GZipMiddleware`, and the global 240 req/min `security_and_timing_middleware`.

Routing decision order inside `handle_mcp_unified_gateway()`:
1. **Host Allowlist Check (`is_allowed_mcp_host`)** — runs **before** `OPTIONS`, rate limiting, and `GET /mcp` diagnostics. Invalid or spoofed hosts return **`421 Misdirected Request`**.
   - Port parsing (`_parse_port`) accepts only ASCII decimal digits, length `<= 5`, range `[1, 65535]`, catching `ValueError`.
2. **CORS Preflight (`OPTIONS`)** — returns `204` with exact origin reflection (only if allowed), `Access-Control-Max-Age: 86400`, and restricted `Allow-Headers`.
3. **Per-IP Flat Rate Limit (`MCP_RATE_LIMIT_CACHE`)** — `60 req/min` guarded by `threading.RLock()`. Returns `429` with `Retry-After: 60` and dedicated CORS headers.
4. **Transport Dispatch:**
   - `/mcp/messages*` → `sse_app` at `/messages/` (trailing slash avoids `307` redirects).
   - `Mcp-Session-Id` header present → `streamable_http_app` at `/`.
   - `GET /mcp` with `Accept: text/event-stream` and **no** `application/json` (or explicit `/mcp/sse`) → `sse_app` at `/sse`.
   - Plain `GET /mcp` (and dual-accept `GET` with `application/json, text/event-stream` without session ID) → diagnostic JSON (`tools_count: 8`, `resources_count: 2`, `authentication: "None (Public read-only)"`).
   - `POST /mcp` → `streamable_http_app` at `/` (direct ASGI streaming via `ASGIAppResponse`).

Both MCP sub-apps are initialized **once** inside FastAPI `lifespan` with no bare `except TypeError:` fallbacks (preventing silent stripping of `TransportSecuritySettings`).

| Sub-app | Parameters |
|---|---|
| `streamable_http_app` | `streamable_http_path="/"`, `transport_security=sec_settings`, `max_request_body_size=1_048_576`, `session_idle_timeout=300`, `max_sessions=int(MCP_MAX_SESSIONS=50)` |
| `sse_app` | `transport_security=sec_settings`, `max_request_body_size=1_048_576` *(no `session_idle_timeout`, unsupported by `mcp==2.3.0`)* |

### 3.2 OS-Level `stdio` Transport Isolation
When launched with `python -m backend.mcp_server --transport stdio`, **before** any heavy library imports:
1. Sets `MCP_STDIO_MODE=1` (skips eager Leaflet GeoJSON loading in `BackendDataService`).
2. Duplicates OS file descriptor `1` (`proto_fd = os.dup(1)`), then redirects fd `1` → fd `2` (`os.dup2(2, 1)`).
3. Wraps `proto_fd` as a UTF-8 line-buffered stream (`anyio.wrap_file(...)`) and passes it to `mcp.server.stdio.stdio_server(stdout=...)`.

This isolates JSON-RPC framing from both Python `print()` statements and native C/C++/OpenMP/BLAS/LLVM stdout output.

---

## 4. Security Architecture

| Layer | Control | Implementation Detail |
|---|---|---|
| **Environment Default** | Fail-closed mode | `_is_prod()` defaults `ENVIRONMENT` to `"production"`. Dev tunnels require `ENVIRONMENT != "production"` **and** `ALLOW_DEV_TUNNELS=true`. |
| **DNS Rebinding** | Strict `Host` guard | Runs before `OPTIONS` and `GET /mcp`. Allows `rainrisk-vcra.onrender.com`, `RENDER_EXTERNAL_HOSTNAME`, `localhost`, `127.0.0.1` (`testserver`/`test` only outside prod). Tunnel `Host` rewrite inside `ASGIAppResponse` executes only when `_allow_dev_tunnels()` is `True`. |
| **CORS** | Dedicated exact allowlist | Allows only `https://claude.ai`, `https://chatgpt.com`, `https://gemini.google.com`, `https://rainrisk-vcra.onrender.com`, and exact entries in `MCP_ALLOWED_ORIGINS` (plus `http://localhost|127.0.0.1[:port]` outside prod). Never emits `*` or wildcard `*.pages.dev`/`*.vercel.app`. Includes `MCP-Protocol-Version` in `Allow-Headers` and `Vary: Origin`. |
| **Proxy IP Extraction** | Right-to-left XFF peeling | `get_client_ip()` parses `TRUSTED_PROXY_IPS` CIDRs (plus `"testclient"` only outside prod) and optional `TRUSTED_PROXY_HOPS`. Peels trusted hops from the **right** of `X-Forwarded-For` — never trusts spoofable `ips[0]`. |
| **Input Validation** | Pydantic + allowlist regex | Enforces `TALUKA_QUERY_PATTERN`, Unicode NFC normalization, length `1..50` (non-numeric `>= 2` for substring/fuzzy), `year: 2020..2026`, `month: 1..12`, strict `YYYY-MM-DD` dates, `Literal["en", "mr", "both"]`, and `max_neighbors: 1..12`. |
| **Error Sanitization** | Zero raw `str(e)` leaks | `AuditAndSanitizeMiddleware` intercepts `tools/call` **including** pre-handler Pydantic `ValidationError` and returns `CallToolResult(is_error=True)` with sanitized JSON `{code, message, suggestions, retry_allowed, request_id}`. REST `404`/`500` handlers similarly log tracebacks server-side and return generic details. |
| **Compute Abuse / XAI DoS** | Memoization + singleflight + cap | TreeSHAP explanations are cached in `TTLCache(maxsize=512, ttl=21600)` keyed by `(taluka_lgd_code, as_of_date, model_digest_short)` with per-key singleflight locking. Uncached misses are capped by `MAX_UNCACHED_XAI_PER_MIN` (default `20/min`) while cache hits continue serving normally. |
| **Model Integrity** | Streaming SHA-256 | `verify_and_load_artifact()` hashes `.joblib` files in 64 KB chunks via `secrets.compare_digest()` before `joblib.load()` and caches the **runtime-verified** digests in `get_model_hashes()`. |
| **Supply Chain** | Exact MCP pin | `requirements.txt` pins `mcp==2.3.0`. Zero `redis` or unused JWT packages installed. |

---

## 5. Tool & Resource Surface

All 8 tools carry `ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)` and attach a compact `meta` object (`data_as_of`, `source_mode`, `is_latest_calibrated`, `model_digest_short`, `degraded`, plus `cache` on XAI and `date_range` on reservoirs).

### 5.1 Tools (8)

| Tool | Inputs & Bounds | Output Highlights |
|---|---|---|
| `get_taluka_risk` | `taluka` (`str`), `year` (`Optional[int]`, `2020..2026`), `month` (`Optional[int]`, `1..12`; both or neither required) | Exact historical or latest diagnosis, `drought_probability`, 30-day forecast + real `trend`, and 4 telemetry gauges (SPI-3, soil moisture, dam storage, dry spell days). Inference selected by `str(t_code)`. |
| `explain_drought_prediction` | `taluka` (`str`), `as_of_date` (`Optional[str]`, strict `YYYY-MM-DD`) | TreeSHAP top 3 risk escalators, top mitigating buffer, bilingual farmer narratives, and truthful `meta.cache` (`"hit"` / `"miss"`). |
| `get_bilingual_advisory` | `taluka` (`str`), `language` (`Literal["en", "mr", "both"]`) | Prescriptive actions anchored to Maharashtra's 4 State Agricultural Universities (MPKV, VNMKV, PDKV, BSKKV). |
| `get_state_drought_summary` | *(none)* | Risk distribution across 194 talukas, season-adjusted statewide averages (per-row month), and top 5 hotspots. |
| `get_adjacent_talukas` | `taluka` (`str`), `max_neighbors` (`int`, `1..12`, default `6`) | Verified topological neighbors, distances (km), and contagion corridor assessment. |
| `get_district_summary` | `district` (`str`) | District rollup across all 36 districts using `DISTRICT_ALIASES`, assigned reservoir, most vulnerable taluka, and taluka roster. |
| `compare_talukas` | `taluka_a` (`str`), `taluka_b` (`str`) | Trimmed head-to-head comparison (risk tiers, 4 gauges, numeric deltas, more vulnerable taluka; omits verbose `chart_history`). |
| `list_reservoirs` | `district` (`Optional[str]`) | Chronologically latest sorted snapshot of 12 major dams. `meta.data_as_of` and `meta.date_range` come from reservoir observation dates (not `master_panel.parquet`); `is_latest_calibrated=False`. |

### 5.2 Static Resources (2)

| URI | Description |
|---|---|
| `maharainrisk://talukas` | Compact LGD directory JSON of all 194 monitored talukas (EN/MR, district, division, university). |
| `maharainrisk://status` | Live system status from `service.get_system_status()`: dataset coverage windows/row counts, `latest_period`, `source_mode`, and runtime-verified model SHA-256 hashes. |

---

## 6. Location Resolution (`backend/location_resolver.py`)

Verified against all **194 talukas** and **36 districts** in `data/geo/lgd_maharashtra_master.csv`:
- **Separate alias maps** (`TALUKA_ALIASES` vs `DISTRICT_ALIASES`) prevent collisions where official district and taluka names differ:
  - `Chhatrapati Sambhajinagar` (district) vs `Aurangabad` (taluka)
  - `Dharashiv` (district) vs `Osmanabad` (taluka)
  - `Ahmednagar` / `Ahilyanagar` (`अहिल्यानगर (अहमदनगर)`) district vs `Nagar` (taluka)
  - `Buldhana` (exact spelling with `h`), `North Solapur` / `South Solapur`, `Nagpur Rural`
- **Pipeline:** NFC normalize → `TALUKA_QUERY_PATTERN` check → LGD numeric code (taluka only) → alias map → exact EN/MR → substring (`len >= 2`) → `difflib.SequenceMatcher` top-3 fuzzy suggestions (`cutoff=0.72`).

---

## 7. Memory, Concurrency & Observability

### 7.1 Single-Instance Memory Optimizations (Windows Python 3.13 `WorkingSet64`)
- `master_panel.parquet` is loaded **once** in `BackendDataService` and injected into `MahaRainRiskInference(panel_df=...)`.
- Dead duplicate `backend_service.explainer` removed; `geojson_data` discarded after building `_annotated_geojson` (skipped entirely in `MCP_STDIO_MODE=1`).
- SHA-256 verification streams in 64 KB chunks instead of loading full `.joblib` blobs with `f.read()`.

| Stage | RSS (`WorkingSet64`) |
|---|---|
| Python baseline | `17.96 MB` |
| After `backend_service` startup | `292.49 MB` |
| After warm TreeSHAP (`Paithan` / `Baramati`) | `357.60 MB` / `357.65 MB` |
| After FastAPI import (`backend.main.app`) | **`369.14 MB`** (~`142.86 MB` headroom under 512 MB) |

### 7.2 Concurrency & Lock Ordering
- `LazyServiceManager.get_service()` uses double-checked `threading.Lock()`.
- `_run_in_thread()` offloads blocking CPU work via `anyio.to_thread.run_sync` using lazily-created per-event-loop `WeakKeyDictionary` `anyio.CapacityLimiter` instances:
  - Always acquires `general_limiter` (`MCP_MAX_CONCURRENCY`, default `2`) first.
  - When `xai=True`, nests `xai_limiter` (`1`) inside `general_limiter` (strict consistent ordering).
- `explainer.shap_values()` is additionally guarded by `threading.Lock()`.

### 7.3 Structured Audit Log & Error Codes
Every `tools/call` emits one JSON line to `stderr`:
```json
{"event":"mcp_tool_call","request_id":"...","tool":"get_taluka_risk","args_sha256":"...","status":"ok","error_code":null,"latency_ms":14.2}
```
Sanitized error codes returned with `is_error=True`:
- `INVALID_ARGUMENT` — Pydantic validation failure, unsafe characters, partial `(year, month)`, or malformed date.
- `NOT_FOUND` — unknown taluka/district (includes fuzzy `suggestions`).
- `UNSUPPORTED_PERIOD` — in-range period missing from `master_panel.parquet`.
- `RATE_LIMITED` — uncached TreeSHAP budget exceeded (`retry_allowed: true`).
- `INTERNAL` — unexpected exception (logged server-side only; zero raw `str(e)` leaked).

---

## 8. Verification & Live Production Probes

### Automated Tests
- **376/376 pytest passing** across security, MCP, gateway, XAI, cache, ML, Render, frontend, and API suites, including [test_mcp_security_and_hardening.py](file:///d:/PBL_selfmade/MahaRainRisk/tests/test_mcp_security_and_hardening.py) (bounded OS-level `stdio` pure JSON-RPC 2.0 smoke testing, duplicate-LGD check, ASCII/length port parsing, XAI limiter restoration) and [test_full_contracts_and_invariants.py](file:///d:/PBL_selfmade/MahaRainRisk/tests/test_full_contracts_and_invariants.py) (full 194-taluka & 36-district invariants, `compare_talukas` delta math, `list_reservoirs(district=...)`, both MCP resources, 22 host/port boundary cases, `>1 MB` POST rejection, and concurrent `CapacityLimiter` stress).

### Live Probes (`https://rainrisk-vcra.onrender.com/mcp`)
| Probe | Status | Verified Output |
|---|---|---|
| `GET /mcp` | `200` | `tools_count: 8`, `resources_count: 2`, `authentication: "None (Public read-only)"`, no wildcard `ACAO` |
| `GET /mcp` (`Host: evil.trycloudflare.com`) | `403` | Blocked (no `ACAO`) |
| `OPTIONS /mcp` (`Origin: https://evil.example`) | `204` | No `ACAO`, restricted `Allow-Headers` |
| `OPTIONS /mcp` (`Origin: https://claude.ai`) | `204` | Reflects `https://claude.ai`, `Max-Age: 86400`, includes `MCP-Protocol-Version` |
| `POST /mcp` (`initialize`, `Origin: https://claude.ai`) | `200` | Valid JSON-RPC 2.0, `Mcp-Session-Id` returned, exact `ACAO` reflected |

---

## 9. Configuration Reference (`render.yaml` / `.env.example`)

| Env Var | Default | Purpose |
|---|---|---|
| `ENVIRONMENT` | `production` | Fail-closed prod switch; disables dev tunnels and `testserver` host/proxy entries. |
| `ALLOW_DEV_TUNNELS` | `false` | Allows `.loca.lt`/`.trycloudflare.com`/`.ngrok-free.app` only when `ENVIRONMENT != "production"`. |
| `TRUSTED_PROXY_IPS` | `""` (non-prod adds `testclient`) | Comma-separated proxy IPs/CIDRs trusted for right-to-left `X-Forwarded-For` peeling. |
| `TRUSTED_PROXY_HOPS` | `1` (in `render.yaml`) | Optional hop count for right-to-left `X-Forwarded-For` extraction. |
| `MCP_ALLOWED_ORIGINS` | *(empty)* | Extra exact origins permitted on `/mcp` CORS. |
| `MCP_MAX_SESSIONS` | `50` | Maximum concurrent Streamable HTTP sessions. |
| `MCP_MAX_CONCURRENCY` | `2` | Max concurrent MCP worker threads (`general_limiter`). |
| `MAX_UNCACHED_XAI_PER_MIN` | `20` | Global sliding-window cap on uncached TreeSHAP misses. |
| `ADMIN_API_KEY` | *(unset, `sync: false`)* | Required in `X-Admin-Key` for `/api/v1/cache/clear`. |

---

## 10. Known Residual Risks & Optional Follow-Ups
1. **Unauthenticated public access (by design):** Distributed callers across many IPs can exhaust the global 60/min or uncached XAI caps temporarily; cached XAI hits remain available.
2. **Startup XAI model reuse nit:** `backend/main.py` (`lifespan`) currently calls `get_xai_engine()` without passing `backend_service.inference_engine.diag_model` / `diag_artifact`, deserializing `drought_model.joblib` once more at startup. Passing those saves additional RSS on Render.
3. **Linux/Render RSS confirmation:** `369.14 MB` was measured on Windows Python 3.13; re-check Render's live metrics chart under traffic.
4. **Deferred capabilities (`MCP2.0.md`):** Additional tools (`get_taluka_history`, `get_teleconnections`, `batch_get_taluka_risk`), prompts, and auth scopes can be added later if real client demand or hardware tier increases.
