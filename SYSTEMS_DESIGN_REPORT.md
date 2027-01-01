# MahaRainRisk — Full Systems Design Report

**System:** MahaRainRisk (Operational Maharashtra Taluka-Level Agritech Drought Early Warning, Forecasting, XAI & Advisory Platform)  
**Version:** `2.0.0` (`FastAPI(version="2.0.0")`)  
**Geographic & Temporal Scope:** **194 Talukas**, **36 Districts**, **4 State Agricultural Universities (SAUs)** across Maharashtra (`2020–2026` master panel: `15,908` monthly rows × `58` columns; `484,224` daily weather rows)  
**Verification Basis:** Every file path, symbol, threshold, schema, SQL table, endpoint, and metric in this document is verified directly against the live codebase (`d:\PBL_selfmade\MahaRainRisk\`). Where legacy documentation diverges from the live code, the live code is documented as authoritative and the drift is explicitly cataloged in Section 9.

---

## 1. System Overview, Scope & Engineering Requirements

MahaRainRisk is an end-to-end drought intelligence and agronomic decision-support platform designed to translate raw hydro-meteorological telemetry into taluka-level drought diagnoses, 30-day lead-time forecasts, TreeSHAP feature attributions, bilingual (English and Marathi) prescriptive advisories, and neural voice broadcasts.

### 1.1 Functional Requirements
1. **Mode 1 — Current-Month Drought Diagnosis:** Classify any of the 194 monitored talukas into 5 severity tiers (`0: Safe`, `1: Watch`, `2: Alert`, `3: Severe`, `4: Extreme`) using 19 meteorological, hydrological, and oceanic teleconnection features.
2. **Mode 2 — 30-Day Early Warning Forecast:** Predict `t + 1 month` risk (`drought_risk_lead_1`) using 31 features (current telemetry, 1-month rate-of-change velocity deltas, sinusoidal monsoon phase encodings, and geographic/soil encodings), paired with 7-day daily and 30-day weekly operational weather outlooks.
3. **Explainable AI (TreeSHAP):** Compute per-taluka local SHAP attributions across all 19 Mode 1 features, surfacing the top 3 risk escalators, top 1 mitigating buffer, relative impact percentages, and bilingual farmer narratives.
4. **University-Anchored Bilingual Advisory & Neural TTS:** Route taluka risk tiers through a deterministic 36-district → 4-SAU (`VNMKV Parbhani`, `MPKV Rahuri`, `PDKV Akola`, `BSKKV Dapoli`) `5 × 4` advisory matrix and synthesize MP3 broadcasts in Marathi and English.
5. **Dual-Transport AI Agent Gateway (MCP `mcp==2.3.0`):** Expose **8 read-only intelligence tools + 2 static resources** over OS-isolated local `stdio` and remote `Streamable HTTP` (canonical) + legacy `SSE` transports at `/mcp`.
6. **Zero-Build Geospatial Web Dashboard:** Deliver an interactive Leaflet + frosted-glass dashboard supporting English/Marathi UI switching, Devanagari numeral rendering, GPS taluka snapping, adjacent-taluka spatial corridor inspection, and offline `localStorage` caching.

### 1.2 Non-Functional & Architectural Constraints
| Dimension | Engineering Target / Implementation |
|---|---|
| **Latency** | `< 15 ms` `/health`; `< 20 ms` cached taluka detail; `< 10 ms` cached TreeSHAP `/explain`; `p(95) < 200 ms` under `k6` load. |
| **Offline & DB-Outage Resilience** | 3-tier resolution (`Tier 2 RAM TTLCache` → `Tier 3 PostgreSQL` → `in_memory_telemetry_fallback` via `master_panel.parquet` + live ML inference). |
| **Serialization Safety** | Strict **Zero-Pickle** cache policy (`validate_zero_pickle()` in `backend/cache.py` rejects `\x80\x02`–`\x80\x05` magic prefixes and enforces JSON/Pydantic serializability). |
| **Model Supply-Chain Integrity** | `SEC-06`: SHA-256 digest verification via `secrets.compare_digest()` before every `joblib.load()` call. |
| **Rate Limiting & Edge Security** | Trusted-proxy `X-Forwarded-For` extraction; `240 req/min` global IP limit; `60 req/min` MCP limit; `10 req/min` + `X-Admin-Key` on cache clear; HSTS, CSP, `X-Frame-Options: DENY`. |
| **Bilingual & Platform Fidelity** | Bidirectional Devanagari (`०-९`) ↔ ASCII (`0-9`) numeral conversion; Windows `stdio` UTF-8 enforcement and `stderr`-only logging in `mcp_server.py`. |

---

## 2. High-Level System Architecture & Deployment Topology

### 2.1 Component Architecture

```mermaid
flowchart TB
    subgraph Clients["Client & Agent Layer"]
        Browser["Web SPA (Vanilla JS + Leaflet)<br/>frontend/index.html (1,722 lines)"]
        Agent["AI Agents (Claude / ChatGPT / IDE)<br/>MCP Streamable HTTP / SSE / stdio"]
    end

    subgraph Edge["FastAPI Application (backend/main.py v2.0.0)"]
        MCPGW["Outer ASGI MCP Gateway (/mcp, /mcp/*)<br/>Host Guard (421) • Exact-Origin CORS • Right-to-Left XFF • 60 req/min"]
        MW["REST Middleware Stack<br/>CORSMiddleware • GZipMiddleware(1000) • security_and_timing_middleware"]
        REST["REST Router (/api/*, /api/v1/*)"]
    end

    subgraph Core["Service, Cache & Intelligence Layer"]
        SVC["BackendService (backend/services.py)<br/>Single master_df • Singleflight XAI Cache • 1h Forecast Cache"]
        LOC["Location Resolver (backend/location_resolver.py)<br/>LGD-Verified Taluka & 36-District Aliases • NFC • Fuzzy"]
        CACHE["MultiTierCacheManager (backend/cache.py)<br/>TTLCache(maxsize=500, ttl=21600, Zero-Pickle)"]
        ML["MahaRainRiskInference (ml/predict.py)<br/>Shared panel_df • Mode 1 RF (19f) • Mode 2 RF (31f) • Chunked SHA-256"]
        XAI["MahaRainRiskXAI (ml/xai_engine.py)<br/>Shared diag_model • Thread-Safe TreeSHAP Explainer"]
        ADV["Advisory Engine (ml/advisory_engine.py)<br/>36 Districts → 4 SAUs • 5×4 Matrix"]
        TTS["TTSService (backend/tts_service.py)<br/>edge-tts → gTTS • Atomic MP3 Cache"]
        MCP["MCP 2.3.0 Server (backend/mcp_server.py)<br/>8 Tools + 2 Resources • LGD-Verified Location Resolver"]
    end

    subgraph Data["Persistence & Model Artifacts"]
        PG["PostgreSQL / Supabase (backend/db.py)<br/>ThreadedConnectionPool(2..20) + RLS"]
        PARQ["Parquet & GeoJSON Store<br/>master_panel.parquet • imd_monthly • reservoirs • lgd_master"]
        MODELS["Joblib Artifacts<br/>drought_model.joblib (15.59 MiB)<br/>drought_forecaster.joblib (42.01 MiB)"]
    end

    subgraph Batch["Scheduled ETL (GitHub Actions 06:00 AM IST)"]
        CRON["etl/daily_cron_ingestion.py<br/>Open-Meteo Micro-Batch (2/req) + ML Upsert"]
        FBUILD["etl/build_daily_forecasts.py<br/>Generates forecasts_daily.json"]
    end

    Browser -->|HTTPS REST + Audio| MW
    Agent -->|POST/GET /mcp| MW
    MW --> REST
    MW --> MCPGW
    REST --> SVC
    REST --> CACHE
    REST --> TTS
    MCPGW --> MCP
    MCP --> SVC
    SVC --> ML
    SVC --> XAI
    SVC --> PARQ
    ML --> ADV
    ML --> MODELS
    XAI --> MODELS
    CACHE --> PG
    CACHE -.->|Offline Fallback| SVC
    CRON -->|Transactional Upsert| PG
    FBUILD -->|Commit JSON| PARQ
```

### 2.2 Application Startup & Shutdown Lifespan (`backend/main.py:159-191`)
FastAPI executes a deterministic startup sequence inside `@asynccontextmanager async def lifespan(app: FastAPI)` before serving requests:
1. **Tier 2 Cache Pre-warming:** Calls `cache_manager.prewarm_all_talukas()` (`main.py:164`), attempting `fetch_all_latest_risks()` from PostgreSQL; if offline or empty, it computes all 194 talukas in memory from `master_panel.parquet` + `MahaRainRiskInference`.
2. **TreeSHAP Pre-compilation:** Imports and calls `ml.xai_engine.get_xai_engine()` (`main.py:172-173`), verifying `drought_model.joblib` via SHA-256 and compiling `shap.TreeExplainer(self.model)` once into module-level memory.
3. **MCP Streamable HTTP Session Manager:** Resets `_mcp_streamable_app = None`, calls `get_mcp_streamable_app()`, and enters `async with current_streamable_app.router.lifespan_context(current_streamable_app): yield` (`main.py:179-184`).
4. **Teardown:** On shutdown, calls `cache_manager.clear()` (`main.py:190`).

### 2.3 Deployment & Runtime Infrastructure
| Artifact | Configuration Details |
|---|---|
| **`Dockerfile`** | `python:3.13-slim`, installs `curl` + `requirements.txt`, copies `backend/`, `frontend/`, `ml/`, `data/{processed,geo,interim}/`, runs as non-root `appuser` (`uid 1000`), exposes `8000`, `HEALTHCHECK` on `/health`, CMD `uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8000}`. |
| **`render.yaml`** | Web service `maharainrisk-api` (`runtime: python`, `plan: free`, `region: singapore`, `PYTHON_VERSION: 3.13.0`, `ENVIRONMENT: production`, `healthCheckPath: /health`). Root `d:\PBL_selfmade\render.yaml` sets `rootDir: MahaRainRisk`; `MahaRainRisk\render.yaml` omits `rootDir` and includes `https://maharainrisk.pages.dev` in `CORS_ORIGINS`. |
| **`Procfile` & `runtime.txt`** | `Procfile`: `web: python -m uvicorn backend.main:app --host 0.0.0.0 --port $PORT`. `runtime.txt`: `python-3.11.9` (flagged drift vs `3.13` in Docker/Render). |
| **`run.py`** | `find_smart_port()` checks `$PORT`, probes `(8008, 8080, 8888, 5000, 3000)`, falls back to OS ephemeral port, auto-opens browser unless `PORT`/`RENDER`/`ENVIRONMENT=production`/`NO_BROWSER=1`. |
| **`.github/workflows/daily_ingest.yml`** | Cron `30 0 * * *` (`06:00 AM IST`) + `workflow_dispatch` (`target_date`, `force`) on `ubuntu-latest` (Python `3.12`). Runs `etl/daily_cron_ingestion.py` then `etl/build_daily_forecasts.py`, committing `forecasts_daily.json` to `frontend/assets/data/` and `backend/data/`. |

