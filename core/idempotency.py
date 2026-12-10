"""
SapticAI — Durable Write Action Idempotency Shield (Phase 1 Hardening)
Prevents duplicate writes (reminders, calendar events, emails, contacts, Drive uploads)
across restarts, network drops, duplicate webhooks, duplicate confirmations, and concurrent workers.
Uses PostgreSQL-backed uniqueness constraints (with SQLite compatibility for local/CI tests)
plus a bounded in-memory fast-path mirror.
"""
import time
import json
import hashlib
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Tuple
from sqlalchemy import text
from core.cache import BoundedTTLCache
from core.json_safe import safe_json_dumps

logger = logging.getLogger("peculiar_idempotency")

# Bounded fast-path in-memory mirror: {idempotency_key: (expires_ts, result_dict)}
_IDEMPOTENCY_CACHE = BoundedTTLCache("core.idempotency", maxsize=128, ttl=300.0)
_IDEMPOTENCY_TTL_SECONDS = 45.0
_EXTERNAL_WRITE_TTL_SECONDS = 300.0
_IN_FLIGHT_LEASE_SECONDS = 60.0
_MAX_CACHE_ENTRIES = 100
_TABLE_SYNCED_ENGINE_ID: Optional[int] = None

IDEMPOTENT_WRITE_TOOLS = {
    "create_reminder",
    "create_meeting",
    "create_calendar_event",
    "send_email",
    "upload_to_drive",
    "delete_meeting",
    "delete_reminder",
    "save_contact",
    "save_note_or_fact",
    "update_contact_commitment",
    "request_master_privacy_wipe",
    "create_notion_page",
    "update_notion_page",
}

EXTERNAL_WRITE_TOOLS = {
    "create_meeting",
    "create_calendar_event",
    "send_email",
    "upload_to_drive",
    "upload_file",
    "delete_meeting",
    "create_notion_page",
    "update_notion_page",
    "append_notion_page",
    "update_github_file",
}


