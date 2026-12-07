# SapticAI — Production Hardening Master Tracker

> **Single Cumulative Engineering Record** across Phase 1 → Phase 4.  
> Updated strictly with directly verified repository state, code locations, tests, and metrics.

---

## A. Project Baseline

| Metric / Component | Observed Baseline Value |
|---|---|
| **Git Branch** | `main` |
| **Git HEAD** | `5a2cf67` (`fix(email): heal processed_user_emails schema, add atomic fingerprint dedupe & filter job-board promos`) |
| **Working Tree** | Tracked files clean; untracked: `SapticAI_Invite_Cohort_System_Guide.pdf`, `SapticAI_Token_Architecture_and_Cost_Report.pdf`, `SapticAI_Token_and_Prompt_Optimization_Strategy.pdf` |
| **Discrepancy vs Docs** | `BEST_COMMIT.md` references Snapshot 5 (`3f77b93`) as latest; actual `main` HEAD is `5a2cf67` |
| **Hosting (`render.yaml` + Render API)** | Render Web Service (`peculiar-ai-backend`, `plan: free`, `numInstances: 1`, ~512 MB RAM, shared CPU, sleeps after 15m inactivity, ephemeral disk) |
| **Python & Server** | Python `3.11.9` (Render) / local `3.13`, `uvicorn main:app --host 0.0.0.0 --port $PORT` |
| **Database** | Neon PostgreSQL (`DATABASE_URL`); local unit tests default to SQLite `:memory:` |
| **App Python Files (excl. tests/venv)** | `131` |
| **Test Files (`tests/`)** | `114` (`test_*.py`) |
| **Registered Tools (`agent/tools.py`)** | `80` (`TOOL_DEFINITIONS`) |
| **Tool Groups (`agent/tools.py`)** | `24` (`TOOL_GROUPS`) |
| **Tool Metadata (`agent/tool_metadata.py`)** | `85` entries (`manage_invites` missing from `TOOL_METADATA`; unlisted tools previously defaulted to `TOOL_RISK_READ`) |
| **FastAPI Routes** | `153` (`91` in `api/v1/endpoints.py`, `17` in `api/v1/admin.py`, `45` in `main.py`) |
| **Preserved Core Systems** | `DISABLE_LOCAL_EMBEDDINGS="1"`, `services/embeddings.py` (Cloud Gemini 384-dim, `_EMBED_CACHE` max 1000), `db.py` `FOR UPDATE SKIP LOCKED`, `core/token_budget.py`, `core/email_verifier.py`, `core/rate_limiter.py`, `narrow_tools_for_turn`, `/admin` |
| **Baseline Phase 1 Test Run** | `63 passed, 3 failed` across 7 baseline files (`test_pending_state.py`, `test_glass_tower_features.py`, `test_live_calendar_and_language_resolution.py`, `test_phase4_prompt_and_routing.py`, `test_phase6_meaning_regex_removal.py`, `test_token_optimization_and_cache.py`, `tests/heldout/test_missing_info_heldout.py`) — all 3 pre-existing failures are in `tests/test_live_calendar_and_language_resolution.py` (2 past-date fixtures `2026-11-12` + 1 mock/verifier assertion) |

---

## B. Phase Execution Records

