"""
MahaRainRisk: Unified Taluka Drought Inference & Advisory Service
Combines:
1. Mode 1: Live Multi-Source Drought Diagnostic Classifier
2. Mode 2: 30-Day Ahead Early Warning Forecaster
3. Bilingual Agricultural University Advisory Engine (MPKV, VNMKV, PDKV, BSKKV)
"""

import os
import sys
import hashlib
import secrets
import threading
import unicodedata
from typing import Any, Dict, Optional, Tuple, Union
import joblib
import cachetools
import pandas as pd
import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

PROCESSED_DIR = os.path.join(BASE_DIR, "data", "processed")
ML_DIR = os.path.join(BASE_DIR, "ml")

# Import Advisory Engine
from ml.advisory_engine import get_farmer_advisory

_HASH_KEY_TO_ROLE: Dict[str, str] = {
    "EXPECTED_HASH_DROUGHT_MODEL": "diagnostic",
    "EXPECTED_HASH_FORECASTER": "forecaster",
}
_VERIFIED_HASHES: Dict[str, str] = {}
_VERIFIED_HASHES_LOCK = threading.Lock()


class UnsupportedPeriodError(ValueError):
    """Raised when a requested (year, month) period is unavailable and fallback is disabled."""


def get_model_hashes() -> Dict[str, str]:
    """Returns actually verified SHA-256 hex digests for loaded model artifacts."""
    with _VERIFIED_HASHES_LOCK:
        return dict(_VERIFIED_HASHES)


def verify_and_load_artifact(filepath: str, env_hash_key: str, return_hash: bool = False) -> Any:
    """
    SEC-06: Computes streaming SHA-256 (64 KB chunks) before joblib.load() to prevent
    arbitrary code execution via deserialization of tampered or untrusted model binaries.
    """
    expected_hash = os.getenv(env_hash_key)
    KNOWN_HASHES = {
        "EXPECTED_HASH_DROUGHT_MODEL": "fd79a8ab712fcf29dd71caad93ca48ec1f207b987255718d523fe7143c3799bc",
        "EXPECTED_HASH_FORECASTER": "737f7bc54652c26abeb974d868bc5f52ef945f5c0bdbffca425d39b4a775136a"
    }
    expected = expected_hash or KNOWN_HASHES.get(env_hash_key)

    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    actual_hash = hasher.hexdigest()

    if expected and not secrets.compare_digest(actual_hash.lower(), expected.lower()):
        raise PermissionError(f"Security Alert: SHA-256 integrity check failed for model artifact {filepath}!")

    role = _HASH_KEY_TO_ROLE.get(env_hash_key)
    if role:
        with _VERIFIED_HASHES_LOCK:
            _VERIFIED_HASHES[role] = actual_hash

    artifact = joblib.load(filepath)
    if return_hash:
        return artifact, actual_hash
    return artifact


