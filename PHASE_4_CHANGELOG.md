# Phase 4 Changelog — Resource Profiles, Observability & Cross-Phase Final Review

**Date:** 2026-12-07
**Phase:** Phase 4 of 4 (`SAPTICAI — MASTER ENGINEERING DIRECTIVE V3`)
**Scope:** Configuration-driven vertical/horizontal hardware scaling profiles (`RESOURCE_PROFILE`), zero-dependency live RSS telemetry, `/health` & `/health/ready` readiness probes, `/api/v1/admin/overview` + `/api/v1/admin/system/health` observability, deployment guide, and 18-suite Cross-Phase Final Regression Review.

---

## 1. Summary of Changes

### 1.1 Resource-Adaptive Scaling Profiles
- **[core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py)** *(new)*
  - Defined `ResourceProfile` tiers: `free_512mb` (default: `memory_budget_mb=450`, `db_pool_size=5`, `db_max_overflow=5`, `max_workers=1`, `disable_local_embeddings=True`), `starter_2gb`, `standard_4gb`, and `worker_pro`.
  - Unknown `RESOURCE_PROFILE` names warn and fail safe to `free_512mb`.
  - Explicit env vars (`MEMORY_BUDGET_MB`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`, `DISABLE_LOCAL_EMBEDDINGS`, `MAX_WORKERS`, `CACHE_SCALE`, `ENABLE_LOCAL_RERANKER`) always override profile defaults.
  - Added zero-dependency live memory measurement `get_process_memory_mb()` (Linux `/proc/self/statm`, Windows `K32GetProcessMemoryInfo`, POSIX `resource`) and `get_resource_snapshot()` (`rss_mb`, `memory_utilization_pct`, `memory_pressure`).
- **[db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py)**
  - Wired `_RESOURCE_PROFILE = _get_resource_profile()` defaults into `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`, and included `"resource_profile"` in `get_db_pool_metrics()`.

### 1.2 Health, Readiness & Admin Operations Observability
- **[main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py)**
  - Enriched `GET /health` (preserving all existing fields) with `resources` (`profile`, `rss_mb`, `memory_budget_mb`, `memory_pressure`, `max_workers`), `db_pool`, `caches` (`total_caches`, `total_entries`, `total_evictions`), and `embeddings.local_disabled`.
  - Added `GET /health/ready` fail-closed readiness probe returning `503` if database connectivity or LLM API keys are unavailable.
- **[api/v1/admin.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/api/v1/admin.py)**
  - Added `resources`, `db_pool`, and `caches` to `GET /api/v1/admin/overview` (all existing keys intact).
  - Added admin-authenticated `GET /api/v1/admin/system/health` exposing live resource snapshot, DB pool telemetry, full `get_all_cache_metrics()`, `pending_actions_by_status`, and `idempotency_keys_by_status`.
- **[DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md)** *(new)*
  - Documented Render Free 512 MB constraints, upgrade profile matrix, fail-closed security env vars, and health/observability endpoints.

---

## 2. Cross-Phase Verification & Observed Metrics

- **Test Suite Created:** [tests/test_phase4_observability_and_parity.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase4_observability_and_parity.py)
- **Startup Resource & Parity Measurement (`sqlite:///:memory:`, `DISABLE_LOCAL_EMBEDDINGS="1"`):**
  - Cold `import main` duration: **`1772.4 ms`**
  - Process RSS (`get_resource_snapshot()["rss_mb"]`): **`80.11 MB`** (Budget: `450 MB`, Profile: `free_512mb`)
  - Heavy modules loaded on startup (`openpyxl`, `reportlab`, `matplotlib`, `streamlit`, `fastembed`, `PIL`, `qrcode`): **`[]`**
  - Registered bounded caches: **`30`**
  - DB Pool defaults: **`5 + 5`** (`free_512mb`)
  - Parity: **`80` tools**, **`24` tool groups**, **`178` flattened routes** (`>= 153`), `narrow_tools_for_turn` + `evaluate_turn_token_health` intact.
- **Cross-Phase 18-Suite Pytest Run (`.\venv\Scripts\python.exe -m pytest`):**
  - Suites executed: `test_phase1_action_safety.py`, `test_phase2_ram_and_persistence.py`, `test_phase3_hardcoding_and_security.py`, `test_phase4_observability_and_parity.py`, `test_security_hardening.py`, `test_oauth_security.py`, `test_no_hardcoding.py`, `test_token_optimization_and_cache.py`, `test_pending_state.py`, `test_device_sessions.py`, `test_frontier_memorae.py`, `test_phase7_deployment_and_resilience.py`, `test_notion_advanced.py`, `test_api_endpoints.py`, `test_connected_email_intelligence.py`, `test_document_generation_and_delivery.py`, `test_glass_tower_features.py`, `test_part2_architecture_fixes.py`
  - Result: **`167 passed, 0 failed`** (`112.03s`).
