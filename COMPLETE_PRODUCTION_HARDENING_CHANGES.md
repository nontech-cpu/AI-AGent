# SapticAI — Complete Production Hardening & Verification Consolidated Record

**Branch / Baseline:** `main` @ `5a2cf67`  
**Updated:** `2026-12-07`  
**Deploy / Git Push Status:** **Local-only changes** (no `git push`, no Render deploy, no live Neon DB writes, `.env` untouched)

> This single file consolidates every implementation change, test addition/fix, resource measurement, and deployment requirement completed across **Phases 1–4** and **Final Production Verification** (also tracked per-phase in [PRODUCTION_HARDENING_MASTER_TRACKER.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PRODUCTION_HARDENING_MASTER_TRACKER.md)).

---

## 1. Complete Summary of Engineering Changes (All Phases + Final Verification)

### Phase 1 — Action Safety, Multi-Action Confirmations & Durable Idempotency
- **[agent/tool_metadata.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/tool_metadata.py):** Added missing `manage_invites` (`80/80` tool metadata coverage); enforced fail-closed handling for unlisted tools (`TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE`, blocked in `validate_tool_call_parameters()`).
- **[core/idempotency.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/idempotency.py):** Added durable PostgreSQL + SQLite-compatible table `action_idempotency_keys` (`UNIQUE idempotency_key`), `claim_execution_slot()`, `mark_idempotency_unknown()`, and `release_idempotency_slot()` so duplicate writes, restarts, and mid-request crashes (`unknown_outcome`) cannot trigger blind duplicate external side effects.
- **[state/pending.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/state/pending.py):** Added `pending_action_groups` + grouped pending columns (`group_id`, `action_uid`, `risk_level`, `idempotency_key`, `execution_result`, `error_code`, `slot_index`), `get_pending_actions()`, `select_target_pending_actions()`, `execute_pending_group()`, and atomic `_acquire_pending_action_lock()` (ownership check, expiry check, `pending -> executing` lock, durable idempotency).
- **[agent/tools.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/tools.py):** Wired durable idempotency + unlisted tool blocking into `execute_tool()`, added pre-connector `_verify_recipients_provenance()` for `send_email` & `create_meeting` attendees, and attached `provenance` to `get_contact`.
- **[agent/loop.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/loop.py) & [agent/prompt.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/prompt.py):** Enabled multi-action confirmation queueing under `turn_group_id` without overwriting sibling confirmations, deterministic `format_companion_tool_receipts()`, and compact `_get_pending_str()`.

### Phase 2 — 512 MB RAM Safety & PostgreSQL Persistence
- **[core/cache.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/cache.py):** *(New)* Implemented zero-dependency thread-safe `BoundedTTLCache` (`OrderedDict` + `RLock`) with LRU eviction, TTL expiration, `invalidate_user()`, and `get_all_cache_metrics()`.
- **Bounded 30 Global Mutable Caches:** Converted module-level global dictionaries across [db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py) (10 caches), [google_services.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/google_services.py), [agent/prompt.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/prompt.py), [api/v1/endpoints.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/api/v1/endpoints.py), [memory/retrieval.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/memory/retrieval.py), [memory/store.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/memory/store.py), [services/relationship_service.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/services/relationship_service.py), [services/embeddings.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/services/embeddings.py), [state/active_context.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/state/active_context.py), [state/pending.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/state/pending.py), [state/timeline.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/state/timeline.py), [core/email_verifier.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/email_verifier.py), [core/file_dispatch.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/file_dispatch.py), and [main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py).
- **Database Pool Hardening ([db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py)):** Lowered pool defaults from `15 + 25` to `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT=15`, `DB_POOL_RECYCLE=180`, `DB_POOL_PRE_PING=True` + added `get_db_pool_metrics()`.
- **PostgreSQL-Only Prod Verification:** Guarded `sqlite3.connect(WEB_VERIFY_DB)` calls in [main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py), [db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py), and [api/v1/endpoints.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/api/v1/endpoints.py) with `dialect.name != "postgresql"`.
- **Lazy Heavy Libraries ([file_generator.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/file_generator.py), [core/payment_engine.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/payment_engine.py)):** Deferred `openpyxl`, `reportlab`, `qrcode`, and `PIL` imports until demand.

