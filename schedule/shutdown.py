"""
Graceful Shutdown Coordinator, Dead-Letter Telegram Replay Queue & DB Watchdog Locks
(`schedule/shutdown.py`).
- Handles SIGTERM / SIGINT signal draining cleanly across Render deploys.
- Tracks & drains in-flight background tasks and daemon loops cleanly before exit.
- Persists failed Telegram outbound deliveries into `telegram_dead_letters` for automatic replay.
- Provides DB-backed `claim_watchdog_slot` replacing volatile RAM watchdog dedupe caches.
"""
from __future__ import annotations

import asyncio
import json
import logging
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

from sqlalchemy import text

logger = logging.getLogger("schedule.shutdown")

_SHUTDOWN_FLAG = threading.Event()
_TABLES_ENGINE_ID: Optional[int] = None
_TABLE_LOCK = threading.Lock()


def is_shutting_down() -> bool:
    return _SHUTDOWN_FLAG.is_set()


def request_shutdown(reason: str = "signal") -> None:
    if not _SHUTDOWN_FLAG.is_set():
        logger.info("Graceful shutdown requested (%s): draining background workers.", reason)
        _SHUTDOWN_FLAG.set()


def reset_shutdown_flag() -> None:
    _SHUTDOWN_FLAG.clear()


def install_signal_handlers() -> None:
    """Registers SIGTERM/SIGINT handlers safely when running on main thread."""
    if threading.current_thread() is not threading.main_thread():
        return

    def _on_sig(signum, _frame):
        request_shutdown(f"signal_{signum}")

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_sig)
            except Exception:
                pass


async def drain_background_work(
    *,
    bg_tasks: Optional[Iterable[asyncio.Task]] = None,
    daemon_tasks: Optional[Iterable[asyncio.Task]] = None,
    timeout_seconds: float = 10.0,
) -> Dict[str, int]:
    """
    Drains in-flight webhook/user tasks gracefully up to `timeout_seconds`,
    cancels sleeping daemon loops cleanly, and avoids dropping live user responses.
    """
    request_shutdown("lifespan_teardown")
    summary = {"drained": 0, "cancelled_daemons": 0, "timed_out": 0}

    in_flight = [t for t in list(bg_tasks or []) if isinstance(t, asyncio.Task) and not t.done()]
    if in_flight:
        done, pending = await asyncio.wait(in_flight, timeout=max(0.5, float(timeout_seconds)))
        summary["drained"] = len(done)
        for p in pending:
            summary["timed_out"] += 1
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    daemons = [t for t in list(daemon_tasks or []) if isinstance(t, asyncio.Task) and not t.done()]
    for dt in daemons:
        dt.cancel()
        summary["cancelled_daemons"] += 1
    if daemons:
        await asyncio.gather(*daemons, return_exceptions=True)
    return summary


def ensure_scheduler_resilience_tables(engine_obj: Any = None) -> None:
    """Idempotently creates `telegram_dead_letters` and `watchdog_claims` tables."""
    global _TABLES_ENGINE_ID
    import db

    eng = engine_obj or db.engine
    cur_id = id(eng)
    if _TABLES_ENGINE_ID == cur_id:
        return
    with _TABLE_LOCK:
        if _TABLES_ENGINE_ID == cur_id:
            return
        try:
            is_pg = eng.dialect.name == "postgresql"
            with eng.begin() as conn:
                if is_pg:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS telegram_dead_letters (
                            id SERIAL PRIMARY KEY,
                            method VARCHAR(64) NOT NULL,
                            chat_id BIGINT,
                            payload_json TEXT NOT NULL,
                            error_reason TEXT,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            status VARCHAR(24) NOT NULL DEFAULT 'pending',
                            next_retry_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                        );
                    """))
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS watchdog_claims (
                            slot_key VARCHAR(160) PRIMARY KEY,
                            claimed_by VARCHAR(80),
                            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            expires_at TIMESTAMPTZ NOT NULL
                        );
                    """))
                else:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS telegram_dead_letters (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            method TEXT NOT NULL,
                            chat_id INTEGER,
                            payload_json TEXT NOT NULL,
                            error_reason TEXT,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            status TEXT NOT NULL DEFAULT 'pending',
                            next_retry_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                        );
                    """))
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS watchdog_claims (
                            slot_key TEXT PRIMARY KEY,
                            claimed_by TEXT,
                            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            expires_at TIMESTAMP NOT NULL
                        );
                    """))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS idx_tg_dead_letters_status_retry "
                    "ON telegram_dead_letters (status, next_retry_at)"
                ))
            _TABLES_ENGINE_ID = cur_id
        except Exception as exc:
            logger.warning("ensure_scheduler_resilience_tables notice: %s", type(exc).__name__)