### Phase 1 — Action Safety and Multi-Action Confirmations
- **Status:** `COMPLETED`
- **Source Files Inspected:** `state/pending.py`, `core/idempotency.py`, `agent/tool_metadata.py`, `agent/tools.py`, `agent/loop.py`, `agent/prompt.py`, `connectors/gmail.py`, `db.py`, `PROJECT_RULES.md`, `HANDOVER_CONTEXT.md`, `BEST_COMMIT.md`.
- **Source Files Modified:**
  - `agent/tool_metadata.py` (added `manage_invites`; fail-closed unlisted tools as `TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE`; blocked unlisted tools in `validate_tool_call_parameters`)
  - `core/idempotency.py` (added durable DB table `action_idempotency_keys` with unique constraint, atomic `claim_execution_slot`, `unknown_outcome` crash/timeout protection, stale in-flight guard, and bounded 500-entry memory fast mirror)
  - `state/pending.py` (added `pending_action_groups` + multi-action columns on `pending_actions`, `get_pending_actions`, selective/grouped `select_target_pending_actions` + `execute_pending_group`, expiry + ownership + atomic `pending -> executing` claim + idempotency inside `execute_pending_action`)
  - `agent/tools.py` (wired durable `claim_execution_slot` / `mark_idempotency_unknown` + unlisted fail-closed guard into `execute_tool`; enforced pre-connector contact/user recipient provenance `_verify_recipients_provenance` for `send_email` and `create_meeting` attendees; added `provenance` to `get_contact`)
  - `agent/loop.py` (wired `turn_group_id` non-overwriting confirmation queue `_enqueue_turn_pending_action`, turn-level `verified_emails` tracking, `execute_pending_group` confirmation routing, deterministic multi-action `format_companion_tool_receipts` surfacing errors/missing-info/incomplete contacts alongside confirmations)
  - `agent/prompt.py` (updated `_get_pending_str` to summarize multi-action pending queues compactly without payload token bloat)
  - `tests/test_phase1_action_safety.py` (new deterministic Phase 1 safety suite — 6 test functions covering 12+ Phase 1 scenarios)
- **Root Causes Discovered:**
  1. `save_pending_action()` previously marked all prior pending rows `'superseded'` and `_deferred_fast_reply` overwrote previous confirmation prompts in multi-tool batches.
  2. `PENDING_GOOGLE_ACTIONS[chat_id] = payload` triggered `PersistentPendingDict.__setitem__` un-grouped DB overwrite.
  3. `core/idempotency.py` was memory-only (45s TTL), losing protection across restarts/timeouts and missing `unknown_outcome` state.
  4. `send_email` dispatches via `connectors/gmail.py` BEFORE legacy `elif tool_name == "send_email":` in `agent/tools.py`, bypassing legacy checks unless enforced pre-connector.
  5. `format_companion_tool_receipts()` skipped all non-success statuses (`error`, `failed`, `needs_info`), hiding failed sibling actions.
  6. `manage_invites` was absent from `TOOL_METADATA`, and unlisted tools defaulted to `TOOL_RISK_READ`.
- **Tests Executed:**
  - `python -m py_compile agent\tool_metadata.py core\idempotency.py state\pending.py agent\tools.py agent\loop.py agent\prompt.py tests\test_phase1_action_safety.py` -> Passed (`0` errors)
  - `pytest` across 10 suites (`test_phase1_action_safety.py`, `test_pending_state.py`, `test_glass_tower_features.py`, `test_phase4_prompt_and_routing.py`, `test_phase6_meaning_regex_removal.py`, `test_token_optimization_and_cache.py`, `heldout/test_missing_info_heldout.py`, `test_connected_email_intelligence.py`, `test_google_drive_intelligence.py`, `test_meeting_intelligence.py`) -> **84 passed, 0 failed** (198 warnings).
  - *Baseline note:* Pre-existing 3 failures in `tests/test_live_calendar_and_language_resolution.py` (unrelated past-date fixture `2026-11-12` + verifier assertion recorded under `P1-005`) were NOT modified in Phase 1.
- **Tool & Route Parity:** `TOOLS=80`, `GROUPS=24`, `MISSING_META=0`, `ROUTES=153` (100% preserved).
- **Database Migrations:** Additive runtime migrations via `ensure_idempotency_table()` (`action_idempotency_keys`) and `ensure_pending_table()` (`pending_action_groups` + `group_id`, `action_uid`, `risk_level`, `idempotency_key`, `execution_result`, `error_code`, `slot_index` on `pending_actions`). Backward-compatible with existing rows.
- **Token Optimization Impact:** Preserved `narrow_tools_for_turn`, `verifier_skipped=True`, task-specific `max_tokens`, and compacted `_get_pending_str` summary (~20–40 tokens when pending active); multi-action receipts built deterministically without extra LLM synthesis calls.
- **Remaining Risks:** Live PostgreSQL transactional locking not executed against live Neon DB in CI (verified via SQLite SQLAlchemy mock DB; Neon isolated test DB listed in Section D).

