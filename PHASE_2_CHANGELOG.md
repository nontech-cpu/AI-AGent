# PHASE 2 CHANGELOG — 512 MB RAM Safety & PostgreSQL Persistence

**Baseline Commit:** `5a2cf67` (with Phase 1 local changes preserved)  
**Status:** `COMPLETED` (local verification passed; not pushed/deployed per change control)

---

## Summary of Changes

1. **Bounded Thread-Safe LRU + TTL Cache Subsystem ([core/cache.py](core/cache.py))**
   - Implemented `BoundedTTLCache` (`OrderedDict` + `RLock`) with `maxsize`, optional per-entry `ttl`, `invalidate_user()`, eviction/hit/miss counters, and global `get_all_cache_metrics()`.
   - Converted **30 global mutable caches** across `db.py`, `google_services.py`, `agent/prompt.py`, `api/v1/endpoints.py`, `memory/retrieval.py`, `memory/store.py`, `services/relationship_service.py`, `services/embeddings.py`, `state/active_context.py`, `state/pending.py`, `state/timeline.py`, `core/email_verifier.py`, `core/file_dispatch.py`, and `main.py`.

2. **Conservative Free-Tier Database Connection Pool ([db.py](db.py))**
   - Replaced hardcoded `pool_size=15, max_overflow=25, pool_pre_ping=False` with validated env-configurable defaults targeting 512 MB / Neon Free: `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT=15`, `DB_POOL_RECYCLE=180`, `DB_POOL_PRE_PING=True`.
   - Added `get_db_pool_metrics()` for operational telemetry.

3. **PostgreSQL-Only Production Web Verification ([main.py](main.py), [db.py](db.py), [api/v1/endpoints.py](api/v1/endpoints.py))**
   - Guarded all `sqlite3.connect(WEB_VERIFY_DB)` mirror reads/writes with `dialect.name != "postgresql"` so Render PostgreSQL production performs zero ephemeral local SQLite disk I/O while keeping SQLite unit test fixtures compatible.
   - Updated `_init_web_verifications_tables()` to track `_WEB_VERIF_SYNCED_ENGINE_ID` per SQLAlchemy engine lifecycle.

4. **Heavy Library Lazy Imports & Local ML Protection ([file_generator.py](file_generator.py), [core/payment_engine.py](core/payment_engine.py), [services/embeddings.py](services/embeddings.py))**
   - Moved `openpyxl`, `reportlab`, `qrcode`, and `PIL` imports lazily inside document/QR builder functions.
   - Kept `DISABLE_LOCAL_EMBEDDINGS="1"` & Cloud Gemini 384-dim embeddings intact; converted `_EMBED_CACHE` to smooth LRU (`maxsize=1000`).

---

## Verification Evidence

- **Startup Memory & Import Benchmark:**
  - Process `WorkingSet64` after full `import main`: **`78.0 MB`** (from `13.5 MB` bare Python).
  - Heavy modules loaded on startup (`openpyxl`, `reportlab`, `matplotlib`, `streamlit`, `fastembed`, `PIL`, `qrcode`): **`[]` (0 loaded)**.
  - Local embedding model initialized: `None` (`DISABLE_LOCAL_EMBEDDINGS="1"`).
  - Bounded caches active: **`30`**.
  - DB pool configured: `pool_size=5, max_overflow=5, pool_timeout=15, pool_recycle=180, pool_pre_ping=True`.
- **Tests (`11` suites in `venv`):** **`107 passed, 1 pre-existing date-rot failure`** (`tests/test_payment_and_upi_qr.py::test_future_scheduled_payment_does_not_disturb_payer_today` hardcoded `due_date="2026-12-01"` on `2026-12-07`, logged as `P2-004`). All Phase 1 & Phase 2 tests passed 100%.
- **Parity:** `TOOLS=80`, `GROUPS=24`, `ROUTES=153` preserved.
