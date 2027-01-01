# -*- coding: utf-8 -*-
"""
Full-Output Contract & Invariant Test Suite for MahaRainRisk.
Covers:
1. Full 194-taluka & 36-district output invariants (no NaN, no constant 0.8 probability, valid EN/MR & SAU)
2. Full-output contracts for compare_talukas, list_reservoirs(district=...), and MCP resources
3. _extract_host_only() & _parse_port() boundary matrix (IPv6, invalid/long/non-ASCII ports, smuggling)
4. Duplicate taluka_name LGD-code isolation in get_taluka_detail()
5. Gateway max_request_body_size (>1 MB POST rejection) & concurrent CapacityLimiter stress
6. Bilingual advisory language filtering & TreeSHAP full-output invariants
"""

import asyncio
import json
import math
import os
import sys
from unittest.mock import patch

import pandas as pd
import pytest
from starlette.testclient import TestClient

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

LGD_CSV_PATH = os.path.join(BASE_DIR, "data", "geo", "lgd_maharashtra_master.csv")
_LGD_DF = pd.read_csv(LGD_CSV_PATH)
ALL_TALUKA_CODES = sorted(int(c) for c in _LGD_DF["taluka_lgd_code"].unique().tolist())
ALL_DISTRICT_NAMES = sorted(str(d) for d in _LGD_DF["district_name"].unique().tolist())

VALID_SAUS = {"MPKV Rahuri", "VNMKV Parbhani", "PDKV Akola", "BSKKV Dapoli"}
VALID_SAU_FULL_NAMES = {
    "Vasantrao Naik Marathwada Krishi Vidyapeeth, Parbhani",
    "Mahatma Phule Krishi Vidyapeeth, Rahuri",
    "Dr. Panjabrao Deshmukh Krishi Vidyapeeth, Akola",
    "Dr. Balasaheb Sawant Konkan Krishi Vidyapeeth, Dapoli",
}
VALID_RISK_LABELS = {"Safe", "Watch", "Alert", "Severe", "Extreme"}
VALID_TRENDS = {"Worsening", "Improving", "Stable"}


def _extract_mcp_payload(call_res) -> dict:
    if hasattr(call_res, "structured_content") and call_res.structured_content:
        if "result" in call_res.structured_content:
            return call_res.structured_content["result"]
        return call_res.structured_content
    if hasattr(call_res, "content") and call_res.content:
        return json.loads(call_res.content[0].text)
    raise AssertionError(f"Empty MCP tool result: {call_res}")


# ---------------------------------------------------------------------------
# 1. All 194 talukas & 36 districts full-output sweep
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("lgd_code", ALL_TALUKA_CODES)
def test_01_all_194_talukas_full_output_invariants(lgd_code: int):
    """Every one of the 194 talukas must return valid, non-NaN telemetry, real ML probability, and valid SAU."""
    from backend.services import backend_service

    detail = backend_service.get_taluka_detail(str(lgd_code))
    meta = detail["meta"]
    assert meta["taluka_lgd_code"] == lgd_code
    assert meta["taluka"]
    assert meta["taluka_mr"]
    assert meta["district"]
    assert meta["is_latest_calibrated"] is True

    diag = detail["live_diagnosis"]
    assert 0 <= int(diag["category_code"]) <= 4
    assert diag["label_en"] in VALID_RISK_LABELS
    assert diag["label_mr"]
    assert 0.0 <= float(diag["drought_probability"]) <= 1.0
    assert 0.0 < float(diag["confidence_pct"]) <= 100.0

    fc = detail["30_day_forecast"]
    assert 0 <= int(fc["category_code"]) <= 4
    assert fc["label_en"] in VALID_RISK_LABELS
    assert fc["trend_en"] in VALID_TRENDS

    cards = detail["farmer_cards"]
    for key in ("rainfall_deficit", "soil_moisture", "dam_storage", "dry_gap"):
        assert key in cards
        assert cards[key]["status_en"]
        assert cards[key]["status_mr"]
    assert not math.isnan(float(cards["soil_moisture"]["value_pct"]))
    assert not math.isnan(float(cards["dam_storage"]["value_pct"]))
    assert 0.0 <= float(cards["soil_moisture"]["value_pct"]) <= 100.0
    assert 0.0 <= float(cards["dam_storage"]["value_pct"]) <= 100.0
    assert int(cards["dry_gap"]["value_days"]) >= 0

    anchor = detail["advisory"]["university_anchor"]
    assert anchor["university_key"] in VALID_SAUS
    assert anchor["university_name_en"] in VALID_SAU_FULL_NAMES


def test_01b_probabilities_vary_across_talukas():
    """Guard against constant-fallback regressions like the old 0.8 bug."""
    from backend.services import backend_service

    probs = {
        round(float(backend_service.get_taluka_detail(str(code))["live_diagnosis"]["drought_probability"]), 4)
        for code in ALL_TALUKA_CODES[:30]
    }
    assert len(probs) > 1, f"Expected varying probabilities across talukas, got constant {probs}"


