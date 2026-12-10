# Phase 3 Changelog — Hardcoding Removal & Security Hardening

**Date:** 2026-12-07
**Phase:** Phase 3 of 4 (`SAPTICAI — MASTER ENGINEERING DIRECTIVE V3`)
**Scope:** Elimination of developer-specific Telegram ID fallbacks, legacy ngrok tunnel URLs, wildcard credentialed CORS regexes, and hardcoded OAuth signing/client secret fallbacks; enforcement of fail-closed security controls while preserving hybrid AI token optimization and full tool/route parity.

---

## 1. Summary of Changes

### 1.1 Developer Identity & Fallback Hardcoding Removal
- **[db.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/db.py)**
  - Emptied `_CONSENTED_CHAT_IDS_CACHE` (removed pre-seeded `{1758056012, 1234828592}`).
  - Removed automatic SQLite seed `INSERT OR IGNORE INTO identity_links ... VALUES (1234828592, 1758056012, 'Neerav secondary account')`; identity links now originate strictly from explicit database operations.
  - Updated `get_all_active_telegram_users()` to fail closed (`[]`) when the database is unavailable unless `DEFAULT_ALERT_CHAT_IDS` is explicitly configured via environment variables (removed hardcoded `[1758056012, 1234828592]`).
- **[heartbeat.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/heartbeat.py)**
  - Replaced `return [1758056012]` and `TARGET_CHAT_IDS = [1234828592, 1758056012]` with `_configured_fallback_chat_ids()` backed by optional `HEARTBEAT_FALLBACK_CHAT_IDS` (default `[]`).
  - Removed hardcoded `https://peculiar-ai-backend.onrender.com` fallback in `_ping_keep_alive()`, pinging only when `RENDER_EXTERNAL_URL` or `PUBLIC_BASE_URL` is configured.
- **[main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py)**
  - Replaced hardcoded `(1758056012, 1234828592)` startup prompt warmup with a database query loading up to 2 recent consented `telegram_chat_id` users.
- **[services/frontier_router.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/services/frontier_router.py)**
  - Removed `return 1234828592` fallback in `resolve_chat_id()`.
  - Enforced `Authorization: Bearer sapp_...` validation (`cid` claim check) + cross-account mismatch `403`, permitting header/body `chat_id` only when `is_unverified_chat_id_allowed()` is enabled, and failing closed (`401`) otherwise.

### 1.2 CORS, Redirects & Deprecated Ngrok Cleanup
- **[core/security.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/core/security.py)**
  - Added `is_production_env()`, `get_allowed_cors_origins()`, `get_allowed_cors_origin_regex()`, and `get_frontend_connect_url()`.
  - Removed fallback regex allowing wildcard `*.netlify.app`, `*.github.io`, `*.vercel.app`, and `*.onrender.com` origins with `allow_credentials=True`.
  - Updated `_app_signing_secret()` to fail closed (`RuntimeError`) in production (`RENDER=true`, `ENV=production`, `ENVIRONMENT=production`, `APP_ENV=production`) when signing secrets are missing, instead of falling back to `_EPHEMERAL_APP_SECRET`.
- **[main.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/main.py)**
  - Updated `CORSMiddleware` to use `get_allowed_cors_origins()` and `get_allowed_cors_origin_regex()` (removing `https://tightly-barbell-creamed.ngrok-free.dev` and wildcard hosting domain regex).
  - Hardened `_safe_web_redirect()` to check explicitly allowed configured hosts and safe root-relative paths (`/path`, rejecting `//evil.com` and wildcard `.netlify.app` / `ngrok-free.dev`).
- **[connectors/calendar.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/connectors/calendar.py)**, **[connectors/drive.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/connectors/drive.py)**, **[connectors/gmail.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/connectors/gmail.py)**, **[connectors/notion.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/connectors/notion.py)**
  - Removed hardcoded `tightly-barbell-creamed.ngrok-free.dev` and personal Netlify defaults in `connect_instructions()`, delegating to `build_auth_url()` or `core.security.get_frontend_connect_url()`.

