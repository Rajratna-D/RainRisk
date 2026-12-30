# -*- coding: utf-8 -*-
"""
MahaRainRisk: Hardened Production Model Context Protocol (MCP) Server (mcp==2.3.0)
- OS-level stdio isolation (fd 1 -> fd 2) in --transport stdio mode before heavy imports
- Thread-safe LazyServiceManager with double-checked locking
- Async tool handlers offloading CPU work via anyio.to_thread.run_sync + per-loop CapacityLimiter
- ServerMiddleware intercepting tools/call for zero-leak error sanitization + stderr JSON audit logs
- Standardized read-only ToolAnnotations on all 8 tools + 2 static resources
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
import weakref
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, TextIO, Tuple, Union

# Ensure base project path is in sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


# =========================================================================
# SAFEGUARD 1: Early OS-level stdio isolation (BEFORE any heavy import)
# =========================================================================
def _parse_cli_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MahaRainRisk Production MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="MCP transport protocol: 'stdio' (default for Claude Desktop/Cursor) or 'sse' (HTTP remote)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_HOST", "0.0.0.0"),
        help="Host for SSE transport (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", 8001)),
        help="Port for SSE transport (default: 8001)",
    )
    return parser.parse_args(argv)


def _isolate_stdio_streams() -> TextIO:
    """
    Diverts OS fd 1 (stdout) -> fd 2 (stderr) so neither Python print() nor native
    C/OpenMP/BLAS/LLVM noise can corrupt JSON-RPC framing on stdout.
    Returns a dedicated UTF-8 line-buffered stream bound to the original stdout fd.
    """
    os.environ.setdefault("MCP_STDIO_MODE", "1")
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        sys.stderr.flush()
    except Exception:
        pass

    proto_fd = os.dup(1)
    os.dup2(2, 1)
    try:
        sys.stdout = sys.stderr
    except Exception:
        pass

    if sys.platform.startswith("win"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    return os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1, newline="\n", closefd=True)


_STDIO_PROTO_STREAM: Optional[TextIO] = None
_CLI_ARGS: Optional[argparse.Namespace] = None

if __name__ == "__main__":
    _CLI_ARGS = _parse_cli_args()
    if _CLI_ARGS.transport == "stdio":
        _STDIO_PROTO_STREAM = _isolate_stdio_streams()
elif sys.platform.startswith("win"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# Force all internal loggers to stderr (NEVER stdout!)
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s [%(name)s]: %(message)s",
)
logger = logging.getLogger("MahaRainRisk-MCP")

import anyio
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import AliasChoices, Field, ValidationError

# Backward-compatible re-exports from unified location resolver
from backend.location_resolver import (  # noqa: F401
    CANONICAL_TALUKA_ALIASES,
    InvalidLocationQueryError,
    LocationNotFoundError,
    normalize_taluka_query,
)


# =========================================================================
# SAFEGUARD 2: Audit Log & Zero-Leak Error Sanitization Middleware
# =========================================================================
_AUDIT_LOCK = threading.Lock()
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _emit_audit_log(
    *,
    request_id: str,
    tool: str,
    args_sha256: str,
    status: str,
    error_code: Optional[str],
    latency_ms: float,
) -> None:
    """Emits exactly one structured JSON audit log line to stderr."""
    record = {
        "event": "mcp_tool_call",
        "request_id": request_id,
        "tool": tool,
        "args_sha256": args_sha256,
        "status": status,
        "error_code": error_code,
        "latency_ms": round(latency_ms, 2),
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with _AUDIT_LOCK:
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except Exception:
            pass


def _build_error_payload(
    code: str,
    message: str,
    *,
    suggestions: Optional[List[Dict[str, Any]]] = None,
    retry_allowed: bool = False,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "status": "ERROR",
        "error": {
            "code": code,
            "message": message,
            "suggestions": list(suggestions) if suggestions else [],
            "retry_allowed": bool(retry_allowed),
            "request_id": request_id or uuid.uuid4().hex[:12],
        },
    }


def _build_error_result(
    code: str,
    message: str,
    *,
    suggestions: Optional[List[Dict[str, Any]]] = None,
    retry_allowed: bool = False,
    request_id: Optional[str] = None,
) -> CallToolResult:
    payload = _build_error_payload(
        code=code,
        message=message,
        suggestions=suggestions,
        retry_allowed=retry_allowed,
        request_id=request_id,
    )
    return CallToolResult(
        is_error=True,
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
    )


def _try_parse_sanitized_error(result: Any) -> Optional[Tuple[Dict[str, Any], bool]]:
    """
    Checks whether a tool result (CallToolResult OR serialized wire dict from ServerRunner._inner)
    is an error result, returning (parsed_envelope, is_already_sanitized) or None if not an error.
    """
    text: Optional[str] = None
    if isinstance(result, CallToolResult):
        if not result.is_error:
            return None
        if result.content:
            raw = getattr(result.content[0], "text", None)
            text = raw if isinstance(raw, str) else None
    elif isinstance(result, dict):
        if not (result.get("isError") or result.get("is_error")):
            return None
        content = result.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict) and isinstance(first.get("text"), str):
                text = first["text"]
            elif hasattr(first, "text") and isinstance(first.text, str):
                text = first.text
    else:
        return None

    if text is None:
        return {"raw_text": ""}, False

    try:
        parsed = json.loads(text)
    except Exception:
        return {"raw_text": text}, False

    if (
        isinstance(parsed, dict)
        and parsed.get("status") == "ERROR"
        and isinstance(parsed.get("error"), dict)
        and isinstance(parsed["error"].get("code"), str)
        and isinstance(parsed["error"].get("message"), str)
    ):
        return parsed, True
    return {"raw_text": text}, False


def _classify_raw_error_text(text: str) -> Tuple[str, str, bool]:
    lower = text.lower()
    if "validation error" in lower or "field required" in lower or "input should be" in lower:
        return (
            "INVALID_ARGUMENT",
            "Invalid tool arguments. Verify parameter types, allowed values, and bounds.",
            False,
        )
    if "unknown tool" in lower:
        return (
            "NOT_FOUND",
            "Requested tool does not exist on this server.",
            False,
        )
    return (
        "INTERNAL_ERROR",
        "An internal error occurred while executing the tool.",
        False,
    )


def _extract_tool_call_meta(params: Any) -> Tuple[str, Dict[str, Any]]:
    if params is None:
        return "unknown", {}
    if isinstance(params, dict):
        name = str(params.get("name") or "unknown")
        args = params.get("arguments")
        return name, args if isinstance(args, dict) else {}
    name = str(getattr(params, "name", None) or "unknown")
    args = getattr(params, "arguments", None)
    return name, args if isinstance(args, dict) else {}


def _hash_args(args: Dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditAndSanitizeMiddleware:
    """
    mcp==2.3.0 ServerMiddleware intercepting tools/call:
    - Sanitizes Pydantic ValidationError, ToolError, and unexpected exceptions into
      CallToolResult(is_error=True, ...) with zero raw str(e) leakage.
    - Emits one structured JSON audit line to stderr per tool call.
    """

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: Any,
    ) -> Any:
        if getattr(ctx, "method", None) != "tools/call":
            return await call_next(ctx)

        tool_name, raw_args = _extract_tool_call_meta(getattr(ctx, "params", None))
        args_sha256 = _hash_args(raw_args)
        ctx_req_id = getattr(ctx, "request_id", None)
        request_id = str(ctx_req_id) if ctx_req_id is not None else uuid.uuid4().hex[:12]
        t0 = time.perf_counter()

        try:
            result = await call_next(ctx)
        except ValidationError:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            _emit_audit_log(
                request_id=request_id,
                tool=tool_name,
                args_sha256=args_sha256,
                status="ERROR",
                error_code="INVALID_ARGUMENT",
                latency_ms=latency_ms,
            )
            return _build_error_result(
                "INVALID_ARGUMENT",
                "Invalid tool arguments. Verify parameter types, allowed values, and bounds.",
                retry_allowed=False,
                request_id=request_id,
            )
        except ToolError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            if isinstance(exc.__cause__, ValidationError):
                code, msg, retry = (
                    "INVALID_ARGUMENT",
                    "Invalid tool arguments. Verify parameter types, allowed values, and bounds.",
                    False,
                )
            else:
                code, msg, retry = _classify_raw_error_text(str(exc))
            _emit_audit_log(
                request_id=request_id,
                tool=tool_name,
                args_sha256=args_sha256,
                status="ERROR",
                error_code=code,
                latency_ms=latency_ms,
            )
            return _build_error_result(code, msg, retry_allowed=retry, request_id=request_id)
        except MCPError:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            _emit_audit_log(
                request_id=request_id,
                tool=tool_name,
                args_sha256=args_sha256,
                status="ERROR",
                error_code="PROTOCOL_ERROR",
                latency_ms=latency_ms,
            )
            return _build_error_result(
                "PROTOCOL_ERROR",
                "Malformed tool invocation request.",
                retry_allowed=False,
                request_id=request_id,
            )
        except Exception:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            logger.exception("Unhandled error in MCP tool middleware for tool=%s req=%s", tool_name, request_id)
            _emit_audit_log(
                request_id=request_id,
                tool=tool_name,
                args_sha256=args_sha256,
                status="ERROR",
                error_code="INTERNAL_ERROR",
                latency_ms=latency_ms,
            )
            return _build_error_result(
                "INTERNAL_ERROR",
                "An internal error occurred while executing the tool.",
                retry_allowed=False,
                request_id=request_id,
            )

        latency_ms = (time.perf_counter() - t0) * 1000.0

        err_info = _try_parse_sanitized_error(result)
        if err_info is not None:
            parsed, already_sanitized = err_info
            if already_sanitized:
                err_obj = parsed["error"]
                if not err_obj.get("request_id"):
                    err_obj["request_id"] = request_id
                    result = CallToolResult(
                        is_error=True,
                        content=[TextContent(type="text", text=json.dumps(parsed, ensure_ascii=False))],
                    )
                _emit_audit_log(
                    request_id=str(err_obj["request_id"]),
                    tool=tool_name,
                    args_sha256=args_sha256,
                    status="ERROR",
                    error_code=str(err_obj["code"]),
                    latency_ms=latency_ms,
                )
                return result

            # Raw error text from MCPServer._handle_call_tool (e.g. Pydantic ValidationError or unknown tool)
            raw_text = str(parsed.get("raw_text") or "")
            code, msg, retry = _classify_raw_error_text(raw_text)
            _emit_audit_log(
                request_id=request_id,
                tool=tool_name,
                args_sha256=args_sha256,
                status="ERROR",
                error_code=code,
                latency_ms=latency_ms,
            )
            return _build_error_result(code, msg, retry_allowed=retry, request_id=request_id)

        _emit_audit_log(
            request_id=request_id,
            tool=tool_name,
            args_sha256=args_sha256,
            status="SUCCESS",
            error_code=None,
            latency_ms=latency_ms,
        )
        return result


# =========================================================================
# SAFEGUARD 3: Thread-safe Lazy Singleton Service Manager
# =========================================================================
class LazyServiceManager:
    _service = None
    _lock = threading.Lock()

    @classmethod
    def get_service(cls):
        """Loads heavy backend service and ML models once using double-checked locking."""
        if cls._service is None:
            with cls._lock:
                if cls._service is None:
                    logger.info("Lazy-loading MahaRainRisk BackendDataService and TreeSHAP...")
                    from backend.services import backend_service

                    cls._service = backend_service
                    logger.info("BackendDataService initialized successfully.")
        return cls._service


# =========================================================================
# SAFEGUARD 4: Lazily-initialized per-event-loop anyio.CapacityLimiter
# =========================================================================
_LIMITER_LOCK = threading.Lock()
_LOOP_LIMITERS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]]" = (
    weakref.WeakKeyDictionary()
)


def _get_limiters() -> Tuple[anyio.CapacityLimiter, anyio.CapacityLimiter]:
    """Returns (general_limiter, xai_limiter) bound lazily to the current running loop."""
    loop = asyncio.get_running_loop()
    with _LIMITER_LOCK:
        pair = _LOOP_LIMITERS.get(loop)
        if pair is None:
            try:
                max_conc = max(1, int(os.getenv("MCP_MAX_CONCURRENCY", "2")))
            except ValueError:
                max_conc = 2
            pair = (anyio.CapacityLimiter(max_conc), anyio.CapacityLimiter(1))
            _LOOP_LIMITERS[loop] = pair
        return pair


async def _run_in_thread(fn: Any, *args: Any, xai: bool = False) -> Any:
    general_limiter, xai_limiter = _get_limiters()
    async with general_limiter:
        if xai:
            async with xai_limiter:
                return await anyio.to_thread.run_sync(fn, *args)
        return await anyio.to_thread.run_sync(fn, *args)


# =========================================================================
# Shared Helpers: Meta Builder & Domain Exception Mapping
# =========================================================================
def _get_model_digest_short() -> str:
    try:
        from ml.predict import get_model_hashes

        diag_hash = get_model_hashes().get("diagnostic", "")
        return diag_hash[:12] if diag_hash else "unknown"
    except Exception:
        return "unknown"


def _build_meta(
    service: Any,
    *,
    data_as_of: Optional[str] = None,
    is_latest_calibrated: Optional[bool] = None,
    model_digest_short: Optional[str] = None,
    degraded: bool = False,
    cache: Optional[str] = None,
) -> Dict[str, Any]:
    latest_period = getattr(service, "latest_period", None)
    as_of = data_as_of or latest_period or ""
    if is_latest_calibrated is None:
        is_latest_calibrated = bool(latest_period and as_of == latest_period)
    source_mode = getattr(service, "source_mode", "calibrated_panel")
    meta: Dict[str, Any] = {
        "data_as_of": as_of,
        "source_mode": source_mode,
        "is_latest_calibrated": bool(is_latest_calibrated),
        "model_digest_short": model_digest_short or _get_model_digest_short(),
        "degraded": bool(degraded),
    }
    if cache is not None:
        meta["cache"] = cache
    return meta


def _map_domain_exception(exc: Exception, *, tool_name: str, request_id: Optional[str] = None) -> CallToolResult:
    """Translates typed domain exceptions into zero-leak CallToolResult(is_error=True)."""
    from ml.predict import UnsupportedPeriodError

    try:
        from backend.services import RateLimitExceededError
    except Exception:
        RateLimitExceededError = None  # type: ignore[assignment,misc]

    if isinstance(exc, InvalidLocationQueryError):
        return _build_error_result(
            "INVALID_ARGUMENT",
            "Invalid location query format. Provide a valid Maharashtra taluka or district name in English or Marathi.",
            retry_allowed=False,
            request_id=request_id,
        )
    if isinstance(exc, LocationNotFoundError):
        suggestions = getattr(exc, "suggestions", None) or []
        return _build_error_result(
            "NOT_FOUND",
            "Requested location was not found in MahaRainRisk records. Check suggestions for valid spellings.",
            suggestions=suggestions,
            retry_allowed=False,
            request_id=request_id,
        )
    if isinstance(exc, UnsupportedPeriodError):
        return _build_error_result(
            "UNSUPPORTED_PERIOD",
            "Requested year/month period is not available in the calibrated dataset.",
            retry_allowed=False,
            request_id=request_id,
        )
    if RateLimitExceededError is not None and isinstance(exc, RateLimitExceededError):
        return _build_error_result(
            "RATE_LIMITED",
            "Uncached explainability compute budget temporarily exhausted. Please retry shortly.",
            retry_allowed=True,
            request_id=request_id,
        )
    if isinstance(exc, ValueError):
        return _build_error_result(
            "INVALID_ARGUMENT",
            "Invalid input parameter provided.",
            retry_allowed=False,
            request_id=request_id,
        )

    logger.exception("Unexpected failure in MCP tool '%s'", tool_name)
    return _build_error_result(
        "INTERNAL_ERROR",
        "An internal error occurred while executing the tool.",
        retry_allowed=False,
        request_id=request_id,
    )


def _trim_taluka_for_compare(detail: Dict[str, Any]) -> Dict[str, Any]:
    """Removes verbose chart_history arrays while preserving core risk & 4 farmer gauges."""
    meta = detail["meta"]
    diag = detail["live_diagnosis"]
    fc = detail["30_day_forecast"]
    cards = detail["farmer_cards"]
    return {
        "taluka_lgd_code": meta.get("taluka_lgd_code"),
        "taluka_name": meta.get("taluka", ""),
        "taluka_name_mr": meta.get("taluka_mr", ""),
        "district_name": meta.get("district", ""),
        "district_name_mr": meta.get("district_mr", ""),
        "live_diagnosis": {
            "category_code": diag["category_code"],
            "risk_tier": diag["label_en"],
            "risk_label_mr": diag["label_mr"],
            "confidence_pct": round(float(diag.get("confidence_pct", 0.0)), 1),
            "drought_probability": (
                round(float(diag["drought_probability"]), 4)
                if diag.get("drought_probability") is not None
                else None
            ),
        },
        "early_warning_30day": {
            "forecast_code": fc["category_code"],
            "forecast_tier": fc["label_en"],
            "forecast_label_mr": fc["label_mr"],
            "trend": fc.get("trend_en"),
        },
        "telemetry_gauges": {
            "rainfall_3month_mm": round(float(cards["rainfall_deficit"]["value_mm"]), 1),
            "rainfall_status_en": cards["rainfall_deficit"]["status_en"],
            "soil_moisture_pct": cards["soil_moisture"]["value_pct"],
            "soil_status_en": cards["soil_moisture"]["status_en"],
            "dam_storage_pct": cards["dam_storage"]["value_pct"],
            "dam_name": cards["dam_storage"].get("dam_name", ""),
            "dry_spell_days": cards["dry_gap"]["value_days"],
            "dry_status_en": cards["dry_gap"]["status_en"],
        },
    }


def _validate_iso_date(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    clean = value.strip()
    if not _ISO_DATE_RE.match(clean):
        raise ValueError("as_of_date must match YYYY-MM-DD")
    datetime.strptime(clean, "%Y-%m-%d")
    return clean


# =========================================================================
# MCP 2.3.0 Server Instance (Tool-First Instructions + Middleware)
# =========================================================================
mcp = MCPServer(
    "MahaRainRisk Drought Intelligence Engine",
    instructions=(
        "You are connected to MahaRainRisk — a public, read-only drought early-warning system "
        "covering 194 rainfed talukas and 36 districts in Maharashtra, India.\n\n"
        "Tool selection guide (all tools are read-only, idempotent, and need no authentication):\n"
        "1. Specific taluka drought risk or historical period -> get_taluka_risk(taluka, year?, month?)\n"
        "2. Why a taluka is at risk (TreeSHAP feature drivers & narrative) -> explain_drought_prediction(taluka, as_of_date?)\n"
        "3. Crop-specific farming advice (EN/MR, anchored to 4 SAUs) -> get_bilingual_advisory(taluka, language?)\n"
        "4. Statewide overview & top 5 hotspots -> get_state_drought_summary()\n"
        "5. Neighboring talukas & regional drought corridor -> get_adjacent_talukas(taluka, max_neighbors?)\n"
        "6. District-level rollup & most vulnerable taluka -> get_district_summary(district)\n"
        "7. Side-by-side comparison of two talukas -> compare_talukas(taluka_a, taluka_b)\n"
        "8. Major dam/reservoir live storage snapshot -> list_reservoirs(district?)\n\n"
        "Handling names & errors:\n"
        "- English and Marathi Devanagari names are supported.\n"
        "- If a tool returns NOT_FOUND, inspect error.suggestions and retry with an exact suggested name.\n"
        "- District vs taluka names can differ (e.g. district 'Chhatrapati Sambhajinagar' / 'Dharashiv' / "
        "'Ahmednagar' vs taluka 'Aurangabad' / 'Osmanabad' / 'Nagar').\n"
        "- NEVER invent taluka names, dam names, coordinates, or historical statistics."
    ),
    middleware=[AuditAndSanitizeMiddleware()],
)


# =========================================================================
# MCP TOOL 1: Taluka Drought Status & Dual-Mode Telemetry
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_taluka_risk(
    taluka: str = Field(
        ...,
        validation_alias=AliasChoices("taluka", "taluka_name", "query", "location", "name"),
        description="Official Maharashtra Taluka name in English or Marathi (e.g., 'Paithan', 'Baramati', 'पैठण').",
    ),
    year: Optional[int] = Field(
        default=None,
        ge=2020,
        le=2026,
        description="Assessment year (2020-2026). Must be provided together with month; defaults to latest calibrated period.",
    ),
    month: Optional[int] = Field(
        default=None,
        ge=1,
        le=12,
        description="Assessment month (1-12). Must be provided together with year; defaults to latest calibrated period.",
    ),
) -> Dict[str, Any]:
    """
    Evaluates current (or exact historical) and 30-day forecast drought conditions for any Maharashtra taluka.
    Returns physical telemetry (SPI-3, 3-month rainfall, root-zone soil moisture %, dam storage %, dry spell days),
    dual-mode ML classifications (Diagnostic & Forecaster), and compact freshness metadata.
    """
    if (year is None) != (month is None):
        return _build_error_result(
            "INVALID_ARGUMENT",
            "Both 'year' and 'month' must be provided together, or both omitted for the latest calibrated period.",
            retry_allowed=False,
        )

    def _work() -> Dict[str, Any]:
        resolved_name = normalize_taluka_query(taluka)
        service = LazyServiceManager.get_service()
        is_hist = year is not None and month is not None
        detail = service.get_taluka_detail(
            resolved_name,
            year=year,
            month=month,
            allow_fallback=not is_hist,
        )
        meta = detail["meta"]
        diag = detail["live_diagnosis"]
        fc = detail["30_day_forecast"]
        cards = detail["farmer_cards"]

        code = int(meta["taluka_lgd_code"]) if meta.get("taluka_lgd_code") is not None else service.resolve_taluka_code(resolved_name)
        eval_period = str(meta.get("data_as_of") or (f"{year}-{month:02d}" if is_hist else service.latest_period))
        is_latest = bool(meta.get("is_latest_calibrated", eval_period == service.latest_period))

        # Pull exact SPI-3 from meta (historical-safe) or from matching row in master_df
        spi3_val: Optional[float] = None
        if meta.get("spi_3") is not None:
            spi3_val = float(meta["spi_3"])
        elif is_hist and hasattr(service, "master_df"):
            match = service.master_df[
                (service.master_df["taluka_lgd_code"] == code)
                & (service.master_df["year"] == year)
                & (service.master_df["month"] == month)
            ]
            if not match.empty:
                spi3_val = float(match.iloc[0].get("spi_3", 0.0))
        else:
            row = service.resolve_taluka_row(resolved_name)
            spi3_val = float(row.get("spi_3", 0.0))

        # Real model drought probability & trend (no hardcoded fake constants)
        raw_prob = diag.get("drought_probability")
        if raw_prob is None:
            raw_prob = diag.get("risk_score")
        drought_prob = round(float(raw_prob), 4) if raw_prob is not None else None

        trend_en = fc.get("trend_en")
        if not trend_en:
            fc_code = int(fc["category_code"])
            d_code = int(diag["category_code"])
            trend_en = "Worsening" if fc_code > d_code else ("Improving" if fc_code < d_code else "Stable")

        return {
            "status": "SUCCESS",
            "taluka_lgd_code": code,
            "taluka_name": meta["taluka"],
            "taluka_name_mr": meta.get("taluka_mr", ""),
            "district_name": meta["district"],
            "district_name_mr": meta.get("district_mr", ""),
            "evaluated_period": eval_period,
            "is_latest_calibrated": is_latest,
            "live_diagnosis": {
                "category_code": diag["category_code"],
                "risk_tier": diag["label_en"],
                "risk_label_mr": diag["label_mr"],
                "confidence_pct": round(float(diag.get("confidence_pct", 0.0)), 1),
                "drought_probability": drought_prob,
            },
            "early_warning_30day": {
                "forecast_code": fc["category_code"],
                "forecast_tier": fc["label_en"],
                "forecast_label_mr": fc["label_mr"],
                "trend": trend_en,
            },
            "telemetry_gauges": {
                "spi_3": round(float(spi3_val if spi3_val is not None else 0.0), 2),
                "rainfall_3month_mm": round(float(cards["rainfall_deficit"]["value_mm"]), 1),
                "rainfall_status_en": cards["rainfall_deficit"]["status_en"],
                "rainfall_status_mr": cards["rainfall_deficit"]["status_mr"],
                "soil_moisture_pct": cards["soil_moisture"]["value_pct"],
                "soil_status_en": cards["soil_moisture"]["status_en"],
                "soil_status_mr": cards["soil_moisture"]["status_mr"],
                "dam_storage_pct": cards["dam_storage"]["value_pct"],
                "dam_name": cards["dam_storage"].get("dam_name", ""),
                "dam_name_mr": cards["dam_storage"].get("dam_name_mr", ""),
                "dry_spell_days": cards["dry_gap"]["value_days"],
                "dry_status_en": cards["dry_gap"]["status_en"],
                "dry_status_mr": cards["dry_gap"]["status_mr"],
            },
            "meta": _build_meta(
                service,
                data_as_of=eval_period,
                is_latest_calibrated=is_latest,
                model_digest_short=meta.get("model_digest_short"),
            ),
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="get_taluka_risk")


# =========================================================================
# MCP TOOL 2: TreeSHAP Explainable AI (XAI) Attribution & Narratives
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def explain_drought_prediction(
    taluka: str = Field(
        ...,
        validation_alias=AliasChoices("taluka", "taluka_name", "query", "location", "name"),
        description="Official Maharashtra Taluka name in English or Marathi (e.g., 'Paithan', 'Baramati', 'पैठण').",
    ),
    as_of_date: Optional[str] = Field(
        default=None,
        description="Assessment date in strict YYYY-MM-DD format. Defaults to latest calibrated date.",
    ),
) -> Dict[str, Any]:
    """
    Delivers exact TreeSHAP local feature attribution and bilingual farmer explanations.
    Identifies the top risk escalators, top mitigating buffer, cache status, and verified Marathi/English narratives.
    """
    try:
        validated_date = _validate_iso_date(as_of_date)
    except ValueError:
        return _build_error_result(
            "INVALID_ARGUMENT",
            "Parameter 'as_of_date' must be a valid calendar date in YYYY-MM-DD format.",
            retry_allowed=False,
        )

    def _work() -> Dict[str, Any]:
        resolved_name = normalize_taluka_query(taluka)
        service = LazyServiceManager.get_service()
        res, cache_status = service.explain_taluka_with_meta(resolved_name, validated_date)

        pred = res.get("predicted_tier", {})
        pred_code = pred.get("code", 0) if isinstance(pred, dict) else int(pred)
        pred_label = pred.get("label_en", "Safe") if isinstance(pred, dict) else str(pred)

        escalators = [
            {
                "feature_name": esc.get("feature_key", ""),
                "human_label": esc.get("name_en", ""),
                "human_label_mr": esc.get("name_mr", ""),
                "icon": esc.get("icon", "⚠️"),
                "observed_value": esc.get("raw_value", 0.0),
                "unit": esc.get("unit", ""),
                "shap_importance_pct": esc.get("impact_pct", 0.0),
                "direction": "ESCALATING_RISK",
            }
            for esc in res.get("top_risk_escalators", [])
        ]

        top_buf = None
        raw_buffers = res.get("top_mitigating_buffers", [])
        if raw_buffers:
            b0 = raw_buffers[0]
            top_buf = {
                "feature_name": b0.get("feature_key", ""),
                "human_label": b0.get("name_en", ""),
                "human_label_mr": b0.get("name_mr", ""),
                "icon": b0.get("icon", "🛡️"),
                "observed_value": b0.get("raw_value", 0.0),
                "unit": b0.get("unit", ""),
                "shap_importance_pct": b0.get("impact_pct", 0.0),
                "direction": "MITIGATING_BUFFER",
            }

        return {
            "status": "SUCCESS",
            "taluka_lgd_code": res["taluka_lgd_code"],
            "taluka_name": res["taluka_name"],
            "taluka_name_mr": res["taluka_name_mr"],
            "district_name": res["district_name"],
            "as_of_date": res["as_of_date"],
            "predicted_category": pred_code,
            "predicted_label": pred_label,
            "confidence_pct": round(float(res.get("confidence_pct", 0.0)), 1),
            "top_risk_escalators": escalators,
            "top_mitigating_buffer": top_buf,
            "farmer_narrative": res.get("farmer_summary", {}),
            "meta": _build_meta(
                service,
                data_as_of=str(res.get("as_of_date") or service.latest_period),
                is_latest_calibrated=(validated_date is None),
                cache=cache_status,
            ),
        }

    try:
        return await _run_in_thread(_work, xai=True)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="explain_drought_prediction")


# =========================================================================
# MCP TOOL 3: Bilingual Agricultural University Advisory
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_bilingual_advisory(
    taluka: str = Field(
        ...,
        validation_alias=AliasChoices("taluka", "taluka_name", "query", "location", "name"),
        description="Official Maharashtra Taluka name in English or Marathi (e.g., 'Paithan', 'Baramati', 'पैठण').",
    ),
    language: Literal["en", "mr", "both"] = Field(
        default="both",
        description="Advisory language filter: 'en' for English, 'mr' for Marathi, or 'both'.",
    ),
) -> Dict[str, Any]:
    """
    Retrieves localized, crop-specific agronomic advisories anchored to Maharashtra's
    4 State Agricultural Universities: MPKV Rahuri, VNMKV Parbhani, PDKV Akola, or BSKKV Dapoli.
    """

    def _work() -> Dict[str, Any]:
        resolved_name = normalize_taluka_query(taluka)
        service = LazyServiceManager.get_service()
        detail = service.get_taluka_detail(resolved_name)
        meta = detail["meta"]
        adv = detail["advisory"]
        u_anchor = adv["university_anchor"]
        actions = adv["prescriptive_actions"]

        def _filter_lang(item: Any) -> Union[str, Dict[str, str]]:
            if isinstance(item, dict):
                if language == "en":
                    return str(item.get("en", ""))
                if language == "mr":
                    return str(item.get("mr", ""))
                return {"en": str(item.get("en", "")), "mr": str(item.get("mr", ""))}
            return str(item)

        university_payload: Dict[str, Any] = {
            "code": u_anchor.get("university_key", "MPKV Rahuri"),
            "full_name_en": u_anchor.get("university_name_en", ""),
            "full_name_mr": u_anchor.get("university_name_mr", ""),
            "regional_focus": u_anchor.get("regional_focus", ""),
        }
        primary_crops = u_anchor.get("primary_crops") or adv.get("primary_crops")
        if primary_crops:
            university_payload["primary_crops"] = primary_crops

        return {
            "status": "SUCCESS",
            "taluka_name": meta["taluka"],
            "district_name": meta["district"],
            "risk_tier": detail["live_diagnosis"]["label_en"],
            "university_anchor": university_payload,
            "prescriptive_actions": {
                "irrigation_strategy": _filter_lang(actions.get("irrigation_strategy", {})),
                "moisture_conservation": _filter_lang(actions.get("moisture_conservation", {})),
                "foliar_and_nutrients": _filter_lang(actions.get("foliar_and_nutrients", {})),
                "contingency_management": _filter_lang(actions.get("contingency_management", {})),
            },
            "meta": _build_meta(
                service,
                data_as_of=meta.get("data_as_of"),
                is_latest_calibrated=meta.get("is_latest_calibrated"),
                model_digest_short=meta.get("model_digest_short"),
            ),
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="get_bilingual_advisory")


# =========================================================================
# MCP TOOL 4: Statewide Drought Overview & Hotspot Monitoring
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_state_drought_summary() -> Dict[str, Any]:
    """
    Returns statewide macro climatological summary across all 194 monitored rainfed talukas in Maharashtra.
    Provides risk category distributions, statewide averages, and the top 5 critical drought hotspots.
    """

    def _work() -> Dict[str, Any]:
        service = LazyServiceManager.get_service()
        overview = service.get_statewide_overview()
        return {
            "status": "SUCCESS",
            "total_talukas_monitored": overview["total_talukas"],
            "total_districts": overview["total_districts"],
            "risk_distribution": overview["risk_distribution"],
            "state_averages": {
                "rainfall_deficit_pct": overview["state_avg_rainfall_deficit_pct"],
                "soil_moisture_pct": overview["state_avg_soil_moisture_pct"],
                "major_reservoir_storage_pct": overview["state_avg_dam_storage_pct"],
            },
            "top_5_drought_hotspots": overview["top_hotspots"],
            "policy_recommendation": (
                "Prioritize emergency protective irrigation scheduling from Jayakwadi, Ujjani, "
                "and Majalgaon reservoirs for hotspots exhibiting consecutive dry gaps > 15 days."
            ),
            "meta": _build_meta(service, data_as_of=service.latest_period, is_latest_calibrated=True),
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="get_state_drought_summary")


# =========================================================================
# MCP TOOL 5: Spatial Topology & Regional Contagion Analysis
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_adjacent_talukas(
    taluka: str = Field(
        ...,
        validation_alias=AliasChoices("taluka", "taluka_name", "query", "location", "name"),
        description="Target taluka name in English or Marathi (e.g., 'Paithan', 'Baramati', 'पैठण').",
    ),
    max_neighbors: int = Field(
        default=6,
        ge=1,
        le=12,
        description="Maximum number of topological neighbors to return (1-12, default: 6).",
    ),
) -> Dict[str, Any]:
    """
    Evaluates topological adjacency and spatial contagion corridors around any Maharashtra taluka.
    Returns verified geographic neighbors, risk tiers, root-zone soil moisture, and corridor stress.
    """

    def _work() -> Dict[str, Any]:
        resolved_name = normalize_taluka_query(taluka)
        service = LazyServiceManager.get_service()
        adj = service.get_adjacent_talukas(resolved_name, max_neighbors=max_neighbors)
        return {
            "status": "SUCCESS",
            **adj,
            "meta": _build_meta(service, data_as_of=service.latest_period, is_latest_calibrated=True),
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="get_adjacent_talukas")


# =========================================================================
# MCP TOOL 6: District Administrative Rollup & Vulnerability Assessment
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_district_summary(
    district: str = Field(
        ...,
        validation_alias=AliasChoices("district", "district_name", "query", "name"),
        description="Maharashtra District name in English or Marathi (e.g., 'Solapur', 'Pune', 'छत्रपती संभाजीनगर').",
    ),
) -> Dict[str, Any]:
    """
    Administrative aggregation of all monitored talukas within a specified Maharashtra district.
    Returns risk distribution, average soil moisture, assigned major reservoir storage %, and the most vulnerable taluka.
    """

    def _work() -> Dict[str, Any]:
        service = LazyServiceManager.get_service()
        dist_summary = service.get_district_summary(district)
        return {
            "status": "SUCCESS",
            **dist_summary,
            "meta": _build_meta(service, data_as_of=service.latest_period, is_latest_calibrated=True),
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="get_district_summary")


# =========================================================================
# MCP TOOL 7: Trimmed Head-to-Head Taluka Comparison (NEW)
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def compare_talukas(
    taluka_a: str = Field(
        ...,
        description="First Maharashtra taluka name in English or Marathi (e.g., 'Paithan').",
    ),
    taluka_b: str = Field(
        ...,
        description="Second Maharashtra taluka name in English or Marathi (e.g., 'Baramati').",
    ),
) -> Dict[str, Any]:
    """
    Performs a compact head-to-head drought comparison between two Maharashtra talukas.
    Returns risk tiers, the 4 farmer gauges, numeric deltas (taluka_a minus taluka_b),
    and the more vulnerable taluka without verbose 10-year chart arrays.
    """

    def _work() -> Dict[str, Any]:
        name_a = normalize_taluka_query(taluka_a)
        name_b = normalize_taluka_query(taluka_b)
        service = LazyServiceManager.get_service()
        raw = service.compare_talukas(name_a, name_b)
        return {
            "status": "SUCCESS",
            "taluka_a": _trim_taluka_for_compare(raw["taluka_1"]),
            "taluka_b": _trim_taluka_for_compare(raw["taluka_2"]),
            "analysis_delta": raw["analysis_delta"],
            "meta": _build_meta(service, data_as_of=service.latest_period, is_latest_calibrated=True),
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="compare_talukas")


# =========================================================================
# MCP TOOL 8: Major Reservoir / Dam Storage Snapshot (NEW)
# =========================================================================
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def list_reservoirs(
    district: Optional[str] = Field(
        default=None,
        description="Optional Maharashtra district name in English or Marathi to filter reservoirs.",
    ),
) -> Dict[str, Any]:
    """
    Returns the latest sorted storage snapshot for Maharashtra's 12 major monitored reservoirs/dams.
    Optionally filters by district using canonical EN/MR/historic alias resolution.
    """

    def _work() -> Dict[str, Any]:
        service = LazyServiceManager.get_service()
        reservoirs = service.get_reservoirs_list(district=district)
        obs_dates = sorted(
            str(r["date"])[:10] for r in reservoirs if r.get("date")
        )
        data_as_of = obs_dates[-1] if obs_dates else ""
        meta = _build_meta(
            service,
            data_as_of=data_as_of,
            is_latest_calibrated=False,
        )
        if obs_dates:
            meta["date_range"] = {"earliest": obs_dates[0], "latest": obs_dates[-1]}
        return {
            "status": "SUCCESS",
            "count": len(reservoirs),
            "district_filter": district.strip() if isinstance(district, str) and district.strip() else None,
            "reservoirs": reservoirs,
            "meta": meta,
        }

    try:
        return await _run_in_thread(_work)
    except Exception as exc:
        return _map_domain_exception(exc, tool_name="list_reservoirs")


# =========================================================================
# MCP RESOURCES (2 Static Read-Only Resources)
# =========================================================================
@mcp.resource(
    "maharainrisk://talukas",
    name="talukas_directory",
    title="Maharashtra 194 Talukas LGD Directory",
    description="Compact LGD directory JSON of all 194 monitored rainfed talukas (EN/MR, district, division, university).",
    mime_type="application/json",
)
async def resource_talukas_directory() -> str:
    def _work() -> str:
        service = LazyServiceManager.get_service()
        rows: List[Dict[str, Any]] = []
        for _, r in service.latest_df.sort_values(by=["district_name", "taluka_name"]).iterrows():
            rows.append(
                {
                    "taluka_lgd_code": int(r["taluka_lgd_code"]),
                    "taluka_name": str(r["taluka_name"]),
                    "taluka_name_mr": str(r.get("taluka_name_mr", "")),
                    "district_name": str(r["district_name"]),
                    "division_name": str(r.get("division_name", "")),
                    "university": str(r.get("university_affiliation", "MPKV Rahuri")),
                }
            )
        payload = {
            "count": len(rows),
            "latest_period": getattr(service, "latest_period", ""),
            "talukas": rows,
        }
        return json.dumps(payload, ensure_ascii=False)

    return await _run_in_thread(_work)


@mcp.resource(
    "maharainrisk://status",
    name="system_status",
    title="MahaRainRisk Model & Dataset Status",
    description="Verified model SHA-256 hashes, feature counts, metrics, dataset coverage windows, and latest period.",
    mime_type="application/json",
)
async def resource_system_status() -> str:
    def _work() -> str:
        service = LazyServiceManager.get_service()
        status_payload = service.get_system_status()
        return json.dumps(status_payload, ensure_ascii=False)

    return await _run_in_thread(_work)


# =========================================================================
# CLI ENTRYPOINT & TRANSPORT EXECUTION
# =========================================================================
async def _run_isolated_stdio(proto_stream: TextIO) -> None:
    async with stdio_server(stdout=anyio.wrap_file(proto_stream)) as (read_stream, write_stream):
        await mcp._lowlevel_server.run(
            read_stream,
            write_stream,
            mcp._lowlevel_server.create_initialization_options(),
        )


if __name__ == "__main__":
    args = _CLI_ARGS or _parse_cli_args()

    if args.transport == "stdio":
        logger.info("Starting MahaRainRisk MCP Server over OS-isolated stdio transport...")
        stream = _STDIO_PROTO_STREAM or _isolate_stdio_streams()
        try:
            anyio.run(_run_isolated_stdio, stream)
        finally:
            try:
                stream.flush()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
    elif args.transport == "sse":
        logger.info("Starting MahaRainRisk MCP Server over SSE transport on %s:%s...", args.host, args.port)
        mcp.run(transport="sse")