@pytest.mark.parametrize("district_name", ALL_DISTRICT_NAMES)
def test_01c_all_36_districts_full_rollup(district_name: str):
    """Every one of the 36 districts must return consistent counts, reservoir, and roster."""
    from backend.services import backend_service

    out = backend_service.get_district_summary(district_name)
    assert out["district_name"] == district_name
    assert out["taluka_count"] >= 1
    assert len(out["talukas"]) == out["taluka_count"]
    dist = out["risk_distribution"]
    assert sum(dist.values()) == out["taluka_count"]
    assert out["assigned_reservoir"]["name"]
    assert 0.0 <= float(out["district_averages"]["soil_moisture_pct"]) <= 100.0
    assert out["most_vulnerable_taluka"]["taluka_name"]


# ---------------------------------------------------------------------------
# 2. compare_talukas, list_reservoirs(district=...), and MCP resources
# ---------------------------------------------------------------------------
def test_02_compare_talukas_and_list_reservoirs_and_resources():
    from backend.mcp_server import mcp

    async def _run():
        # compare_talukas exact delta math & trimmed output
        cmp_res = await mcp.call_tool("compare_talukas", {"taluka_a": "Paithan", "taluka_b": "Baramati"})
        assert cmp_res.is_error is not True
        cmp_data = _extract_mcp_payload(cmp_res)
        assert cmp_data["status"] == "SUCCESS"
        assert "chart_history" not in cmp_data["taluka_a"]
        assert "chart_history" not in cmp_data["taluka_b"]

        ta = cmp_data["taluka_a"]["telemetry_gauges"]
        tb = cmp_data["taluka_b"]["telemetry_gauges"]
        delta = cmp_data["analysis_delta"]
        assert delta["soil_moisture_pct_delta"] == round(
            ta["soil_moisture_pct"] - tb["soil_moisture_pct"], 1
        )
        assert delta["rainfall_mm_delta"] == round(
            ta["rainfall_3month_mm"] - tb["rainfall_3month_mm"], 1
        )
        assert delta["dam_storage_pct_delta"] == round(
            ta["dam_storage_pct"] - tb["dam_storage_pct"], 1
        )
        assert delta["dry_gap_days_delta"] == (
            ta["dry_spell_days"] - tb["dry_spell_days"]
        )
        assert delta["more_vulnerable_taluka"] in {"Paithan", "Baramati"}

        # list_reservoirs filtered by district alias ("Aurangabad" -> Chhatrapati Sambhajinagar)
        res_filt = await mcp.call_tool("list_reservoirs", {"district": "Aurangabad"})
        assert res_filt.is_error is not True
        filt_data = _extract_mcp_payload(res_filt)
        assert filt_data["status"] == "SUCCESS"
        assert filt_data["count"] >= 1
        assert filt_data["count"] == len(filt_data["reservoirs"])
        assert all(r["district"] == "Chhatrapati Sambhajinagar" for r in filt_data["reservoirs"])
        assert filt_data["meta"]["is_latest_calibrated"] is False

        # MCP Resource 1: maharainrisk://talukas
        talukas_raw = await mcp.read_resource("maharainrisk://talukas")
        talukas_text = talukas_raw.contents[0].content if hasattr(talukas_raw, "contents") else str(talukas_raw[0].content)
        talukas_doc = json.loads(talukas_text)
        assert talukas_doc["count"] == 194
        codes = {t["taluka_lgd_code"] for t in talukas_doc["talukas"]}
        assert len(codes) == 194

        # MCP Resource 2: maharainrisk://status
        status_raw = await mcp.read_resource("maharainrisk://status")
        status_text = status_raw.contents[0].content if hasattr(status_raw, "contents") else str(status_raw[0].content)
        status_doc = json.loads(status_text)
        assert len(status_doc["model_hashes"]["diagnostic"]) == 64
        assert len(status_doc["model_hashes"]["forecaster"]) == 64
        assert status_doc["datasets"]["master_panel"]["row_count"] >= 15000

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. _extract_host_only() & _parse_port() boundary matrix
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "header,expected",
    [
        ("rainrisk-vcra.onrender.com", "rainrisk-vcra.onrender.com"),
        ("localhost:8000", "localhost"),
        ("LOCALHOST.:65535", "localhost"),
        ("LOCALHOST:65535.", None),
        ("[::1]:8000", "::1"),
        ("[::1]", "::1"),
        ("", None),
        ("   ", None),
        ("localhost:0", None),
        ("localhost:65536", None),
        ("localhost:-1", None),
        ("localhost:abc", None),
        ("localhost:" + "9" * 10000, None),
        ("[::1]:" + "9" * 10000, None),
        ("localhost:\u096e\u0966", None),   # Devanagari digits
        ("[::1]:\u0668\u0660", None),      # Arabic-Indic digits
        ("user@localhost", None),
        ("localhost/evil", None),
        ("localhost\\evil", None),
        ("localhost?x=1", None),
        ("localhost#frag", None),
        ("[::1", None),
        ("a:b:8000", None),
    ],
)
def test_03_extract_host_only_boundary_matrix(header: str, expected):
    from backend.main import _extract_host_only

    assert _extract_host_only(header) == expected


