"""
MahaRainRisk: Production FastAPI Backend
Serves real-time agrometeorological telemetry, dual-mode machine learning predictions,
annotated Leaflet GIS map boundaries, and official bilingual farmer advisories.
Equipped with IP rate-limiting, CORS protection, security headers, and static file mounting.
"""

import os
import sys
import time
import re
import secrets
import logging
import ipaddress
import threading
import cachetools
from typing import Dict, Any, List, Optional, Tuple, Union, Set
from collections import defaultdict
from contextlib import asynccontextmanager

logger = logging.getLogger("maharainrisk.api")

# SEC-07: Strict allowlist regex for taluka queries (English letters, Marathi Devanagari, digits, spaces, hyphens, dots, parentheses)
TALUKA_QUERY_PATTERN = re.compile(r"^[a-zA-Z0-9\s\-_\.,\(\)\u0900-\u097F]+$")

def sanitize_and_validate_taluka_query(query: str) -> str:
    """
    SEC-07: Strict allowlist validation for taluka query parameters.
    Rejects illegal injection characters, directory traversals, and excessively long inputs.
    """
    clean_query = query.strip().strip("/")
    if not clean_query or len(clean_query) > 50 or not TALUKA_QUERY_PATTERN.match(clean_query):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid taluka query characters."
        )
    return clean_query

from fastapi import FastAPI, Request, HTTPException, status, BackgroundTasks, Query, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

# Ensure base directory in sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from backend.services import backend_service
from backend.tts_service import tts_service
from backend.cache import cache_manager
from backend.schemas import (
    HealthResponse,
    TalukaSummaryItem,
    TalukaDetailResponse,
    OverviewResponse,
    DistrictRollupItem,
    TalukaComparisonResponse,
    ReservoirItem,
    ErrorEnvelope,
    TalukaRiskResponse,
    CacheStatsResponse,
    TalukaExplainResponse,
    TalukaForecastResponse
)

# -------------------------------------------------------------------------
# FAIL-CLOSED ENVIRONMENT FLAGS & MCP SECURITY POLICIES
# -------------------------------------------------------------------------
IS_PROD = os.getenv("ENVIRONMENT", "production").strip().lower() == "production"
ALLOW_DEV_TUNNELS = (not IS_PROD) and os.getenv("ALLOW_DEV_TUNNELS", "false").strip().lower() == "true"

def _is_prod() -> bool:
    """Fail-closed production check evaluated from ENVIRONMENT (defaults to production)."""
    return os.getenv("ENVIRONMENT", "production").strip().lower() == "production"

def _allow_dev_tunnels() -> bool:
    """Dev tunnels are permitted ONLY outside production AND when explicitly enabled."""
    return (not _is_prod()) and os.getenv("ALLOW_DEV_TUNNELS", "false").strip().lower() == "true"

_TUNNEL_HOST_SUFFIXES = (".loca.lt", ".ngrok-free.app", ".trycloudflare.com")
_LOCALHOST_ORIGIN_RE = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?$")

DEFAULT_MCP_ALLOWED_ORIGINS = (
    "https://claude.ai",
    "https://chatgpt.com",
    "https://gemini.google.com",
    "https://rainrisk-vcra.onrender.com",
)

DEFAULT_MCP_TOOLS = (
    "get_taluka_risk",
    "explain_drought_prediction",
    "get_bilingual_advisory",
    "get_state_drought_summary",
    "get_adjacent_talukas",
    "get_district_summary",
    "compare_talukas",
    "list_reservoirs",
)

DEFAULT_MCP_RESOURCES = (
    "maharainrisk://talukas",
    "maharainrisk://status",
)

def _parse_port(port_str: str) -> Optional[int]:
    """Parses an ASCII decimal TCP port in [1, 65535]; returns None on invalid input."""
    if not port_str or len(port_str) > 5 or not port_str.isascii() or not port_str.isdigit():
        return None
    try:
        port = int(port_str)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None

def _extract_host_only(host_header: str) -> Optional[str]:
    """Extracts lowercase hostname without optional port; returns None if malformed."""
    if not host_header:
        return None
    raw = host_header.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None
    if any(ch in raw for ch in ("@", "/", "\\", "?", "#")):
        return None
    if raw.startswith("["):
        end_bracket = raw.find("]")
        if end_bracket == -1:
            return None
        host = raw[1:end_bracket].lower()
        rest = raw[end_bracket + 1:]
        if rest:
            if not rest.startswith(":") or _parse_port(rest[1:]) is None:
                return None
        return host or None
    if ":" in raw:
        parts = raw.rsplit(":", 1)
        if ":" in parts[0] or _parse_port(parts[1]) is None:
            return None
        host = parts[0].lower()
    else:
        host = raw.lower()
    return host.rstrip(".") or None

def _is_tunnel_host(host: str) -> bool:
    """True strictly for subdomain hosts under approved dev tunnel suffixes."""
    return any(host.endswith(suffix) and len(host) > len(suffix) for suffix in _TUNNEL_HOST_SUFFIXES)