---

### Phase 2 — 512 MB RAM and PostgreSQL Persistence
- **Status:** `COMPLETED`
- **Source Files Inspected:** `db.py`, `google_services.py`, `agent/prompt.py`, `api/v1/endpoints.py`, `memory/retrieval.py`, `memory/store.py`, `services/relationship_service.py`, `services/embeddings.py`, `state/active_context.py`, `state/pending.py`, `state/timeline.py`, `core/email_verifier.py`, `core/file_dispatch.py`, `core/payment_engine.py`, `file_generator.py`, `main.py`, `tests/test_device_sessions.py`.
- **Source Files Modified:**
  - `core/cache.py` (new zero-dependency thread-safe `BoundedTTLCache` with LRU eviction, TTL expiration, user invalidation, and `get_all_cache_metrics()`)
  - `db.py` (replaced hardcoded `pool_size=15, max_overflow=25` with env-driven low defaults `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT=15`, `DB_POOL_RECYCLE=180`, `DB_POOL_PRE_PING=True`; added `get_db_pool_metrics()`; converted all 10 mutable caches to `BoundedTTLCache`; restricted SQLite `WEB_VERIFY_DB` mirror calls to `engine.dialect.name != "postgresql"`; fixed `_WEB_VERIF_SYNCED_ENGINE_ID` per-engine schema init)
  - `google_services.py` (converted `_ACCESS_TOKEN_CACHE`, `_CALENDAR_CACHE`, `_USER_TZ_CACHE` to `BoundedTTLCache`, fixed in-place cache invalidation)
  - `agent/prompt.py` (converted `_USER_META_CACHE`, `_UNIFIED_PROMPT_CACHE` to `BoundedTTLCache`)
  - `api/v1/endpoints.py` (converted `DOCUMENT_TRUNK`, `_CALENDAR_EVENTS_CACHE`, `_DASHBOARD_CACHE`, `_TASKS_CACHE`, `_LISTS_CACHE`, `_REMINDERS_CACHE`, `_SNAPSHOT_CACHE`, `_VERIFIED_TOKEN_CACHE` to `BoundedTTLCache`; skipped SQLite `WEB_VERIFY_DB` lookup when dialect is `postgresql`)
  - `memory/retrieval.py` & `memory/store.py` (converted `_MEM_CTX_CACHE`, `_EMBED_QUERY_CACHE`, `_RESOLVED_USER_ID_CACHE`, `_MEASUREMENTS_CACHE`, `_CORE_PROFILE_CACHE`, `_CONV_SUMMARY_CACHE`, `_WORKING_CTX_CACHE`, `_RECENT_ACTIONS_CACHE`, `_PROJECTS_CACHE`, `_USER_ENTITIES_CACHE`, `_FACTS_CACHE` to `BoundedTTLCache`)
  - `services/relationship_service.py`, `services/embeddings.py` (converted `_REL_CACHE` & `_EMBED_CACHE` to `BoundedTTLCache` with smooth LRU at 1,000 entries, preserving Cloud Gemini 384-dim + `DISABLE_LOCAL_EMBEDDINGS="1"`)
  - `state/active_context.py`, `state/pending.py`, `state/timeline.py`, `core/email_verifier.py`, `core/file_dispatch.py` (converted store/caches to `BoundedTTLCache`)
  - `main.py` (converted `PENDING_WIPE_CODES`, `_UNIFIED_SCHED_CACHE`, `_GOOGLE_CONN_CACHE`, `_CHAT_LOCKS` to `BoundedTTLCache`; restricted all `sqlite3.connect(WEB_VERIFY_DB)` mirror calls strictly to non-PostgreSQL local dev/test mode)
  - `file_generator.py` & `core/payment_engine.py` (moved `openpyxl`, `reportlab`, `qrcode`, and `PIL` imports lazily inside feature functions so normal FastAPI/Telegram startup skips heavy libraries)
  - `tests/test_phase2_ram_and_persistence.py` (new Phase 2 suite: bounded LRU/TTL eviction, user isolation, concurrency, DB pool defaults, OTP lockout/verify, lazy-import & local-ML guard)