---

## 3. Data Engineering & ETL Pipeline Design

### 3.1 Multi-Source Data Inventory
All pipelines key off the master geographic registry `data/geo/lgd_maharashtra_master.csv` (**194 talukas**, **36 districts**):

| Source / Script | Granularity & Window | Fetch / Generation & Transformation Mechanics | Output Artifacts |
|---|---|---|---|
| **IMD 0.25° Reference** (`compute_comprehensive_spi.py`) | 194 talukas, 2014–2023 monthly | Pre-extracted `real_imd_taluka_monthly_2014_2023.parquet` (`source = "IMD_Pune_Gridded_0.25deg"`). | `data/processed/imd_10yr_taluka_spi.parquet` |
| **Calibrated IMD Daily** (`etl/fetch_imd.py`) | 194 talukas, `2018-01-01` to `2026-10-19` | `generate_calibrated_imd_series` (`seed=42`): uses taluka `normal_annual_rainfall_mm` & `agro_climatic_zone`, monthly monsoon weights (Jun `0.20`, Jul `0.35`, Aug `0.25`, Sep `0.13`), Gamma rain events (`shape_k=1.2`), sinusoidal temperatures, drought modifiers for `2015, 2018, 2023, 2026`, `is_rainy_day = int(rain >= 2.5)`, `dry_spell_days`. | `data/interim/imd_daily.parquet`, `kharif_2026_taluka_summary.csv` |
| **Open-Meteo ERA5-Land Bulk** (`etl/fetch_openmeteo_resilient.py`) | 194 talukas, `2020-01-01` to `2026-10-15` | `archive-api.open-meteo.com/v1/archive` (`timezone="Asia/Kolkata"`). Variables: `precipitation_sum`, `temperature_2m_max`, `temperature_2m_min`, `et0_fao_evapotranspiration`, `soil_moisture_28_to_100cm_mean`. `BATCH_SIZE = 6`, `timeout=25s`, 4 retries (exponential backoff on `429`), `3.5s` sleep, disk-backed `resilient_batch_{idx:03d}.json`. Aggregates `water_deficit_p_minus_pet_mm = round(total_rainfall_mm - total_et0_mm, 1)`. | `data/interim/openmeteo_daily.parquet`, `openmeteo_monthly.parquet` |
| **Teleconnections** (`etl/fetch_teleconnections.py`) | Monthly global indices, `1950–2026` | NOAA CPC Niño 3.4 (`psl.noaa.gov/data/correlation/nina34.data`) & JAMSTEC DMI (`dmi.long.data`), `timeout=8s`. Parses 12-month matrix (`< -90.0` → `NaN`), synthetic fallback (`seed=42`). Computes `oni` = 3-month centered rolling mean; `enso_phase` (`El Nino >= 0.5`, `La Nina <= -0.5`); `iod_phase` (`Positive >= 0.4`, `Negative <= -0.4`). | `data/interim/teleconnections.{parquet,csv}` |
| **Reservoirs** (`fetch_reservoirs.py`, `compile_reservoir_status.py`) | 12 major dams (Jayakwadi, Ujjani, Koyna, Mula, Bhandardara, Majalgaon, Yeldari, Totladoh, Upper Wardha, Girna, Khadakwasla, Bhatsa) | Bi-weekly synthetic series (`2015–2026-10`, `seed=101`) with seasonal curves and drought reductions + static Oct 12, 2026 WRD/CWC bulletin snapshot in MCUM. | `data/interim/reservoirs.{parquet,csv}`, `maharashtra_wrd_reservoir_status_2026.csv` |
| **Groundwater** (`compile_groundwater_data.py`) | 34 districts (CGWB / India-WRIS) | Static baseline (`pre_monsoon_depth_m_bgl`, `post_monsoon_depth_m_bgl`, `water_level_rise_m`, `aquifer_category`, `monitored_stations`). | `data/raw/groundwater/maharashtra_cgwb_groundwater_status.csv` |
| **Crop Statistics** (`compile_crop_statistics.py`) | 51 district-crop-year records (`2018, 2022–2024`) | Static DES APY / MoAFW dataset across 8 crops (Cotton, Soybean, Bajra, Tur, Gram, Rabi Jowar, Sugarcane, Onion). Standalone reference (not merged into `master_panel`). | `data/raw/crops/maharashtra_crop_statistics_post2017.csv` |