### Phase 3 — Hardcoding Removal & Security Hardening
- **Removed Developer Telegram IDs (`1758056012`, `1234828592`):** Cleaned [db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py) (`_CONSENTED_CHAT_IDS_CACHE`, SQLite `identity_links` seed, `get_all_active_telegram_users()` fallback), [heartbeat.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/heartbeat.py) (`get_active_target_chat_ids()`, `TARGET_CHAT_IDS`), [main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py) (DB-based startup warmup), and [services/frontier_router.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/services/frontier_router.py) (`resolve_chat_id()` now verifies `Bearer sapp_...` `cid` claims & fails closed `401`/`403`).
- **Removed Ngrok & Wildcard CORS:** Removed `tightly-barbell-creamed.ngrok-free.dev` defaults and wildcard `netlify.app|github.io|vercel.app|onrender.com` regex from [main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py) and [connectors/](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/connectors/calendar.py); added explicit origin/redirect helpers (`get_allowed_cors_origins()`, `get_allowed_cors_origin_regex()`, `get_frontend_connect_url()`) and production fail-closed `_app_signing_secret()` in [core/security.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/security.py).
- **Removed Hardcoded OAuth Fallback Secrets:** Removed `"peculiar_github_oauth_fallback_secret"`, `"peculiar_notion_oauth_fallback_secret"`, hardcoded Notion `NOTION_CLIENT_ID`/`NOTION_CLIENT_SECRET`, and hardcoded callback fallbacks in [github_auth.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/github_auth.py), [notion_auth.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/notion_auth.py), and [google_auth.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/google_auth.py); enforced production HTTPS callback validation.

### Phase 4 — Resource Profiles, Readiness & Observability
- **[core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py):** *(New)* Implemented scaling tiers (`free_512mb`, `starter_2gb`, `standard_4gb`, `worker_pro`) with explicit env override precedence, zero-dependency live RSS measurement (`get_process_memory_mb()` via Linux `/proc/self/statm` & Windows `K32GetProcessMemoryInfo`), and `get_resource_snapshot()`.
- **[main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py) & [api/v1/admin.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/api/v1/admin.py):** Enriched `GET /health` and `GET /api/v1/admin/overview` with `resources`, `db_pool`, and `caches`; added fail-closed `GET /health/ready` (`503` when DB/LLM unready) and admin-only `GET /api/v1/admin/system/health` (`pending_actions_by_status`, `idempotency_keys_by_status`).

### Final Production Verification — Deferred Bug Fixes, Postgres Integration & Guards
- **P1-005 ([agent/verifier.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/agent/verifier.py), [tests/test_live_calendar_and_language_resolution.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_live_calendar_and_language_resolution.py)):** Added `_EQUIVALENT_MUTATING_ACTIONS` in `verify_and_ground_reply` Check 2A so same-domain `update_reminder -> create_reminder` recovery is accepted cleanly while cross-domain error claims fail closed; updated `2026-11-12` fixtures to dynamic future dates and added cross-domain negative regression test.
- **P2-004 ([tests/test_payment_and_upi_qr.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_payment_and_upi_qr.py)):** Replaced hardcoded `due_date="2026-12-01"` with `timeutil.today(IST) + timedelta(days=5)`.
- **P3-004 ([tests/test_multiturn_e2e_journeys.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_multiturn_e2e_journeys.py)):** Updated outdated SEO assertion (`"location address website"`) to match actual Google Places query builder (`"kmall in jodhpur"`, `"shopping malls in jodhpur"`).
- **512 MB Local-ML Hard Guard ([core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py), [services/embeddings.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/services/embeddings.py), [memory/store.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/memory/store.py)):** Added `is_local_ml_allowed()` requiring BOTH `memory_budget_mb >= 1800` (non-free tier) AND explicit opt-in (`DISABLE_LOCAL_EMBEDDINGS=0` / `ENABLE_LOCAL_EMBEDDINGS=1`).
- **Mode B External Scheduler Trigger ([main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py)):** Added authenticated `POST /internal/cron/tick` (`X-Cron-Secret` / `Bearer` verified with `hmac.compare_digest` against `CRON_SECRET` / `WEBHOOK_SECRET`), running idempotent reminder catch-up without duplicate sends.
- **Render Environment & Scheduling Docs ([DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md)):** Full 4-tier env var matrix, Manual Render Dashboard checklist, and Mode A / Mode B / Mode C scheduling trade-offs.