### 1.3 OAuth State & Client Secret Fail-Closed Hardening
- **[github_auth.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/github_auth.py)**
  - Removed `"peculiar_github_oauth_fallback_secret"` fallback in `_state_signature()`; now raises `RuntimeError` if `GITHUB_STATE_SECRET` / `WEBHOOK_SECRET` is missing.
  - Updated `github_callback_url()` to require valid `clean_public_base_url()` and enforce `https` in production instead of falling back to `http://localhost:8001`.
- **[notion_auth.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/notion_auth.py)**
  - Removed hardcoded Notion `NOTION_CLIENT_ID` and `NOTION_CLIENT_SECRET` fallback strings.
  - Removed hardcoded `https://peculiar-ai-backend.onrender.com` fallback in `clean_public_base_url()`, `http://localhost:8001` fallback in `notion_callback_url()`, and `"peculiar_notion_oauth_fallback_secret"` in `_state_signature()`; now fails closed cleanly.
- **[google_auth.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/google_auth.py)**
  - Updated `_check_config()` to evaluate live environment overrides via `os.getenv(...)` alongside module imports and made `_state_signature()` fail closed if `WEBHOOK_SECRET` is empty.

---

## 2. Test Updates & Verification Evidence

### Updated Test Fixtures & Assertions
- **[tests/conftest.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/conftest.py):** Reset `timeutil.set_frozen_clock(None)` before and after every test inside `reset_provider_cooldowns_fixture()` so frozen-clock tests cannot leak virtual time into later tests.
- **[tests/test_security_hardening.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_security_hardening.py):** Updated CORS preflight test to validate configured origin (`https://sapticai.shapebytes.com`) passes while untrusted `*.github.io`, `*.netlify.app`, `*.onrender.com`, and `ngrok-free.dev` origins are denied.
- **[tests/test_multiturn_e2e_journeys.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_multiturn_e2e_journeys.py)** & **[tests/test_oauth_security.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_oauth_security.py):** Explicitly establish DB-backed `db.link_user_identities(1234828592, 1758056012)` inside tests instead of relying on the removed SQLite hardcode.
- **[tests/test_phase7_deployment_and_resilience.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase7_deployment_and_resilience.py):** Updated `test_morning_briefing_resilience_when_db_down` to verify fail-closed empty list by default and env-configured `DEFAULT_ALERT_CHAT_IDS` fallback.
- **[tests/test_phase3_hardcoding_and_security.py](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/tests/test_phase3_hardcoding_and_security.py):** Created dedicated Phase 3 regression suite verifying runtime literal scans, non-preseeded consent/linking, fail-closed OAuth/signing/router security, explicit CORS allowlist & redirect filtering, and full parity (`80` tools, `24` tool groups, `178` flattened routes >= `153`, and `narrow_tools_for_turn` preservation).

### Verification Command & Results
- **Syntax Compile:** `.\venv\Scripts\python.exe -m py_compile` across all modified files -> Exit code `0`.
- **Pytest Run (12 Suites):** `test_phase3_hardcoding_and_security.py`, `test_security_hardening.py`, `test_oauth_security.py`, `test_no_hardcoding.py`, `test_notion_advanced.py`, `test_phase7_deployment_and_resilience.py`, `test_frontier_memorae.py`, `test_phase1_action_safety.py`, `test_phase2_ram_and_persistence.py`, `test_token_optimization_and_cache.py`, `test_pending_state.py`, `test_device_sessions.py` -> **`104 passed`**, `0 failed` (`57.82s`).
- *(Note: Earlier broader run including `test_multiturn_e2e_journeys.py` surfaced 1 pre-existing unrelated failure at line 288 `assert "location address website" in kmall_res["search_query"].lower()` where `utilities.find_nearby_places` returns `"kmall in Jodhpur"`; logged in `PRODUCTION_HARDENING_MASTER_TRACKER.md`.)*