### 3.2 Daily Production Ingestion State Machine (`etl/daily_cron_ingestion.py`)
The daily cron pipeline enforces **194-taluka transactional atomicity**:
1. **Backfill Window Discovery:** If `--date` is omitted, queries `SELECT MAX(record_date) FROM daily_weather;` and generates missing dates through yesterday (IST, `UTC+05:30`), capped at `MAX_BACKFILL_DAYS = 14`. Dates within `<= 4` days route to `https://api.open-meteo.com/v1/forecast`; older dates route to `https://archive-api.open-meteo.com/v1/archive`.
2. **Micro-Batch Fetching & Disk Checkpointing:** Queries `BATCH_SIZE` (`INGESTION_BATCH_SIZE` env, default `2`) talukas per request with `TIMEOUT` (`INGESTION_TIMEOUT` env, default `45s`) and `0.2s` sleep. Persists completed talukas to `data/interim/ingest_checkpoints/checkpoint_{target_date}.json` for crash-resume.
3. **5-Attempt Retry & Single-Taluka Degradation:** `fetch_weather_batch_resilient()` retries up to 5 times: HTTP `429` honors `Retry-After` or `5 * 2^(attempt-1)`s; `5xx` waits `3 * attempt`s; network/timeouts wait `2 * attempt`s. If a multi-taluka batch fails, it falls back to single-taluka requests.
4. **Physical Bounds Clamping & Atomicity Gate:** Clamps `precip` `[0, 500]`, `t_max` `[10, 52]`, `t_min` `[0, 38]`, `et0` `[0, 15]`, and `sm` `[0.01, 0.95]`. Raises `RuntimeError` before opening a DB write transaction if `len(weather_records) != 194`.
5. **Transactional Upsert & Live ML Refresh:** Under `conn.autocommit = False`:
   - Upserts `daily_weather` via `psycopg2.extras.execute_values` (`ON CONFLICT (taluka_lgd_code, record_date) DO UPDATE`).
   - Computes each taluka's current dry-day streak (`rainfall_mm < 2.5`) over the trailing 30 days using `ROW_NUMBER() OVER (PARTITION BY taluka_lgd_code ORDER BY record_date DESC)`.
   - Invokes `MahaRainRiskInference().analyze_taluka(str(code))` per taluka, upserts `taluka_risk_latest`, and appends to `taluka_risk_history` (`ON CONFLICT (taluka_lgd_code, as_of_date) DO NOTHING`), then executes `conn.commit()`.

### 3.3 SPI / SPEI Mathematics & Master Panel (`etl/compute_comprehensive_spi.py`, `etl/build_master_panel.py`)
- **Zero-Inflated Gamma SPI (`SPI-1`, `SPI-3`, `SPI-6`; `SPI-12` not implemented):** Following McKee et al. (1993), rolling precipitation totals are fitted to a 2-parameter Gamma distribution (`scipy.stats.gamma.fit(positive_vals, floc=0)`) mixed with zero-rain probability $q = m / n$:
  $$H(x) = q + (1 - q)\,G(x), \qquad Z_{\text{SPI}} = \Phi^{-1}\!\big(\text{clip}(H(x),\, 10^{-5},\, 1 - 10^{-5})\big)$$
  - *Grouping difference:* `etl/compute_spi.py` (on `imd_daily.parquet`) requires `valid >= 5` and `positive >= 3` (else `-2.5`), clips $H(x) \in [10^{-6}, 1-10^{-6}]$, $Z \in [-4.0, 4.0]$, and fits **per taluka and per calendar month**. `etl/compute_comprehensive_spi.py` (used by `etl/pipeline.py` Stage 2 on `openmeteo_monthly.parquet`) treats `<= 0.1` as zero, falls back to z-score if `len(valid) < 4` or Gamma fails, clips $Z \in [-3.8, 3.8]$, and fits **per taluka across all months combined**.
- **WMO Classification (`classify_wmo`):** `>= 2.0` Extremely Wet, `>= 1.5` Very Wet, `>= 1.0` Moderately Wet, `> -1.0` Normal, `> -1.5` Moderate Drought (Watch), `> -2.0` Severe Drought (Alert), `<= -2.0` Extreme Drought.
- **SPEI-3:** Standardized per taluka via z-score of 3-month rolling `water_deficit_p_minus_pet_mm`, clipped to `[-3.8, 3.8]` (no Log-Logistic/GEV fitting).
- **Master Panel Biophysical Engineering (`etl/build_master_panel.py` → `15,908` rows × `58` cols, `2020-01` to `2026-10`):**
  - **Soil Moisture Index (`[5.0, 98.0]`):** `np.clip((mean_soil_moisture_root - 0.12) / (0.40 - 0.12) * 100.0, 5.0, 98.0)` (vertisol wilting point `0.12`, field capacity `0.40`).
  - **Groundwater Depth (`[1.2, 28.0]` m bgl):** Jul–Nov uses `post_monsoon - 0.5 * spi_6`; Dec–Jun uses `pre_monsoon - 0.8 * spi_6`.
  - **Vegetation Condition Index (`[10.0, 96.0]`):** `np.clip(50.0 + 18.0 * spei_3, 10.0, 96.0)`.
  - **Dry-Spell Streak (`max_consecutive_dry_days`):** Max consecutive days with `rainfall_mm < 2.5` per `(taluka_lgd_code, year, month)` from `openmeteo_daily.parquet`.