- **Root Causes Discovered:**
  1. 30+ global dictionaries across `db.py`, `main.py`, `memory/`, `api/v1/`, `state/`, `google_services.py` lacked maxsize/LRU bounds.
  2. `db.py` pool defaulted to `15 + 25 = 40` connections with `pool_pre_ping=False`.
  3. `file_generator.py` and `core/payment_engine.py` eagerly imported `openpyxl`, `reportlab`, `qrcode`, and `PIL` at web server boot.
  4. `main.py` / `db.py` / `api/v1/endpoints.py` executed local SQLite mirror I/O even when running on PostgreSQL.
- **Tests Executed:**
  - `py_compile` across all 18 files -> Passed (`0` errors).
  - `.\venv\Scripts\python.exe -m pytest` across 11 suites (`test_phase2_ram_and_persistence.py`, `test_device_sessions.py`, `test_payment_and_upi_qr.py`, `test_document_generation_and_delivery.py`, `test_phase1_action_safety.py`, `test_pending_state.py`, `test_glass_tower_features.py`, `test_token_optimization_and_cache.py`, `test_part2_architecture_fixes.py`, `test_connected_email_intelligence.py`, `test_oauth_security.py`) -> **107 passed, 1 pre-existing date-rot failure** (`test_payment_and_upi_qr.py::test_future_scheduled_payment_does_not_disturb_payer_today` hardcodes `due_date="2026-12-01"`, logged as `P2-004`).
- **Observed Resource & Parity Measurements:**
  - Startup RAM (`WorkingSet64`): `13.5 MB` base $\rightarrow$ **`78.0 MB` after full `import main`** (`DISABLE_LOCAL_EMBEDDINGS="1"`).
  - Heavy modules loaded on startup: **`[]`** (`openpyxl`, `reportlab`, `matplotlib`, `streamlit`, `fastembed`, `PIL`, `qrcode` all absent).
  - Bounded caches registered: **`30`** (`total_caches=30`).
  - Tool & Route Parity: `TOOLS=80`, `GROUPS=24`, `ROUTES=153` preserved.

---

### Phase 3 — Hardcoding Removal and Security Hardening
- **Status:** `COMPLETED` (verified locally; pending Phase 4)
- **Changelog:** [PHASE_3_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_3_CHANGELOG.md)
- **Key Deliverables:**
  1. Removed hardcoded developer Telegram chat IDs (`1758056012`, `1234828592`) from `db.py` (`_CONSENTED_CHAT_IDS_CACHE`, SQLite `identity_links` seed, `get_all_active_telegram_users` fallback), `heartbeat.py` (`get_active_target_chat_ids`, `TARGET_CHAT_IDS`), `main.py` (startup warmup), and `services/frontier_router.py` (`resolve_chat_id` now enforces Bearer token or explicit dev-mode verification).
  2. Removed deprecated `tightly-barbell-creamed.ngrok-free.dev` defaults across `main.py` and `connectors/{calendar,drive,gmail}.py`, replacing wildcard CORS regex (`netlify.app|github.io|vercel.app|onrender.com`) with explicit config helpers in `core/security.py`.
  3. Removed hardcoded OAuth fallback secrets in `github_auth.py` and `notion_auth.py` (including hardcoded Notion `NOTION_CLIENT_ID`/`NOTION_CLIENT_SECRET`), hardened `google_auth.py`, and enforced production fail-closed `_app_signing_secret()` in `core/security.py`.
  4. Added `timeutil.set_frozen_clock(None)` hygiene in `tests/conftest.py` and created [tests/test_phase3_hardcoding_and_security.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase3_hardcoding_and_security.py).
