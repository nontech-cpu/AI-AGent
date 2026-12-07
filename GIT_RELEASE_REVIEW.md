# Git Release Review & Selective Staging Guide

**Branch:** `main`  
**Base HEAD:** `5a2cf6748259246ecc3376544ea82a36e1e18cb2`  
**Staged Files:** `0` (`git diff --cached --stat` empty)  
**Working Tree Totals (before final doc writes):** `39` modified tracked files, `22` untracked files (excl. gitignored `.env`, `*.db`, `*.sqlite3`, `scratch/`, `venv/`)  

> **Sensitive-File Audit Result:** `.env`, `render.yaml`, and `requirements.txt` are **unmodified**. Regex scan across all modified & untracked text files found **0 real API keys, OAuth secrets, or Postgres credentials** (`test_oauth_security.py` / `test_phase7_deployment_and_resilience.py` contain clearly labeled mock strings; `STAGING_RELEASE_CHECKLIST.md` contains URL syntax placeholders only; `.gitignore` already excludes `.env`, `*.db`, `*.sqlite3`, `scratch/`, `logs/` — recommend adding `*.sqlite` as an optional safeguard).

---

## 1. Modified Tracked Production Files (`32` files)

| File Path | Category | Purpose | Release? | Sensitive Info | Recommended Action |
|---|---|---|---|---|---|
| `agent/loop.py` | Production Code | Multi-action confirmation grouping & deterministic multi-action receipts | Yes | None | **Include** |
| `agent/prompt.py` | Production Code | Bounded prompt/meta caches + compact `_get_pending_str` summary | Yes | None | **Include** |
| `agent/tool_metadata.py` | Production Code | Added `manage_invites` (80/80 parity) & fail-closed unlisted tool guard | Yes | None | **Include** |
| `agent/tools.py` | Production Code | Durable idempotency slot claim, unlisted tool guard & pre-connector recipient provenance | Yes | None | **Include** |
| `agent/verifier.py` | Production Code | Same-domain fallback equivalence (`update_reminder -> create_reminder`) in Check 2A | Yes | None | **Include** |
| `api/v1/admin.py` | Production Code | Added resource/cache/pool telemetry to `/overview` + `/system/health` endpoint | Yes | None | **Include** |
| `api/v1/endpoints.py` | Production Code | Bounded 8 caches + skipped SQLite mirror when dialect is `postgresql` | Yes | None | **Include** |
| `connectors/calendar.py` | Production Code | Removed hardcoded ngrok fallback; uses `get_frontend_connect_url()` | Yes | None | **Include** |
| `connectors/drive.py` | Production Code | Removed hardcoded ngrok fallback; delegates to `build_auth_url` / `get_frontend_connect_url()` | Yes | None | **Include** |
| `connectors/gmail.py` | Production Code | Removed hardcoded ngrok fallback; delegates to `build_auth_url` / `get_frontend_connect_url()` | Yes | None | **Include** |
| `connectors/notion.py` | Production Code | Replaced personal Netlify fallback with `get_frontend_connect_url()` | Yes | None | **Include** |
| `core/email_verifier.py` | Production Code | Converted cache dict to `BoundedTTLCache` | Yes | None | **Include** |
| `core/file_dispatch.py` | Production Code | Converted cache dict to `BoundedTTLCache` | Yes | None | **Include** |
| `core/idempotency.py` | Production Code | DB-backed `action_idempotency_keys`, split PG DDL statements, `unknown_outcome` state | Yes | None | **Include** |
| `core/payment_engine.py` | Production Code | Lazy-loaded `qrcode` / `PIL` on QR generation rather than import time | Yes | None | **Include** |
| `core/security.py` | Production Code | Production fail-closed signing secret, explicit CORS origin helpers, connect URL resolver | Yes | None | **Include** |
| `db.py` | Production Code | Pool sizing via `RESOURCE_PROFILE` (`5+5`), 10 bounded caches, SQLite-only mirror guard, removed dev Telegram ID fallbacks | Yes | None | **Include** |
| `file_generator.py` | Production Code | Lazy-loaded `openpyxl` & `reportlab` inside generator functions | Yes | None | **Include** |
| `github_auth.py` | Production Code | Removed hardcoded fallback HMAC secret & `localhost:8001`; fail-closed HTTPS callback check | Yes | None | **Include** |
| `google_auth.py` | Production Code | Live `os.getenv` checks & empty `WEBHOOK_SECRET` fail-closed guard | Yes | None | **Include** |
| `google_services.py` | Production Code | Converted `_ACCESS_TOKEN_CACHE`, `_CALENDAR_CACHE`, `_USER_TZ_CACHE` to `BoundedTTLCache` | Yes | None | **Include** |
| `heartbeat.py` | Production Code | Removed hardcoded dev Telegram IDs & Render keepalive fallback URL | Yes | None | **Include** |
| `main.py` | Production Code | Multi-action queue integration, bounded caches, DB warmup, explicit CORS, `/health` enrichment, `/health/ready`, `/internal/cron/tick` | Yes | None | **Include** |
| `memory/retrieval.py` | Production Code | Converted cache dicts to `BoundedTTLCache` | Yes | None | **Include** |
| `memory/store.py` | Production Code | Bounded caches + enforced `is_local_ml_allowed()` >= 2 GB check | Yes | None | **Include** |
| `notion_auth.py` | Production Code | Removed hardcoded Notion client ID/secret & fallback OAuth HMAC secret; HTTPS callback check | Yes | None | **Include** |
| `services/embeddings.py` | Production Code | Smooth LRU `BoundedTTLCache(1000)` + enforced `is_local_ml_allowed()` 512 MB guard | Yes | None | **Include** |
| `services/frontier_router.py` | Production Code | Removed `return 1234828592` fallback; enforces `Bearer sapp_...` `cid` verification & `401`/`403` | Yes | None | **Include** |
| `services/relationship_service.py` | Production Code | Converted `_REL_CACHE` to `BoundedTTLCache` | Yes | None | **Include** |
| `state/active_context.py` | Production Code | Converted cache store to `BoundedTTLCache` | Yes | None | **Include** |
| `state/pending.py` | Production Code | Added `pending_action_groups`, additive column migrations, atomic claim locking & group execution | Yes | None | **Include** |
| `state/timeline.py` | Production Code | Converted cache store to `BoundedTTLCache` | Yes | None | **Include** |