---

## 2. Modified & Created Files Inventory

- **Modified Runtime Files (`32`):**
  `agent/loop.py`, `agent/prompt.py`, `agent/tool_metadata.py`, `agent/tools.py`, `agent/verifier.py`, `api/v1/admin.py`, `api/v1/endpoints.py`, `connectors/calendar.py`, `connectors/drive.py`, `connectors/gmail.py`, `connectors/notion.py`, `core/email_verifier.py`, `core/file_dispatch.py`, `core/idempotency.py`, `core/payment_engine.py`, `core/security.py`, `db.py`, `file_generator.py`, `github_auth.py`, `google_auth.py`, `google_services.py`, `heartbeat.py`, `main.py`, `memory/retrieval.py`, `memory/store.py`, `notion_auth.py`, `services/embeddings.py`, `services/frontier_router.py`, `services/relationship_service.py`, `state/active_context.py`, `state/pending.py`, `state/timeline.py`
- **Modified Test Files (`7`):**
  `tests/conftest.py`, `tests/test_live_calendar_and_language_resolution.py`, `tests/test_multiturn_e2e_journeys.py`, `tests/test_oauth_security.py`, `tests/test_payment_and_upi_qr.py`, `tests/test_phase7_deployment_and_resilience.py`, `tests/test_security_hardening.py`
- **New Code & Test Files (`8`):**
  - [core/cache.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/cache.py)
  - [core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py)
  - [tests/test_phase1_action_safety.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase1_action_safety.py)
  - [tests/test_phase2_ram_and_persistence.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase2_ram_and_persistence.py)
  - [tests/test_phase3_hardcoding_and_security.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase3_hardcoding_and_security.py)
  - [tests/test_phase4_observability_and_parity.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase4_observability_and_parity.py)
  - [tests/test_postgres_concurrency_and_locking.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_postgres_concurrency_and_locking.py)
  - [tests/test_runtime_memory_and_concurrency.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_runtime_memory_and_concurrency.py)
- **New / Updated Documentation Files (`8`):**
  - [COMPLETE_PRODUCTION_HARDENING_CHANGES.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/COMPLETE_PRODUCTION_HARDENING_CHANGES.md) *(this file)*
  - [PRODUCTION_HARDENING_MASTER_TRACKER.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PRODUCTION_HARDENING_MASTER_TRACKER.md)
  - [FINAL_PRODUCTION_VERIFICATION_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/FINAL_PRODUCTION_VERIFICATION_CHANGELOG.md)
  - [DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md)
  - [PHASE_1_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_1_CHANGELOG.md), [PHASE_2_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_2_CHANGELOG.md), [PHASE_3_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_3_CHANGELOG.md), [PHASE_4_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_4_CHANGELOG.md)

---

## 3. Verified Numbers & Remaining Actions

| Check | Observed Value |
|---|---|
| **Pytest Cross-Phase Run (23 suites)** | **`209 passed, 5 skipped, 0 failed`** (`134.57s`) |
| **Skipped Tests Detail** | `5` tests in `test_postgres_concurrency_and_locking.py` (`TEST_DATABASE_URL` not set locally; safely guards against prod Neon DB) |
| **RSS Measurements (`free_512mb`)** | Cold **`44.18 MB`** $\rightarrow$ Import **`78.05 MB`** $\rightarrow$ Warm HTTP **`83.31 MB`** $\rightarrow$ Cache-Populated **`85.16 MB`** (`budget=450 MB`, `pressure="ok"`, `HEAVY=[]`) |
| **Tools / Groups / Routes Parity** | **`80` tools**, **`24` tool groups**, **`181` flattened FastAPI routes**, `narrow_tools_for_turn` & `core/token_budget.py` intact |
| **Next Manual Steps Before Deploy** | (1) Review git diff & push/deploy when ready; (2) Verify Render Dashboard env vars from `DEPLOYMENT.md`; (3) Optionally run `test_postgres_concurrency_and_locking.py` against an isolated `TEST_DATABASE_URL` |
