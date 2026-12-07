# Pre-Deployment Validation, PostgreSQL Audit & Staging Readiness Changelog

**Date:** `2026-12-07`  
**Baseline:** `main` @ `5a2cf67` (with local hardening Phases 1–4 + Final Verification applied, unpushed/undeployed)  
**Release Classification:** **`C. STAGING READY`** *(V5-002 resolved on isolated Neon PostgreSQL 18.7)*

---

## 1. Key Audits & Targeted Fixes Applied

- **Priority 1 — Isolated PostgreSQL Verification ([tests/test_postgres_concurrency_and_locking.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_postgres_concurrency_and_locking.py), [db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py#L862-L872)):**
  - Verified strictly against isolated Neon PostgreSQL 18.7 (`ep-restless-feather-bdguxbwm.c-8.us-east-2.aws.neon.tech`, DB `neondb`), non-production (`PROD_DB_FINGERPRINT` & `DATABASE_URL` mismatch enforced; zero credentials stored/printed).
  - Live Postgres execution exposed missing `sent BOOLEAN DEFAULT false` on synthetic `reminders` table; added additive `ALTER TABLE reminders ADD COLUMN IF NOT EXISTS sent BOOLEAN DEFAULT false;` inside `db._init_reminders_scheduler_columns()`, scoped test cleanup strictly to synthetic `910000100–910000199` rows, and tuned remote TLS waits.
  - Added per-loop `_CRON_LOOP_LOCKS` (`weakref.WeakKeyDictionary`) in `main.py` around `/internal/cron/tick` and verified ASGI concurrency cleanly in `test_staging_smoke.py`.
- **Priority 2 — Cron Endpoint & Scheduler Safety ([main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py#L6565-L6595)):**
  - Confirmed only one cron endpoint exists (`POST /internal/cron/tick`).
  - Added `asyncio.wait_for(..., timeout=25.0)` bound plus non-leaking `504` / `500` exception handlers (`uvicorn` exception logged cleanly without returning DB/secret internals).
- **Priority 3 — Additive Migrations Compatibility ([core/idempotency.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/idempotency.py#L67-L85)):**
  - Split PostgreSQL `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` into separate `conn.execute(...)` statements for strict driver compatibility; verified legacy `pending_actions` rows (`NULL` group/slot columns) and 3x repeated initializations succeed cleanly on SQLite.
- **Priority 4–6 — Diff, Parity, Render Audit & 512 MB Safety:**
  - Confirmed `80` tools, `24` tool groups, `MISSING_META=0`, `181` flattened routes, all connectors preserved, `narrow_tools_for_turn` + `core/token_budget.py` + `DISABLE_LOCAL_EMBEDDINGS="1"` preserved, `.env` and `render.yaml` untouched, `0` hardcoded runtime secrets/IDs/ngrok/wildcards.
- **Staging Preparation ([STAGING_RELEASE_CHECKLIST.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/STAGING_RELEASE_CHECKLIST.md), [tests/test_staging_smoke.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_staging_smoke.py), [DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md)):**
  - Added staging smoke suite covering health/readiness, zero secret leaks, legacy migration compat, webhook/cron/admin/CORS security, concurrent cron tick dedupe, 20-request HTTP burst memory headroom (`< 450 MB`), pending group receipts, OAuth URL builders, and mocked Cloud memory embeddings.

---

## 2. Final Regression Results Observed
- **`py_compile`:** Exit code `0` (`main.py`, `db.py`, `tests/test_staging_smoke.py`, `tests/test_postgres_concurrency_and_locking.py`).
- **Isolated PostgreSQL 18.7 Standalone (`test_postgres_concurrency_and_locking.py`):** **`6 passed, 0 skipped, 0 failed`** (`152.12s`).
- **Isolated PostgreSQL Repeat Concurrency Pass (`test_pg_A`, `test_pg_B`, `test_pg_E`):** **`3 passed, 0 failed`** (`79.60s`).
- **Full 24-Suite Cross-Phase Regression (with isolated PostgreSQL active):** **`221 passed, 0 skipped, 0 failed`** (`317.52s`).