def is_allowed_mcp_host(host_header: str) -> bool:
    """Strict Host header allowlist enforced before OPTIONS, rate-limiting, and GET diagnostics."""
    host = _extract_host_only(host_header)
    if not host:
        return False

    always_allowed: Set[str] = {
        "rainrisk-vcra.onrender.com",
        "localhost",
        "127.0.0.1",
    }
    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host:
        parsed_render = _extract_host_only(render_host)
        if parsed_render:
            always_allowed.add(parsed_render)

    if host in always_allowed:
        return True

    if (not _is_prod()) and host in {"testserver", "test"}:
        return True

    if _allow_dev_tunnels() and _is_tunnel_host(host):
        return True

    return False

def get_mcp_allowed_origins() -> Set[str]:
    """Exact-match origin allowlist for /mcp (never wildcard '*')."""
    origins: Set[str] = set(DEFAULT_MCP_ALLOWED_ORIGINS)
    extra_env = os.getenv("MCP_ALLOWED_ORIGINS", "")
    for item in extra_env.split(","):
        cleaned = item.strip().rstrip("/")
        if cleaned and "*" not in cleaned:
            origins.add(cleaned)
    return origins

def is_allowed_mcp_origin(origin: Optional[str]) -> bool:
    """Validates Origin strictly against exact /mcp allowlist (localhost only outside prod)."""
    if not origin:
        return False
    cleaned = origin.strip().rstrip("/")
    if not cleaned or "*" in cleaned:
        return False
    if cleaned in get_mcp_allowed_origins():
        return True
    if (not _is_prod()) and _LOCALHOST_ORIGIN_RE.match(cleaned):
        return True
    return False

def build_mcp_cors_headers(origin: Optional[str], is_preflight: bool = False) -> Dict[str, str]:
    """Builds dedicated /mcp CORS headers: exact Origin reflection + Vary: Origin, never '*'."""
    headers: Dict[str, str] = {
        "Vary": "Origin",
        "Access-Control-Expose-Headers": "Mcp-Session-Id, mcp-session-id",
    }
    if origin and is_allowed_mcp_origin(origin):
        headers["Access-Control-Allow-Origin"] = origin.strip().rstrip("/")
    if is_preflight:
        headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
        headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Accept, Authorization, Mcp-Session-Id, Last-Event-ID, MCP-Protocol-Version"
        )
        headers["Access-Control-Max-Age"] = "86400"
    return headers

# -------------------------------------------------------------------------
# FAST MCP / MODEL CONTEXT PROTOCOL APP INITIALIZATION (LIFESPAN ONLY)
# -------------------------------------------------------------------------
_mcp_streamable_app = None
_mcp_sse_app = None
current_streamable_app = None
mcp_sse_app = None

def get_mcp_security_settings():
    from mcp.server.transport_security import TransportSecuritySettings

    allowed_hosts = [
        "rainrisk-vcra.onrender.com",
        "rainrisk-vcra.onrender.com:*",
        "localhost",
        "localhost:*",
        "127.0.0.1",
        "127.0.0.1:*",
    ]
    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host:
        parsed_render = _extract_host_only(render_host)
        if parsed_render:
            allowed_hosts.extend([parsed_render, f"{parsed_render}:*"])

    is_prod = _is_prod()
    if not is_prod:
        allowed_hosts.extend([
            "testserver",
            "testserver:*",
            "test",
            "test:*",
        ])

    allowed_origins = sorted(get_mcp_allowed_origins())
    if not is_prod:
        allowed_origins.extend([
            "http://localhost",
            "http://localhost:*",
            "http://127.0.0.1",
            "http://127.0.0.1:*",
        ])

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )

def get_mcp_streamable_app():
    global _mcp_streamable_app
    if _mcp_streamable_app is not None:
        return _mcp_streamable_app
    from backend.mcp_server import mcp
    sec_settings = get_mcp_security_settings()
    max_sessions = int(os.getenv("MCP_MAX_SESSIONS", "50"))
    _mcp_streamable_app = mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=sec_settings,
        max_request_body_size=1_048_576,
        session_idle_timeout=300,
        max_sessions=max_sessions,
    )
    return _mcp_streamable_app

def get_mcp_sse_app():
    global _mcp_sse_app
    if _mcp_sse_app is not None:
        return _mcp_sse_app
    from backend.mcp_server import mcp
    sec_settings = get_mcp_security_settings()
    _mcp_sse_app = mcp.sse_app(
        transport_security=sec_settings,
        max_request_body_size=1_048_576,
    )
    return _mcp_sse_app

