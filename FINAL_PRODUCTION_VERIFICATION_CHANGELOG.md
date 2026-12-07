# Final Production Verification & Remaining Issues Resolution Changelog

**Date:** 2026-12-07
**Scope:** Resolution of remaining tracker items (`P1-005`, `P2-004`, `P3-004`), isolated PostgreSQL concurrency/locking integration suite (`TEST_DATABASE_URL`), full Render environment variable audit & classification, runtime RSS/concurrency & 512 MB local-ML hard-guard verification, Mode B authenticated scheduler tick + catch-up verification, and 23-suite Cross-Phase Final Regression Review.

---

## 1. Issues Resolved & Implementation Changes

### 1.1 Tracker Audit (`Attention Item 1`)
- Confirmed [PRODUCTION_HARDENING_MASTER_TRACKER.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PRODUCTION_HARDENING_MASTER_TRACKER.md) contains one authoritative Phase 4 status (`COMPLETED`) matching [core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py), [PHASE_4_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_4_CHANGELOG.md), [DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md), and [tests/test_phase4_observability_and_parity.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase4_observability_and_parity.py).

### 1.2 Previously Deferred Issues (`P1-005`, `P2-004`, `P3-004`)
- **P1-005** ([agent/verifier.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/verifier.py), [tests/test_live_calendar_and_language_resolution.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_live_calendar_and_language_resolution.py)):
  - Diagnosed real production bug in `verify_and_ground_reply` Check 2A: when `update_reminder` failed with `reminder_not_found` and fallback `create_reminder` succeeded in the same turn, Check 2A rejected the grounded success reply because `"update_reminder"` did not substring-match `"create_reminder"`. Added explicit same-domain equivalence (`_EQUIVALENT_MUTATING_ACTIONS`) for reminder & calendar fallback pairs while keeping cross-domain errors fail-closed.
  - Replaced hardcoded past `due_date="2026-11-12"` fixtures in 2 tests with deterministic future dates (`timeutil.today(IST) + timedelta(days=5)`).
  - Added negative cross-domain regression test (`test_verifier_still_rejects_cross_domain_error_when_unrelated_action_succeeded`) proving failed `send_email` + succeeded `save_note_or_fact` still rejects `"I have sent the email successfully."`.
- **P2-004** ([tests/test_payment_and_upi_qr.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_payment_and_upi_qr.py)):
  - Updated `test_future_scheduled_payment_does_not_disturb_payer_today` from hardcoded `"2026-12-01"` to dynamic `(timeutil.today(IST) + timedelta(days=5)).isoformat()`, preserving timezone & payer non-notification assertions.
- **P3-004** ([tests/test_multiturn_e2e_journeys.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_multiturn_e2e_journeys.py)):
  - Inspected `utilities.py:find_nearby_places`: runtime cleanly queries Google Places (`"kmall in Jodhpur"` for specific venues, `"shopping malls in Jodhpur"` for generic malls); legacy assertion `"location address website"` was outdated SEO drift and was updated to assert both specific and generic Google Places query formatting.

### 1.3 Isolated PostgreSQL Concurrency Suite (`Attention Item 3`)
- Created [tests/test_postgres_concurrency_and_locking.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_postgres_concurrency_and_locking.py):
  - Targets only isolated `TEST_DATABASE_URL` and raises `RuntimeError` if `PROD_DB_FINGERPRINT` appears in the URL (safely skipped when `TEST_DATABASE_URL` is unset).
  - Covers concurrent `claim_execution_slot`, concurrent `execute_pending_action`, multi-action group independence (`execute_pending_group`), `unknown_outcome` blocking, mid-transaction rollback, and `FOR UPDATE OF r SKIP LOCKED` disjoint reminder worker claims.

### 1.4 512 MB Local-ML Hard Guard, Mode B External Cron & Runtime Memory Telemetry (`Attention Items 4, 5 & 6`)
- **[core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py)**, **[services/embeddings.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/services/embeddings.py)**, **[memory/store.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/memory/store.py)**:
  - Added `is_local_ml_allowed()` requiring BOTH `memory_budget_mb >= 1800` (non-free tier) AND explicit opt-in (`DISABLE_LOCAL_EMBEDDINGS=0` or `ENABLE_LOCAL_EMBEDDINGS=1`), preventing FastEmbed/ONNX loading on 512 MB Free even under accidental env misconfiguration.
- **[main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py)**:
  - Added Mode B authenticated external scheduler endpoint `POST /internal/cron/tick` protected by `hmac.compare_digest` against `CRON_SECRET` / `WEBHOOK_SECRET` (`401` on invalid/missing, `503` if unconfigured) dispatching idempotent `run_reminders(is_catchup=True)`.
- **[DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md)**:
  - Audited and documented all runtime env vars into Startup Mandatory, Per-Integration, Optional/Tuning, and Dev/Test-Only tiers + Manual Render Dashboard Checklist + Mode A / Mode B / Mode C scheduling trade-offs.
- **[tests/test_runtime_memory_and_concurrency.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_runtime_memory_and_concurrency.py)**:
  - Added runtime verification for multi-stage RSS, concurrent LRU/TTL/user-isolated cache pressure, `is_local_ml_allowed()` 512 MB lock, `/internal/cron/tick` security, and repeated catch-up deduplication.

---

## 2. Final Verification Results

- **Runtime Memory Stages (`free_512mb`, `DISABLE_LOCAL_EMBEDDINGS="1"`, `sqlite:///:memory:`):**
  - Cold startup RSS (before `import main`): **`44.18 MB`**
  - Import startup RSS (after `import main`): **`78.05 MB`**
  - Warm HTTP RSS (after `TestClient(app).get("/health")`): **`83.31 MB`**
  - Cache-populated RSS (all 30+ `BoundedTTLCache` instances saturated): **`85.16 MB`**
  - Memory Budget / Pressure: **`450 MB`** (`pressure="ok"`, `~18.9%` utilization)
- **Syntax Compile (`py_compile`):** Passed (`0` errors).
- **23-Suite Cross-Phase Regression (`.\venv\Scripts\python.exe -m pytest -m "not live_llm" ...`):**
  - **`209 passed, 5 skipped, 0 failed`** (`134.57s`)
  - *(5 skipped = `tests/test_postgres_concurrency_and_locking.py`, awaiting isolated `TEST_DATABASE_URL` PostgreSQL instance.)*
- **Registry & Route Parity:** `80` registered tools, `24` tool groups, `181` flattened FastAPI routes (`>= 153`, including `/health/ready`, `/api/v1/admin/system/health`, and `POST /internal/cron/tick`), `narrow_tools_for_turn` + `core/token_budget.py` + `DISABLE_LOCAL_EMBEDDINGS="1"` preserved, `.env` untouched.