- **Composite Ground-Truth Risk Matrix (`determine_risk`, `build_master_panel.py:104-125`):**
  | Tier | Label (EN / MR) | Composite Physical Trigger Condition |
  |---|---|---|
  | `4` | Extreme / अति तीव्र दुष्काळ | `spi_3 <= -2.0` **OR** (`spi_3 <= -1.6` & `smi < 25.0`) **OR** (`smi < 20.0` & `dam < 20.0`) |
  | `3` | Severe / तीव्र दुष्काळ | `spi_3 <= -1.5` **OR** (`spi_3 <= -1.2` & `smi < 35.0`) **OR** (`vci < 35.0` & `smi < 30.0`) |
  | `2` | Alert / सतर्कता (मध्यम) | `spi_3 <= -1.0` **OR** (`spi_3 <= -0.8` & `smi < 45.0`) **OR** (`dam < 35.0` & `smi < 40.0`) |
  | `1` | Watch / लक्ष ठेवा (अल्प तूट) | `spi_3 <= -0.5` **OR** `smi < 50.0` |
  | `0` | Safe / सुरक्षित | Otherwise |
- **Pipeline Orchestrator (`etl/pipeline.py`):** Runs `--all` or `--stage {audit,spi,panel,ml,test}`, asserting `194` talukas, `36` districts, and `0` nulls in `drought_risk_category`.

---

## 4. Database & Multi-Tier Caching Architecture

### 4.1 PostgreSQL / Supabase Schema (`db/supabase_schema.sql` & `db/supabase_migration_phase_c.sql`)

```mermaid
erDiagram
    talukas ||--o{ daily_weather : "1:N daily telemetry"
    talukas ||--o| taluka_risk_latest : "1:1 current snapshot"
    talukas ||--o{ taluka_risk_history : "1:N audit ledger"

    talukas {
        INT taluka_lgd_code PK
        TEXT taluka_name
        TEXT taluka_name_mr
        INT district_lgd_code
        TEXT district_name
        TEXT district_name_mr
        TEXT division_name
        TEXT division_name_mr
        DOUBLE latitude
        DOUBLE longitude
        TEXT agro_climatic_zone
        TEXT agro_climatic_zone_mr
        TEXT university_affiliation
        TEXT soil_type
        DOUBLE normal_annual_rainfall_mm
        TEXT major_crops
        TEXT major_crops_mr
    }
    daily_weather {
        INT taluka_lgd_code PK,FK
        DATE record_date PK
        DOUBLE rainfall_mm
        DOUBLE temp_max_c
        DOUBLE temp_min_c
        DOUBLE et0_evapotranspiration_mm
        DOUBLE soil_moisture_root_zone
        SMALLINT is_rainy_day
        TIMESTAMPTZ created_at
    }
    taluka_risk_latest {
        INT taluka_lgd_code PK,FK
        DATE as_of_date
        INT risk_category
        DOUBLE risk_score
        DOUBLE confidence
        TEXT forecast_month
        INT predicted_risk_lead_1
        DOUBLE spi_1
        DOUBLE spi_3
        DOUBLE spi_6
        DOUBLE spei_3
        DOUBLE soil_moisture_index
        INT max_consecutive_dry_days
        DOUBLE district_dam_storage_pct
        DOUBLE groundwater_depth_mbgl
        JSONB shap_summary
        JSONB bilingual_advisory
        TIMESTAMPTZ updated_at
    }
    taluka_risk_history {
        INT taluka_lgd_code PK,FK
        DATE as_of_date PK
        INT risk_category
        DOUBLE risk_score
        DOUBLE confidence
        INT predicted_risk_lead_1
        DOUBLE spi_1
        DOUBLE spi_3
        DOUBLE spi_6
        DOUBLE spei_3
        DOUBLE soil_moisture_index
        INT max_consecutive_dry_days
        DOUBLE district_dam_storage_pct
        DOUBLE groundwater_depth_mbgl
        JSONB shap_summary
        JSONB bilingual_advisory
        TIMESTAMPTZ created_at
    }
```

- **Constraints & Indexes:** `daily_weather.is_rainy_day` enforces `CHECK (is_rainy_day IN (0, 1))`. Indexes: `idx_daily_weather_lookup` on `daily_weather(taluka_lgd_code, record_date DESC)` (duplicated as `idx_daily_weather_taluka_date` in Phase C), `idx_talukas_district` on `talukas(district_name)`, GIN indexes `idx_taluka_risk_shap_gin` and `idx_taluka_risk_advisory_gin` on `taluka_risk_latest`, and `idx_risk_history_date` on `taluka_risk_history(as_of_date DESC)`. No SQL views or RPCs are defined.
- **Bulk Seeding (`etl/seed_local_db.py`):** `TRUNCATE TABLE ... CASCADE` followed by `execute_values` for 194 `talukas`, PostgreSQL `COPY ... FROM STDIN (FORMAT CSV, DELIMITER E'\t')` for 484,224 `daily_weather` rows, and `2026-10` snapshot insertion into `taluka_risk_latest`.

### 4.2 Connection Pooling, SQLi Defense & RLS Hardening (`backend/db.py`, `db/security_hardening.sql`)
- **`DatabasePool` (`backend/db.py:74-162`):** Lazy-initialized singleton wrapping `psycopg2.pool.ThreadedConnectionPool` (`minconn=2`, `maxconn=20`, `connect_timeout=5`, `RealDictCursor`). Enforces `-c statement_timeout=5000 -c idle_in_transaction_session_timeout=10000`. Always calls `conn.rollback()` on exception and in `finally` before `putconn(conn)`.
- **Input Whitelisting:** `VALID_TALUKA_CODES` loads all 194 LGD codes from `lgd_maharashtra_master.csv`; `TalukaCodeValidator` and `DateRangeValidator` (`YYYY-MM-DD`) validate inputs before `%s`-parameterized queries execute.
- **Least-Privilege & RLS:** `supabase_schema.sql` enables RLS (`FOR SELECT USING (true)`) and grants `SELECT` to `anon, authenticated` (`ALL` to `service_role`) on `talukas`, `daily_weather`, `taluka_risk_latest`; `supabase_migration_phase_c.sql` adds RLS to `taluka_risk_history`. `db/security_hardening.sql` & `db/apply_security.py` create login role `maharain_app` (`SELECT`-only, revoking `INSERT, UPDATE, DELETE, TRUNCATE, CREATE`).

### 4.3 Multi-Tier Caching & Offline Fallback (`backend/cache.py` & `backend/services.py`)
`MultiTierCacheManager` (`backend/cache.py:154-444`) implements a thread-safe (`threading.RLock`), Zero-Pickle cache hierarchy:
1. **Tier 2 (`TTLCache(maxsize=500, ttl=21600)`):** 6-hour TTL, LRU eviction. `get()` and `set()` perform `copy.deepcopy()` to prevent caller mutation. `get_or_compute(key, compute_fn)` uses **double-checked locking** (computing outside the lock) and runs `validate_zero_pickle()` (rejecting pickle magic bytes `\x80\x02`–`\x80\x05`, requiring JSON serializability or `BaseModel`).
   - Key formats: `risk:{taluka_lgd_code}:{YYYY-MM-DD}` and `explain:{taluka_lgd_code}:{YYYY-MM-DD}` (helpers `overview_key` and `map_key` exist in `cache.py` but `services.py` uses direct memoization).