- **Tests Executed:**
  - `.\venv\Scripts\python.exe -m py_compile` across all modified files -> Exit `0`.
  - `.\venv\Scripts\python.exe -m pytest` across 12 suites (`test_phase3_hardcoding_and_security.py`, `test_security_hardening.py`, `test_oauth_security.py`, `test_no_hardcoding.py`, `test_notion_advanced.py`, `test_phase7_deployment_and_resilience.py`, `test_frontier_memorae.py`, `test_phase1_action_safety.py`, `test_phase2_ram_and_persistence.py`, `test_token_optimization_and_cache.py`, `test_pending_state.py`, `test_device_sessions.py`) -> **104 passed, 0 failed**.
- **Parity Verified:** `TOOLS=80`, `GROUPS=24`, flattened HTTP routes=`178` (`>= 153`), `narrow_tools_for_turn` preserved.

---

### Phase 4 — Resource Profiles, Observability and Targeted Testing
- **Status:** `COMPLETED` (verified locally across all 4 phases)
- **Changelog:** [PHASE_4_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PHASE_4_CHANGELOG.md)
- **Deployment Guide:** [DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md)
- **Key Deliverables:**
  1. Created [core/resource_profile.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/resource_profile.py) (`free_512mb`, `starter_2gb`, `standard_4gb`, `worker_pro` profiles, explicit env override precedence, and zero-dependency `get_process_memory_mb()` + `get_resource_snapshot()`).
  2. Wired resource profile defaults into `db.py` (`5+5` pool on `free_512mb`) and exposed live `resources`, `db_pool`, and `caches` on `GET /health` + new fail-closed `GET /health/ready` in `main.py`.
  3. Enriched `GET /api/v1/admin/overview` and added `GET /api/v1/admin/system/health` in `api/v1/admin.py` (with `pending_actions` and `action_idempotency_keys` counts).
  4. Created [tests/test_phase4_observability_and_parity.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase4_observability_and_parity.py) and ran 18-suite Cross-Phase Final Regression Review.
- **Tests & Measurements:**
  - Startup RSS (`import main`, `free_512mb`, `DISABLE_LOCAL_EMBEDDINGS="1"`): **`80.11 MB`** (`1772.4 ms`, `HeavyImported=[]`, `Caches=30`, `Pool=5+5`, `Tools=80`, `Groups=24`).
  - Cross-Phase 18-Suite Pytest Run -> **`167 passed, 0 failed`** (`112.03s`).

---

## C. Permanent Unresolved Issues Register