# ---------------------------------------------------------------------------
# 4. Duplicate taluka_name LGD-code isolation
# ---------------------------------------------------------------------------
def test_04_duplicate_taluka_name_lgd_isolation():
    """When two rows share the same taluka_name with different LGD codes, inference & telemetry use the requested code."""
    from backend.services import backend_service

    orig_row = backend_service.master_df[
        (backend_service.master_df["taluka_lgd_code"] == 4123)
        & (backend_service.master_df["year"] == 2023)
        & (backend_service.master_df["month"] == 8)
    ].iloc[0].copy()

    dup_code = 999999
    dup_row = orig_row.copy()
    dup_row["taluka_lgd_code"] = dup_code
    dup_row["spi_3"] = -2.25
    dup_row["soil_moisture_index"] = 18.0

    calls = []
    real_analyze = backend_service.inference_engine.analyze_taluka

    def spy_analyze(q, year=None, month=None, allow_fallback=True):
        calls.append((q, year, month, allow_fallback))
        return real_analyze("4123", year=year, month=month, allow_fallback=allow_fallback)

    orig_master = backend_service.master_df
    orig_by_code = dict(backend_service._latest_by_code)
    try:
        backend_service.master_df = pd.concat([orig_master, pd.DataFrame([dup_row])], ignore_index=True)
        backend_service._latest_by_code[dup_code] = dup_row
        with patch.object(backend_service.inference_engine, "analyze_taluka", side_effect=spy_analyze):
            r1 = backend_service.get_taluka_detail("4123", year=2023, month=8)
            r2 = backend_service.get_taluka_detail(str(dup_code), year=2023, month=8)
        assert calls == [("4123", 2023, 8, False), (str(dup_code), 2023, 8, False)]
        assert r1["meta"]["taluka_lgd_code"] == 4123
        assert r2["meta"]["taluka_lgd_code"] == dup_code
        assert r2["meta"]["spi_3"] == -2.25
        assert r1["meta"]["spi_3"] != r2["meta"]["spi_3"]
    finally:
        backend_service.master_df = orig_master
        backend_service._latest_by_code = orig_by_code


# ---------------------------------------------------------------------------
# 5. Gateway max_request_body_size (>1 MB) & concurrent CapacityLimiter stress
# ---------------------------------------------------------------------------
def test_05_oversized_mcp_post_rejected_and_concurrent_calls_succeed(monkeypatch):
    from backend.main import MCP_RATE_LIMIT_CACHE, app
    from backend.mcp_server import mcp

    monkeypatch.setenv("ENVIRONMENT", "test")
    MCP_RATE_LIMIT_CACHE.clear()

    oversized_body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_taluka_risk", "arguments": {"taluka": "Paithan", "pad": "x" * 1_100_000}},
    }).encode("utf-8")

    with TestClient(app, base_url="http://localhost") as client:
        r = client.post(
            "/mcp",
            content=oversized_body,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        assert r.status_code in (400, 413), f"Expected 413/400 for >1MB POST, got {r.status_code}"

    async def _run_concurrent():
        tasks = [
            mcp.call_tool("get_taluka_risk", {"taluka": name})
            for name in ("Paithan", "Baramati", "Mehkar", "Haveli", "Jalna", "Georai")
        ]
        results = await asyncio.gather(*tasks)
        assert len(results) == 6
        for res in results:
            assert res.is_error is not True
            payload = _extract_mcp_payload(res)
            assert payload["status"] == "SUCCESS"

    asyncio.run(_run_concurrent())


# ---------------------------------------------------------------------------
# 6. Bilingual advisory filtering & TreeSHAP full-output invariants
# ---------------------------------------------------------------------------
def test_06_bilingual_advisory_modes_and_treeshap_full_invariants():
    from backend.mcp_server import mcp

    async def _run():
        for lang, expect_type in (("en", str), ("mr", str), ("both", dict)):
            res = await mcp.call_tool("get_bilingual_advisory", {"taluka": "Paithan", "language": lang})
            assert res.is_error is not True
            data = _extract_mcp_payload(res)
            assert data["status"] == "SUCCESS"
            for action in data["prescriptive_actions"].values():
                assert isinstance(action, expect_type)

        xai_res = await mcp.call_tool("explain_drought_prediction", {"taluka": "Paithan"})
        assert xai_res.is_error is not True
        xai_data = _extract_mcp_payload(xai_res)
        assert xai_data["status"] == "SUCCESS"
        assert len(xai_data["top_risk_escalators"]) > 0
        for esc in xai_data["top_risk_escalators"]:
            assert esc["human_label"]
            assert esc["human_label_mr"]
            assert 0.0 <= float(esc["shap_importance_pct"]) <= 100.0
        assert xai_data["farmer_narrative"]["en"]
        assert xai_data["farmer_narrative"]["mr"]

    asyncio.run(_run())