2. **Tier 3 (`backend.db.fetch_latest_risk`):** On Tier 2 miss, queries PostgreSQL, parses JSONB fields, tags `source = "tier3_db"`, and promotes to Tier 2.
3. **Offline Fallback (`_compute_in_memory_risk_fallback`):** If PostgreSQL is unavailable, invokes `backend_service.get_taluka_detail()`, tags `source = "in_memory_telemetry_fallback"`, and caches in Tier 2.
4. **Service-Level Caches (`backend/services.py`):** Startup pre-computations `_annotated_geojson`, `_overview_cache`, `_districts_cache`, `_imd_chart_cache`, `_daily_forecasts_map`, plus 1-hour (`3600s`) per-taluka `_forecast_cache` for Open-Meteo responses.

---

## 5. Machine Learning, Forecasting & Explainability (XAI) Engine

### 5.1 Cryptographic Model Integrity (`SEC-06`)
`verify_and_load_artifact()` in `ml/predict.py` and `ml/xai_engine.py` computes the SHA-256 digest of `.joblib` files and verifies it via `secrets.compare_digest()` against env overrides or hardcoded `KNOWN_HASHES` (`EXPECTED_HASH_DROUGHT_MODEL`: `fd79a8ab...77518d523fe7143c3799bc`; `EXPECTED_HASH_FORECASTER`: `737f7bc5...425d39b4a775136a`) before calling `joblib.load()`, raising `PermissionError` on mismatch.

### 5.2 Mode 1: Diagnostic Classifier (`ml/train.py` → `ml/drought_model.joblib`, `15.59 MiB`)
- **Temporal Split & Class Balance:** `master_panel.parquet` (`15,908` rows, class counts `{0: 9148, 1: 2757, 2: 2642, 3: 1149, 4: 212}`), split into `train_df` (`year < 2026`) and `test_df` (`year == 2026`). Train-only medians stored in `feature_medians`.
- **19 Features:** `rainfall_monthly_mm`, `rainy_days`, `temp_max_mean`, `temp_min_mean`, `max_consecutive_dry_days`, `rain_roll_1`, `rain_roll_3`, `rain_roll_6`, `spi_1`, `spi_3`, `spi_6`, `normal_annual_rainfall_mm`, `nino34_anomaly`, `oni`, `dmi`, `district_dam_storage_pct`, `soil_moisture_index`, `vci`, `groundwater_depth_mbgl`.
- **Algorithm & Metrics:** `RandomForestClassifier(n_estimators=250, max_depth=12, min_samples_split=5, class_weight="balanced", oob_score=True, random_state=42)`. Observed artifact metrics: **2026 Accuracy = `97.32%`**, **Macro-F1 = `0.8015`**, **OOB Score = `99.06%`**.
- **Calibrated Policy (`ML-01`):** `p[4] >= 0.20 → 4`, `p[3] >= 0.35 → 3`, `p[2] >= 0.40 → 2`, `p[1] >= 0.45 → 1`, else `argmax(p)`.

### 5.3 Mode 2: 30-Day Forecaster (`ml/train_forecaster.py` → `ml/drought_forecaster.joblib`, `42.01 MiB`)
- **Target:** `drought_risk_lead_1` (`groupby("taluka_lgd_code")["drought_risk_category"].shift(-1)`).
- **31 Features:**
  - *19 Current Telemetry:* `current_risk_tier` (`drought_risk_category`) + 18 core features (excluding `nino34_anomaly`).
  - *4 Velocity Deltas (1-month lag diff per taluka):* `delta_soil_moisture`, `delta_spi3`, `delta_temp_max`, `delta_dam_storage`.
  - *4 Monsoon Phase:* `month_sin`, `month_cos`, `is_monsoon` (`[6,7,8,9]`), `is_kharif_peak` (`[7,8]`).
  - *4 Geo-Physical:* `latitude`, `longitude`, `zone_encoded` (`OrdinalEncoder` on `agro_climatic_zone`), `soil_encoded` (`OrdinalEncoder` on `soil_type`).
- **Champion Selection & Metrics:** Benchmarks `RandomForestClassifier(n_estimators=250, max_depth=14, min_samples_split=4, class_weight="balanced")` vs `HistGradientBoostingClassifier(max_iter=300, learning_rate=0.06, max_depth=10, min_samples_leaf=8, class_weight="balanced")` on 2026 Macro-F1. **Random Forest** won champion selection (`champion_type = "Enhanced Random Forest (250 Trees)"`) with **2026 Accuracy = `79.38%`** and **Macro-F1 = `0.5220`**.
- **Cost-Sensitive Policy (`ML-01`):** `p[4] >= 0.15 → 4`, `p[3] >= 0.25 → 3`, `p[2] >= 0.35 → 2`, `p[1] >= 0.40 → 1`, else `argmax(p)`.

### 5.4 Inference, TreeSHAP XAI & Agronomic Advisory
- **Inference (`MahaRainRiskInference` in `ml/predict.py`):** Maintains O(1) lookup maps (`_by_lgd`, `_by_name`, `_by_name_mr`) and a 6-hour `TTLCache(maxsize=500)`. `analyze_taluka(query, year=2026, month=10)` resolves queries via 5-stage matching (numeric LGD → exact EN → exact MR → substring EN → substring MR), runs Mode 1, passes `diag_pred` as `current_risk_tier` into Mode 2 (defaulting missing delta baselines to `50.0`, `0.0`, `30.0`, `75.0`), and calls `get_farmer_advisory()`.
- **TreeSHAP (`MahaRainRiskXAI` in `ml/xai_engine.py`):** Singleton `get_xai_engine()` pre-compiles `shap.TreeExplainer(self.model)` using artifact `feature_medians` (`PERF-07`). Handles list, 3D, and 2D SHAP tensor outputs, computes relative impact percentages across all 19 features:
  $$\text{Impact}_i(\%) = \frac{|\phi_i^{(c)}|}{\sum_{j=1}^{19} |\phi_j^{(c)}| + 10^{-6}} \times 100$$
  Applies the **`ML-05` Semantic Polarity Fix** (for Class `0` Safe, `sv < 0` is an escalator pulling away from Safe; for Classes `1–4`, `sv > 0` is an escalator) and formats bilingual `farmer_summary` (`top_risk_escalators[:3]`, `top_mitigating_buffers[:1]`) using all 19 `FEATURE_METADATA` entries.
- **Advisory Engine (`ml/advisory_engine.py`):** Deterministically maps all 36 districts to 4 SAUs (`VNMKV Parbhani` [8 districts], `MPKV Rahuri` [10 districts], `PDKV Akola` [11 districts], `BSKKV Dapoli` [7 districts]; default `"MPKV Rahuri"`) and indexes the `5 × 4` bilingual `ADVISORY_MATRIX` (`moisture_conservation`, `foliar_and_nutrients`, `irrigation`, `contingency`, e.g., Tier 2 `1% KNO₃` / `8% Kaolin` spray; Tier 3 bud nipping + `2% Urea + 1% MOP`; Tier 4 irrigation shutdown + Horse Gram/Moth Bean/Bajra contingency).

