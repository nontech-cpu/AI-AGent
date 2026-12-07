# SapticAI Deployment, Environment Audit & Scheduling Guide

## 1. Current Production Environment (Render Free Tier)
- **Service:** Render Web Service (`render.yaml`, `plan: free`, `numInstances: 1`, `~512 MB RAM`, shared CPU)
- **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
- **Database:** Managed PostgreSQL (Neon via `DATABASE_URL`)
- **Resource Profile:** `RESOURCE_PROFILE=free_512mb` (default)
  - `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT=15`, `DB_POOL_RECYCLE=180`, `DB_POOL_PRE_PING=true`
  - `DISABLE_LOCAL_EMBEDDINGS="1"` (Cloud Gemini 384d embeddings only; FastEmbed/ONNX hard-blocked under `is_local_ml_allowed()` below 1800 MB)
  - 30 in-memory caches strictly bounded (`core/cache.py:BoundedTTLCache`)
  - Heavy generators (`openpyxl`, `reportlab`, `qrcode`, `PIL`) lazy-loaded per request

## 2. Scaling Upward via Configuration (No Code Rewrite Required)
When upgrading hardware, set `RESOURCE_PROFILE` in environment variables:

| `RESOURCE_PROFILE` | Memory Budget | `DB_POOL_SIZE` | `DB_MAX_OVERFLOW` | `MAX_WORKERS` | Local ML Eligible |
|---|---|---|---|---|---|
| `free_512mb` (default) | 450 MB (512 MB container) | 5 | 5 | 1 | **Never** (hard-blocked) |
| `starter_2gb` | 1800 MB (2 GB) | 10 | 10 | 2 | Opt-in (`ENABLE_LOCAL_EMBEDDINGS=1` or `DISABLE_LOCAL_EMBEDDINGS=0`) |
| `standard_4gb` | 3600 MB (4 GB) | 20 | 15 | 4 | Opt-in (`enable_local_reranker=True`) |
| `worker_pro` | 7200 MB (8 GB+) | 25 | 25 | 6 | Opt-in (`enable_local_reranker=True`) |