def record_telegram_dead_letter(
    method: str,
    payload: Dict[str, Any],
    error_reason: str = "",
) -> Optional[int]:
    """Enqueues a failed Telegram outbound delivery into Postgres/SQLite dead-letter replay queue."""
    import db

    ensure_scheduler_resilience_tables(db.engine)
    chat_id = None
    if isinstance(payload, dict) and payload.get("chat_id") is not None:
        try:
            chat_id = int(payload["chat_id"])
        except Exception:
            chat_id = None
    now_utc = datetime.now(timezone.utc)
    next_retry = now_utc + timedelta(seconds=30)
    try:
        is_pg = db.engine.dialect.name == "postgresql"
        with db.engine.begin() as conn:
            if is_pg:
                rid = conn.execute(
                    text("""
                        INSERT INTO telegram_dead_letters (method, chat_id, payload_json, error_reason, attempts, status, next_retry_at, created_at, updated_at)
                        VALUES (:m, :c, :pj, :er, 1, 'pending', :nr, :now, :now)
                        RETURNING id
                    """),
                    {
                        "m": str(method)[:64],
                        "c": chat_id,
                        "pj": json.dumps(payload or {}, default=str),
                        "er": str(error_reason or "")[:300],
                        "nr": next_retry,
                        "now": now_utc,
                    },
                ).scalar()
                return int(rid) if rid else None
            else:
                res = conn.execute(
                    text("""
                        INSERT INTO telegram_dead_letters (method, chat_id, payload_json, error_reason, attempts, status, next_retry_at, created_at, updated_at)
                        VALUES (:m, :c, :pj, :er, 1, 'pending', :nr, :now, :now)
                    """),
                    {
                        "m": str(method)[:64],
                        "c": chat_id,
                        "pj": json.dumps(payload or {}, default=str),
                        "er": str(error_reason or "")[:300],
                        "nr": next_retry,
                        "now": now_utc,
                    },
                )
                return int(res.lastrowid) if res.lastrowid else None
    except Exception as exc:
        logger.debug("record_telegram_dead_letter notice: %s", type(exc).__name__)
        return None


async def replay_telegram_dead_letters(
    sender_fn: Callable[[str, Dict[str, Any]], Awaitable[Any]],
    *,
    limit: int = 10,
    max_attempts: int = 4,
) -> int:
    """Replays due pending dead-letter deliveries; marks dead permanently after `max_attempts`."""
    import db

    if is_shutting_down():
        return 0
    ensure_scheduler_resilience_tables(db.engine)
    now_utc = datetime.now(timezone.utc)
    rows: List[Dict[str, Any]] = []
    try:
        with db.engine.connect() as conn:
            res = conn.execute(
                text("""
                    SELECT id, method, payload_json, attempts
                    FROM telegram_dead_letters
                    WHERE status = 'pending' AND next_retry_at <= :now
                    ORDER BY id ASC
                    LIMIT :lim
                """),
                {"now": now_utc, "lim": max(1, int(limit))},
            ).mappings().all()
            rows = [dict(r) for r in res]
    except Exception:
        return 0

    replayed = 0
    for r in rows:
        if is_shutting_down():
            break
        dl_id = int(r["id"])
        attempts = int(r.get("attempts") or 0) + 1
        try:
            payload = json.loads(r.get("payload_json") or "{}")
            resp = await sender_fn(r["method"], payload)
            ok = (resp is not None and getattr(resp, "status_code", 500) == 200)
        except Exception:
            ok = False

        try:
            with db.engine.begin() as conn:
                if ok:
                    conn.execute(
                        text("UPDATE telegram_dead_letters SET status = 'delivered', attempts = :a, updated_at = :now WHERE id = :id"),
                        {"a": attempts, "now": datetime.now(timezone.utc), "id": dl_id},
                    )
                    replayed += 1
                elif attempts >= max_attempts:
                    conn.execute(
                        text("UPDATE telegram_dead_letters SET status = 'dead', attempts = :a, updated_at = :now WHERE id = :id"),
                        {"a": attempts, "now": datetime.now(timezone.utc), "id": dl_id},
                    )
                else:
                    next_dt = datetime.now(timezone.utc) + timedelta(seconds=60 * attempts)
                    conn.execute(
                        text("UPDATE telegram_dead_letters SET attempts = :a, next_retry_at = :nr, updated_at = :now WHERE id = :id"),
                        {"a": attempts, "nr": next_dt, "now": datetime.now(timezone.utc), "id": dl_id},
                    )
        except Exception:
            pass
    return replayed


def claim_watchdog_slot(slot_key: str, *, ttl_seconds: int = 86400, worker_id: str = "worker") -> bool:
    """
    Atomic DB-backed watchdog deduplication replacing volatile RAM dictionaries.
    Returns True ONLY for the instance that wins the claim for `slot_key`.
    """
    import db

    clean_key = (slot_key or "").strip()[:160]
    if not clean_key:
        return False
    ensure_scheduler_resilience_tables(db.engine)
    now_utc = datetime.now(timezone.utc)
    exp_utc = now_utc + timedelta(seconds=max(60, int(ttl_seconds)))
    try:
        is_pg = db.engine.dialect.name == "postgresql"
        with db.engine.begin() as conn:
            conn.execute(
                text("DELETE FROM watchdog_claims WHERE slot_key = :k AND expires_at <= :now"),
                {"k": clean_key, "now": now_utc},
            )
            params = {"k": clean_key, "wb": str(worker_id)[:80], "now": now_utc, "exp": exp_utc}
            if is_pg:
                row = conn.execute(
                    text("""
                        INSERT INTO watchdog_claims (slot_key, claimed_by, created_at, expires_at)
                        VALUES (:k, :wb, :now, :exp)
                        ON CONFLICT (slot_key) DO NOTHING
                        RETURNING slot_key
                    """),
                    params,
                ).first()
                return row is not None
            cur = conn.execute(
                text("""
                    INSERT OR IGNORE INTO watchdog_claims (slot_key, claimed_by, created_at, expires_at)
                    VALUES (:k, :wb, :now, :exp)
                """),
                params,
            )
            return getattr(cur, "rowcount", 0) > 0
    except Exception as exc:
        logger.debug("claim_watchdog_slot notice: %s", type(exc).__name__)
        return False