---

## 2. Modified Tracked Test Files (`7` files)

| File Path | Category | Purpose | Release? | Sensitive Info | Recommended Action |
|---|---|---|---|---|---|
| `tests/conftest.py` | Test Fixture | Reset `timeutil.set_frozen_clock(None)` per test to eliminate clock leaks | Yes | Mock test env only | **Include** |
| `tests/test_live_calendar_and_language_resolution.py` | Test File | Dynamic future dates (`P1-005`) + cross-domain negative verifier test | Yes | Synthetic test IDs | **Include** |
| `tests/test_multiturn_e2e_journeys.py` | Test File | Explicit DB `link_user_identities` + accurate Google Places query check (`P3-004`) | Yes | Legacy test IDs (`1234828592` / `1758056012` in fixture only) | **Review Manually / Include** *(optionally anonymize fixture IDs later)* |
| `tests/test_oauth_security.py` | Test File | Explicit DB `link_user_identities` for Hinglish propagation test | Yes | Mock GitHub OAuth string (`gho_mock_...`), legacy fixture ID | **Include** |
| `tests/test_payment_and_upi_qr.py` | Test File | Dynamic future `due_date` (`P2-004`) | Yes | None | **Include** |
| `tests/test_phase7_deployment_and_resilience.py` | Test File | Tests fail-closed `get_all_active_telegram_users()` & `DEFAULT_ALERT_CHAT_IDS` | Yes | Mock PAT strings (`ghp_...`) | **Include** |
| `tests/test_security_hardening.py` | Test File | Updated CORS test for explicit allowlist & wildcard domain denial | Yes | None | **Include** |

