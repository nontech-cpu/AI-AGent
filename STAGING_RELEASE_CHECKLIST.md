# SapticAI — Staging Release Checklist & Runbook

## 1. Runtime & Build Specification
| Item | Required Value |
|---|---|
| **Python Version** | `3.11.9` (`render.yaml` `PYTHON_VERSION=3.11.9`) |
| **Dependencies Install** | `pip install -r requirements.txt` |
| **Start Command** | `uvicorn main:app --host 0.0.0.0 --port $PORT` |
| **Resource Profile** | `RESOURCE_PROFILE=free_512mb` (for 512 MB Free) or `starter_2gb` (when upgraded to >= 2 GB RAM) |
| **Local Embeddings Flag** | `DISABLE_LOCAL_EMBEDDINGS="1"` (strictly required on 512 MB Free; hard-guarded by `is_local_ml_allowed()`) |

## 2. Staging Environment Isolation Requirements
Before deploying staging, ensure:
- Dedicated staging Render Web Service (`saptic-ai-staging`, **not** `peculiar-ai-backend`).
- Dedicated staging PostgreSQL database (`DATABASE_URL`), completely separate from production Neon (`ep-steep-dawn-b4f6w0un`). Never reuse production credentials.
- Dedicated staging `WEBHOOK_SECRET`, `APP_SESSION_SECRET`, `ADMIN_JWT_SECRET`, `AES_SECRET_KEY`, and `CRON_SECRET`.
- Dedicated Telegram test bot (`TELEGRAM_BOT_TOKEN`) + optional staging OAuth client IDs (`GOOGLE_*`, `GITHUB_*`, `NOTION_*`).
- `PUBLIC_BASE_URL` set to staging `https://<staging-service>.onrender.com` (never production URL).
- `FRONTEND_URL` / `ALLOWED_ORIGINS` set strictly to explicit staging frontend origins (`ALLOW_UNVERIFIED_CHAT_ID=false`, `ENABLE_DEBUG_ROUTES=false`, `ALLOW_LOCALHOST_CORS=false`).

## 3. Database Connection, Backups & Additive Migration Procedure
1. Ensure isolated `DATABASE_URL` PostgreSQL instance is reachable and empty/staging-only.
2. **Backup Considerations:** Take/verify an automated Neon snapshot/branch checkpoint before promoting schema changes on staging or production, even though all migrations below are additive.
3. Verify `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT=15`, `DB_POOL_RECYCLE=180`, `DB_POOL_PRE_PING=true` on 512 MB tier.
4. On startup / migration check, SapticAI executes additive `CREATE TABLE IF NOT EXISTS` and `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` statements automatically (`pending_action_groups`, `pending_actions`, `action_idempotency_keys`, `reminders`, `web_verifications`). Zero destructive table/column drops exist.
5. Pre-deploy CI database verification:
   ```powershell
   $env:TEST_DATABASE_URL="postgresql://<user>:<pass>@<isolated-test-host>:5432/<test_db>"
   .\venv\Scripts\python.exe -m pytest tests/test_postgres_concurrency_and_locking.py -v
   ```

### Staging Smoke Verification Command (Deterministic, Zero Live External Sends)
```powershell
.\venv\Scripts\python.exe -m pytest tests/test_staging_smoke.py tests/test_runtime_memory_and_concurrency.py -v
```
Verifies `/health`, `/health/ready`, `/api/v1/admin/system/health`, Telegram webhook `403` rejection, Mode B `/internal/cron/tick` auth + concurrent dedupe, legacy migrations, pending group lifecycle, idempotency, mocked memory retrieval, OAuth URL construction, and burst memory headroom (`< 450 MB`).

## 4. Health, Readiness & Observability Endpoints
| Endpoint | Auth | Expected Healthy Response |
|---|---|---|
| `GET /health` | Public | HTTP `200`, `"status": "healthy"`, `database.status == "connected"`, `resources.profile`, `db_pool`, `caches` |
| `GET /health/ready` | Public | HTTP `200` when DB + LLM keys configured; `503` otherwise |
| `GET /api/v1/admin/overview` | Admin Bearer | HTTP `200` with token telemetry, `resources`, `db_pool`, `caches` (`401` unauthenticated) |
| `GET /api/v1/admin/system/health` | Admin Bearer | HTTP `200` with per-cache stats, `pending_actions_by_status`, `idempotency_keys_by_status` (`401` unauthenticated) |

## 5. Cron & OAuth Callback Configuration
- **Mode B External Cron (Optional on Free Tier):**
  ```http
  POST https://<staging-host>/internal/cron/tick
  X-Cron-Secret: <STAGING_CRON_SECRET>
  ```
  Run every 5–10 minutes (`401` unauth, `503` unconfigured, idempotent `FOR UPDATE OF r SKIP LOCKED`).
- **OAuth Redirect URIs (register exact HTTPS URLs in developer consoles):**
  - Google: `https://<staging-host>/google/callback`
  - GitHub: `https://<staging-host>/auth/github/callback`
  - Notion: `https://<staging-host>/auth/notion/callback`

## 6. Post-Deploy Log Inspection & Rollback Strategy
- **Logs to verify on boot:**
  - Startup completes cleanly without `CRITICAL STARTUP ERROR` or `CRITICAL STAGING GUARD` aborts.
  - `GET /health` returns HTTP `200` with `rss_mb` comfortably below `450` MB and `local_disabled: true`.
  - No secrets, tokens, or `DATABASE_URL` strings printed in logs.