class MahaRainRiskInference:
    def __init__(self, panel_df: Optional[pd.DataFrame] = None):
        # Load Mode 1: Diagnostic Model with integrity verification
        diag_path = os.path.join(ML_DIR, "drought_model.joblib")
        if not os.path.exists(diag_path):
            raise FileNotFoundError(f"Diagnostic model artifact not found at {diag_path}")
        self.diag_artifact, diag_hash = verify_and_load_artifact(
            diag_path, "EXPECTED_HASH_DROUGHT_MODEL", return_hash=True
        )
        self.diag_model = self.diag_artifact["model"]
        if hasattr(self.diag_model, "n_jobs"):
            self.diag_model.n_jobs = 1

        # Load Mode 2: Forecaster Model with integrity verification
        fore_path = os.path.join(ML_DIR, "drought_forecaster.joblib")
        if not os.path.exists(fore_path):
            raise FileNotFoundError(f"Forecaster model artifact not found at {fore_path}")
        self.fore_artifact, fore_hash = verify_and_load_artifact(
            fore_path, "EXPECTED_HASH_FORECASTER", return_hash=True
        )
        self.fore_model = self.fore_artifact["model"]
        if hasattr(self.fore_model, "n_jobs"):
            self.fore_model.n_jobs = 1

        self.model_hashes: Dict[str, str] = {
            "diagnostic": diag_hash,
            "forecaster": fore_hash,
        }

        self.feature_names = self.diag_artifact["feature_names"]
        self.medians = self.diag_artifact.get("feature_medians", {})
        self.labels_en = self.diag_artifact["labels_en"]
        self.labels_mr = self.diag_artifact["labels_mr"]

        # Reuse injected panel_df when provided to avoid double-reading master_panel.parquet
        if panel_df is not None:
            self.panel_df = panel_df.sort_values(["taluka_lgd_code", "year", "month"]).reset_index(drop=True)
        else:
            panel_path = os.path.join(PROCESSED_DIR, "master_panel.parquet")
            self.panel_df = pd.read_parquet(panel_path)
            self.panel_df = self.panel_df.sort_values(["taluka_lgd_code", "year", "month"]).reset_index(drop=True)

        # Pre-build fast O(1) slice-backed lookup dictionaries and bounded cache (BUG-06 / PERF-04)
        self._by_lgd: Dict[int, pd.DataFrame] = {}
        self._by_name: Dict[str, pd.DataFrame] = {}
        self._by_name_mr: Dict[str, pd.DataFrame] = {}
        self._inference_cache: cachetools.TTLCache = cachetools.TTLCache(maxsize=500, ttl=21600)
        self._cache_lock = threading.Lock()

        # Encoders for forecaster features
        self.zone_map = self.fore_artifact.get("zone_map", {})
        self.soil_map = self.fore_artifact.get("soil_map", {})
        if not self.zone_map:
            zones = sorted(self.panel_df["agro_climatic_zone"].dropna().unique())
            self.zone_map = {z: float(i) for i, z in enumerate(zones)}
        if not self.soil_map:
            soils = sorted(self.panel_df["soil_type"].dropna().unique())
            self.soil_map = {s: float(i) for i, s in enumerate(soils)}

        has_mr = "taluka_name_mr" in self.panel_df.columns
        for code, idxs in self.panel_df.groupby("taluka_lgd_code", sort=False).indices.items():
            start = int(idxs[0])
            end = int(idxs[-1]) + 1
            if len(idxs) == (end - start):
                sorted_g = self.panel_df.iloc[start:end]
            else:
                sorted_g = self.panel_df.iloc[idxs].sort_values(["year", "month"])

            self._by_lgd[int(code)] = sorted_g
            t_name = unicodedata.normalize("NFC", str(sorted_g.iloc[0]["taluka_name"]).strip()).lower()
            self._by_name[t_name] = sorted_g
            if has_mr:
                t_mr_raw = sorted_g.iloc[0]["taluka_name_mr"]
                if pd.notna(t_mr_raw):
                    t_mr = unicodedata.normalize("NFC", str(t_mr_raw).strip())
                    if t_mr:
                        self._by_name_mr[t_mr] = sorted_g

    def analyze_taluka(
        self,
        taluka_query: str,
        year: Optional[int] = None,
        month: Optional[int] = None,
        allow_fallback: bool = True,
    ) -> Dict[str, Any]:
        """
        Runs dual-mode evaluation and advisory lookup for any Maharashtra taluka.
        Fast O(1) indexed lookup with thread-safe in-memory inference caching.
        """
        if (year is None) != (month is None):
            raise UnsupportedPeriodError("Both 'year' and 'month' must be provided together, or both omitted.")

        clean_q = unicodedata.normalize("NFC", str(taluka_query)).strip().strip("/")
        matches = None

        # 1. Exact numeric LGD code match (O(1))
        if clean_q.isdigit():
            matches = self._by_lgd.get(int(clean_q))
        else:
            # 2. Exact English name match (O(1))
            q_lower = clean_q.lower()
            matches = self._by_name.get(q_lower)

            # 3. Exact Marathi name match (O(1))
            if matches is None:
                matches = self._by_name_mr.get(clean_q)

            # 4. English substring fallback (requires len >= 2)
            if matches is None and len(clean_q) >= 2:
                for name, df in self._by_name.items():
                    if q_lower in name:
                        matches = df
                        break

            # 5. Marathi substring fallback (requires len >= 2)
            if matches is None and len(clean_q) >= 2:
                for name_mr, df in self._by_name_mr.items():
                    if clean_q in name_mr:
                        matches = df
                        break

        if matches is None or matches.empty:
            raise ValueError(f"Taluka '{taluka_query}' not found in Maharashtra 194-taluka master database.")

        # Determine target row for year/month (default dynamically to latest available for this taluka)
        if year is None and month is None:
            row_match = matches.tail(1)
        else:
            row_match = matches[(matches["year"] == year) & (matches["month"] == month)]
            if row_match.empty:
                if not allow_fallback:
                    raise UnsupportedPeriodError(f"Unsupported period {int(year)}-{int(month):02d}")
                row_match = matches.tail(1)

        row = row_match.iloc[0]
        taluka_name = str(row["taluka_name"])
        district_name = str(row["district_name"])
        taluka_lgd = int(row["taluka_lgd_code"])
        actual_year = int(row["year"])
        actual_month = int(row["month"])

        cache_key = (taluka_lgd, actual_year, actual_month)
        with self._cache_lock:
            cached = self._inference_cache.get(cache_key)
        if cached is not None:
            return cached

        # 1. Prepare Features for Model 1 (Diagnostic - 19 features)
        diag_features = self.diag_artifact["feature_names"]
        diag_medians = self.diag_artifact.get("feature_medians", {})
        X_diag_vals = [
            0.0 if (v := row.get(f, diag_medians.get(f, 0.0))) is None or pd.isna(v) else float(v)
            for f in diag_features
        ]
        X_diag = np.asarray([X_diag_vals], dtype=np.float64)

        # Single predict_proba call gives both probability and calibrated prediction (ML-01)
        import warnings
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="X does not have valid feature names", category=UserWarning)
            diag_proba = self.diag_model.predict_proba(X_diag)[0]
        if len(diag_proba) >= 5 and diag_proba[4] >= 0.20:
            diag_pred = 4
        elif len(diag_proba) >= 4 and diag_proba[3] >= 0.35:
            diag_pred = 3
        elif len(diag_proba) >= 3 and diag_proba[2] >= 0.40:
            diag_pred = 2
        elif len(diag_proba) >= 2 and diag_proba[1] >= 0.45:
            diag_pred = 1
        else:
            diag_pred = int(np.argmax(diag_proba))

        if len(diag_proba) > 0:
            drought_probability = round(max(0.0, min(1.0, 1.0 - float(diag_proba[0]))), 4)
        else:
            drought_probability = round(float(diag_proba[diag_pred]), 4)

        # 2. Prepare Features for Model 2 (Forecaster - 31 features)
        fore_features = self.fore_artifact["feature_names"]
        fore_medians = self.fore_artifact.get("feature_medians", {})

        # Dynamic features calculation from already-sorted taluka history
        curr_idx = row_match.index[0]
        pos = matches.index.get_loc(curr_idx)
        if isinstance(pos, (int, np.integer)) and int(pos) > 0:
            prev_row = matches.iloc[int(pos) - 1]
        else:
            prev_row = row

        dyn_dict = {
            "current_risk_tier": diag_pred,
            "delta_soil_moisture": float(row.get("soil_moisture_index", 50.0)) - float(prev_row.get("soil_moisture_index", 50.0)),
            "delta_spi3": float(row.get("spi_3", 0.0)) - float(prev_row.get("spi_3", 0.0)),
            "delta_temp_max": float(row.get("temp_max_mean", 30.0)) - float(prev_row.get("temp_max_mean", 30.0)),
            "delta_dam_storage": float(row.get("district_dam_storage_pct", 75.0)) - float(prev_row.get("district_dam_storage_pct", 75.0)),
            "month_sin": float(np.sin(2 * np.pi * actual_month / 12.0)),
            "month_cos": float(np.cos(2 * np.pi * actual_month / 12.0)),
            "is_monsoon": 1 if actual_month in [6, 7, 8, 9] else 0,
            "is_kharif_peak": 1 if actual_month in [7, 8] else 0,
            "zone_encoded": float(self.zone_map.get(str(row.get("agro_climatic_zone", "Unknown")), -1.0)),
            "soil_encoded": float(self.soil_map.get(str(row.get("soil_type", "Medium Black Soil")), -1.0))
        }

        X_fore_vals = []
        for f in fore_features:
            if f in dyn_dict:
                v = dyn_dict[f]
            elif f in row:
                v = row[f]
            else:
                v = fore_medians.get(f, 0.0)
            X_fore_vals.append(v if not pd.isna(v) else fore_medians.get(f, 0.0))

        X_fore = np.asarray([[0.0 if v is None or pd.isna(v) else float(v) for v in X_fore_vals]], dtype=np.float64)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="X does not have valid feature names", category=UserWarning)
            fore_proba = self.fore_model.predict_proba(X_fore)[0]

        # ML-01: Cost-sensitive decision policy to prevent catastrophic recall collapse on severe/extreme droughts
        if len(fore_proba) >= 5 and fore_proba[4] >= 0.15:
            fore_pred = 4
        elif len(fore_proba) >= 4 and fore_proba[3] >= 0.25:
            fore_pred = 3
        elif len(fore_proba) >= 3 and fore_proba[2] >= 0.35:
            fore_pred = 2
        elif len(fore_proba) >= 2 and fore_proba[1] >= 0.40:
            fore_pred = 1
        else:
            fore_pred = int(np.argmax(fore_proba))

        if fore_pred > diag_pred:
            trend_en = "Worsening"
        elif fore_pred < diag_pred:
            trend_en = "Improving"
        else:
            trend_en = "Stable"

        # 3. Advisory Lookup
        advisory = get_farmer_advisory(
            district_name=district_name,
            taluka_name=taluka_name,
            drought_risk_category=diag_pred,
            smi=float(row.get("soil_moisture_index", 50.0)),
            dam_pct=float(row.get("district_dam_storage_pct", 75.0))
        )

        latest_row = matches.iloc[-1]
        is_latest_calibrated = (actual_year, actual_month) == (int(latest_row["year"]), int(latest_row["month"]))
        diag_digest = self.model_hashes.get("diagnostic", "")

        result = {
            "meta": {
                "taluka": taluka_name,
                "district": district_name,
                "taluka_lgd_code": taluka_lgd,
                "period": f"{actual_year}-{actual_month:02d}",
                "is_latest_calibrated": is_latest_calibrated,
                "model_digest_short": diag_digest[:12],
            },
            "live_diagnosis": {
                "category_code": diag_pred,
                "label_en": self.labels_en[diag_pred],
                "label_mr": self.labels_mr[diag_pred],
                "confidence_pct": round(float(diag_proba[diag_pred]) * 100, 1),
                "drought_probability": drought_probability,
            },
            "30_day_forecast": {
                "category_code": fore_pred,
                "label_en": self.labels_en[fore_pred],
                "label_mr": self.labels_mr[fore_pred],
                "confidence_pct": round(float(fore_proba[fore_pred]) * 100, 1),
                "trend_en": trend_en,
            },
            "telemetry_gauges": {
                "spi_3": round(float(row.get("spi_3", 0.0)), 2),
                "soil_moisture_index_pct": round(float(row.get("soil_moisture_index", 50.0)), 1),
                "dam_storage_pct": round(float(row.get("district_dam_storage_pct", 75.0)), 1),
                "groundwater_depth_mbgl": round(float(row.get("groundwater_depth_mbgl", 6.5)), 2)
            },
            "advisory": advisory
        }

        with self._cache_lock:
            self._inference_cache[cache_key] = result

        return result