---

## 6. API, MCP Gateway & TTS Service Design

### 6.1 FastAPI Middleware & Complete REST Endpoint Surface (`backend/main.py` & `backend/schemas.py`)
Requests pass through `CORSMiddleware` (explicit origins + regex for `*.pages.dev`, `*.vercel.app`, `claude.ai`, `chatgpt.com`, `gemini.google.com`, `localhost`), `GZipMiddleware(minimum_size=1000)`, and `security_and_timing_middleware`:
- **Trusted Proxy & Rate Limiting:** `X-Forwarded-For` is trusted only if `request.client.host` is in `TRUSTED_PROXIES` (`127.0.0.1,::1,testclient`). Global `IP_REQUEST_TIMESTAMPS = TTLCache(maxsize=10000, ttl=60.0)` enforces **240 req/min** (`429` with `Retry-After: 60`). `/mcp` enforces **60 req/min** (`maxsize=5000`); `/api/v1/cache/clear` enforces **10 req/min** + `X-Admin-Key` (`secrets.compare_digest` against `ADMIN_API_KEY`).
- **Input Sanitization & Error Envelope:** `sanitize_and_validate_taluka_query()` enforces `1 <= len <= 50` and regex `^[a-zA-Z0-9\s\-_\.,\(\)\u0900-\u097F]+$`. Errors return `ErrorEnvelope {error, detail, timestamp}`.

| Method & Path | Response Schema (`backend/schemas.py`) | Service & Caching Behavior |
|---|---|---|
| `GET /health`, `/api/health` | `HealthResponse` | Executes `SELECT 1 as ping;` if DB env configured; returns taluka/district counts & model labels. |
| `GET /api/talukas`, `/api/v1/talukas` | `List[TalukaSummaryItem]` | Reads sorted in-memory `latest_df` (194 talukas). |
| `GET /api/taluka/{query:path}` | `TalukaDetailResponse` (`30_day_forecast` alias) | `analyze_taluka()` + `_latest_by_name` + 4 `FarmerCards` + `_imd_chart_cache` + `AdvisoryPayload`. |
| `GET /api/analytics/overview`, `/api/v1/state/summary` | `OverviewResponse` | Memoized `_overview_cache` (state averages, `RiskTierDistribution`, top 5 `DroughtHotspotItem`). |
| `GET /api/districts` | `List[DistrictRollupItem]` | Memoized `_districts_cache` (36 districts). |
| `GET /api/compare?taluka1=&taluka2=` | `TalukaComparisonResponse` | Calls `get_taluka_detail` twice and computes `analysis_delta`. |
| `GET /api/map/geojson` | Untyped GeoJSON dict | Returns startup pre-built `_annotated_geojson`. |
| `GET /api/reservoirs` | `List[ReservoirItem]` | Reads `reservoirs_df` (12 major dams). |
| `GET /api/audio/advisory/{query:path}?lang=mr\|en` | `FileResponse` (`audio/mpeg`) | `TTSService.generate_advisory_audio()`, `Cache-Control: public, max-age=86400`. |
| `GET /api/v1/taluka/{query}/risk`, `/api/risk/{query}` | `TalukaRiskResponse` (`frozen=True`) | `MultiTierCacheManager.get_taluka_risk_multitier(code, as_of_date)`. |
| `GET /api/v1/taluka/{query}/explain`, `/api/explain/{query}` | `TalukaExplainResponse` (`frozen=True`) | `run_in_threadpool` + `cache_manager.get_or_compute(explain_key)`. |
| `GET /api/v1/taluka/{query}/adjacent`, `/api/adjacent/{query}` | Untyped JSON dict | `taluka_adjacency.json` + `_latest_by_code` (`max_neighbors` `1..12`, default `6`). |
| `GET /api/v1/forecasts/daily` | Untyped JSON dict | Startup-loaded `forecasts_daily.json` (else `404`). |
| `GET /api/v1/taluka/{query}/forecast`, `/api/forecast/{query}` | `TalukaForecastResponse` (`frozen=True`) | `forecasts_daily.json` → 1h `_forecast_cache` → `httpx.get` Open-Meteo (`3.5s` timeout) + seasonal fallback + Mode 2. |
| `GET /api/v1/cache/stats` | `CacheStatsResponse` | Returns `size, maxsize, ttl_seconds, hits, misses, hit_ratio_pct, tier3_db_hits, in_memory_fallbacks, uptime_seconds`. |
| `POST /api/v1/cache/clear` | JSON `{status, message}` | Admin-key/local-IP gated `cache_manager.clear()`. |
| `GET /` | `FileResponse` (`frontend/index.html`) | `Cache-Control: no-cache, no-store, must-revalidate`. |