- **Rollback strategy:**
  1. In Render Dashboard $\rightarrow$ *Events / Deploys*, redeploy previous known-good commit immediately.
  2. Because all Phase 1–4 database schema updates are strictly additive (`ADD COLUMN IF NOT EXISTS` / new tables `pending_action_groups`, `action_idempotency_keys`), the previous application revision remains backward-compatible without destructive DB rollbacks.

---

## 7. Staging Environment Configuration Matrix *(No Secrets Printed)*

> **Infrastructure Warning (`ep-restless-feather-bdguxbwm`):** The Neon PostgreSQL DB created during `V5-002` testing had its password pasted in chat. Rotate its password or create a brand-new dedicated `sapticai-staging` Neon project before using it as permanent staging `DATABASE_URL`.

| Variable Name | Category | Required / Optional | Staging Status | User Action Required | Safe Setup Instructions |
|---|---|---|---|---|---|
| `DATABASE_URL` | Cat A — Startup | **Required** | `REQUIRES USER ACTION` | Yes | Create fresh staging Neon project/DB (never prod `ep-steep-dawn-b4f6w0un`); paste into Render Staging Dashboard only |
| `WEBHOOK_SECRET` | Cat A — Startup | **Required** | `REQUIRES USER ACTION` | Yes | Generate unique random 32+ char staging secret (do not reuse prod) |
| `APP_SESSION_SECRET` / `ADMIN_JWT_SECRET` | Cat A — Startup | **Required** (at least 1) | `REQUIRES USER ACTION` | Yes | Generate unique random 32+ char secret for staging session/admin JWTs |
| `AES_SECRET_KEY` | Cat A — Startup | **Required** (encryption) | `REQUIRES USER ACTION` | Yes | Generate 64-char hex key (`python -c "import os; print(os.urandom(32).hex())"`) |
| `PUBLIC_BASE_URL` | Cat A — Startup | **Required** | `REQUIRES USER ACTION` | Yes | Set to exact staging HTTPS URL (`https://<staging-service>.onrender.com`) |
| `GEMINI_API_KEY` / `GROQ_API_KEY` | Cat A — Startup | **Required** (at least 1) | `REQUIRES USER ACTION` | Yes | Set staging/dev API key (at least one mandatory for `/health/ready` `200`) |
| `DISABLE_LOCAL_EMBEDDINGS` | Cat A — Startup | **Required (512 MB)** | Defined in `render.yaml` (`"1"`) | Confirm in Render | Keep `"1"` on 512 MB tier (`is_local_ml_allowed()` hard-blocks FastEmbed below 1800 MB) |
| `RESOURCE_PROFILE` | Cat A — Startup | Optional (default `free_512mb`) | Defaults safe | Confirm | Keep `free_512mb` on Free tier; set `starter_2gb` if upgraded |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME` | Cat B — Integration | Optional (if Telegram enabled) | `REQUIRES USER ACTION` | If testing bot | Use a separate BotFather staging test bot; never production bot token |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_TOKEN_KEY` | Cat B — Integration | Optional (if Google enabled) | `REQUIRES USER ACTION` | If testing Google | Register staging `https://<staging-host>/google/callback` URI |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_STATE_SECRET` | Cat B — Integration | Optional (if GitHub enabled) | `REQUIRES USER ACTION` | If testing GitHub | Register staging `https://<staging-host>/auth/github/callback` URI |
| `NOTION_CLIENT_ID`, `NOTION_CLIENT_SECRET`, `NOTION_STATE_SECRET` | Cat B — Integration | Optional (if Notion enabled) | `REQUIRES USER ACTION` | If testing Notion | Register staging `https://<staging-host>/auth/notion/callback` URI |
| `R2_*` / `AWS_*` / `ELEVENLABS_*` / `SERPER_*` / `TAVILY_*` / `RAPIDAPI_*` | Cat B — Integration | Optional | Unset unless testing | Only if needed | Configure separate/non-prod buckets or keys if testing files/TTS/search |
| `CRON_SECRET` | Cat C — Operations | Optional (recommended) | `REQUIRES USER ACTION` | If testing Mode B | Unique secret for `POST /internal/cron/tick` (`X-Cron-Secret` header) |
| `ALLOWED_ORIGINS`, `FRONTEND_URL`, `FRONTEND_CONNECT_URL` | Cat C — Operations | Optional (recommended) | `REQUIRES USER ACTION` | If testing web UI | Set exact staging frontend `https://...` origin(s); no wildcard domains |
| `ADMIN_ID`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_ALLOWED_IPS` | Cat C — Operations | Optional | `REQUIRES USER ACTION` | If testing `/admin` | Use staging-only admin credentials; never copy prod admin password |
| `DEFAULT_ALERT_CHAT_IDS`, `HEARTBEAT_FALLBACK_CHAT_IDS` | Cat C — Operations | Optional (default `[]`) | Safely empty | Keep unset | Leave unset or set strictly staging test chat ID |
| `ALLOW_UNVERIFIED_CHAT_ID`, `ENABLE_DEBUG_ROUTES`, `ALLOW_LOCALHOST_CORS` | Cat D — Test-Only | Keep **`false` / Unset** | Must stay disabled | Verify `false` | Never enable unverified IDs or debug routes in deployed staging |
| `TESTING`, `USE_FAKE_LLM`, `FORCE_PROVIDER_FAIL`, `TEST_LLM_KEY`, `TEST_DATABASE_URL` | Cat D — Test-Only | **Forbidden in Staging** | Must stay **Unset** | Verify unset | Never set `TEST_DATABASE_URL` or test flags on deployed Render staging |