| Issue ID | Discovered In | Priority | Category | File / Function | Root Cause | Required Fix | Reason Unresolved | Dependencies | Status | Verification |
|---|---|---|---|---|---|---|---|---|---|---|
| `P1-001` | Baseline | P0 | Action Safety | `state/pending.py` & `agent/loop.py` | Single-slot `pending_actions` supersedes earlier confirmations when multi-action turn creates >1 confirmation; `_deferred_fast_reply` overwrites previous confirmation prompt | Durable `pending_action_groups` + grouped pending queue + selective execution + non-overwriting loop queue | Resolved & tested | Additive schema auto-created at runtime | `Resolved` | `tests/test_phase1_action_safety.py` |
| `P1-002` | Baseline | P0 | Idempotency | `core/idempotency.py` & `state/pending.py` | In-memory `_IDEMPOTENCY_CACHE` (45s TTL) loses state on restart/timeout and cannot reconcile `unknown_outcome` | DB-backed `action_idempotency_keys` with UNIQUE key constraint, in-flight lock & `unknown_outcome` state | Resolved (SQLite tested; live PG on deploy) | Isolated PG test DB recommended for CI concurrency test | `Resolved` | `tests/test_phase1_action_safety.py` |
| `P1-003` | Baseline | P0 | Tool Registry | `agent/tool_metadata.py` | `manage_invites` missing from `TOOL_METADATA`; unlisted tools defaulted to `TOOL_RISK_READ` | Added `manage_invites` & fail closed (`TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE` + `unlisted_tool_blocked`) | Resolved & tested | None | `Resolved` | `test_tool_metadata_parity_and_fail_closed_unlisted` |
| `P1-004` | Baseline | P0 | Contact Grounding | `agent/tools.py` & `agent/loop.py` | External write tools accepted fabricated recipient emails without verifying user/contact provenance; connector dispatched before legacy email handler | Pre-connector `_verify_recipients_provenance` + `create_meeting` attendee validation + `get_contact` provenance | Resolved & tested | None | `Resolved` | `test_contact_provenance_rejects_fabricated_recipient_and_allows_db_contact` |
| `P1-005` | Baseline | P2 | Verifier / Test Rot | `agent/verifier.py`, `tests/test_live_calendar_and_language_resolution.py` | Check 2A didn't recognize `update_reminder -> create_reminder` same-domain fallback recovery; 2 tests hardcoded `due_date="2026-11-12"` | Added safe `_EQUIVALENT_MUTATING_ACTIONS` for reminder/calendar fallbacks + dynamic future fixtures + negative cross-domain test | Resolved & tested | None | `Resolved` | `pytest tests/test_live_calendar_and_language_resolution.py` (`20 passed`) |
| `P2-001` | Discovery | P1 | RAM / Caches | `db.py`, `google_services.py`, `main.py`, `memory/`, `api/v1/`, `state/`, `core/` | 30 global mutable dicts lacked maxsize/LRU bounds | Wrapped 30 mutable caches in `core/cache.py:BoundedTTLCache` with LRU eviction, TTL, & metrics | Resolved & tested | None | `Resolved` | `tests/test_phase2_ram_and_persistence.py` |
| `P2-002` | Discovery | P1 | Database Pool | `db.py:42-70` | `pool_size=15, max_overflow=25` allowed up to 40 connections on 512 MB / Neon free tier | Configured env-driven defaults `DB_POOL_SIZE=5, DB_MAX_OVERFLOW=5, DB_POOL_PRE_PING=True` + telemetry | Resolved & tested | None | `Resolved` | `test_db_pool_free_tier_defaults_and_telemetry` |
| `P2-003` | Discovery | P1 | Persistence | `main.py`, `db.py`, `api/v1/endpoints.py` | Local SQLite `WEB_VERIFY_DB` touched even alongside PostgreSQL | Restricted SQLite mirror strictly to `dialect.name != "postgresql"`; PostgreSQL serves 100% of prod verification state | Resolved & tested (`test_device_sessions.py`) | Legacy test `test_device_sessions.py` SQLite hook kept only for SQLite test fixtures | `Resolved` | `tests/test_device_sessions.py`, `tests/test_phase2_ram_and_persistence.py` |
| `P2-004` | Phase 2 | P2 | Test Date Drift | `tests/test_payment_and_upi_qr.py:173` | Test hardcoded past date `due_date="2026-12-01"` on `2026-12-07` | Updated fixture to `(timeutil.today(IST) + timedelta(days=5)).isoformat()` | Resolved & tested | None | `Resolved` | `pytest tests/test_payment_and_upi_qr.py` |
| `P3-001` | Discovery | P1 | Hardcoding | `db.py`, `heartbeat.py`, `main.py`, `services/frontier_router.py` | Hardcoded developer Telegram IDs `1758056012` / `1234828592` as fallbacks & default user | Remove fallback IDs; use DB/config & fail closed | Resolved & tested | None | `Resolved` | `tests/test_phase3_hardcoding_and_security.py` |
| `P3-002` | Discovery | P1 | Security | `main.py`, `github_auth.py`, `core/security.py`, `connectors/` | Hardcoded ngrok URL, wildcard CORS regex with `allow_credentials=True`, GitHub OAuth secret fallback, ephemeral prod signing secret | Explicit origin allowlist + fail-closed secret & HTTPS callback checks | Resolved & tested | None | `Resolved` | `tests/test_phase3_hardcoding_and_security.py`, `tests/test_security_hardening.py` |
| `P3-003` | Phase 3 | P0 | Security / Secrets | `notion_auth.py`, `google_auth.py` | Hardcoded Notion client ID/secret fallback (`secret_aiYGwh...`) and OAuth state fallback secret (`peculiar_notion_oauth_fallback_secret`) | Remove hardcoded credential defaults; fail closed if `WEBHOOK_SECRET`/`PUBLIC_BASE_URL` missing | Resolved & tested | Production env must provide `NOTION_CLIENT_ID`/`NOTION_CLIENT_SECRET` if Notion OAuth enabled | `Resolved` | `test_oauth_secrets_and_urls_fail_closed` |
| `P3-004` | Phase 3 | P2 | Pre-existing Test Drift | `tests/test_multiturn_e2e_journeys.py:288` | Test asserted deprecated SEO string `'location address website'` whereas `find_nearby_places` cleanly outputs `'kmall in Jodhpur'` for Google Places | Verified runtime Google Places query builder & updated test for specific + generic queries | Resolved & tested | None | `Resolved` | `pytest tests/test_multiturn_e2e_journeys.py` |
| `V5-001` | Final Verification | P1 | Local ML 512 MB Guard & Mode B Cron | `core/resource_profile.py`, `services/embeddings.py`, `memory/store.py`, `main.py` | `services/embeddings.py`/`memory/store.py` relied only on `DISABLE_LOCAL_EMBEDDINGS` flag; no authenticated external cron trigger for sleeping Free tier | Added `is_local_ml_allowed()` requiring opt-in AND `>= 1800 MB` budget + fail-closed `POST /internal/cron/tick` + catch-up tests | Resolved & tested locally | Configure `CRON_SECRET` / external cron for Mode B | `Resolved` | `tests/test_runtime_memory_and_concurrency.py` |
| `V5-002` | Final Verification | P1 | Isolated Live PG Verification | `tests/test_postgres_concurrency_and_locking.py`, `db.py` | `TEST_DATABASE_URL` not previously provisioned; live PG run caught missing `sent` DDL on minimal `reminders` table & 15s TLS timeout on US-East-2 Neon | Added `ALTER TABLE reminders ADD COLUMN IF NOT EXISTS sent BOOLEAN DEFAULT false;` in `db.py`, `_CRON_LOOP_LOCKS` in `main.py`, user-scoped test cleanup, and ran all 6 PG tests + 3x concurrency repeat + 24-suite regression against isolated Neon PG 18.7 (`ep-restless-feather-bdguxbwm`) | Resolved & tested | Non-prod Neon PG 18.7 verified | `Resolved` | `6 passed` (`152.12s`), repeat `3 passed` (`79.60s`), full batch `221 passed, 0 failed` (`317.52s`) |