---

## 3. Untracked New Files (`24` total including this review & readiness report)

| File Path | Category | Purpose | Release? | Sensitive Info | Recommended Action |
|---|---|---|---|---|---|
| `core/cache.py` | New Prod Code | Thread-safe `BoundedTTLCache` LRU + TTL + metrics | Yes | None | **Include** |
| `core/resource_profile.py` | New Prod Code | Resource tiers (`free_512mb`–`worker_pro`), `is_local_ml_allowed()`, live RSS telemetry | Yes | None | **Include** |
| `tests/test_phase1_action_safety.py` | New Test Suite | Phase 1 multi-action, idempotency, metadata & recipient provenance tests | Yes | None | **Include** |
| `tests/test_phase2_ram_and_persistence.py` | New Test Suite | Phase 2 bounded caches, pool defaults, SQLite-free prod & lazy imports | Yes | None | **Include** |
| `tests/test_phase3_hardcoding_and_security.py` | New Test Suite | Phase 3 zero-hardcoding, fail-closed OAuth/secrets & CORS allowlist tests | Yes | Scans for literal absence (no secrets) | **Include** |
| `tests/test_phase4_observability_and_parity.py` | New Test Suite | Phase 4 resource profiles, `/health`, `/health/ready`, `/admin/system/health` | Yes | None | **Include** |
| `tests/test_postgres_concurrency_and_locking.py` | New Test Suite | Isolated `TEST_DATABASE_URL` concurrency, idempotency, `SKIP LOCKED`, migration suite | Yes | None (`PROD_DB_FINGERPRINT` guarded) | **Include** |
| `tests/test_runtime_memory_and_concurrency.py` | New Test Suite | Cold/warm/cache-populated RSS, 512 MB local-ML hard guard, Mode B cron & catch-up | Yes | None | **Include** |
| `tests/test_staging_smoke.py` | New Test Suite | Staging smoke suite (health, security, cron concurrency, migrations, burst RAM) | Yes | None | **Include** |
| `DEPLOYMENT.md` | Documentation | Production env classification, scaling profiles & Mode A/B/C scheduling | Yes | Placeholder strings only | **Include** |
| `STAGING_RELEASE_CHECKLIST.md` | Documentation | Staging setup, isolation, DB backup/rollback & smoke checklist | Yes | Placeholder strings only | **Include** |
| `PRODUCTION_HARDENING_MASTER_TRACKER.md` | Engineering Record | Single cumulative tracker across Phases 1–4 + verification | Yes (or docs branch) | References legacy ID literals in issue descriptions | **Include / Review Manually** |
| `PHASE_1_CHANGELOG.md` .. `PHASE_4_CHANGELOG.md`, `FINAL_PRODUCTION_VERIFICATION_CHANGELOG.md`, `PRE_DEPLOYMENT_VALIDATION_CHANGELOG.md`, `COMPLETE_PRODUCTION_HARDENING_CHANGES.md`, `GIT_RELEASE_REVIEW.md`, `FINAL_RELEASE_READINESS_REPORT.md` | Generated Engineering Reports | Traceable changelogs & release audit reports | Optional Docs | `PHASE_3_CHANGELOG.md` / `COMPLETE_...` mention legacy ID numbers in audit notes | **Review Manually** |
| `SapticAI_Invite_Cohort_System_Guide.pdf` | Pre-existing User Artifact | Strategy/system guide PDF in repo root | No (unrelated doc) | Unknown binary PDF — review separately | **Exclude** (keep locally, do not stage) |
| `SapticAI_Token_Architecture_and_Cost_Report.pdf` | Pre-existing User Artifact | Cost architecture PDF in repo root | No (unrelated doc) | Unknown binary PDF — review separately | **Exclude** (keep locally, do not stage) |
| `SapticAI_Token_and_Prompt_Optimization_Strategy.pdf` | Pre-existing User Artifact | Token strategy PDF in repo root | No (unrelated doc) | Unknown binary PDF — review separately | **Exclude** (keep locally, do not stage) |