def ensure_idempotency_table() -> None:
    """Create action_idempotency_keys table once per SQLAlchemy engine."""
    global _TABLE_SYNCED_ENGINE_ID
    import db
    cur_id = id(db.engine)
    if _TABLE_SYNCED_ENGINE_ID == cur_id:
        return
    try:
        is_pg = db.engine.dialect.name == "postgresql"
        with db.engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS action_idempotency_keys (
                        id SERIAL PRIMARY KEY,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        chat_id BIGINT NOT NULL,
                        tool_name TEXT NOT NULL,
                        request_fingerprint TEXT,
                        status TEXT NOT NULL DEFAULT 'executing',
                        result_json TEXT,
                        error_code TEXT,
                        created_at TIMESTAMPTZ DEFAULT now(),
                        updated_at TIMESTAMPTZ DEFAULT now(),
                        expires_at TIMESTAMPTZ NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_idempotency_chat_tool
                        ON action_idempotency_keys (chat_id, tool_name, expires_at)
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS action_idempotency_keys (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        chat_id INTEGER NOT NULL,
                        tool_name TEXT NOT NULL,
                        request_fingerprint TEXT,
                        status TEXT NOT NULL DEFAULT 'executing',
                        result_json TEXT,
                        error_code TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        expires_at TIMESTAMP NOT NULL
                    )
                """))
                conn.execute(text("""
                    CREATE INDEX IF NOT EXISTS idx_idempotency_chat_tool
                        ON action_idempotency_keys (chat_id, tool_name, expires_at)
                """))
        _TABLE_SYNCED_ENGINE_ID = cur_id
    except Exception as exc:
        logger.warning(f"ensure_idempotency_table notice: {exc}")


def compute_idempotency_key(chat_id: int, tool_name: str, arguments: dict) -> str:
    """Compute a deterministic SHA-256 idempotency key for a write action."""
    try:
        clean_args = {k: v for k, v in sorted((arguments or {}).items()) if v is not None}
        args_str = safe_json_dumps(clean_args, sort_keys=True, ensure_ascii=False)
    except Exception:
        args_str = str(sorted((arguments or {}).items()))
    payload = f"{chat_id}:{tool_name}:{args_str}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_utc_dt(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def _prune_memory_cache(now_ts: float) -> None:
    _IDEMPOTENCY_CACHE._purge_expired_locked(now_ts) if hasattr(_IDEMPOTENCY_CACHE, "_purge_expired_locked") else None


def check_idempotency(
    chat_id: int,
    tool_name: str,
    arguments: dict,
    explicit_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Check in-memory fast cache and durable DB for an existing idempotent outcome.

    Returns a replay / in-flight / unknown_outcome dictionary when found, else None.
    """
    if tool_name not in IDEMPOTENT_WRITE_TOOLS and tool_name not in EXTERNAL_WRITE_TOOLS and not explicit_key:
        return None

    key = explicit_key or compute_idempotency_key(chat_id, tool_name, arguments)
    now_ts = time.time()
    entry = _IDEMPOTENCY_CACHE.get(key)
    if entry:
        exp_ts, cached_res = entry
        if now_ts < exp_ts:
            logger.info(f"Idempotency fast-cache hit for {tool_name} (chat_id={chat_id})")
            replay_res = dict(cached_res)
            if replay_res.get("status") != "unknown_outcome":
                replay_res["idempotent_replay"] = True
            return replay_res
        _IDEMPOTENCY_CACHE.pop(key, None)

    ensure_idempotency_table()
    try:
        import db
        now_utc = datetime.now(timezone.utc)
        with db.engine.connect() as conn:
            row = conn.execute(
                text("SELECT status, result_json, error_code, updated_at, expires_at FROM action_idempotency_keys WHERE idempotency_key = :k LIMIT 1"),
                {"k": key},
            ).first()
            if not row:
                return None
            st, res_json, err_code, updated_at, expires_at = row
            exp_dt = _parse_utc_dt(expires_at)
            if exp_dt is not None and now_utc >= exp_dt:
                return None

            if st == "succeeded" and res_json:
                parsed = json.loads(res_json)
                if isinstance(parsed, dict):
                    replay_res = dict(parsed)
                    replay_res["idempotent_replay"] = True
                    _IDEMPOTENCY_CACHE[key] = (now_ts + _IDEMPOTENCY_TTL_SECONDS, dict(parsed))
                    return replay_res

            if st == "unknown_outcome":
                return {
                    "status": "unknown_outcome",
                    "action": tool_name,
                    "tool_name": tool_name,
                    "error": err_code or "uncertain_external_outcome",
                    "idempotency_key": key,
                    "message": (
                        f"Previous '{tool_name}' execution had an uncertain external outcome (timeout/crash). "
                        f"Refusing blind duplicate retry — please verify before re-sending."
                    ),
                }

            if st == "executing":
                upd_dt = _parse_utc_dt(updated_at)
                if upd_dt is not None and (now_utc - upd_dt).total_seconds() < _IN_FLIGHT_LEASE_SECONDS:
                    return {
                        "status": "error",
                        "action": tool_name,
                        "tool_name": tool_name,
                        "error": "duplicate_concurrent_execution",
                        "idempotency_key": key,
                        "message": f"'{tool_name}' is already executing with identical arguments.",
                    }
                # Stale in-flight external write: fail safe as unknown_outcome
                if tool_name in EXTERNAL_WRITE_TOOLS:
                    return {
                        "status": "unknown_outcome",
                        "action": tool_name,
                        "tool_name": tool_name,
                        "error": "stale_inflight_external_write",
                        "idempotency_key": key,
                        "message": (
                            f"Previous '{tool_name}' was interrupted mid-execution. "
                            f"Cannot safely retry without verifying external state."
                        ),
                    }
    except Exception as exc:
        logger.warning(f"check_idempotency DB notice: {exc}")
    return None


def claim_execution_slot(
    chat_id: int,
    tool_name: str,
    arguments: dict,
    explicit_key: Optional[str] = None,
    ttl_seconds: Optional[float] = None,
) -> Tuple[str, Optional[Dict[str, Any]], str]:
    """Atomically claim a durable execution lock row in action_idempotency_keys.

    Returns (state, existing_outcome_or_none, key) where state is one of:
    'acquired' | 'replay' | 'in_flight' | 'unknown_outcome'
    """
    key = explicit_key or compute_idempotency_key(chat_id, tool_name, arguments)
    if tool_name not in IDEMPOTENT_WRITE_TOOLS and tool_name not in EXTERNAL_WRITE_TOOLS and not explicit_key:
        return "acquired", None, key

    existing = check_idempotency(chat_id, tool_name, arguments, explicit_key=key)
    if existing is not None:
        st = existing.get("status")
        if st == "unknown_outcome":
            return "unknown_outcome", existing, key
        if existing.get("error") == "duplicate_concurrent_execution":
            return "in_flight", existing, key
        return "replay", existing, key

    ensure_idempotency_table()
    resolved_ttl = ttl_seconds or (_EXTERNAL_WRITE_TTL_SECONDS if tool_name in EXTERNAL_WRITE_TOOLS else _IDEMPOTENCY_TTL_SECONDS)
    now_utc = datetime.now(timezone.utc)
    exp_utc = now_utc + timedelta(seconds=resolved_ttl)
    fp = compute_idempotency_key(chat_id, tool_name, arguments)[:24]

    try:
        import db
        is_pg = db.engine.dialect.name == "postgresql"
        with db.engine.begin() as conn:
            # Reclaim expired rows for this exact key first
            conn.execute(
                text("DELETE FROM action_idempotency_keys WHERE idempotency_key = :k AND expires_at <= :now"),
                {"k": key, "now": now_utc},
            )
            params = {
                "k": key,
                "c": int(chat_id),
                "t": str(tool_name),
                "fp": fp,
                "now": now_utc,
                "exp": exp_utc,
            }
            if is_pg:
                row = conn.execute(
                    text("""
                        INSERT INTO action_idempotency_keys
                            (idempotency_key, chat_id, tool_name, request_fingerprint, status, created_at, updated_at, expires_at)
                        VALUES (:k, :c, :t, :fp, 'executing', :now, :now, :exp)
                        ON CONFLICT (idempotency_key) DO NOTHING
                        RETURNING id
                    """),
                    params,
                ).first()
                won = row is not None
            else:
                cur = conn.execute(
                    text("""
                        INSERT OR IGNORE INTO action_idempotency_keys
                            (idempotency_key, chat_id, tool_name, request_fingerprint, status, created_at, updated_at, expires_at)
                        VALUES (:k, :c, :t, :fp, 'executing', :now, :now, :exp)
                    """),
                    params,
                )
                won = getattr(cur, "rowcount", 0) > 0
        if won:
            return "acquired", None, key
    except Exception as exc:
        logger.warning(f"claim_execution_slot DB notice: {exc}")
        if tool_name in EXTERNAL_WRITE_TOOLS:
            # Fail closed on durable lock outage for external side-effect tools
            return "unknown_outcome", {
                "status": "unknown_outcome",
                "action": tool_name,
                "tool_name": tool_name,
                "error": "idempotency_store_unavailable",
                "idempotency_key": key,
                "message": (
                    f"Unable to verify durable execution lock for '{tool_name}'. "
                    "Blocking potentially duplicate external write for safety."
                ),
            }, key
        return "acquired", None, key

    # Another worker raced right before us — inspect current winner state
    race_existing = check_idempotency(chat_id, tool_name, arguments, explicit_key=key)
    if race_existing is not None:
        if race_existing.get("status") == "unknown_outcome":
            return "unknown_outcome", race_existing, key
        if race_existing.get("error") == "duplicate_concurrent_execution":
            return "in_flight", race_existing, key
        return "replay", race_existing, key
    return "in_flight", {
        "status": "error",
        "action": tool_name,
        "tool_name": tool_name,
        "error": "duplicate_concurrent_execution",
        "idempotency_key": key,
        "message": f"'{tool_name}' is already executing in a concurrent request.",
    }, key


def record_idempotency(
    chat_id: int,
    tool_name: str,
    arguments: dict,
    result: dict,
    explicit_key: Optional[str] = None,
) -> None:
    """Persist successful result in durable store & bounded cache; release slot on clean error."""
    if not isinstance(result, dict):
        return
    if tool_name not in IDEMPOTENT_WRITE_TOOLS and tool_name not in EXTERNAL_WRITE_TOOLS and not explicit_key:
        return

    key = explicit_key or compute_idempotency_key(chat_id, tool_name, arguments)
    status = result.get("status")

    # Unknown outcome must stick conservatively (never silently allow blind duplicate write)
    if status == "unknown_outcome":
        mark_idempotency_unknown(chat_id, tool_name, arguments, reason=result.get("error") or "unknown_outcome", explicit_key=key)
        return

    # Clean validation / precondition errors OR pre-confirm stages release the lock so valid retries succeed
    if status in ("error", "failed", "needs_info", "ambiguous", "needs_confirmation", "confirmation_required"):
        release_idempotency_slot(chat_id, tool_name, arguments, explicit_key=key)
        return

    now_ts = time.time()
    ttl = _EXTERNAL_WRITE_TTL_SECONDS if tool_name in EXTERNAL_WRITE_TOOLS else _IDEMPOTENCY_TTL_SECONDS
    _prune_memory_cache(now_ts)
    _IDEMPOTENCY_CACHE[key] = (now_ts + ttl, dict(result))

    ensure_idempotency_table()
    try:
        import db
        now_utc = datetime.now(timezone.utc)
        exp_utc = now_utc + timedelta(seconds=ttl)
        res_str = safe_json_dumps(result, ensure_ascii=False)
        with db.engine.begin() as conn:
            upd = conn.execute(
                text("""
                    UPDATE action_idempotency_keys
                    SET status = 'succeeded', result_json = :rj, error_code = NULL, updated_at = :now, expires_at = :exp
                    WHERE idempotency_key = :k
                """),
                {"rj": res_str, "now": now_utc, "exp": exp_utc, "k": key},
            )
            if getattr(upd, "rowcount", 0) == 0:
                conn.execute(
                    text("""
                        INSERT INTO action_idempotency_keys
                            (idempotency_key, chat_id, tool_name, request_fingerprint, status, result_json, created_at, updated_at, expires_at)
                        VALUES (:k, :c, :t, :fp, 'succeeded', :rj, :now, :now, :exp)
                    """),
                    {
                        "k": key,
                        "c": int(chat_id),
                        "t": str(tool_name),
                        "fp": key[:24],
                        "rj": res_str,
                        "now": now_utc,
                        "exp": exp_utc,
                    },
                )
    except Exception as exc:
        logger.warning(f"record_idempotency DB notice: {exc}")


def mark_idempotency_unknown(
    chat_id: int,
    tool_name: str,
    arguments: dict,
    reason: str = "external_timeout_or_crash",
    explicit_key: Optional[str] = None,
) -> str:
    """Persist 'unknown_outcome' after external timeout/crash to prevent blind duplicate writes."""
    key = explicit_key or compute_idempotency_key(chat_id, tool_name, arguments)
    now_ts = time.time()
    unknown_payload = {
        "status": "unknown_outcome",
        "action": tool_name,
        "tool_name": tool_name,
        "error": reason[:120],
        "idempotency_key": key,
    }
    _prune_memory_cache(now_ts)
    _IDEMPOTENCY_CACHE[key] = (now_ts + _EXTERNAL_WRITE_TTL_SECONDS, unknown_payload)

    ensure_idempotency_table()
    try:
        import db
        now_utc = datetime.now(timezone.utc)
        exp_utc = now_utc + timedelta(seconds=_EXTERNAL_WRITE_TTL_SECONDS)
        with db.engine.begin() as conn:
            upd = conn.execute(
                text("""
                    UPDATE action_idempotency_keys
                    SET status = 'unknown_outcome', error_code = :ec, updated_at = :now, expires_at = :exp
                    WHERE idempotency_key = :k
                """),
                {"ec": reason[:120], "now": now_utc, "exp": exp_utc, "k": key},
            )
            if getattr(upd, "rowcount", 0) == 0:
                conn.execute(
                    text("""
                        INSERT INTO action_idempotency_keys
                            (idempotency_key, chat_id, tool_name, request_fingerprint, status, error_code, created_at, updated_at, expires_at)
                        VALUES (:k, :c, :t, :fp, 'unknown_outcome', :ec, :now, :now, :exp)
                    """),
                    {
                        "k": key,
                        "c": int(chat_id),
                        "t": str(tool_name),
                        "fp": key[:24],
                        "ec": reason[:120],
                        "now": now_utc,
                        "exp": exp_utc,
                    },
                )
    except Exception as exc:
        logger.warning(f"mark_idempotency_unknown DB notice: {exc}")
    return key


def release_idempotency_slot(
    chat_id: int,
    tool_name: str,
    arguments: dict,
    explicit_key: Optional[str] = None,
) -> None:
    """Release an executing lock when a deterministic pre-check or safe error occurs."""
    key = explicit_key or compute_idempotency_key(chat_id, tool_name, arguments)
    _IDEMPOTENCY_CACHE.pop(key, None)
    try:
        import db
        ensure_idempotency_table()
        with db.engine.begin() as conn:
            conn.execute(text("DELETE FROM action_idempotency_keys WHERE idempotency_key = :k"), {"k": key})
    except Exception:
        pass


def clear_idempotency_cache() -> None:
    """Testing helper to reset both in-memory and DB idempotency state."""
    _IDEMPOTENCY_CACHE.clear()
    try:
        import db
        ensure_idempotency_table()
        with db.engine.begin() as conn:
            conn.execute(text("DELETE FROM action_idempotency_keys"))
    except Exception:
        pass