---

## D. Infrastructure-Dependent Backlog

| Item | Why Code Alone Cannot Solve It | Category |
|---|---|---|
| **Exact-minute scheduled reminders while sleeping** | Render Free sleeps after 15 min of inactivity; DB `SKIP LOCKED` catches up overdue jobs upon wakeup, not while container is suspended | Hosting SLA / External Cron or Paid Non-Sleeping Instance |
| **Dedicated background worker process** | Render Free runs single process (`numInstances: 1`) | Hosting Upgrade (Render Starter/Worker) |
| **Local FastEmbed / ONNX embeddings & reranking** | Requires >= 2 GB container RAM (`DISABLE_LOCAL_EMBEDDINGS="1"` required on 512 MB Free) | Hosting Upgrade (>= 2 GB RAM) |
| **Isolated live PostgreSQL CI test DB** | Neon DB is production; local `pytest` defaults to SQLite `:memory:` unless `TEST_DATABASE_URL` is configured | Environment Configuration |

---

## E. Final Consolidated Readiness
*(Pre-Deployment Changelog: [PRE_DEPLOYMENT_VALIDATION_CHANGELOG.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/PRE_DEPLOYMENT_VALIDATION_CHANGELOG.md) | Git Review: [GIT_RELEASE_REVIEW.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/GIT_RELEASE_REVIEW.md) | Staging Checklist: [STAGING_RELEASE_CHECKLIST.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/STAGING_RELEASE_CHECKLIST.md) | Release Report: [FINAL_RELEASE_READINESS_REPORT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/FINAL_RELEASE_READINESS_REPORT.md))*  
**Release Classification:** **`B. CODE READY — STAGING DEPLOYMENT & LIVE SMOKE VERIFICATION PENDING`** *(All code & 24 test suites pass **`221 passed, 0 skipped, 0 failed`** including `6/6` isolated Neon PostgreSQL 18.7 tests (`V5-002` Resolved); under pre-deployment staging rules, `C. STAGING READY / VERIFIED` unlocks only after dedicated Render staging infrastructure is provisioned, deployed, and passes Phase 6 live smoke tests.)*