# -------------------------------------------------------------------------
# LIFESPAN CONTEXT MANAGER: STARTUP PRE-WARMING & CLEAN SHUTDOWN
# -------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Prewarm cache for all 194 talukas to eliminate cold-start stampedes
    logger.info("FastAPI Lifespan Startup: Pre-warming Tier 2 cache for all 194 talukas...")
    try:
        count = cache_manager.prewarm_all_talukas()
        logger.info("Successfully pre-warmed %d talukas into RAM. Cold-start latency eliminated.", count)
    except Exception as e:
        logger.warning("Lifespan cache pre-warm encountered: %s", e)

    # Startup: Pre-compile TreeSHAP Explainable AI decision graph
    logger.info("FastAPI Lifespan Startup: Pre-compiling TreeSHAP decision graph structure...")
    try:
        from ml.xai_engine import get_xai_engine
        get_xai_engine(
            model=backend_service.inference_engine.diag_model,
            artifact=backend_service.inference_engine.diag_artifact,
        )
        logger.info("TreeSHAP Explainability Engine warm in memory.")
    except Exception as e:
        logger.warning("TreeSHAP engine pre-initialization encountered: %s", e)

    # Startup: Initialize MCP ASGI apps ONCE per lifespan (no import-time double init)
    global _mcp_streamable_app, _mcp_sse_app, current_streamable_app, mcp_sse_app
    _mcp_streamable_app = None
    _mcp_sse_app = None
    current_streamable_app = get_mcp_streamable_app()
    mcp_sse_app = get_mcp_sse_app()
    logger.info(
        "Remote MCP Server initialized (Streamable HTTP + SSE, DNS rebinding secured, is_prod=%s, dev_tunnels=%s).",
        _is_prod(),
        _allow_dev_tunnels(),
    )
    if current_streamable_app and hasattr(current_streamable_app, "router") and hasattr(current_streamable_app.router, "lifespan_context"):
        async with current_streamable_app.router.lifespan_context(current_streamable_app):
            yield
    else:
        yield

    # Shutdown: Clean in-memory caches
    logger.info("FastAPI Lifespan Shutdown: Purging in-memory cache...")
    cache_manager.clear()

app = FastAPI(
    title="MahaRainRisk API",
    description="Operational Maharashtra Taluka-Level Agritech Drought Early Warning & Advisory Platform",
    version="2.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan
)

# -------------------------------------------------------------------------
# SECURITY: PRODUCTION-GRADE CORS MIDDLEWARE
# -------------------------------------------------------------------------
DEFAULT_ALLOWED_ORIGINS = [
    "https://maharainrisk.pages.dev",
    "https://maharainrisk.vercel.app",
    "http://localhost:3000",
    "http://localhost:8000",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000"
]
custom_origins_env = os.getenv("CORS_ORIGINS", "")
if custom_origins_env:
    ALLOWED_ORIGINS = [o.strip() for o in custom_origins_env.split(",") if o.strip()]
else:
    ALLOWED_ORIGINS = DEFAULT_ALLOWED_ORIGINS

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https:\/\/.*\.pages\.dev$|^https:\/\/.*\.vercel\.app$|^https:\/\/claude\.ai$|^https:\/\/.*\.anthropic\.com$|^https:\/\/chatgpt\.com$|^https:\/\/.*\.openai\.com$|^https:\/\/gemini\.google\.com$|^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["mcp-session-id", "Mcp-Session-Id"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# -------------------------------------------------------------------------
# SECURITY & PROXY UTILITIES
# -------------------------------------------------------------------------
TRUSTED_PROXIES = set([p.strip() for p in os.getenv("TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient").split(",") if p.strip()])

def _parse_trusted_proxies() -> Tuple[List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]], Set[str]]:
    """Parses TRUSTED_PROXY_IPS into CIDR networks and safe non-IP exact tokens ('testclient' only outside prod)."""
    raw = os.getenv("TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient")
    networks: List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]] = []
    tokens: Set[str] = set()
    is_prod = _is_prod()
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if item == "testclient":
            if not is_prod:
                tokens.add(item)
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_IPS entry: %s", item)
    return networks, tokens

def _is_trusted_proxy_ip(
    candidate: str,
    networks: List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]],
    tokens: Set[str],
) -> bool:
    if candidate in tokens:
        return True
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    return any(addr in net for net in networks)