---

## 4. Local Artifacts Not Tracked by Git (Verified Ignored)
- `.env` — untouched (`git status --short .env` clean), gitignored.
- Local SQLite files (`peculiar.db`, `peculiarai_oauth_state.sqlite3`, `peculiarai_web_verify.sqlite3`, `test_web_verify.sqlite3`, `web_verifications.sqlite3`) — already excluded by `*.db` / `*.sqlite3` in `.gitignore`.
- Optional `.gitignore` hardening suggestion: add `*.sqlite` and `*.log` if future local scripts generate `.sqlite` extensions.

---

## 5. Proposed Selective Staging & Branching Plan *(Approval Required — Do NOT Run Automatically)*

> **CRITICAL SAFETY WARNING:** [render.yaml](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/render.yaml#L10) sets `name: peculiar-ai-backend` with `autoDeploy: true` on the connected production branch (`main`). Pushing directly to `main` can trigger an unintended **production Render deployment**. Use a dedicated `staging` branch first:

### Recommended Step 1 — Create Dedicated Staging Branch
```powershell
git checkout -b staging
```

### Recommended Step 2 — Selective Staging (Code + Core Modules + Tests + Essential Release Docs)
```powershell
# 1. Production code changes (32 modified + 2 new core modules)
git add -- `
  agent/loop.py agent/prompt.py agent/tool_metadata.py agent/tools.py agent/verifier.py `
  api/v1/admin.py api/v1/endpoints.py `
  connectors/calendar.py connectors/drive.py connectors/gmail.py connectors/notion.py `
  core/cache.py core/email_verifier.py core/file_dispatch.py core/idempotency.py `
  core/payment_engine.py core/resource_profile.py core/security.py `
  db.py file_generator.py github_auth.py google_auth.py google_services.py `
  heartbeat.py main.py memory/retrieval.py memory/store.py notion_auth.py `
  services/embeddings.py services/frontier_router.py services/relationship_service.py `
  state/active_context.py state/pending.py state/timeline.py

# 2. Updated & new regression test suites (7 modified + 7 new)
git add -- `
  tests/conftest.py tests/test_live_calendar_and_language_resolution.py `
  tests/test_multiturn_e2e_journeys.py tests/test_oauth_security.py `
  tests/test_payment_and_upi_qr.py tests/test_phase7_deployment_and_resilience.py `
  tests/test_security_hardening.py `
  tests/test_phase1_action_safety.py tests/test_phase2_ram_and_persistence.py `
  tests/test_phase3_hardcoding_and_security.py tests/test_phase4_observability_and_parity.py `
  tests/test_postgres_concurrency_and_locking.py tests/test_runtime_memory_and_concurrency.py `
  tests/test_staging_smoke.py

# 3. Core operational & tracking docs (optional docs: include only what your team wants tracked)
git add -- `
  DEPLOYMENT.md STAGING_RELEASE_CHECKLIST.md PRODUCTION_HARDENING_MASTER_TRACKER.md `
  GIT_RELEASE_REVIEW.md FINAL_RELEASE_READINESS_REPORT.md `
  PRE_DEPLOYMENT_VALIDATION_CHANGELOG.md FINAL_PRODUCTION_VERIFICATION_CHANGELOG.md
```

### Files Explicitly Excluded (Never Stage)
- `.env`, `.env.test` *(ignored)*
- `peculiar.db`, `peculiarai_*.sqlite3`, `test_web_verify.sqlite3`, `web_verifications.sqlite3` *(ignored)*
- `SapticAI_Invite_Cohort_System_Guide.pdf`, `SapticAI_Token_Architecture_and_Cost_Report.pdf`, `SapticAI_Token_and_Prompt_Optimization_Strategy.pdf` *(pre-existing unrelated PDFs)*