| Dimension | Status | Verified Evidence |
|---|---|---|
| **512 MB RAM Safety (Render Free)** | `Ready` | Cold **`44.18 MB`**, Import **`78.05 MB`**, Warm HTTP **`83.31 MB`**, Cache-populated **`85.16 MB`** (`budget=450 MB`, `[]` heavy startup imports, `30` bounded caches, `is_local_ml_allowed()` hard-blocks FastEmbed below `1800 MB`, 20-request concurrent burst `< 450 MB`) |
| **PostgreSQL State, Migrations & Action Safety** | `Verified (PG 18.7)` | **`6 passed, 0 failed`** (`test_pg_A`..`F` on isolated Neon PostgreSQL 18.7 `ep-restless-feather-bdguxbwm / neondb`: concurrent idempotency, atomic `pending -> executing` claim, group independence, `unknown_outcome`, rollback + `FOR UPDATE OF r SKIP LOCKED`, repeated migrations + legacy NULL rows) |
| **Zero Hardcoding & Fail-Closed Security** | `Ready` | Zero runtime dev Telegram IDs, ngrok URLs, wildcard CORS, or fallback OAuth/Notion secrets; prod signing/OAuth/webhook (`403`)/cron (`401`/`503`/`504`, non-leaking `500`) fail closed |
| **Scheduling & Sleep Resilience** | `Documented + Code Ready` | `FOR UPDATE OF r SKIP LOCKED` + `run_startup_catchup_pass()` + authenticated Mode B `POST /internal/cron/tick` with per-loop `_CRON_LOOP_LOCKS` verified under concurrent ASGI invocations without duplicate dispatch; Mode A/B/C documented in [DEPLOYMENT.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/DEPLOYMENT.md) |
| **Feature & Token Optimization Parity** | `Ready` | `80` tools, `24` tool groups, `MISSING_META=0`, `181` flattened routes (`>= 153`), `narrow_tools_for_turn`, `core/token_budget.py`, `DISABLE_LOCAL_EMBEDDINGS="1"` intact |
| **Automated Test Verification** | `Verified (24 suites)` | **`221 passed, 0 skipped, 0 failed`** (`317.52s` with isolated PostgreSQL 18.7 + `3 passed, 0 failed` repeat concurrency pass `79.60s`) |
| **Render Dashboard & Git State** | `Pending Manual Staging & Approval` | Selective staging guide ready ([GIT_RELEASE_REVIEW.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/GIT_RELEASE_REVIEW.md)); `.env`, `render.yaml`, `requirements.txt`, GitHub push, live Neon DB & Render deploy untouched |