def _get_trusted_proxy_hops() -> Optional[int]:
    raw = os.getenv("TRUSTED_PROXY_HOPS", "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val >= 0 else None
    except ValueError:
        logger.warning("Ignoring invalid TRUSTED_PROXY_HOPS value: %s", raw)
        return None

def get_client_ip(request: Request) -> str:
    """Right-to-left trusted-proxy client IP extraction (never blindly trusts leftmost XFF)."""
    peer_ip = request.client.host if request.client else "unknown"
    networks, tokens = _parse_trusted_proxies()
    if not _is_trusted_proxy_ip(peer_ip, networks, tokens):
        return peer_ip

    hops = _get_trusted_proxy_hops()
    if hops == 0:
        return peer_ip

    forwarded = request.headers.get("x-forwarded-for", "")
    if not forwarded:
        return peer_ip

    ips = [ip.strip() for ip in forwarded.split(",") if ip.strip()]
    if not ips:
        return peer_ip

    # Walk right-to-left peeling trusted proxies (bounded by TRUSTED_PROXY_HOPS if configured).
    # peer_ip itself counts as 1 trusted hop.
    peeled = 1
    for candidate in reversed(ips):
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            # Malformed entry on the right edge: fail closed to peer_ip
            return peer_ip
        if any(addr in net for net in networks) and (hops is None or peeled < hops):
            peeled += 1
            continue
        return str(addr)

    return peer_ip

# -------------------------------------------------------------------------
# PHASE 7: ENTERPRISE MODEL CONTEXT PROTOCOL (UNIVERSAL SINGLE GATEWAY)
# -------------------------------------------------------------------------
MCP_RATE_LIMIT_CACHE: cachetools.TTLCache = cachetools.TTLCache(maxsize=5000, ttl=60.0)
_MCP_RATE_LIMIT_LOCK = threading.RLock()
MCP_RATE_LIMIT_PER_MIN = 60

async def _build_mcp_diagnostics() -> Dict[str, Any]:
    """Builds GET /mcp diagnostic metadata dynamically from the live MCPServer."""
    try:
        from backend.mcp_server import mcp
        tools = [t.name for t in await mcp.list_tools()]
        resources = [str(r.uri) for r in await mcp.list_resources()]
    except Exception as exc:
        logger.warning("Dynamic MCP introspection unavailable, using registered defaults: %s", exc)
        tools = list(DEFAULT_MCP_TOOLS)
        resources = list(DEFAULT_MCP_RESOURCES)

    return {
        "status": "operational",
        "protocol": "Model Context Protocol (MCP) — Universal Gateway",
        "transports": ["Streamable HTTP", "Server-Sent Events (SSE)"],
        "universal_link": "https://rainrisk-vcra.onrender.com/mcp",
        "authentication": "None (Public read-only)",
        "tools_count": len(tools),
        "tools": tools,
        "resources_count": len(resources),
        "resources": resources,
        "connect_instructions": {
            "claude": "Settings -> Connectors -> Add custom connector -> https://rainrisk-vcra.onrender.com/mcp (Auth: None)",
            "gemini": "Customize -> Connectors -> Connect to MCP server -> https://rainrisk-vcra.onrender.com/mcp (Auth: None)",
            "chatgpt": "Plugins -> Add custom MCP server -> https://rainrisk-vcra.onrender.com/mcp (Auth: None)",
            "cursor": "Settings -> MCP -> Add HTTP/SSE -> https://rainrisk-vcra.onrender.com/mcp"
        }
    }

class ASGIAppResponse(Response):
    """Direct ASGI proxy response for streaming SSE and Streamable HTTP without memory buffering."""
    def __init__(self, asgi_app, path_override: str = "/sse", root_path: str = "/mcp"):
        self.asgi_app = asgi_app
        self.path_override = path_override
        self.root_path = root_path
        super().__init__()

    async def __call__(self, scope, receive, send):
        s = dict(scope)
        s["path"] = self.path_override
        s["raw_path"] = self.path_override.encode("ascii")
        s["root_path"] = self.root_path

        allow_tunnels = _allow_dev_tunnels()
        headers = list(scope.get("headers", []))
        request_origin: Optional[str] = None
        new_headers = []
        for k, v in headers:
            lk = k.lower()
            if lk == b"origin":
                request_origin = v.decode("latin-1").strip()
                new_headers.append((k, v))
            elif lk == b"host" and allow_tunnels:
                host_only = _extract_host_only(v.decode("latin-1"))
                if host_only and _is_tunnel_host(host_only):
                    # Rewrite verified dev-tunnel Host to localhost ONLY when ALLOW_DEV_TUNNELS is enabled outside prod
                    new_headers.append((b"host", b"localhost"))
                else:
                    new_headers.append((k, v))
            else:
                new_headers.append((k, v))
        s["headers"] = new_headers

        exact_allowed_origin = (
            request_origin.rstrip("/")
            if request_origin and is_allowed_mcp_origin(request_origin)
            else None
        )

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                resp_headers = [
                    (k, v) for k, v in message.get("headers", [])
                    if k.lower() != b"access-control-allow-origin"
                ]
                if exact_allowed_origin:
                    resp_headers.append((b"access-control-allow-origin", exact_allowed_origin.encode("latin-1")))
                if not any(k.lower() == b"vary" for k, _ in resp_headers):
                    resp_headers.append((b"vary", b"Origin"))
                else:
                    updated_headers = []
                    for k, v in resp_headers:
                        if k.lower() == b"vary" and b"origin" not in v.lower():
                            updated_headers.append((k, v + b", Origin"))
                        else:
                            updated_headers.append((k, v))
                    resp_headers = updated_headers
                if not any(k.lower() == b"access-control-expose-headers" for k, _ in resp_headers):
                    resp_headers.append((b"access-control-expose-headers", b"Mcp-Session-Id, mcp-session-id"))
                message = dict(message)
                message["headers"] = resp_headers
            await send(message)

        await self.asgi_app(s, receive, send_wrapper)

async def handle_mcp_unified_gateway(request: Request, rest: str = ""):
    origin = request.headers.get("origin")

    # 1. Host Allowlist Guard FIRST (before OPTIONS preflight, rate limiting, and GET diagnostics)
    host_header = request.headers.get("host", "")
    if not is_allowed_mcp_host(host_header):
        return JSONResponse(
            status_code=421,
            content={"error": "Misdirected Request", "detail": "Host header not allowed."},
        )

    # 2. Dedicated /mcp CORS Preflight (bypasses Starlette CORSMiddleware completely)
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers=build_mcp_cors_headers(origin, is_preflight=True),
        )

    # 3. Thread-safe per-IP Rate Limiting: 60 req/min on /mcp (single limiter, right-to-left XFF)
    client_ip = get_client_ip(request)
    now = time.time()
    with _MCP_RATE_LIMIT_LOCK:
        ts_list = [t for t in MCP_RATE_LIMIT_CACHE.get(client_ip, []) if now - t < 60.0]
        if len(ts_list) >= MCP_RATE_LIMIT_PER_MIN:
            rate_headers = build_mcp_cors_headers(origin)
            rate_headers["Retry-After"] = "60"
            return JSONResponse(
                status_code=429,
                content={"error": "MCP rate limit exceeded. Max 60 requests/minute per IP."},
                headers=rate_headers,
            )
        ts_list.append(now)
        MCP_RATE_LIMIT_CACHE[client_ip] = ts_list

    accept_header = request.headers.get("accept", "").lower()
    full_path = request.url.path
    has_session_id = bool(request.headers.get("mcp-session-id"))
    cors_headers = build_mcp_cors_headers(origin)

    # 4. SSE Messages sub-path (for active Claude Desktop / Cursor SSE sessions)
    # Uses trailing slash /messages/ to preserve mounted route and avoid Starlette 307 redirect
    if "messages" in rest or "messages" in full_path:
        sse_app = get_mcp_sse_app()
        if not sse_app:
            return JSONResponse(status_code=503, content={"error": "MCP SSE app not initialized"}, headers=cors_headers)
        return ASGIAppResponse(sse_app, path_override="/messages/", root_path="/mcp")

    # 5. Streamable HTTP with active session ID (GET /mcp with Mcp-Session-Id, or DELETE)
    if has_session_id:
        if current_streamable_app:
            return ASGIAppResponse(current_streamable_app, path_override="/", root_path="/mcp")
        return JSONResponse(status_code=503, content={"error": "MCP Streamable HTTP not initialized"}, headers=cors_headers)

    # 6. Legacy SSE Stream initiation: only when text/event-stream is requested WITHOUT application/json
    # (Dual-accept 'application/json, text/event-stream' without session ID must NOT open legacy SSE.)
    if (
        request.method == "GET"
        and "text/event-stream" in accept_header
        and "application/json" not in accept_header
    ):
        sse_app = get_mcp_sse_app()
        if not sse_app:
            return JSONResponse(status_code=503, content={"error": "MCP SSE app not initialized"}, headers=cors_headers)
        return ASGIAppResponse(sse_app, path_override="/sse", root_path="/mcp")

    # 7. Backward compatibility for explicit legacy /mcp/sse URL
    if rest.rstrip("/") == "sse":
        sse_app = get_mcp_sse_app()
        if not sse_app:
            return JSONResponse(status_code=503, content={"error": "MCP SSE app not initialized"}, headers=cors_headers)
        return ASGIAppResponse(sse_app, path_override="/sse", root_path="/mcp")

    # 8. Human browser / developer GET diagnostics (and dual-accept GET without session ID)
    if request.method == "GET":
        diagnostics = await _build_mcp_diagnostics()
        return JSONResponse(diagnostics, headers=cors_headers)

    # 9. Streamable HTTP POST: Gemini, Claude Web, modern MCP JSON-RPC clients
    if current_streamable_app:
        return ASGIAppResponse(current_streamable_app, path_override="/", root_path="/mcp")

    return JSONResponse(status_code=503, content={"error": "MCP Streamable HTTP not initialized"}, headers=cors_headers)