Explicit env vars (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`, `MEMORY_BUDGET_MB`, `MAX_WORKERS`, `DISABLE_LOCAL_EMBEDDINGS`) always override profile defaults.

---

## 3. Production Environment Variable Classification & Render Checklist

Production mode (`RENDER=true` or `ENV=production` or `ENVIRONMENT=production` or `APP_ENV=production`) enforces **fail-closed** startup and security validation.

### Category A — Required for Production Application Startup
| Variable | Purpose | Production Requirement |
|---|---|---|
| `DATABASE_URL` | PostgreSQL connection URL | **Mandatory** (`sqlite` URLs raise startup `RuntimeError`) |
| `WEBHOOK_SECRET` | Telegram webhook & OAuth HMAC state signing | **Mandatory** (fail closed in prod; no fallback secrets) |
| `APP_SESSION_SECRET` / `ADMIN_JWT_SECRET` / `AES_SECRET_KEY` | HMAC session signing (`sapp_...` / admin JWT) + AES-256-GCM encryption | At least one signing secret **mandatory** (`RuntimeError` if all missing in prod); `AES_SECRET_KEY` strongly recommended (64 hex chars) |
| `PUBLIC_BASE_URL` | Canonical backend URL for webhooks & OAuth callbacks | **Mandatory** (`https://...` enforced in prod) |
| `GEMINI_API_KEY` or `GROQ_API_KEY` | Primary/fallback LLM inference (plus Gemini embeddings) | At least one **mandatory** (`/health/ready` returns `503` otherwise) |
| `DISABLE_LOCAL_EMBEDDINGS` | Keeps local FastEmbed/ONNX disabled on 512 MB tier | Set `"1"` on Render Free (`render.yaml` sets `"1"`) |

### Category B — Required per Specific Integration (Only if Enabled)
| Integration | Variables | Behavior if Unset |
|---|---|---|
| **Telegram Bot** | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME` | Telegram webhook/replies inactive |
| **Telegram Web OTP Login** | `TELEGRAM_OTP_BOT_TOKEN`, `TELEGRAM_OTP_BOT_USERNAME` | Web OTP login disabled cleanly |
| **Google Workspace (Gmail, Calendar, Meet, Drive)** | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_TOKEN_KEY` | `_check_config()` refuses Google OAuth until configured |
| **GitHub OAuth / Tools** | `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, optional `GITHUB_STATE_SECRET`, `GITHUB_TOKEN` | `is_github_oauth_configured()` returns `False` |
| **Notion OAuth / Tools** | `NOTION_CLIENT_ID`, `NOTION_CLIENT_SECRET`, optional `NOTION_STATE_SECRET`, `NOTION_API_KEY` | `is_notion_oauth_configured()` returns `False` (no hardcoded credential defaults) |
| **Cloud Object Storage (R2 / S3)** | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `R2_PUBLIC_DOMAIN` (or `AWS_*`/`S3_*`) | Cloud asset upload disabled cleanly |
| **Search / Travel / Voice** | `SERPER_API_KEY`, `TAVILY_API_KEY`, `GOOGLE_SEARCH_API_KEY`, `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `RAPIDAPI_KEY`, `AVIATIONSTACK_API_KEY`, `FLIGHTAWARE_API_KEY` | Graceful per-feature unavailability |

### Category C — Optional & Production Operations Tuning
| Variable | Purpose |
|---|---|
| `FRONTEND_URL`, `FRONTEND_CONNECT_URL`, `ALLOWED_ORIGINS`, `ALLOWED_ORIGIN_REGEX` | Explicit CORS & safe post-OAuth redirect origins (no wildcard `*.netlify.app`/`*.vercel.app`/`*.onrender.com`/`*.github.io` defaults) |
| `CRON_SECRET` | Dedicated bearer/`X-Cron-Secret` for Mode B `POST /internal/cron/tick` (falls back to `WEBHOOK_SECRET` if unset) |
| `RESOURCE_PROFILE`, `MEMORY_BUDGET_MB`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`, `DB_POOL_PRE_PING`, `MAX_WORKERS`, `CACHE_SCALE` | Scaling tier & PostgreSQL pool bounds |
| `ADMIN_ID`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_ALLOWED_IPS`, `ENABLE_ADMIN_PANEL` | Admin dashboard console bootstrap & IP allowlisting |
| `GEMINI_API_KEY_BACKUP`, `GROQ_API_KEY_BACKUP`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `LLM_PROVIDER_CHAIN` | Backup LLM keys & routing chain |
| `RENDER_EXTERNAL_URL`, `DEFAULT_ALERT_CHAT_IDS`, `HEARTBEAT_FALLBACK_CHAT_IDS`, `INVITE_ONLY_MODE`, `ENABLE_API_DOCS` | Operational URL/alerts & feature toggles |

### Category D — Development & Test-Only (Keep Disabled / Unset in Production)
- `ALLOW_UNVERIFIED_CHAT_ID` (`false` in prod)
- `ALLOW_LOCALHOST_CORS` (`false`/unset in prod)
- `ENABLE_DEBUG_ROUTES` (`false` in prod)
- `TESTING`, `USE_FAKE_LLM`, `FORCE_PROVIDER_FAIL`, `TEST_LLM_KEY`
- `TEST_DATABASE_URL`, `PROD_DB_FINGERPRINT`
- `PECULIARAI_WEB_VERIFY_DB` (local SQLite fallback path only when dialect != `postgresql`)

### Manual Verification Required in Render Dashboard
Since live Render secret values are never printed or modified from local automation, verify these directly in **Render Dashboard → Environment** before enabling production traffic:
- [ ] `RENDER=true` (auto-set by Render) & `DISABLE_LOCAL_EMBEDDINGS="1"` present
- [ ] `RESOURCE_PROFILE=free_512mb` (or `starter_2gb` when upgraded to >= 2 GB RAM)
- [ ] `DATABASE_URL` points to Neon PostgreSQL (`postgresql://...`)
- [ ] `PUBLIC_BASE_URL` uses exact `https://...` backend URL (no `http://` or trailing query string)
- [ ] `WEBHOOK_SECRET` and at least one signing secret (`AES_SECRET_KEY` / `APP_SESSION_SECRET` / `ADMIN_JWT_SECRET`) set to strong random values
- [ ] `CRON_SECRET` set if using Mode B external cron (`POST /internal/cron/tick`)
- [ ] `ALLOWED_ORIGINS` / `FRONTEND_URL` set to exact frontend production URL(s)
- [ ] OAuth credentials (`GOOGLE_*`, `GITHUB_*`, `NOTION_*`) match Render callback URIs (`/google/callback`, `/auth/github/callback`, `/auth/notion/callback`)

### Disposable Test PostgreSQL Provisioning (`TEST_DATABASE_URL`)
Never point integration tests at the production Neon database (`PROD_DB_FINGERPRINT` protection aborts execution if detected). To run the 6-test PostgreSQL concurrency & migration suite (`V5-002`):
1. Create a disposable **Neon branch/project** or launch a temporary local Docker Postgres container (`docker run -d --name saptic-test-pg -e POSTGRES_PASSWORD=testpass -e POSTGRES_DB=sapticai_test -p 5432:5432 postgres:16`).
2. Run:
   ```powershell
   $env:TEST_DATABASE_URL="postgresql://postgres:testpass@localhost:5432/sapticai_test"
   .\venv\Scripts\python.exe -m pytest tests/test_postgres_concurrency_and_locking.py -v
   ```

---

## 4. Render Free Scheduling Limitations & Deployment Modes

Render Free spins down web containers after **15 minutes of inactivity**. Database persistence (`reminders`, `pending_actions`, `action_idempotency_keys`) survives sleep in PostgreSQL, and `claim_pending_reminders()` uses atomic `FOR UPDATE OF r SKIP LOCKED` + `mark_sent()` idempotency so catch-up runs never duplicate already-sent reminders.

Choose the operational mode that matches your reliability SLA:

### Mode A — Render Free Only (Current Setup — Best-Effort)
- **How it works:** Container runs 1 Uvicorn process (`reminder_loop` ticks every 30s while awake). After 15 min idle, Render sleeps the container. Upon HTTP/webhook wake-up, lifespan starts `run_startup_catchup_pass()` to claim overdue reminders (`⚠️ [Delivered late — Server wake-up catch-up]`) while suppressing stale pre-alerts.
- **Guarantee:** Zero exact-minute guarantee during sleep windows; overdue jobs are caught up only after next wake event.

### Mode B — Render Free + Authenticated External Cron (Low-Cost Improved Cadence)
- **How it works:** Configure an external scheduler (e.g., GitHub Actions scheduled workflow, Cloudflare Cron Worker, or cron service) every 5–10 minutes to send an authenticated POST request:
  ```http
  POST https://<your-service>/internal/cron/tick
  X-Cron-Secret: <CRON_SECRET or WEBHOOK_SECRET>
  ```
- **Guarantee:** Keeps reminder catch-up latency bounded to cron interval without keeping unauthenticated routes open. Fail-closed (`401` on invalid/missing secret, `503` if unconfigured, `504` on >25s timeout, `500` non-leaking error handler) and idempotent (`SKIP LOCKED` + `mark_sent` prevents duplicate sends even under concurrent cron retries).

See also [STAGING_RELEASE_CHECKLIST.md](file:///c:/Users/neera/OneDrive/ai%20agent/ai-agent/STAGING_RELEASE_CHECKLIST.md) for full staging isolation, smoke verification, and rollback procedures.

### Mode C — Non-Sleeping Instance / Dedicated Worker (Strict SLA)
- **How it works:** Upgrade to a non-sleeping paid Render instance (`RESOURCE_PROFILE=starter_2gb` or higher) and optionally run a dedicated background worker coordinating against the same Neon PostgreSQL database (`claim_pending_reminders` with `FOR UPDATE OF r SKIP LOCKED`).
- **Guarantee:** Continuous 30s polling with zero 15-minute container suspension and multi-worker duplicate prevention enforced at the database lock level.

---

## 5. Health & Operations Observability
- `GET /health` — DB latency, LLM provider status, embeddings status, active `resources` snapshot + live RSS/pressure, `db_pool`, bounded `caches` summary
- `GET /health/ready` — Strict readiness probe (`200` when DB + LLM ready, `503` fail-closed otherwise)
- `POST /internal/cron/tick` — Mode B secret-authenticated, idempotent reminder catch-up endpoint
- `GET /api/v1/admin/overview` (Admin Bearer Auth) — Metrics, token telemetry, resource snapshot, cache stats
- `GET /api/v1/admin/system/health` (Admin Bearer Auth) — Per-cache breakdown, DB pool live telemetry, `pending_actions_by_status`, `idempotency_keys_by_status`