### 6.2 Universal Dual-Transport MCP Gateway (`backend/mcp_server.py` & `backend/main.py`)
- **Single-Instance & Memory Hygiene (`mcp==2.3.0`):** `BackendDataService` loads `master_panel.parquet` once and passes `panel_df=self.master_df` into `MahaRainRiskInference`, shares `diag_model`/`diag_artifact` with `get_xai_engine()`, discards raw GeoJSON after building `_annotated_geojson`, and keeps GeoJSON lazy when `MCP_STDIO_MODE=1`. Measured warm FastAPI + TreeSHAP RSS is **`369.14 MB`** (`~142.86 MB` headroom under Render's `512 MB` free tier).
- **OS-Level `stdio` Isolation:** In `--transport stdio` mode (before heavy imports), `os.dup(1)` captures the JSON-RPC fd and `os.dup2(2, 1)` redirects stdout → stderr, passing an `anyio.wrap_file(...)` UTF-8 stream to `stdio_server(stdout=...)` so neither Python `print()` nor native C/OpenMP output can corrupt JSON-RPC framing.
- **Outer ASGI Policy Gateway (`MCPGatewayMiddleware`):** Registered outermost in `app.user_middleware` (index `0`), completely bypassing `BaseHTTPMiddleware` (`240/min` limiter), `CORSMiddleware`, and `GZipMiddleware` for `/mcp` and `/mcp/*`.
  1. **Fail-Closed Host Guard FIRST:** `IS_PROD` defaults to `True` when `ENVIRONMENT` is unset; `ALLOW_DEV_TUNNELS` is `True` only when `not IS_PROD` and explicitly enabled. Rejects disallowed hosts (including `testserver` and tunnels in production) with `421 Misdirected Request` before `OPTIONS` preflight, rate limiting, and `GET /mcp` diagnostics.
  2. **Dedicated Exact-Origin CORS:** Reflects only exact allowed origins (`https://claude.ai`, `https://chatgpt.com`, `https://gemini.google.com`, `https://rainrisk-vcra.onrender.com`, `MCP_ALLOWED_ORIGINS`, plus `http://localhost|127.0.0.1[:port]` outside prod) with `Vary: Origin`, `MCP-Protocol-Version` in `Allow-Headers`, `Mcp-Session-Id` exposed, and `Max-Age: 86400`. Never emits `*` or `*.pages.dev`/`*.vercel.app` wildcards.
  3. **Right-to-Left Trusted-Proxy Limiter:** `get_client_ip()` parses `TRUSTED_PROXY_IPS` CIDRs (keeping `"testclient"` only outside prod) and peels trusted hops from the right of `X-Forwarded-For` (honoring optional `TRUSTED_PROXY_HOPS`). `MCP_RATE_LIMIT_CACHE` + `threading.RLock()` enforces `60 req/min`.
  4. **Lifespan-Only Init & Dual-Accept Routing:** `streamable_http_app` (`max_request_body_size=1MB`, `session_idle_timeout=300`, `max_sessions=50`) and `sse_app` (`max_request_body_size=1MB`) initialize once in `lifespan` without bare `except TypeError:` fallbacks. Dual-accept `GET /mcp` (`Accept: application/json, text/event-stream`, no session ID) no longer falls into legacy SSE.
- **LGD-Verified Location Resolver (`backend/location_resolver.py`):** Separates `TALUKA_ALIASES` and `DISTRICT_ALIASES` (all 36 districts EN/MR/historic, fixing `Buldhana`, `Ahilyanagar`/`Ahmednagar` → `Nagar`, `Aurangabad` vs `Chhatrapati Sambhajinagar`, `Osmanabad` vs `Dharashiv`, `North Solapur`/`South Solapur`, `Nagpur Rural`) with NFC normalization, `TALUKA_QUERY_PATTERN`, and `difflib.SequenceMatcher` fuzzy suggestions.
- **Middleware Audit & Sanitization (`AuditAndSanitizeMiddleware`):** Intercepts `tools/call` via `MCPServer(..., middleware=[...])`, sanitizing Pydantic `ValidationError` and domain/internal errors into MCP-native `CallToolResult(is_error=True, ...)` JSON payloads (zero raw `str(e)` leakage) and emitting structured JSON audit lines to `stderr`. Uses double-checked `LazyServiceManager` (`threading.Lock`) and per-loop `anyio.CapacityLimiter` (`MCP_MAX_CONCURRENCY`, default `2`; `1` for XAI).
- **8 Read-Only Tools (`ToolAnnotations(read_only_hint=True)`) + 2 Static Resources:**
  1. `get_taluka_risk(taluka, year=None, month=None)` (exact historical telemetry, real `drought_probability` & `trend`, `is_latest_calibrated`)
  2. `explain_drought_prediction(taluka, as_of_date=None)` (singleflight memoized TreeSHAP `TTLCache(512, 21600)`, `meta.cache`, `MAX_UNCACHED_XAI_PER_MIN` cap)
  3. `get_bilingual_advisory(taluka, language="both")`
  4. `get_state_drought_summary()`
  5. `get_adjacent_talukas(taluka, max_neighbors=6)`
  6. `get_district_summary(district)`
  7. `compare_talukas(taluka_a, taluka_b)` (trimmed head-to-head, no `chart_history`)
  8. `list_reservoirs(district=None)` (sorted latest dam snapshot)
  - **Resources:** `maharainrisk://talukas` (194-taluka LGD directory), `maharainrisk://status` (verified SHA-256 hashes, dataset coverage, `source_mode`).

### 6.3 Neural TTS Service (`backend/tts_service.py`)
`TTSService` builds a bilingual broadcast script from `meta`, `university_anchor`, and `prescriptive_actions` (`_build_script`), synthesizes audio via `edge_tts.Communicate(..., rate="-4%")` (`mr-IN-ManoharNeural` / `en-IN-PrabhatNeural`) with `gTTS` fallback (`asyncio.to_thread`), and caches MP3s in `frontend/assets/audio/cache/{taluka}_{lang}_{cat}.mp3` using `os.path.commonpath()` traversal protection, `asyncio.Lock` + `_in_flight` task deduplication, and atomic writes (`{filepath}.{pid}_{task_id}.tmp` → `getsize > 1000` → `os.replace`).

---

## 7. Frontend Architecture (`frontend/`)

A **zero-build, zero-bundler** Vanilla JS + CSS Glassmorphism SPA (`frontend/index.html`, 1,722 lines):
- **CSS Modules (`frontend/css/`):** `variables.css` (frosted-glass tokens), `layout.css`, `header.css`, `cards.css`, `panels.css`, `modals.css` (6 modal overlays), `landing.css`.
- **JS Modules (`frontend/js/`, loaded in strict order):**
  1. `state.js`: `API_BASE` auto-detection (`""` on `:8000`, `http://127.0.0.1:8000` on other localhost ports, `https://rainrisk-vcra.onrender.com` in prod), `DEFAULT_INITIAL_DATA` (Paithan), global `state`, and `formatNumber()`.
  2. `map.js`: Leaflet map (`[19.7515, 75.7139]`, `zoom: 7`), OpenStreetMap tiles, `L.geoJSON` (`/api/map/geojson`), `L.circleMarker` pins, zoom-dependent labels (`zoom >= 9`).
  3. `dashboard.js`: Calls `prewarmBackend()` (`/health`), updates SVG risk gauge (`ARC_LENGTH = 204.2`), 4 farmer cards, 30-day stepped SVG, `fetchTalukaExplain()` (top-3 escalators + top-1 buffer), `fetchTalukaAdjacent()` (corridor cards), and `openForecastModal()` (`forecasts_daily.json` + `/forecast` with `6s` `AbortController` timeout). Analytics tab uses pure CSS/HTML/inline-SVG (no Chart.js).
  4. `advisory.js`: Populates main advisory banner and 5-card Smart AI Advisor modal with 3-item FAQ accordion.
  5. `audio.js`: `toggleAudioSpeech()` plays `/api/audio/advisory/{taluka}` (`400ms` debounce) with `window.speechSynthesis` fallback (guarded against non-Marathi voices when `lang === "mr"`), plus `SpeechRecognition` (`mr-IN`/`en-IN`).
  6. `i18n.js`: `applyLanguage()` + `sweepDomNumerals(isMr)` for Devanagari/ASCII conversion.
  7. `app.js`: `DOMContentLoaded` bootstrap, `localStorage` offline cache (`mrr_taluka_{name}`), Haversine GPS snapping (`locateUserTaluka`), and `.txt` report export.
  8. `landing.js`: Scroll parallax and `#dashboard` hash routing.

---

## 8. Security, Verification & QA Architecture

### 8.1 Security Controls Matrix
| ID | Threat / Surface | Implemented Control |
|---|---|---|
| `SEC-01` | Audio path traversal | `lang in {"mr", "en"}` + `os.path.commonpath()` check (`tts_service.py`) |
| `SEC-02` | CORS / DNS rebinding | `DEFAULT_ALLOWED_ORIGINS` + regex + `TransportSecuritySettings` (`/mcp`) |
| `SEC-03` | Unauthenticated cache clear | `X-Admin-Key` via `secrets.compare_digest` + `10 req/min` limit |
| `SEC-04` | Rate-limit memory DoS | Bounded `TTLCache(maxsize=10000, ttl=60)` IP tracking |
| `SEC-06` | Tampered `.joblib` load | Pre-load SHA-256 verification via `secrets.compare_digest` |
| `DB-SQLi` | SQL injection | 194-code LGD whitelist + `YYYY-MM-DD` regex + `%s` parameterization |

### 8.2 Verification & Test Suite
- **`tests/test_critical_fixes.py` & `backend/test_api.py`:** Regression and E2E `TestClient(app)` coverage of `SEC-01`–`SEC-06`, `ML-01`, `ML-05`, `DB-02`, `< 20ms` latency, and `/api/v1/*` contracts.
- **Phased Suites (`test_phase1`–`test_phase10`):**
  - `test_phase1_ml_and_validation.py`: Validates `.joblib` shapes/trees, `master_panel.parquet` (`194` talukas, `>= 10,000` rows), and 4 SAUs.
  - `test_phase2_db_security.py`: 8 SQLi payloads against `fetch_taluka_by_code` + optional 6-gate live PostgreSQL audit.
  - `test_phase3_etl_pipeline.py`: Micro-batching, JSON checkpoint round-trip, clamping, `< 194` atomicity `RuntimeError`.
  - `test_phase4_caching.py`: `< 2ms` hit latency, `deepcopy` anti-mutation, `ZeroPickleViolationError`, 10-thread concurrency, 194-taluka pre-warming.
  - `test_phase5_render_production.py`: `render.yaml`, `Dockerfile` (`USER appuser`, `HEALTHCHECK`), `< 15ms` `/health`.
  - `test_phase6_xai_explainer.py`: 19-feature TreeSHAP (`98%–102%` impact sum), `ML-05` polarity, `< 10ms` cached `/explain`.
  - `test_phase7_mcp_server.py`, `test_phase10_mcp_gateway.py`, `test_mcp_security_and_hardening.py` & `test_full_contracts_and_invariants.py`: 8 read-only `mcp==2.3.0` tools + 2 static resources, full 194-taluka & 36-district invariants, LGD-verified alias separation & NFC fuzzy matching, outer ASGI Host guard (`421` in prod incl. tunnels), exact-origin CORS (no `*`/wildcards), right-to-left XFF spoofing defense, protocol-level error sanitization, historical `2023-08` telemetry parity, singleflight TreeSHAP cache + uncached compute cap, REST 500 sanitization, OS-isolated `stdio` pure JSON-RPC smoke, dual-accept `GET /mcp` routing, `>1 MB` POST rejection, and concurrent `CapacityLimiter` stress (**376/376 passing** across all suites).
  - `test_phase8_frontend_integration.py` & `tests/verify_i18n.js`: GeoJSON `<= 450 KB`, DOM hooks, Haversine GPS, Node `vm` Devanagari/ASCII numeral test.
  - `test_phase9_load_and_production.py` & `tests/load_test.js`: `ThreadPoolExecutor` concurrency (`50` VUs on `/risk`) and `k6` (`p(95) < 200ms`, `rate < 0.01`).

---

## 9. Architectural Trade-offs, Observed Code-vs-Doc Drift & Scaling Roadmap

### 9.1 Key Engineering Trade-offs
1. **Parquet + In-Memory ML Fallback vs. Pure DB Dependency:** Co-locating `master_panel.parquet` and `.joblib` artifacts guarantees resilience during free-tier Postgres/Render cold starts at the expense of higher container RAM (~400+ MB).
2. **Random Forest vs. Gradient Boosting (Mode 2):** `RandomForestClassifier` outperformed `HistGradientBoostingClassifier` on 2026 Macro-F1 (`0.5220`) while keeping Mode 1 compatible with exact `TreeExplainer`.
3. **Zero-Build Vanilla JS vs. React/Vite:** Removes Node build steps from Docker/Render while requiring manual DOM i18n sweeps (`sweepDomNumerals`).
4. **Pre-Computed Daily Forecasts + 1h Cache:** GitHub Actions pre-builds `forecasts_daily.json` at `06:00 AM IST` to shield against upstream Open-Meteo `429` throttling.

### 9.2 Observed Technical Debt & Code-vs-Doc Drift
1. **`MODEL_CARD.md` Drift:** Claims `2014–2023` training data, Mode 1 `98.0%` acc / `0.96` F1 (`12.2 MB`), and Mode 2 `"Balanced Gradient Boosted Trees"` `77.2%` acc / `0.74` F1 (`28.0 MB`). Live code trains on **2020–2025** (tested on **2026**), Mode 1 is **`97.32%` acc / `0.8015` F1 (`15.59 MiB`)**, and Mode 2 is **`RandomForestClassifier` at `79.38%` acc / `0.5220` F1 (`42.01 MiB`)**.
2. **`XAI_PRODUCTION_PLAYBOOK.md` & `API_DOCUMENTATION.md` Drift:** Playbook describes 3 grouped drivers and 8 metadata entries; `ml/xai_engine.py` returns **19 individual features** with the `ML-05` fix. `API_DOCUMENTATION.md` states `120 req/min`; `backend/main.py` enforces **`240 req/min`**.
3. **SQL Schema & Index Parity:** `db/security_hardening.sql` drops `idx_risk_shap_gin` / `idx_risk_advisory_gin`, whereas `db/supabase_schema.sql` names them `idx_taluka_risk_shap_gin` / `idx_taluka_risk_advisory_gin`. `taluka_risk_history` RLS/grants live in `supabase_migration_phase_c.sql` rather than `supabase_schema.sql`, and Phase C duplicates `idx_daily_weather_lookup` as `idx_daily_weather_taluka_date`.
4. **SPI Grouping & Runtime Version:** `compute_spi.py` fits Gamma per `(taluka, month)`, whereas `compute_comprehensive_spi.py` fits per `taluka` across all months. `runtime.txt` specifies `python-3.11.9` vs `3.13` in `Dockerfile`/`render.yaml`.
5. **Minor Code Hygiene:** `ml/predict.py` uses `Dict[...]` local annotations without importing `Dict`; `tests/test_phase1_ml_and_validation.py` passes `smi`/`dam_pct` positionally into `primary_crop`/`smi` in `get_farmer_advisory()`.

### 9.3 Scaling Roadmap
- **Tier 2 Cache:** Externalize `MultiTierCacheManager` to **Redis** for multi-worker `uvicorn` scaling while preserving the Zero-Pickle JSON contract.
- **Database:** Migrate `daily_weather` to **TimescaleDB** hypertables and `talukas` to **PostGIS**, replacing blocking `psycopg2` with `asyncpg`.
- **Live Telemetry:** Replace synthetic/calibrated IMD and reservoir generators (`fetch_imd.py`, `fetch_reservoirs.py`) with automated IMD NetCDF (`imdlib`), MODIS/Sentinel-2 NDVI/VCI, and live WRD dam telemetry.