class MCPGatewayMiddleware:
    """
    Outer ASGI dispatcher mounted outside BaseHTTPMiddleware, CORSMiddleware, and GZipMiddleware
    so /mcp and /mcp/* are governed solely by handle_mcp_unified_gateway.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path", "")
            if path == "/mcp" or path.startswith("/mcp/"):
                rest = path[len("/mcp"):].lstrip("/")
                request = Request(scope, receive=receive)
                response = await handle_mcp_unified_gateway(request, rest=rest)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)

# -------------------------------------------------------------------------
# SECURITY & OBSERVABILITY: BOUNDED RATE LIMITER & LATENCY TIMING MIDDLEWARE
# -------------------------------------------------------------------------
# PERF-04: Bounded in-memory TTLCache prevents memory leaks and OOM under DDoS
IP_REQUEST_TIMESTAMPS: cachetools.TTLCache = cachetools.TTLCache(maxsize=10000, ttl=60.0)
RATE_LIMIT_PER_MINUTE = 240 # Generous 240 req/min for real-time map tile and audio streaming

@app.middleware("http")
async def security_and_timing_middleware(request: Request, call_next):
    # Defense-in-depth: /mcp paths are already bypassed by outer MCPGatewayMiddleware
    if request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
        return await call_next(request)

    start_time = time.perf_counter()
    now = time.time()

    # 1. Rate Limiting Check with trusted client IP resolution
    client_ip = get_client_ip(request)
    is_test_client = client_ip == "testclient" and os.getenv("ENVIRONMENT") != "production"

    if not is_test_client:
        timestamps = [t for t in IP_REQUEST_TIMESTAMPS.get(client_ip, []) if now - t < 60.0]
        if len(timestamps) >= RATE_LIMIT_PER_MINUTE:
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={
                    "error": "Too Many Requests",
                    "detail": "Rate limit exceeded. Please wait a moment.",
                    "timestamp": now
                },
                headers={
                    "X-RateLimit-Limit": str(RATE_LIMIT_PER_MINUTE),
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": "60"
                }
            )
        timestamps.append(now)
        IP_REQUEST_TIMESTAMPS[client_ip] = timestamps
        remaining_requests = max(0, RATE_LIMIT_PER_MINUTE - len(timestamps))
    else:
        remaining_requests = RATE_LIMIT_PER_MINUTE

    # 2. Process Request
    response = await call_next(request)

    # 3. Inject Observability & Security Headers
    process_time_ms = (time.perf_counter() - start_time) * 1000.0
    response.headers["X-Process-Time-Ms"] = f"{process_time_ms:.2f}"
    response.headers["X-RateLimit-Limit"] = str(RATE_LIMIT_PER_MINUTE)
    response.headers["X-RateLimit-Remaining"] = str(remaining_requests)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https://tile.openstreetmap.org *.tile.openstreetmap.org; "
        "media-src 'self' blob:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none';"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith(("/css", "/js")) or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif request.method == "GET" and request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=60"

    return response

# -------------------------------------------------------------------------
# CENTRALIZED EXCEPTION HANDLERS
# -------------------------------------------------------------------------
@app.exception_handler(HTTPException)
async def custom_http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.detail if isinstance(exc.detail, str) else "HTTP Error",
            "detail": str(exc.detail),
            "timestamp": time.time()
        }
    )

# -------------------------------------------------------------------------
# REST API ENDPOINTS
# -------------------------------------------------------------------------

@app.get("/health", response_model=HealthResponse, tags=["System Health"])
@app.get("/api/health", response_model=HealthResponse, tags=["System Health"])
async def health_check():
    """Liveness and readiness probe confirming service, cache, database, and model health."""
    db_status = "unconfigured"
    db_pass = os.getenv("PGPASSWORD") or os.getenv("DB_PASSWORD")
    db_url = os.getenv("DATABASE_URL")
    if db_pass or db_url:
        try:
            from backend.db import execute_query
            res = execute_query("SELECT 1 as ping;", fetch_one=True)
            db_status = "connected" if res and res.get("ping") == 1 else "degraded"
        except Exception:
            db_status = "disconnected"

    return {
        "status": "healthy" if db_status in ("connected", "unconfigured") else "degraded",
        "platform": "MahaRainRisk Agritech",
        "talukas_covered": len(backend_service.get_talukas_list()),
        "districts_covered": 36,
        "models": {
            "mode_1_diagnostic": "250-Tree Random Forest (98% accuracy)",
            "mode_2_forecaster": "30-Day Early Warning Forecaster (Calibrated Thresholds)",
            "database": db_status
        }
    }

@app.get("/api/talukas", response_model=List[TalukaSummaryItem], tags=["Talukas"])
async def get_all_talukas():
    """Returns metadata for all 194 talukas for search & voice autocomplete."""
    return backend_service.get_talukas_list()

@app.get("/api/taluka/{query:path}", response_model=TalukaDetailResponse, tags=["Talukas"])
async def get_taluka_insights(query: str):
    """
    Returns live diagnosis, 30-day forecast, 4 farmer cards,
    and official bilingual university advisory for any Maharashtra taluka.
    Audio generation is performed on demand via /api/audio/advisory to prevent event loop congestion (PERF-02).
    """
    clean_query = sanitize_and_validate_taluka_query(query)

    try:
        data = backend_service.get_taluka_detail(clean_query)
        return data
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested taluka not found.")
    except Exception:
        logger.exception("Error serving taluka detail for query=%s", clean_query)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while computing taluka insights.")

@app.get("/api/analytics/overview", response_model=OverviewResponse, tags=["Analytics"])
@app.get("/api/v1/state/summary", response_model=OverviewResponse, tags=["Analytics"])
async def get_statewide_overview():
    """
    Returns macro state-wide telemetry, risk tier distribution (Safe/Watch/Alert/Severe/Extreme),
    and top 5 drought hotspots across all 194 Maharashtra talukas.
    """
    return backend_service.get_statewide_overview()

@app.get("/api/districts", response_model=List[DistrictRollupItem], tags=["Analytics"])
async def get_all_districts():
    """
    Returns aggregated district-level statistics, taluka counts,
    and dominant risk tiers for all 36 Maharashtra districts.
    """
    return backend_service.get_districts_list()

@app.get("/api/compare", response_model=TalukaComparisonResponse, tags=["Analytics"])
async def compare_two_talukas(
    taluka1: str = Query(..., description="First taluka name, LGD code, or Marathi name"),
    taluka2: str = Query(..., description="Second taluka name, LGD code, or Marathi name")
):
    """
    Performs head-to-head agronomic comparison between two Maharashtra talukas,
    computing soil moisture, rainfall deficit, and dry spell differentials.
    """
    q1 = sanitize_and_validate_taluka_query(taluka1)
    q2 = sanitize_and_validate_taluka_query(taluka2)

    try:
        return backend_service.compare_talukas(q1, q2)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="One or more requested talukas were not found.")
    except Exception:
        logger.exception("Error comparing talukas q1=%s q2=%s", q1, q2)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while comparing talukas.")

@app.get("/api/map/geojson", tags=["GIS"])
async def get_map_geojson():
    """
    Returns Maharashtra taluka boundaries with live pre-computed
    risk colors for instant high-speed Leaflet choropleth rendering.
    """
    return backend_service.get_annotated_geojson()

@app.get("/api/reservoirs", response_model=List[ReservoirItem], tags=["Telemetry"])
async def get_major_reservoirs():
    """Returns live storage percentages and status for all 12 major Maharashtra dams."""
    return backend_service.get_reservoirs_list()

ALLOWED_AUDIO_LANGS = {"mr", "en"}

@app.get("/api/audio/advisory/{query:path}")
async def get_taluka_audio_advisory(query: str, lang: str = "mr"):
    """
    Returns natural high-quality Marathi or Indian English neural MP3 audio
    for the specified taluka's crop advisory.
    """
    if lang not in ALLOWED_AUDIO_LANGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid language parameter. Allowed: 'mr', 'en'."
        )
    clean_query = sanitize_and_validate_taluka_query(query)

    try:
        data = backend_service.get_taluka_detail(clean_query)
        audio_path = await tts_service.generate_advisory_audio(data, lang=lang)
        if not os.path.exists(audio_path):
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Audio file not found")
        return FileResponse(
            audio_path,
            media_type="audio/mpeg",
            filename=os.path.basename(audio_path),
            content_disposition_type="inline",
            headers={"Cache-Control": "public, max-age=86400"}
        )
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested taluka not found.")
    except Exception:
        logger.exception("Error generating advisory audio for query=%s lang=%s", clean_query, lang)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while generating audio advisory.")


# -------------------------------------------------------------------------
# PHASE 4 & 5 MULTI-TIER CACHING & INFERENCE ENDPOINTS
# -------------------------------------------------------------------------

@app.get("/api/v1/talukas", response_model=List[TalukaSummaryItem], tags=["Talukas"])
async def get_all_talukas_v1():
    """Version 1 alias returning metadata for all 194 monitored rainfed talukas."""
    return backend_service.get_talukas_list()

@app.get("/api/v1/taluka/{query:path}/risk", response_model=TalukaRiskResponse, tags=["Talukas"])
@app.get("/api/risk/{query:path}", response_model=TalukaRiskResponse, tags=["Talukas"])
async def get_taluka_risk_latest(query: str, as_of_date: Optional[str] = Query(None, description="Optional baseline date YYYY-MM-DD")):
    """
    Tier 2 In-Memory TTLCache backed endpoint.
    Returns latest taluka risk snapshot, TreeSHAP drivers, and bilingual advisory in < 2ms.
    """
    clean_query = sanitize_and_validate_taluka_query(query)
    try:
        return backend_service.get_taluka_risk_v1(clean_query, as_of_date=as_of_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested taluka not found.")
    except Exception:
        logger.exception("Error resolving risk for query=%s as_of_date=%s", clean_query, as_of_date)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while resolving taluka risk.")

@app.get("/api/v1/taluka/{query:path}/explain", response_model=TalukaExplainResponse, tags=["Explainability"])
@app.get("/api/explain/{query:path}", response_model=TalukaExplainResponse, tags=["Explainability"])
async def explain_taluka_risk(query: str, as_of_date: Optional[str] = Query(None, description="Optional baseline date YYYY-MM-DD")):
    """
    Phase 6 TreeSHAP Explainable AI Endpoint.
    Computes local Shapley feature attribution, extracting top 3 drought escalators,
    top mitigating buffers, and natural-language Marathi & English farmer narratives.
    Backed by Tier 2 TTLCache (< 2ms on repeat queries).
    """
    clean_query = sanitize_and_validate_taluka_query(query)
    try:
        return await run_in_threadpool(backend_service.explain_taluka_v1, clean_query, as_of_date=as_of_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested taluka not found.")
    except Exception:
        logger.exception("Error generating TreeSHAP explanation for query=%s as_of_date=%s", clean_query, as_of_date)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while generating explanation.")

@app.get("/api/v1/taluka/{query:path}/adjacent", tags=["Spatial"])
@app.get("/api/adjacent/{query:path}", tags=["Spatial"])
async def get_taluka_adjacent(query: str, max_neighbors: int = Query(6, ge=1, le=12)):
    """
    Returns topologically adjacent neighboring talukas and regional contagion status.
    Uses pre-computed spatial adjacency topology graph.
    """
    clean_query = sanitize_and_validate_taluka_query(query)
    try:
        return backend_service.get_adjacent_talukas(clean_query, max_neighbors=max_neighbors)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested taluka not found.")
    except Exception:
        logger.exception("Error resolving adjacent talukas for query=%s", clean_query)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while resolving adjacent talukas.")

@app.get("/api/v1/forecasts/daily", tags=["Forecasting"])
async def get_daily_master_forecasts():
    """Returns the consolidated 194-taluka daily weather and climate forecast master document."""
    if backend_service._daily_forecasts_doc:
        return backend_service._daily_forecasts_doc
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Daily forecasts master snapshot not found.")

@app.get("/api/v1/taluka/{query:path}/forecast", response_model=TalukaForecastResponse, tags=["Forecasting"])
@app.get("/api/forecast/{query:path}", response_model=TalukaForecastResponse, tags=["Forecasting"])
async def get_taluka_weather_and_climate_forecast(query: str):
    """
    Returns 100% verified 7-day live numerical weather forecast (ECMWF/Open-Meteo) 
    and Mode 2 AI GBDT 30-day drought/moisture outlook tailored specifically 
    for the selected Maharashtra taluka's coordinates.
    """
    clean_query = sanitize_and_validate_taluka_query(query)
    try:
        return await run_in_threadpool(backend_service.get_taluka_forecast, clean_query)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Requested taluka not found.")
    except Exception:
        logger.exception("Error generating forecast for query=%s", clean_query)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error while generating forecast.")

@app.get("/api/v1/cache/stats", response_model=CacheStatsResponse, tags=["Observability"])
async def get_cache_telemetry():
    """Returns real-time in-memory TTLCache performance stats, hit ratio, and Tier 3 DB metrics."""
    return cache_manager.stats()

ADMIN_RATE_LIMIT_PER_MINUTE = 10
ADMIN_REQUEST_TIMESTAMPS: cachetools.TTLCache = cachetools.TTLCache(maxsize=1000, ttl=60.0)

@app.post("/api/v1/cache/clear", tags=["Observability"])
async def clear_cache_manually(request: Request, x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key")):
    """Manual in-memory cache purge hook. Protected by ADMIN_API_KEY, audit logging, and dedicated rate limiting."""
    client_ip = get_client_ip(request)
    now = time.time()
    expected_key = os.getenv("ADMIN_API_KEY", "")
    is_prod = os.getenv("ENVIRONMENT") == "production"
    is_test_client = client_ip == "testclient" and not is_prod

    # 1. Dedicated Admin Rate Limiting (10 req/min to prevent cache thrashing DoS)
    if not is_test_client:
        timestamps = [t for t in ADMIN_REQUEST_TIMESTAMPS.get(client_ip, []) if now - t < 60.0]
        if len(timestamps) >= ADMIN_RATE_LIMIT_PER_MINUTE:
            logger.warning("[SECURITY] Admin rate limit exceeded for cache clear from IP: %s", client_ip)
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={
                    "error": "Too Many Requests",
                    "detail": "Admin rate limit exceeded. Please wait a moment.",
                    "timestamp": now
                },
                headers={"Retry-After": "60"}
            )
        timestamps.append(now)
        ADMIN_REQUEST_TIMESTAMPS[client_ip] = timestamps

    # 2. Authentication & Authorization Check
    if expected_key:
        if not x_admin_key or not secrets.compare_digest(x_admin_key, expected_key):
            logger.warning("[AUDIT] Failed admin cache clear attempt with invalid key from IP: %s", client_ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized: Valid administrative key required in X-Admin-Key header."
            )
    elif is_prod or (client_ip not in ("127.0.0.1", "::1", "testclient")):
        logger.warning("[AUDIT] Rejected unauthenticated admin cache clear attempt from non-local IP: %s", client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: ADMIN_API_KEY must be configured for administrative operations."
        )

    # 3. Execution & Audit Logging
    logger.info("[AUDIT] Cache clear authorized and executed by client IP: %s", client_ip)
    cache_manager.clear()
    logger.info("[AUDIT] Tier 2 RAM TTLCache successfully purged.")
    return {"status": "success", "message": "In-memory Tier 2 TTLCache cleared."}


# -------------------------------------------------------------------------
# STATIC FRONTEND MOUNTING
# -------------------------------------------------------------------------
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
if os.path.exists(FRONTEND_DIR):
    # Mount subdirectories if they exist
    for sub in ["css", "js", "assets", "public"]:
        sub_path = os.path.join(FRONTEND_DIR, sub)
        if os.path.exists(sub_path):
            app.mount(f"/{sub}", StaticFiles(directory=sub_path), name=sub)

    # Serve index.html at root "/"
    @app.get("/")
    async def serve_index():
        index_file = os.path.join(FRONTEND_DIR, "index.html")
        if os.path.exists(index_file):
            return FileResponse(
                index_file,
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0"
                }
            )
        return {"message": "MahaRainRisk API operational. Frontend under active construction."}

# Register MCPGatewayMiddleware AFTER all other middlewares (including @app.middleware("http"))
# so Starlette executes it FIRST — completely bypassing BaseHTTPMiddleware, CORSMiddleware, and GZipMiddleware.
app.add_middleware(MCPGatewayMiddleware)

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    host = os.getenv("HOST", "0.0.0.0")
    logging.basicConfig(level=logging.INFO)
    logger.info("Starting MahaRainRisk Backend Server on http://%s:%d", host, port)
    uvicorn.run("backend.main:app", host=host, port=port, reload=False)