if __name__ == "__main__":
    if sys.platform.startswith("win"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    engine = MahaRainRiskInference()

    test_talukas = ["Paithan", "Baramati", "Mehkar"]
    print("=" * 75)
    print(" MahaRainRisk: Dual-Mode Live Drought Inference & Farmer Advisory")
    print("=" * 75)

    for t_name in test_talukas:
        res = engine.analyze_taluka(t_name, year=2024, month=8)
        print(f"\n📍 Taluka: {res['meta']['taluka']} ({res['meta']['district']} District) | Period: {res['meta']['period']}")
        print(f"  🟢 Live Diagnosis: {res['live_diagnosis']['label_en']} ({res['live_diagnosis']['label_mr']}) - {res['live_diagnosis']['confidence_pct']}% conf")
        print(f"  🔮 30-Day Forecast: Next Month -> {res['30_day_forecast']['label_en']} ({res['30_day_forecast']['label_mr']})")
        print(f"  📊 Physical Gauges: SPI-3 = {res['telemetry_gauges']['spi_3']} | Root Soil Moisture = {res['telemetry_gauges']['soil_moisture_index_pct']}% | Dam = {res['telemetry_gauges']['dam_storage_pct']}%")
        print(f"  🏛️  University:     {res['advisory']['university_anchor']['university_name_en']}")
        print(f"  🌾 मराठी सल्ला:   {res['advisory']['prescriptive_actions']['foliar_and_nutrients']['mr']}")
