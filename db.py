import os
import re
import hashlib
import time as pytime
from email.utils import parseaddr
import json
import logging
import contextvars
from typing import Optional, List, Dict, Any, Union
from dotenv import load_dotenv
from sqlalchemy import create_engine, text, bindparam
from core.json_safe import safe_json_dumps
from core.cache import BoundedTTLCache, BoundedSetCache

logger = logging.getLogger(__name__)

# Single-writer ContextVar: prevents double chat_logs insertion when caller (main.py) already logs turns
_EXTERNAL_CHAT_LOG_WRITER: contextvars.ContextVar[bool] = contextvars.ContextVar("_EXTERNAL_CHAT_LOG_WRITER", default=False)

_DB_OUTAGE_UNTIL_TS: float = 0.0
_DB_OUTAGE_REASON: str = ""
_REMINDER_MUTATION_SEQ: int = 0


def is_db_outage_error(exc: Optional[BaseException]) -> bool:
    """Detects database connectivity, quota exhaustion, or pool outage errors."""
    if exc is None:
        return False
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cls_name = type(cur).__name__.lower()
        msg = str(cur).lower()
        if any(
            k in cls_name
            for k in ("operationalerror", "interfaceerror", "databaseunavailableerror", "timeouterror")
        ):
            return True
        if any(
            marker in msg
            for marker in (
                "exceeded the quota",
                "quota",
                "connection failed",
                "could not connect",
                "connection refused",
                "too many connections",
                "remaining connection slots",
                "server closed the connection",
                "terminating connection",
                "connection timed out",
                "timeout expired",
                "network is unreachable",
                "name or service not known",
            )
        ):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def record_db_outage(exc: Optional[BaseException] = None, cooldown_seconds: float = 20.0) -> None:
    """Activates a brief DB cooldown window after an outage/quota error to prevent retry storms."""
    global _DB_OUTAGE_UNTIL_TS, _DB_OUTAGE_REASON
    _DB_OUTAGE_UNTIL_TS = max(_DB_OUTAGE_UNTIL_TS, pytime.time() + max(5.0, float(cooldown_seconds)))
    if exc is not None:
        _DB_OUTAGE_REASON = f"{type(exc).__name__}"


def is_db_in_cooldown() -> bool:
    return pytime.time() < _DB_OUTAGE_UNTIL_TS


def clear_db_outage() -> None:
    global _DB_OUTAGE_UNTIL_TS, _DB_OUTAGE_REASON
    _DB_OUTAGE_UNTIL_TS = 0.0
    _DB_OUTAGE_REASON = ""


def get_reminder_mutation_seq() -> int:
    return _REMINDER_MUTATION_SEQ


def invalidate_reminder_poll_cache() -> None:
    """Signals background reminder loop that reminders were created/updated/deleted."""
    global _REMINDER_MUTATION_SEQ
    _REMINDER_MUTATION_SEQ += 1


def get_next_pending_reminder_at(limit_hours: int = 24):
    """Returns the earliest pending unsent `remind_at` timestamp (or None if nothing pending)."""
    if is_db_in_cooldown():
        return None
    try:
        unsent = _unsent_reminder_sql()
        with engine.connect() as conn:
            row = conn.execute(
                text(f"""
                    SELECT MIN(remind_at)
                    FROM reminders
                    WHERE {unsent}
                      AND (status IS NULL OR status NOT IN ('deleted', 'superseded', 'dead_letter'))
                """)
            ).first()
        clear_db_outage()
        return row[0] if row else None
    except Exception as exc:
        if is_db_outage_error(exc):
            record_db_outage(exc)
        logger.debug("get_next_pending_reminder_at notice: %s", type(exc).__name__)
        return None


def set_external_chat_log_writer(enabled: bool):
    return _EXTERNAL_CHAT_LOG_WRITER.set(enabled)


def reset_external_chat_log_writer(token) -> None:
    _EXTERNAL_CHAT_LOG_WRITER.reset(token)


def has_external_chat_log_writer() -> bool:
    return bool(_EXTERNAL_CHAT_LOG_WRITER.get())

load_dotenv()
is_production = os.getenv("ENV", "").lower() == "production" or os.getenv("RENDER", "").lower() == "true" or os.getenv("ENVIRONMENT", "").lower() == "production"
raw_db_url = os.getenv("DATABASE_URL")
if not raw_db_url:
    if is_production:
        raise RuntimeError("FATAL: DATABASE_URL environment variable is missing in production environment. Refusing silent in-memory SQLite fallback.")
    raw_db_url = "sqlite:///:memory:"

if raw_db_url.startswith("postgres://"):
    raw_db_url = raw_db_url.replace("postgres://", "postgresql://", 1)

def _int_env(name: str, default: int, min_val: int = 1, max_val: int = 50) -> int:
    try:
        v = int(os.getenv(name, str(default)).strip())
        return max(min_val, min(max_val, v))
    except Exception:
        return default


from core.resource_profile import get_resource_profile as _get_resource_profile
_RESOURCE_PROFILE = _get_resource_profile()

DB_POOL_SIZE = _int_env("DB_POOL_SIZE", _RESOURCE_PROFILE.db_pool_size, min_val=1, max_val=50)
DB_MAX_OVERFLOW = _int_env("DB_MAX_OVERFLOW", _RESOURCE_PROFILE.db_max_overflow, min_val=0, max_val=50)
DB_POOL_TIMEOUT = _int_env("DB_POOL_TIMEOUT", _RESOURCE_PROFILE.db_pool_timeout, min_val=3, max_val=120)
DB_POOL_RECYCLE = _int_env("DB_POOL_RECYCLE", _RESOURCE_PROFILE.db_pool_recycle, min_val=30, max_val=3600)
DB_POOL_PRE_PING = os.getenv("DB_POOL_PRE_PING", "true").strip().lower() in ("1", "true", "yes", "on")

if raw_db_url.startswith("sqlite"):
    from sqlalchemy.pool import StaticPool
    engine = create_engine(
        raw_db_url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
else:
    engine = create_engine(
        raw_db_url,
        pool_size=DB_POOL_SIZE,
        max_overflow=DB_MAX_OVERFLOW,
        pool_timeout=DB_POOL_TIMEOUT,
        pool_recycle=DB_POOL_RECYCLE,
        pool_pre_ping=DB_POOL_PRE_PING,
    )


def get_db_pool_metrics() -> Dict[str, Any]:
    """Return current SQLAlchemy pool telemetry without exposing DB credentials."""
    pool = engine.pool
    metrics: Dict[str, Any] = {
        "resource_profile": _RESOURCE_PROFILE.name,
        "dialect": engine.dialect.name,
        "configured_pool_size": DB_POOL_SIZE,
        "configured_max_overflow": DB_MAX_OVERFLOW,
        "pool_timeout_s": DB_POOL_TIMEOUT,
        "pool_recycle_s": DB_POOL_RECYCLE,
        "pool_pre_ping": DB_POOL_PRE_PING,
    }
    for attr in ("size", "checkedin", "checkedout", "overflow"):
        fn = getattr(pool, attr, None)
        if callable(fn):
            try:
                metrics[attr] = fn()
            except Exception:
                pass
    return metrics


def give_consent(chat_id):
    chat_id = canonical_chat_id(chat_id)
    now_expr = "NOW()" if engine.dialect.name == "postgresql" else "CURRENT_TIMESTAMP"
    with engine.begin() as conn:
        conn.execute(
            text(f"""
                INSERT INTO users (telegram_chat_id, consented_at)
                VALUES (:c, {now_expr})
                ON CONFLICT (telegram_chat_id)
                DO UPDATE SET consented_at = {now_expr}
            """),
            {"c": chat_id},
        )
    # If onboarding happens after morning hours (after 10:30 AM IST),
    # mark today's morning briefing as skipped so new user never receives 'Good Morning' in the evening!
    try:
        from datetime import datetime
        from timing import IST
        import core.timeutil as timeutil
        now_ist = timeutil.now(IST)
        if now_ist.hour >= 11:
            record_morning_briefing_sent(chat_id, now_ist.strftime("%Y-%m-%d"), "onboarding_afternoon_skipped")
    except Exception:
        pass


_CONSENTED_CHAT_IDS_CACHE = BoundedSetCache("db.consented_chats", maxsize=2048, ttl=3600.0)


def has_consent(chat_id):
    chat_id = canonical_chat_id(chat_id)
    if chat_id in _CONSENTED_CHAT_IDS_CACHE:
        return True
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT consented_at FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id},
            ).first()
        consented = bool(row and row[0])
        if consented:
            _CONSENTED_CHAT_IDS_CACHE.add(chat_id)
        return consented
    except Exception as exc:
        logger.warning(f"has_consent DB error for {chat_id}: {exc}")
        return True  # Resilient fallback so active users are never blocked on DB hiccups


def set_persona(chat_id, persona):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET persona = :p WHERE telegram_chat_id = :c"),
            {"p": persona, "c": chat_id},
        )


def get_persona(chat_id):
    chat_id = canonical_chat_id(chat_id)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT persona FROM users WHERE telegram_chat_id = :c"),
            {"c": chat_id},
        ).first()
    return row[0] if row else None


def set_categories(chat_id, cats):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        try:
            conn.execute(
                text("UPDATE users SET categories = :cats WHERE telegram_chat_id = :c"),
                {"cats": cats, "c": chat_id},
            )
        except Exception:
            try:
                conn.execute(text("ALTER TABLE users ADD COLUMN categories TEXT"))
                conn.execute(
                    text("UPDATE users SET categories = :cats WHERE telegram_chat_id = :c"),
                    {"cats": json.dumps(cats) if isinstance(cats, (list, dict)) else str(cats), "c": chat_id},
                )
            except Exception as e:
                print("set_categories fallback error:", e)


def get_categories(chat_id):
    chat_id = canonical_chat_id(chat_id)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT categories FROM users WHERE telegram_chat_id = :c"),
            {"c": chat_id},
        ).first()
    return list(row[0]) if row and row[0] else []


def normalize_language_code(lang: Optional[str]) -> str:
    """Normalizes any language code or alias to canonical 'english', 'hindi', or 'hinglish'."""
    if not lang:
        return "hinglish"
    c = str(lang).strip().lower()
    if c in ("english", "en", "eng", "en-us", "en-gb"):
        return "english"
    if c in ("hindi", "hi", "hin"):
        return "hindi"
    if c in ("hinglish", "hi-en", "en-hi"):
        return "hinglish"
    return c


_USER_LANG_CACHE = BoundedTTLCache("db.user_lang", maxsize=512, ttl=600)

def get_user_language(chat_id):
    chat_id = canonical_chat_id(chat_id)
    cached = _USER_LANG_CACHE.get(chat_id)
    import time as _t
    now_ts = _t.time()
    if cached and (now_ts - cached.get("ts", 0) < 180.0):
        return cached.get("lang")
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT language FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id},
            ).first()
            if row and row[0]:
                lang = normalize_language_code(row[0])
                _USER_LANG_CACHE[chat_id] = {"ts": now_ts, "lang": lang}
                return lang
    except Exception as exc:
        print("get_user_language error:", exc)
    return None


_USER_PREF_CACHE = BoundedTTLCache("db.user_pref", maxsize=512, ttl=600)


def set_user_language(chat_id, lang: str):
    chat_id = canonical_chat_id(chat_id)
    ensure_user(chat_id)
    clean_lang = normalize_language_code(lang)
    import time as _t
    _USER_LANG_CACHE[chat_id] = {"ts": _t.time(), "lang": clean_lang}
    _USER_PREF_CACHE.pop(chat_id, None)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET language = :l WHERE telegram_chat_id = :c"),
                {"l": clean_lang, "c": chat_id},
            )
    except Exception as exc:
        print("set_user_language error:", exc)


def set_user_preference(chat_id, reply_language: str, tone: str = "concise"):
    chat_id = canonical_chat_id(chat_id)
    ensure_user(chat_id)
    clean_lang = normalize_language_code(reply_language or "english")
    clean_tone = str(tone or "concise").strip().lower()
    import time as _t
    _USER_LANG_CACHE[chat_id] = {"ts": _t.time(), "lang": clean_lang}
    _USER_PREF_CACHE[chat_id] = {"ts": _t.time(), "data": {"reply_language": clean_lang, "tone": clean_tone}}
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET language = :l, persona = :p WHERE telegram_chat_id = :c"),
                {"l": clean_lang, "p": clean_tone, "c": chat_id},
            )
        save_note_or_fact(chat_id, f"User Communication Preference: Language={clean_lang.title()}, Tone={clean_tone.title()}", category="preference")
    except Exception as exc:
        print("set_user_preference error:", exc)
    return {"reply_language": clean_lang, "tone": clean_tone}


def get_user_preference(chat_id):
    chat_id = canonical_chat_id(chat_id)
    import time as _t
    now_ts = _t.time()
    cached_p = _USER_PREF_CACHE.get(chat_id)
    if cached_p and (now_ts - cached_p["ts"] < 60.0):
        return cached_p["data"]
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT language, persona FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id},
            ).first()
            if row:
                lang = normalize_language_code(row[0]) if row[0] else "hinglish"
                tone = (str(row[1]).strip() if row[1] else "concise")
                _USER_LANG_CACHE[chat_id] = {"ts": now_ts, "lang": lang}
                data = {"reply_language": lang, "tone": tone}
                _USER_PREF_CACHE[chat_id] = {"ts": now_ts, "data": data}
                return data
    except Exception as exc:
        print("get_user_preference error:", exc)
    return {"reply_language": "hinglish", "tone": "concise"}


_MEMORY_ITEMS_RECURRENCE_INITIALIZED = False
_MEMORY_ITEMS_STATUS_INITIALIZED = False

def _init_memory_items_status_column():
    global _MEMORY_ITEMS_STATUS_INITIALIZED
    if _MEMORY_ITEMS_STATUS_INITIALIZED:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("ALTER TABLE memory_items ADD COLUMN IF NOT EXISTS status VARCHAR(50) DEFAULT 'active';"))
            else:
                try:
                    conn.execute(text("ALTER TABLE memory_items ADD COLUMN status TEXT DEFAULT 'active';"))
                except Exception:
                    pass
        _MEMORY_ITEMS_STATUS_INITIALIZED = True
    except Exception as exc:
        print("_init_memory_items_status_column error:", exc)

def _init_memory_items_recurrence_column():
    global _MEMORY_ITEMS_RECURRENCE_INITIALIZED
    if _MEMORY_ITEMS_RECURRENCE_INITIALIZED:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("ALTER TABLE memory_items ADD COLUMN IF NOT EXISTS recurrence VARCHAR(50) DEFAULT 'none';"))
            else:
                try:
                    conn.execute(text("ALTER TABLE memory_items ADD COLUMN recurrence TEXT DEFAULT 'none';"))
                except Exception:
                    pass
        _MEMORY_ITEMS_RECURRENCE_INITIALIZED = True
    except Exception as exc:
        print("_init_memory_items_recurrence_column error:", exc)


def save_memory(chat_id, category, title, amount, due_date, due_time, duration_minutes=30, recurrence="none"):
    _init_memory_items_recurrence_column()
    chat_id = canonical_chat_id(chat_id)
    category = category or "appointments"
    tm = due_time
    d = due_date
    dur = int(duration_minutes) if duration_minutes else 30
    rec = (recurrence or "none").strip().lower()
    if engine.dialect.name == "sqlite":
        if hasattr(due_time, "strftime"):
            tm = due_time.strftime("%H:%M:%S")
        if hasattr(due_date, "isoformat"):
            d = due_date.isoformat()
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO memory_items "
                "(user_id, category, title, amount, due_date, due_time, duration_minutes, recurrence) "
                "SELECT id, :cat, :t, :a, :d, :tm, :dur, :rec FROM users "
                "WHERE telegram_chat_id = :c RETURNING id"
            ),
            {"cat": category, "t": title, "a": amount, "d": d,
             "tm": tm, "dur": dur, "rec": rec, "c": chat_id},
        ).first()
    if row:
        bump_user_sync_version(chat_id, source="memory_item")
    return row[0] if row else None


def list_memories(chat_id):
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.category, m.title, m.amount, m.due_date, m.due_time, COALESCE(m.duration_minutes, 30) AS duration_minutes "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c "
                "ORDER BY m.due_date NULLS LAST, m.due_time NULLS LAST, m.id DESC "
                "LIMIT 20"
            ),
            {"c": chat_id},
        ).fetchall()
    return rows


def items_for_date(chat_id, d):
    chat_id = canonical_chat_id(chat_id)
    _init_memory_items_recurrence_column()
    _init_memory_items_status_column()
    _init_memory_items_recurrence_column()
    _init_memory_items_calendar_id_column()
    d_val = d.isoformat() if hasattr(d, "isoformat") and engine.dialect.name == "sqlite" else d
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.category, m.title, m.amount, m.due_time, m.id, COALESCE(m.duration_minutes, 30) AS duration_minutes, m.due_date, COALESCE(m.recurrence, 'none') AS recurrence "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c "
                "  AND (m.status IS NULL OR m.status != 'deleted') "
                "  AND (m.due_date = :d OR (m.recurrence IS NOT NULL AND m.recurrence != 'none' AND m.due_date <= :d)) "
                "ORDER BY m.due_time NULLS FIRST, m.id"
            ),
            {"c": chat_id, "d": d_val},
        ).fetchall()

    if not rows:
        return []

    from datetime import date as _dt_date
    if isinstance(d, str):
        try:
            target_date = _dt_date.fromisoformat(d.strip()[:10])
        except Exception:
            target_date = None
    elif isinstance(d, _dt_date):
        target_date = d
    else:
        target_date = None

    projected = []
    for r in rows:
        row_due_d = r[6]
        rec = (r[7] if len(r) > 7 else "none") or "none"
        if rec == "none":
            projected.append(r[:7])
            continue

        if target_date is None:
            projected.append(r[:7])
            continue

        if isinstance(row_due_d, str):
            try:
                base_date = _dt_date.fromisoformat(row_due_d.strip()[:10])
            except Exception:
                base_date = target_date
        elif isinstance(row_due_d, _dt_date):
            base_date = row_due_d
        else:
            base_date = target_date

        if target_date < base_date:
            continue

        if rec == "daily":
            projected.append(r[:7])
        elif rec == "weekdays" and target_date.weekday() < 5:
            projected.append(r[:7])
        elif rec == "weekly" and target_date.weekday() == base_date.weekday():
            projected.append(r[:7])

    return projected


def items_for_date_range(chat_id, start_d, end_d):
    chat_id = canonical_chat_id(chat_id)
    _init_memory_items_recurrence_column()
    _init_memory_items_status_column()
    _init_memory_items_recurrence_column()
    _init_memory_items_calendar_id_column()
    s_val = start_d.isoformat() if hasattr(start_d, "isoformat") and engine.dialect.name == "sqlite" else start_d
    e_val = end_d.isoformat() if hasattr(end_d, "isoformat") and engine.dialect.name == "sqlite" else end_d
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.category, m.title, m.amount, m.due_time, m.due_date, m.id, COALESCE(m.duration_minutes, 30) AS duration_minutes, COALESCE(m.recurrence, 'none') AS recurrence "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c "
                "  AND (m.status IS NULL OR m.status != 'deleted') "
                "  AND ((m.due_date >= :s AND m.due_date <= :e) OR (m.recurrence IS NOT NULL AND m.recurrence != 'none' AND m.due_date <= :e)) "
                "ORDER BY m.due_date ASC, m.due_time NULLS FIRST, m.id"
            ),
            {"c": chat_id, "s": s_val, "e": e_val},
        ).fetchall()

    if not rows:
        return []

    from datetime import date as _dt_date, timedelta as _dt_td
    def _coerce_d(val):
        if isinstance(val, _dt_date):
            return val
        if isinstance(val, str):
            try:
                return _dt_date.fromisoformat(val.strip()[:10])
            except Exception:
                return None
        return None

    s_date = _coerce_d(start_d)
    e_date = _coerce_d(end_d)
    if s_date is None or e_date is None or e_date < s_date:
        return [r[:7] for r in rows]

    projected = []
    for r in rows:
        rec = ((r[7] if len(r) > 7 else "none") or "none").strip().lower()
        row_due_d = _coerce_d(r[4])
        if rec == "none" or row_due_d is None:
            projected.append(r[:7])
            continue
        cur = max(s_date, row_due_d)
        while cur <= e_date:
            match = (
                rec == "daily"
                or (rec == "weekdays" and cur.weekday() < 5)
                or (rec == "weekly" and cur.weekday() == row_due_d.weekday())
            )
            if match:
                cur_val = cur.isoformat() if isinstance(r[4], str) else cur
                projected.append((r[0], r[1], r[2], r[3], cur_val, r[5], r[6]))
            cur += _dt_td(days=1)

    projected.sort(key=lambda item: (str(item[4] or ""), str(item[3] or ""), int(item[5] or 0)))
    return projected


def update_memory_time(chat_id, item_id, new_due_time):
    chat_id = canonical_chat_id(chat_id)
    tm = new_due_time
    if engine.dialect.name == "sqlite" and hasattr(new_due_time, "strftime"):
        tm = new_due_time.strftime("%H:%M:%S")
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE memory_items SET due_time = :tm "
                "WHERE id = :id AND user_id IN (SELECT id FROM users WHERE telegram_chat_id = :c)"
            ),
            {"tm": tm, "id": item_id, "c": chat_id}
        )


def update_memory_item_full(chat_id, item_id, title=None, due_time=None, due_date=None, duration_minutes=None, recurrence=None):
    chat_id = canonical_chat_id(chat_id)
    _init_memory_items_recurrence_column()
    updates = []
    params = {"id": item_id, "c": chat_id}
    if title is not None:
        updates.append("title = :t")
        params["t"] = title
    if due_time is not None:
        updates.append("due_time = :tm")
        params["tm"] = due_time.strftime("%H:%M:%S") if (engine.dialect.name == "sqlite" and hasattr(due_time, "strftime")) else due_time
    if due_date is not None:
        updates.append("due_date = :d")
        params["d"] = due_date.isoformat() if (engine.dialect.name == "sqlite" and hasattr(due_date, "isoformat")) else due_date
    if duration_minutes is not None:
        updates.append("duration_minutes = :dur")
        params["dur"] = int(duration_minutes)
    if recurrence is not None:
        updates.append("recurrence = :rec")
        params["rec"] = (recurrence or "none").strip().lower()
    if updates:
        sql = f"UPDATE memory_items SET {', '.join(updates)} WHERE id = :id AND user_id IN (SELECT id FROM users WHERE telegram_chat_id = :c)"
        with engine.begin() as conn:
            conn.execute(text(sql), params)



def delete_user(chat_id):
    canon_cid = canonical_chat_id(chat_id)
    try:
        wipe_all_user_memories(canon_cid)
    except Exception:
        pass
    # memory_items aur reminders apne aap delete honge (ON DELETE CASCADE)
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM users WHERE telegram_chat_id = :c OR telegram_chat_id = :raw_c"),
            {"c": canon_cid, "raw_c": chat_id},
        )


def wipe_all_user_memories(chat_id: int):
    chat_id = canonical_chat_id(chat_id)
    try:
        clear_pending_chat_turns(chat_id)
    except Exception:
        pass
    """
    Complete GDPR/Master Privacy Wipe across ALL ~30 user tables, PII fields on `users`,
    private disk/R2 uploaded files, and in-memory prompt/context/quota caches.
    Each statement runs in an isolated transaction so an absent optional table/column
    never rolls back deletions from other tables.
    """
    uid = None
    with engine.connect() as conn:
        u_row = conn.execute(
            text("SELECT id FROM users WHERE telegram_chat_id = :c"),
            {"c": chat_id}
        ).first()
        if u_row:
            uid = int(u_row[0])

    if not uid:
        return False

    deletions = [
        ("DELETE FROM user_facts WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM reminders WHERE item_id IN (SELECT id FROM memory_items WHERE user_id = :u)", {"u": uid}),
        ("DELETE FROM embedding_retry_queue WHERE memory_id IN (SELECT id FROM memories WHERE user_id = :u)", {"u": uid}),
        ("DELETE FROM memory_items WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM chat_logs WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM contact_memories WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM smart_list_items WHERE list_id IN (SELECT id FROM smart_lists WHERE user_id = :u)", {"u": uid}),
        ("DELETE FROM smart_lists WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM board_cards WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_rules WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM memories WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM entity_aliases WHERE entity_id IN (SELECT id FROM entities WHERE user_id = :u)", {"u": uid}),
        ("DELETE FROM entities WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM measurements WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM memory_versions WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM commitments WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM failed_extractions WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM projects WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM conversation_summaries WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_corrections WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_relationships WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_subscriptions WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM pending_followups WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_integrations WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_mcp_servers WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM google_tokens WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM email_links WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_device_sessions WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM web_verifications WHERE telegram_chat_id = :cs", {"cs": str(chat_id)}),
        ("DELETE FROM web_email_link_sources WHERE telegram_chat_id = :c", {"c": chat_id}),
        ("DELETE FROM pending_actions WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM pending_action_groups WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM processed_user_emails WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM oauth_states WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM turn_traces WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM shared_bubble_members WHERE owner_user_id = :u OR shared_with_chat_id = :c", {"u": uid, "c": chat_id}),
        ("DELETE FROM memory_bubbles WHERE user_id = :u", {"u": uid}),
        ("DELETE FROM user_expenses WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_travel_bookings WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM working_contexts WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM active_contexts WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM directed_dispatches WHERE sender_chat_id = :c OR recipient_chat_id = :c", {"c": chat_id}),
        ("DELETE FROM in_app_notifications WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM payment_requests WHERE creator_chat_id = :c OR payer_chat_id = :c", {"c": chat_id}),
        ("DELETE FROM daily_morning_briefings WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM daily_evening_wrapups WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_location_state WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_sync_state WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_engagement_stats WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM invite_codes WHERE owner_chat_id = :c OR redeemed_by_chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_feedback WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_security_vault WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_token_quotas WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM user_token_usage WHERE chat_id = :c", {"c": chat_id}),
        ("DELETE FROM identity_links WHERE source_chat_id = :c OR canonical_chat_id = :c", {"c": chat_id}),
        ("UPDATE users SET state = NULL, state_data = NULL, persona = NULL, consented_at = NULL WHERE id = :u", {"u": uid}),
        ("UPDATE users SET phone_number = NULL WHERE id = :u", {"u": uid}),
        ("UPDATE users SET upi_id = NULL WHERE id = :u", {"u": uid}),
        ("UPDATE users SET username = NULL, avatar_config = NULL WHERE id = :u", {"u": uid}),
        ("UPDATE users SET display_name = NULL, first_name = NULL, last_name = NULL WHERE id = :u", {"u": uid}),
        ("UPDATE users SET phone = NULL, email = NULL WHERE id = :u", {"u": uid}),
    ]

    if engine.dialect.name == "postgresql":
        with engine.connect() as base_conn:
            ac_conn = base_conn.execution_options(isolation_level="AUTOCOMMIT")
            for sql, params in deletions:
                try:
                    ac_conn.execute(text(sql), params)
                except Exception:
                    pass
    else:
        for sql, params in deletions:
            try:
                with engine.begin() as conn:
                    conn.execute(text(sql), params)
            except Exception:
                pass

    # Clean up private disk uploads owned by this user
    try:
        import shutil
        base_uploads = os.getenv("PRIVATE_UPLOAD_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "private_uploads"))
        for sub in (str(chat_id), str(uid)):
            target_dir = os.path.join(base_uploads, sub)
            if os.path.isdir(target_dir):
                shutil.rmtree(target_dir, ignore_errors=True)
    except Exception:
        pass

    try:
        from state.active_context import clear_active_context
        clear_active_context(chat_id)
    except Exception:
        pass

    try:
        from agent.prompt import _USER_META_CACHE, _UNIFIED_PROMPT_CACHE
        _USER_META_CACHE.pop(chat_id, None)
        _UNIFIED_PROMPT_CACHE.pop(canonical_chat_id(chat_id), None)
        _UNIFIED_PROMPT_CACHE.pop(chat_id, None)
    except Exception:
        pass

    try:
        from memory.store import invalidate_memory_caches
        invalidate_memory_caches(uid)
    except Exception:
        pass

    try:
        from security.quota_manager import reset_quota_l1_cache
        reset_quota_l1_cache()
    except Exception:
        pass

    if engine.dialect.name != "postgresql":
        try:
            import sqlite3
            v_db = os.getenv("PECULIARAI_WEB_VERIFY_DB", "peculiarai_web_verify.sqlite3")
            if os.path.exists(v_db):
                with sqlite3.connect(v_db) as v_conn:
                    v_conn.execute("DELETE FROM web_verifications WHERE telegram_chat_id = ?", (str(chat_id),))
                    v_conn.commit()
        except Exception:
            pass

    bump_user_sync_version(chat_id, source="privacy_wipe")
    try:
        _SECURITY_CODE_MEMORY.pop(chat_id, None)
    except Exception:
        pass
    return True


def export_data(chat_id):
    with engine.connect() as conn:
        u = conn.execute(
            text(
                "SELECT persona, categories, consented_at FROM users "
                "WHERE telegram_chat_id = :c"
            ),
            {"c": chat_id},
        ).first()
        rows = conn.execute(
            text(
                "SELECT m.category, m.title, m.amount, m.due_date, m.due_time, m.created_at "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c ORDER BY m.id"
            ),
            {"c": chat_id},
        ).fetchall()
    if not u:
        return None
    return {
        "persona": u[0],
        "categories": list(u[1] or []),
        "consented_at": u[2],
        "memories": [
            {"category": r[0], "title": r[1], "amount": r[2],
             "due_date": r[3], "due_time": r[4], "saved_at": r[5]}
            for r in rows
        ],
    }


# ---------- Reminders Scheduler & Multi-Instance Locking ----------

_REMINDERS_COLS_INITIALIZED = False

def _unsent_reminder_sql(alias: str = "") -> str:
    """Returns a dialect-safe SQL predicate matching unsent reminder rows."""
    prefix = f"{alias}." if alias else ""
    if engine.dialect.name == "postgresql":
        return f"({prefix}sent IS NOT TRUE)"
    return f"({prefix}sent IS NOT TRUE OR {prefix}sent = 0)"


def _parse_dt_value(val):
    if isinstance(val, str):
        from datetime import datetime
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except Exception:
            try:
                return datetime.strptime(val.split(".")[0], "%Y-%m-%d %H:%M:%S")
            except Exception:
                return val
    return val


def _compute_next_occurrence_datetimes(remind_at, due_at, recurrence: str):
    """Advances remind_at and due_at by one recurrence period ('daily', 'weekly', 'weekdays')."""
    from datetime import timedelta
    remind_dt = _parse_dt_value(remind_at)
    due_dt = _parse_dt_value(due_at)
    step_days = 7 if recurrence == "weekly" else 1
    next_remind_at = (remind_dt + timedelta(days=step_days)) if hasattr(remind_dt, "year") else None
    next_due_at = (due_dt + timedelta(days=step_days)) if hasattr(due_dt, "year") else None
    if recurrence == "weekdays" and next_due_at and next_due_at.weekday() >= 5:
        add_days = 2 if next_due_at.weekday() == 5 else 1
        next_remind_at = (next_remind_at + timedelta(days=add_days)) if next_remind_at else None
        next_due_at = (next_due_at + timedelta(days=add_days)) if next_due_at else None
    return next_remind_at, next_due_at


def _schedule_next_recurring_slot(conn, item_id: int, remind_at, due_at, label: Optional[str], recurrence: str) -> None:
    """Idempotently inserts the next occurrence for (item_id, label) without blocking other labels."""
    if recurrence not in ("daily", "weekly", "weekdays"):
        return
    # Guard: never schedule legacy 9 AM day_before / due_day reminders for recurring tasks
    if label in ("day_before", "due_day"):
        return
    next_remind_at, next_due_at = _compute_next_occurrence_datetimes(remind_at, due_at, recurrence)
    if not next_remind_at:
        return
    unsent_cond = _unsent_reminder_sql()

    # For standard proximity alerts (15min, 5min, at_time), ensure that ALL THREE proximity alerts
    # exist for the upcoming occurrence date, so an item created within 15min never permanently misses 15min.
    if label in ("15min", "5min", "at_time"):
        from timing import IST
        from datetime import datetime as dt_cls, time as dt_time, timedelta
        m_info = conn.execute(
            text("SELECT due_time FROM memory_items WHERE id = :id"),
            {"id": item_id},
        ).first()
        m_due_time = m_info[0] if m_info else None
        if m_due_time:
            if isinstance(m_due_time, str):
                try:
                    parts = [int(p) for p in m_due_time.split(":")[:3]]
                    m_due_time = dt_time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
                except Exception:
                    pass
            if hasattr(m_due_time, "hour"):
                occ_date = next_due_at.date() if hasattr(next_due_at, "date") else next_remind_at.date()
                event_dt = dt_cls.combine(occ_date, m_due_time, tzinfo=IST)
                slots = [
                    (event_dt - timedelta(minutes=15), "15min"),
                    (event_dt - timedelta(minutes=5), "5min"),
                    (event_dt, "at_time"),
                ]
                for s_at, s_label in slots:
                    exists = conn.execute(
                        text(
                            f"SELECT id FROM reminders "
                            f"WHERE item_id = :id "
                            f"  AND COALESCE(label, '') = :label "
                            f"  AND ({unsent_cond} OR remind_at = :slot_at) "
                            f"  AND (status IS NULL OR status NOT IN ('deleted', 'superseded', 'dead_letter'))"
                        ),
                        {"id": item_id, "label": s_label, "slot_at": s_at},
                    ).first()
                    if not exists:
                        conn.execute(
                            text("INSERT INTO reminders (item_id, remind_at, due_at, label) VALUES (:item_id, :remind_at, :due_at, :label)"),
                            {"item_id": item_id, "remind_at": s_at, "due_at": s_at, "label": s_label},
                        )
                return

    existing_next = conn.execute(
        text(
            f"SELECT id FROM reminders "
            f"WHERE item_id = :id "
            f"  AND COALESCE(label, '') = COALESCE(:label, '') "
            f"  AND ({unsent_cond} OR remind_at = :next_remind_at) "
            f"  AND (status IS NULL OR status NOT IN ('deleted', 'superseded', 'dead_letter'))"
        ),
        {"id": item_id, "label": label, "next_remind_at": next_remind_at},
    ).first()
    if not existing_next:
        conn.execute(
            text("INSERT INTO reminders (item_id, remind_at, due_at, label) VALUES (:item_id, :remind_at, :due_at, :label)"),
            {"item_id": item_id, "remind_at": next_remind_at, "due_at": next_due_at, "label": label},
        )


def backfill_recurring_reminders() -> int:
    """
    Scans active recurring items and ensures all upcoming proximity alerts (15min, 5min, at_time)
    are present in the reminders table, healing items that missed their initial 15min alert.
    """
    from timing import IST
    import core.timeutil as timeutil
    from datetime import datetime as dt_cls, timedelta, time as dt_time

    backfilled_count = 0
    unsent_cond = _unsent_reminder_sql()
    now = timeutil.now(IST)

    try:
        with engine.begin() as conn:
            items = conn.execute(text("""
                SELECT m.id, m.due_time, m.recurrence, m.due_date
                FROM memory_items m
                WHERE (m.status IS NULL OR m.status != 'deleted')
                  AND m.recurrence IN ('daily', 'weekly', 'weekdays')
                  AND m.due_time IS NOT NULL
            """)).fetchall()

            for item_id, due_time, rec, due_date in items:
                unsent = conn.execute(text(f"""
                    SELECT id, remind_at, due_at, label
                    FROM reminders
                    WHERE item_id = :id AND {unsent_cond}
                      AND (status IS NULL OR status NOT IN ('deleted', 'superseded', 'dead_letter'))
                    ORDER BY remind_at ASC
                """), {"id": item_id}).fetchall()

                if not unsent:
                    continue

                first_remind_at = _parse_dt_value(unsent[0][1])
                if not hasattr(first_remind_at, "astimezone"):
                    continue
                occ_date = first_remind_at.astimezone(IST).date()

                t_obj = due_time
                if isinstance(t_obj, str):
                    try:
                        parts = [int(p) for p in t_obj.split(":")[:3]]
                        t_obj = dt_time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
                    except Exception:
                        pass
                if not hasattr(t_obj, "hour"):
                    continue

                event_dt = dt_cls.combine(occ_date, t_obj, tzinfo=IST)
                slots = [
                    (event_dt - timedelta(minutes=15), "15min"),
                    (event_dt - timedelta(minutes=5), "5min"),
                    (event_dt, "at_time"),
                ]

                existing_labels = {r[3] for r in unsent}
                for slot_at, slot_label in slots:
                    if slot_label not in existing_labels and slot_at > now:
                        conn.execute(text("""
                            INSERT INTO reminders (item_id, remind_at, due_at, label)
                            VALUES (:mid, :remind_at, :due_at, :label)
                        """), {
                            "mid": item_id,
                            "remind_at": slot_at,
                            "due_at": slot_at,
                            "label": slot_label,
                        })
                        backfilled_count += 1
    except Exception as exc:
        logger.debug(f"backfill_recurring_reminders error: {exc}")
    return backfilled_count


def _init_reminders_scheduler_columns():
    global _REMINDERS_COLS_INITIALIZED
    if _REMINDERS_COLS_INITIALIZED:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS sent BOOLEAN DEFAULT false;
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS due_at TIMESTAMPTZ;
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ;
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS claimed_by VARCHAR(64);
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS status VARCHAR(50) DEFAULT 'active';
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS attempt_count INTEGER DEFAULT 0;
                    ALTER TABLE reminders ADD COLUMN IF NOT EXISTS last_error TEXT;
                """))
            else:
                for col, c_type in [
                    ("due_at", "TIMESTAMP"),
                    ("sent_at", "TIMESTAMP"),
                    ("claimed_by", "TEXT"),
                    ("claimed_at", "TIMESTAMP"),
                    ("status", "TEXT DEFAULT 'active'"),
                    ("attempt_count", "INTEGER DEFAULT 0"),
                    ("last_error", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE reminders ADD COLUMN {col} {c_type}"))
                    except Exception:
                        pass
        _REMINDERS_COLS_INITIALIZED = True
        try:
            backfill_recurring_reminders()
        except Exception:
            pass
    except Exception as exc:
        logger.debug(f"Reminders scheduler column init notice: {exc}")


def add_reminders(item_id, reminders):
    _init_reminders_scheduler_columns()
    with engine.begin() as conn:
        for remind_at, label in reminders:
            conn.execute(
                text(
                    "INSERT INTO reminders (item_id, remind_at, due_at, label) "
                    "VALUES (:i, :a, :a, :l)"
                ),
                {"i": item_id, "a": remind_at, "l": label},
            )
    invalidate_reminder_poll_cache()


def claim_pending_reminders(worker_id: str = "worker_1", now = None, limit: int = 50, stale_seconds: int = 300, max_attempts: int = 3):
    """
    Multi-instance scheduler with concurrency control and dead-letter capping.
    Uses FOR UPDATE SKIP LOCKED on PostgreSQL to prevent double-sending across Render instances.
    On SQLite, uses an atomic transaction.
    """
    from datetime import timedelta
    from timing import IST
    import core.timeutil as timeutil

    if now is None:
        now = timeutil.now(IST)

    _init_reminders_scheduler_columns()
    is_pg = engine.dialect.name == "postgresql"
    stale_cutoff = now - timedelta(seconds=stale_seconds)
    unsent_r = _unsent_reminder_sql("r")
    unsent_plain = _unsent_reminder_sql()

    with engine.begin() as conn:
        # Move any repeatedly failing stale claims to dead_letter so they cannot spam indefinitely
        conn.execute(
            text(f"""
                UPDATE reminders
                SET status = 'dead_letter', claimed_by = NULL, claimed_at = NULL
                WHERE {unsent_plain}
                  AND (status IS NULL OR status NOT IN ('deleted', 'superseded', 'dead_letter'))
                  AND COALESCE(attempt_count, 0) >= :max_attempts
                  AND (claimed_at IS NULL OR claimed_at < :stale_cutoff)
            """),
            {"max_attempts": max_attempts, "stale_cutoff": stale_cutoff},
        )

        if is_pg:
            query = text(f"""
                SELECT r.id, u.telegram_chat_id, m.category, m.title, m.amount,
                       m.due_date, m.due_time, r.label, COALESCE(r.due_at, r.remind_at) as scheduled_at,
                       m.id as item_id
                FROM reminders r
                JOIN memory_items m ON m.id = r.item_id
                JOIN users u ON u.id = m.user_id
                WHERE {unsent_r}
                  AND (m.status IS NULL OR m.status != 'deleted')
                  AND (r.status IS NULL OR r.status NOT IN ('deleted', 'superseded', 'dead_letter'))
                  AND COALESCE(r.attempt_count, 0) < :max_attempts
                  AND (r.claimed_at IS NULL OR r.claimed_at < :stale_cutoff)
                  AND COALESCE(r.due_at, r.remind_at) <= :now
                ORDER BY COALESCE(r.due_at, r.remind_at)
                FOR UPDATE OF r SKIP LOCKED
                LIMIT :limit
            """)
            rows = conn.execute(
                query,
                {"now": now, "stale_cutoff": stale_cutoff, "limit": limit, "max_attempts": max_attempts},
            ).fetchall()
            if rows:
                claimed_ids = [r[0] for r in rows]
                conn.execute(
                    text("UPDATE reminders SET claimed_by = :wid, claimed_at = :now, attempt_count = COALESCE(attempt_count, 0) + 1 WHERE id = ANY(:ids)"),
                    {"wid": worker_id, "now": now, "ids": claimed_ids},
                )
            return rows
        else:
            query = text(f"""
                SELECT r.id, u.telegram_chat_id, m.category, m.title, m.amount,
                       m.due_date, m.due_time, r.label, COALESCE(r.due_at, r.remind_at) as scheduled_at,
                       m.id as item_id
                FROM reminders r
                JOIN memory_items m ON m.id = r.item_id
                JOIN users u ON u.id = m.user_id
                WHERE {unsent_r}
                  AND (m.status IS NULL OR m.status != 'deleted')
                  AND (r.status IS NULL OR r.status NOT IN ('deleted', 'superseded', 'dead_letter'))
                  AND COALESCE(r.attempt_count, 0) < :max_attempts
                  AND (r.claimed_at IS NULL OR r.claimed_at < :stale_cutoff)
                  AND COALESCE(r.due_at, r.remind_at) <= :now
                ORDER BY COALESCE(r.due_at, r.remind_at)
                LIMIT :limit
            """)
            rows = conn.execute(
                query,
                {"now": now, "stale_cutoff": stale_cutoff, "limit": limit, "max_attempts": max_attempts},
            ).fetchall()
            if rows:
                claimed_ids = [r[0] for r in rows]
                for cid in claimed_ids:
                    conn.execute(
                        text("UPDATE reminders SET claimed_by = :wid, claimed_at = :now, attempt_count = COALESCE(attempt_count, 0) + 1 WHERE id = :id"),
                        {"wid": worker_id, "now": now, "id": cid},
                    )
            return rows


def get_pending_reminders(now):
    # Compatibility query for legacy callers
    _init_reminders_scheduler_columns()
    unsent_r = _unsent_reminder_sql("r")
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT r.id, u.telegram_chat_id, m.category, m.title, m.amount, "
                "m.due_date, m.due_time, r.label "
                "FROM reminders r "
                "JOIN memory_items m ON m.id = r.item_id "
                "JOIN users u ON u.id = m.user_id "
                f"WHERE {unsent_r} "
                "AND (m.status IS NULL OR m.status != 'deleted') "
                "AND (r.status IS NULL OR r.status NOT IN ('deleted', 'superseded', 'dead_letter')) "
                "AND COALESCE(r.due_at, r.remind_at) <= :now "
                "ORDER BY COALESCE(r.due_at, r.remind_at)"
            ),
            {"now": now},
        ).fetchall()


def get_upcoming_reminders(chat_id, now):
    _init_reminders_scheduler_columns()
    unsent_r = _unsent_reminder_sql("r")
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT COALESCE(r.due_at, r.remind_at) as remind_at, r.label, m.category, m.title, m.amount, m.due_time "
                "FROM reminders r "
                "JOIN memory_items m ON m.id = r.item_id "
                "JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c "
                f"AND {unsent_r} "
                "AND (m.status IS NULL OR m.status != 'deleted') "
                "AND (r.status IS NULL OR r.status NOT IN ('deleted', 'superseded', 'dead_letter')) "
                "AND COALESCE(r.due_at, r.remind_at) > :now "
                "ORDER BY COALESCE(r.due_at, r.remind_at) LIMIT 30"
            ),
            {"c": chat_id, "now": now},
        ).fetchall()


def _advance_recurring_after_ack(reminder_id: int) -> None:
    """Runs recurring next-slot insertion in an isolated transaction so delivery ack never rolls back."""
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text("""
                    SELECT r.item_id, r.remind_at, r.due_at, r.label, COALESCE(m.recurrence, 'none')
                    FROM reminders r
                    JOIN memory_items m ON m.id = r.item_id
                    WHERE r.id = :i AND (m.status IS NULL OR m.status != 'deleted')
                """),
                {"i": reminder_id},
            ).first()
            if row and row[4] in ("daily", "weekly", "weekdays"):
                _schedule_next_recurring_slot(
                    conn,
                    item_id=row[0],
                    remind_at=row[1],
                    due_at=row[2],
                    label=row[3],
                    recurrence=row[4],
                )
    except Exception as adv_err:
        logger.exception(f"Recurring reminder advancement failed for reminder_id={reminder_id}: {adv_err}")


def mark_sent(reminder_id, sent_at=None):
    if sent_at is None:
        from timing import IST
        import core.timeutil as timeutil
        sent_at = timeutil.now(IST)
    _init_reminders_scheduler_columns()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE reminders SET sent = true, sent_at = :s, claimed_by = NULL, claimed_at = NULL, last_error = NULL WHERE id = :i"),
            {"i": reminder_id, "s": sent_at},
        )
    # Isolated transaction: recurrence scheduling failure must never roll back the sent acknowledgement
    _advance_recurring_after_ack(reminder_id)


def mark_reminder_superseded(reminder_id, sent_at=None):
    """Marks a stale pre-alert as superseded without sending, while preserving next recurring occurrence."""
    if sent_at is None:
        from timing import IST
        import core.timeutil as timeutil
        sent_at = timeutil.now(IST)
    _init_reminders_scheduler_columns()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE reminders SET sent = true, sent_at = :s, status = 'superseded', claimed_by = NULL, claimed_at = NULL WHERE id = :i"),
            {"i": reminder_id, "s": sent_at},
        )
    _advance_recurring_after_ack(reminder_id)


def record_reminder_failure(reminder_id, error_msg: str, max_attempts: int = 3):
    """Records delivery/ack error and transitions exhausted rows to dead_letter."""
    _init_reminders_scheduler_columns()
    try:
        with engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE reminders
                    SET last_error = :err,
                        status = CASE WHEN COALESCE(attempt_count, 0) >= :max_a THEN 'dead_letter' ELSE status END,
                        claimed_by = CASE WHEN COALESCE(attempt_count, 0) >= :max_a THEN NULL ELSE claimed_by END,
                        claimed_at = CASE WHEN COALESCE(attempt_count, 0) >= :max_a THEN NULL ELSE claimed_at END
                    WHERE id = :i
                """),
                {"i": reminder_id, "err": str(error_msg or "")[:500], "max_a": max_attempts},
            )
    except Exception as rec_err:
        logger.exception(f"Failed recording reminder failure for reminder_id={reminder_id}: {rec_err}")

# ---------- Email linking ----------

def create_email_link(chat_id, email, code):
    now_expr = "now()" if engine.dialect.name == "postgresql" else "CURRENT_TIMESTAMP"
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO email_links (user_id, email, code, verified) "
                "SELECT id, :e, :code, false FROM users WHERE telegram_chat_id = :c "
                "ON CONFLICT (user_id) DO UPDATE SET email = EXCLUDED.email, "
                f"code = EXCLUDED.code, verified = false, created_at = {now_expr}"
            ),
            {"e": email, "code": code, "c": chat_id},
        )


def get_link_by_email(email):
    # returns (chat_id, code, verified) ya None
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT u.telegram_chat_id, l.code, l.verified "
                "FROM email_links l JOIN users u ON u.id = l.user_id "
                "WHERE l.email = :e"
            ),
            {"e": email},
        ).first()
    return tuple(row) if row else None


def get_linked_email(chat_id):
    # returns (email, verified) ya None
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT l.email, l.verified FROM email_links l "
                "JOIN users u ON u.id = l.user_id WHERE u.telegram_chat_id = :c"
            ),
            {"c": chat_id},
        ).first()
    return tuple(row) if row else None


def verify_email_link(email):
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE email_links SET verified = true WHERE email = :e"),
            {"e": email},
        )


def remove_email_link(chat_id):
    with engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM email_links WHERE user_id = "
                "(SELECT id FROM users WHERE telegram_chat_id = :c)"
            ),
            {"c": chat_id},
        )

# ---------- Conversation state (WhatsApp-style flow) ----------

# ---------- Dynamic User Identity Mapping (Phase 3) ----------
# Replaced hardcoded dictionary with dynamic database-backed identity_links table
_IDENTITY_LINKS_CACHE = None
_IDENTITY_LINKS_CACHE_EXPIRY = 0.0

def get_identity_links() -> dict:
    global _IDENTITY_LINKS_CACHE, _IDENTITY_LINKS_CACHE_EXPIRY
    import time as _t
    now_ts = _t.time()
    if _IDENTITY_LINKS_CACHE is not None and now_ts < _IDENTITY_LINKS_CACHE_EXPIRY:
        return _IDENTITY_LINKS_CACHE

    links = {}
    try:
        if engine.dialect.name == "sqlite":
            with engine.begin() as conn:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS identity_links (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_chat_id INTEGER UNIQUE NOT NULL,
                        canonical_chat_id INTEGER NOT NULL,
                        label TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """))
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT source_chat_id, canonical_chat_id FROM identity_links")).fetchall()
            for r in rows:
                links[int(r[0])] = int(r[1])
        _IDENTITY_LINKS_CACHE = links
        _IDENTITY_LINKS_CACHE_EXPIRY = now_ts + 60.0  # 60s TTL cache
    except Exception:
        pass
    return _IDENTITY_LINKS_CACHE if _IDENTITY_LINKS_CACHE is not None else links

def link_user_identities(source_chat_id: int, canonical_chat_id: int, label: str = "linked_account"):
    """Persist identity link in database and invalidate cache."""
    global _IDENTITY_LINKS_CACHE_EXPIRY
    is_pg = engine.dialect.name == "postgresql"
    with engine.begin() as conn:
        if is_pg:
            conn.execute(text("""
                INSERT INTO identity_links (source_chat_id, canonical_chat_id, label, created_at)
                VALUES (:src, :canon, :lbl, CURRENT_TIMESTAMP)
                ON CONFLICT (source_chat_id) DO UPDATE SET canonical_chat_id = :canon, label = :lbl
            """), {"src": int(source_chat_id), "canon": int(canonical_chat_id), "lbl": label})
        else:
            conn.execute(text("""
                INSERT OR REPLACE INTO identity_links (source_chat_id, canonical_chat_id, label, created_at)
                VALUES (:src, :canon, :lbl, CURRENT_TIMESTAMP)
            """), {"src": int(source_chat_id), "canon": int(canonical_chat_id), "lbl": label})
    _IDENTITY_LINKS_CACHE_EXPIRY = 0.0

def unlink_user_identity(source_chat_id: int):
    """Removes an identity link from database and invalidates cache."""
    global _IDENTITY_LINKS_CACHE_EXPIRY
    try:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM identity_links WHERE source_chat_id = :src"), {"src": int(source_chat_id)})
    except Exception as exc:
        logger.warning(f"unlink_user_identity error: {exc}")
    _IDENTITY_LINKS_CACHE_EXPIRY = 0.0

class _CanonicalMapProxy(dict):
    """Compatibility proxy that delegates lookups to get_identity_links()."""
    def get(self, key, default=None):
        return get_identity_links().get(key, default)
    def items(self):
        return get_identity_links().items()
    def __getitem__(self, key):
        return get_identity_links()[key]
    def __contains__(self, key):
        return key in get_identity_links()
    def __len__(self):
        return len(get_identity_links())

CANONICAL_CHAT_ID_MAP = _CanonicalMapProxy()

def canonical_chat_id(chat_id):
    try:
        cid_int = int(chat_id)
        links = get_identity_links()
        return links.get(cid_int, cid_int)
    except Exception:
        return chat_id


def get_all_linked_chat_ids(chat_id: int) -> set[int]:
    """Returns all Telegram chat IDs associated with this user identity for broadcast notifications."""
    try:
        cid_int = int(chat_id)
    except Exception:
        return {chat_id}
    canon = canonical_chat_id(cid_int)
    targets = {cid_int, canon}
    links = get_identity_links()
    for orig, c in links.items():
        if c == canon:
            targets.add(orig)
    return targets


def get_most_active_chat_id(chat_id: int) -> int:
    """
    Given a chat_id, resolves all linked identity chat IDs and returns the single chat ID
    that had the most recent user interaction. Prevents stale alerts on dormant sessions.
    """
    try:
        cid_int = int(chat_id)
    except Exception:
        return chat_id

    linked = list(get_all_linked_chat_ids(cid_int))
    if len(linked) <= 1:
        return cid_int

    try:
        stmt_tt = text("SELECT chat_id FROM turn_traces WHERE chat_id IN :cids ORDER BY id DESC LIMIT 1").bindparams(
            bindparam("cids", expanding=True)
        )
        with engine.connect() as conn:
            row = conn.execute(stmt_tt, {"cids": linked}).first()
            if row and row[0]:
                return int(row[0])
    except Exception:
        try:
            stmt_cl = text(
                "SELECT u.telegram_chat_id FROM chat_logs cl JOIN users u ON cl.user_id = u.id "
                "WHERE u.telegram_chat_id IN :cids ORDER BY cl.id DESC LIMIT 1"
            ).bindparams(bindparam("cids", expanding=True))
            with engine.connect() as conn:
                row = conn.execute(stmt_cl, {"cids": linked}).first()
                if row and row[0]:
                    return int(row[0])
        except Exception:
            pass

    return cid_int


def get_user_display_name(chat_id: int) -> str:
    """Return the first name or username of the user for friendly, natural greetings without hardcoding."""
    try:
        cid_int = int(chat_id)
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT first_name, username FROM users WHERE telegram_chat_id = :cid LIMIT 1"),
                {"cid": cid_int}
            ).first()
            if row:
                if row[0] and str(row[0]).strip():
                    return str(row[0]).strip()
                if row[1] and str(row[1]).strip():
                    return str(row[1]).strip().lstrip("@")
    except Exception as exc:
        logger.debug(f"get_user_display_name error for {chat_id}: {exc}")
    return ""


def ensure_user(chat_id):
    chat_id = canonical_chat_id(chat_id)
    try:
        init_status = "active"
        init_batch = "founder_batch"
        if int(chat_id) != 100000001:
            try:
                from services.invite_service import get_invite_system_config
                if get_invite_system_config().get("invite_only_mode"):
                    init_status = "waitlisted"
                    init_batch = "waitlist"
            except Exception:
                pass
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (telegram_chat_id, access_status, cohort_batch) "
                    "VALUES (:c, :st, :bn) "
                    "ON CONFLICT (telegram_chat_id) DO NOTHING"
                ),
                {"c": chat_id, "st": init_status, "bn": init_batch},
            )
    except Exception:
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO users (telegram_chat_id) VALUES (:c) "
                        "ON CONFLICT (telegram_chat_id) DO NOTHING"
                    ),
                    {"c": chat_id},
                )
        except Exception:
            pass


_IN_MEMORY_STATE_CACHE = BoundedTTLCache("db.in_memory_state", maxsize=512, ttl=1800)


def get_state(chat_id):
    chat_id = canonical_chat_id(chat_id)
    # 1. Try fetching from database with resilient fallback
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT state, state_data FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id},
            ).first()
        if not row:
            return _IN_MEMORY_STATE_CACHE.get(chat_id, None)
        st, data = row[0], row[1]
        if isinstance(data, str) and data.strip().startswith(("{", "[")):
            try:
                data = json.loads(data)
            except Exception:
                pass
        _IN_MEMORY_STATE_CACHE[chat_id] = (st, data)
        return (st, data)
    except Exception as exc:
        logger.warning(f"get_state DB error for {chat_id}: {exc}")
        return _IN_MEMORY_STATE_CACHE.get(chat_id, (None, None))


def set_state(chat_id, state, data=None):
    chat_id = canonical_chat_id(chat_id)
    _IN_MEMORY_STATE_CACHE[chat_id] = (state, data)
    serialized_data = data
    if isinstance(data, (dict, list)):
        serialized_data = safe_json_dumps(data)
    try:
        ensure_user(chat_id)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE users SET state = :s, state_data = :d "
                    "WHERE telegram_chat_id = :c"
                ),
                {"s": state, "d": serialized_data, "c": chat_id},
            )
    except Exception as exc:
        logger.warning(f"set_state DB error for {chat_id}: {exc}")


def items_between(chat_id, start, end):
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT m.due_date, m.due_time, m.category, m.title, m.amount "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c AND m.due_date BETWEEN :s AND :e "
                "ORDER BY m.due_date, m.due_time NULLS FIRST, m.id"
            ),
            {"c": chat_id, "s": start, "e": end},
        ).fetchall()


def save_google_token(user_id: int, email: str, refresh_token_enc: str, scopes: str):
    """Insert or update the encrypted Google refresh token."""
    now_expr = "NOW()" if engine.dialect.name == "postgresql" else "CURRENT_TIMESTAMP"
    with engine.begin() as conn:
        conn.execute(
            text(f"""
                INSERT INTO google_tokens
                    (user_id, email, refresh_token_enc, scopes,
                     created_at, updated_at)
                VALUES
                    (:user_id, :email, :refresh_token_enc, :scopes,
                     {now_expr}, {now_expr})
                ON CONFLICT (user_id) DO UPDATE SET
                    email = EXCLUDED.email,
                    refresh_token_enc = EXCLUDED.refresh_token_enc,
                    scopes = EXCLUDED.scopes,
                    updated_at = {now_expr}
            """),
            {
                "user_id": user_id,
                "email": email,
                "refresh_token_enc": refresh_token_enc,
                "scopes": scopes,
            },
        )


def get_google_token(user_id: int):
    """Return the saved Google token row, or None."""
    with engine.connect() as conn:
        result = conn.execute(
            text("""
                SELECT user_id, email, refresh_token_enc, scopes
                FROM google_tokens
                WHERE user_id = :user_id
            """),
            {"user_id": user_id},
        ).mappings().first()

        return dict(result) if result else None


def delete_google_token(user_id: int):
    """Disconnect Google by deleting its stored token."""
    with engine.begin() as conn:
        conn.execute(
            text("""
                DELETE FROM google_tokens
                WHERE user_id = :user_id
            """),
            {"user_id": user_id},
        )

# Add these two functions at the END of your EXISTING db.py.
# Keep your existing Google-token functions and all other code unchanged.

def find_meetings_before(chat_id, due_date, before_time):
    """Return only this user's saved appointment meetings before the requested time."""
    chat_id = canonical_chat_id(chat_id)
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT m.id, m.title, m.due_date, m.due_time "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c AND m.category = 'appointments' "
                "AND (m.status IS NULL OR m.status != 'deleted') "
                "AND m.due_date = :d AND m.due_time IS NOT NULL AND m.due_time < :t "
                "AND (LOWER(m.title) LIKE '%meeting%' OR LOWER(m.title) LIKE '%metting%' "
                "OR LOWER(m.title) LIKE '%meetting%' OR LOWER(m.title) LIKE '%meetng%' "
                "OR LOWER(m.title) LIKE '%call%' OR LOWER(m.title) LIKE '%appointment%') "
                "ORDER BY m.due_time, m.id"
            ),
            {"c": chat_id, "d": due_date, "t": before_time},
        ).fetchall()


def soft_delete_reminders(chat_id, item_ids, scope: str = "all"):
    """Soft delete reminders (status='deleted') strictly by exact IDs owned by this user.
    If scope == 'this' and the item is recurring, only the current occurrence is deleted,
    and the next recurrence is scheduled. If scope == 'all', the entire recurring series is deleted.
    """
    _init_memory_items_status_column()
    _init_memory_items_recurrence_column()
    _init_memory_items_calendar_id_column()
    chat_id = canonical_chat_id(chat_id)
    ids = [int(v) for v in item_ids if isinstance(v, int) or (isinstance(v, str) and v.isdigit())]
    if not ids:
        return []

    with engine.begin() as conn:
        is_pg = engine.dialect.name == "postgresql"
        if is_pg:
            owned = conn.execute(
                text(
                    "SELECT m.id, m.title, COALESCE(m.recurrence, 'none') FROM memory_items m JOIN users u ON u.id = m.user_id "
                    "WHERE u.telegram_chat_id = :c AND m.id = ANY(:ids) AND (m.status IS NULL OR m.status != 'deleted')"
                ),
                {"c": chat_id, "ids": ids},
            ).fetchall()
        else:
            placeholders = ", ".join([f":id_{i}" for i in range(len(ids))])
            param_dict = {f"id_{i}": val for i, val in enumerate(ids)}
            param_dict["c"] = chat_id
            owned = conn.execute(
                text(
                    f"SELECT m.id, m.title, COALESCE(m.recurrence, 'none') FROM memory_items m JOIN users u ON u.id = m.user_id "
                    f"WHERE u.telegram_chat_id = :c AND m.id IN ({placeholders}) AND (m.status IS NULL OR m.status != 'deleted')"
                ),
                param_dict,
            ).fetchall()

        if not owned:
            return []

        safe_ids = [int(r[0]) for r in owned]

        if scope == "this":
            # Delete all alert rows belonging to the earliest pending occurrence cycle
            unsent_cond = _unsent_reminder_sql()
            for r_row in owned:
                m_id, _m_title, m_rec = r_row[0], r_row[1], r_row[2]
                pending_rows = conn.execute(
                    text(
                        f"SELECT id, remind_at, due_at, label FROM reminders "
                        f"WHERE item_id = :mid AND {unsent_cond} "
                        f"  AND (status IS NULL OR status NOT IN ('deleted', 'superseded', 'dead_letter')) "
                        f"ORDER BY COALESCE(due_at, remind_at) ASC, id ASC"
                    ),
                    {"mid": m_id},
                ).fetchall()
                if pending_rows:
                    seen_labels = set()
                    occ_rows = []
                    for pr in pending_rows:
                        lbl = pr[3] or ""
                        if lbl in seen_labels:
                            break
                        seen_labels.add(lbl)
                        occ_rows.append(pr)
                        if lbl in ("at_time", "due"):
                            break

                    for rem_pk, remind_at, due_at, label in occ_rows:
                        conn.execute(
                            text("UPDATE reminders SET status = 'deleted' WHERE id = :rid"),
                            {"rid": rem_pk},
                        )
                        _schedule_next_recurring_slot(
                            conn,
                            item_id=m_id,
                            remind_at=remind_at,
                            due_at=due_at,
                            label=label,
                            recurrence=m_rec,
                        )
                else:
                    # No pending reminder row; mark memory_item deleted
                    conn.execute(text("UPDATE memory_items SET status = 'deleted' WHERE id = :mid"), {"mid": m_id})
        else:
            # scope == "all": Delete parent memory_item and all child reminders
            if is_pg:
                conn.execute(
                    text("UPDATE memory_items SET status = 'deleted' WHERE id = ANY(:ids)"),
                    {"ids": safe_ids},
                )
                try:
                    conn.execute(
                        text("UPDATE reminders SET status = 'deleted' WHERE item_id = ANY(:ids)"),
                        {"ids": safe_ids},
                    )
                except Exception:
                    pass
            else:
                placeholders = ", ".join([f":id_{i}" for i in range(len(safe_ids))])
                param_dict = {f"id_{i}": val for i, val in enumerate(safe_ids)}
                conn.execute(
                    text(f"UPDATE memory_items SET status = 'deleted' WHERE id IN ({placeholders})"),
                    param_dict,
                )
                try:
                    conn.execute(
                        text(f"UPDATE reminders SET status = 'deleted' WHERE item_id IN ({placeholders})"),
                        param_dict,
                    )
                except Exception:
                    pass

        return [(r[0], r[1]) for r in owned]


def restore_reminder(chat_id, rem_id: int):
    """Restores a soft-deleted reminder back to active status by exact ID."""
    _init_memory_items_status_column()
    _init_memory_items_recurrence_column()
    _init_memory_items_calendar_id_column()
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT m.id, m.title FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c AND m.id = :id AND m.status = 'deleted'"
            ),
            {"c": chat_id, "id": int(rem_id)},
        ).first()
        if not row:
            return None
        conn.execute(
            text("UPDATE memory_items SET status = 'active' WHERE id = :id"),
            {"id": int(rem_id)},
        )
        try:
            conn.execute(
                text("UPDATE reminders SET status = 'active' WHERE item_id = :id"),
                {"id": int(rem_id)},
            )
        except Exception:
            pass
        return {"id": row[0], "title": row[1]}


def delete_memory_items(chat_id, item_ids):
    """Delete only previewed items owned by this chat, plus their reminder rows."""
    chat_id = canonical_chat_id(chat_id)
    ids = [int(value) for value in item_ids if isinstance(value, int) or (isinstance(value, str) and value.isdigit())]
    if not ids:
        return 0

    with engine.begin() as conn:
        owned = conn.execute(
            text(
                "SELECT m.id FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c AND m.id IN :ids"
            ).bindparams(bindparam("ids", expanding=True)),
            {"c": chat_id, "ids": ids},
        ).fetchall()
        safe_ids = [int(row[0]) for row in owned]
        if not safe_ids:
            return 0

        conn.execute(
            text("DELETE FROM reminders WHERE item_id IN :ids").bindparams(bindparam("ids", expanding=True)),
            {"ids": safe_ids},
        )
        result = conn.execute(
            text("DELETE FROM memory_items WHERE id IN :ids").bindparams(bindparam("ids", expanding=True)),
            {"ids": safe_ids},
        )
        return result.rowcount or 0

def find_meetings_at_times(chat_id, due_date, times, source_text=None):
    """Return this user's meeting reminders at exact local clock times on a date."""
    chat_id = canonical_chat_id(chat_id)
    time_labels = {f"{int(hour):02d}:{int(minute):02d}" for hour, minute in times}
    if not time_labels:
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.id, m.title, m.due_date, m.due_time "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c AND m.category = 'appointments' "
                "AND (m.status IS NULL OR m.status != 'deleted') "
                "AND m.due_date = :d AND m.due_time IS NOT NULL "
                "ORDER BY m.due_time, m.id"
            ),
            {"c": chat_id, "d": due_date},
        ).fetchall()
    matched = []
    meeting_kws = ("meeting", "appointment", "call", "session", "sync")
    for r in rows:
        r_tm = str(r[3])[:5] if r[3] else ""
        r_title = (r[1] or "").lower()
        if r_tm in time_labels and any(kw in r_title for kw in meeting_kws):
            matched.append(r)
    return matched


def find_recent_meetings(chat_id, limit=3):
    """Return this user's most recently created or upcoming meeting reminders."""
    chat_id = canonical_chat_id(chat_id)
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT m.id, m.title, m.due_date, m.due_time "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :c AND m.category = 'appointments' "
                "AND (m.status IS NULL OR m.status != 'deleted') "
                "ORDER BY m.id DESC LIMIT :lim"
            ),
            {"c": chat_id, "lim": limit},
        ).fetchall()


# ---------- Phase 2: Dynamic Task Boards ----------

def get_board_cards(chat_id):
    """Fetch user's Kanban board cards organized by status."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT b.id, b.title, b.description, b.status, b.priority, b.due_date, b.created_at "
                "FROM board_cards b JOIN users u ON u.id = b.user_id "
                "WHERE u.telegram_chat_id = :c ORDER BY b.id DESC"
            ),
            {"c": chat_id},
        ).fetchall()

    board = {"queue": [], "this_week": [], "today": [], "done": []}
    for r in rows:
        st = r[3] if r[3] in board else "queue"
        board[st].append({
            "id": r[0],
            "title": r[1],
            "description": r[2] or "",
            "status": r[3],
            "priority": r[4],
            "due_date": str(r[5]) if r[5] else None,
            "created_at": r[6].isoformat() if hasattr(r[6], "isoformat") else str(r[6])
        })
    return board


def create_board_card(chat_id, title, description="", status="queue", priority="medium", due_date=None):
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO board_cards (user_id, title, description, status, priority, due_date) "
                "SELECT id, :t, :desc, :st, :pri, :due FROM users WHERE telegram_chat_id = :c RETURNING id"
            ),
            {"t": title, "desc": description, "st": status, "pri": priority, "due": due_date, "c": chat_id},
        ).first()
    if row:
        bump_user_sync_version(chat_id, source="board_create")
    return row[0] if row else None


def move_board_card(chat_id, card_id, new_status):
    now_expr = "now()" if engine.dialect.name == "postgresql" else "CURRENT_TIMESTAMP"
    with engine.begin() as conn:
        result = conn.execute(
            text(
                f"UPDATE board_cards SET status = :st, updated_at = {now_expr} "
                "WHERE id = :cid AND user_id = (SELECT id FROM users WHERE telegram_chat_id = :c)"
            ),
            {"st": new_status, "cid": card_id, "c": chat_id},
        )
    ok = (result.rowcount or 0) > 0
    if ok:
        bump_user_sync_version(chat_id, source="board_move")
    return ok


def delete_board_card(chat_id, card_id):
    with engine.begin() as conn:
        result = conn.execute(
            text(
                "DELETE FROM board_cards WHERE id = :cid AND user_id = (SELECT id FROM users WHERE telegram_chat_id = :c)"
            ),
            {"cid": card_id, "c": chat_id},
        )
    ok = (result.rowcount or 0) > 0
    if ok:
        bump_user_sync_version(chat_id, source="board_delete")
    return ok


# ---------- Phase 2: Persistent Smart Lists ----------

def get_smart_lists(chat_id):
    chat_id = canonical_chat_id(chat_id)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT l.id, l.name, l.category, l.created_at, "
                "       it.id as item_id, it.title as item_title, it.quantity, it.checked "
                "FROM smart_lists l "
                "JOIN users u ON u.id = l.user_id "
                "LEFT JOIN smart_list_items it ON it.list_id = l.id "
                "WHERE u.telegram_chat_id = :c "
                "ORDER BY l.id ASC, it.id ASC"
            ),
            {"c": chat_id},
        ).fetchall()

        lists_dict = {}
        for r in rows:
            lid = r[0]
            if lid not in lists_dict:
                lists_dict[lid] = {
                    "id": lid,
                    "name": r[1],
                    "category": r[2],
                    "items": []
                }
            if r[4] is not None:  # item_id exists
                lists_dict[lid]["items"].append({
                    "id": r[4],
                    "title": r[5],
                    "quantity": r[6],
                    "checked": bool(r[7])
                })
        return list(lists_dict.values())



def create_smart_list(chat_id, name, category="general"):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO smart_lists (user_id, name, category) "
                "SELECT id, :n, :cat FROM users WHERE telegram_chat_id = :c RETURNING id"
            ),
            {"n": name.strip(), "cat": category, "c": chat_id},
        ).first()
    if row:
        bump_user_sync_version(chat_id, source="smart_list_create")
    return row[0] if row else None


def create_smart_list_with_items(chat_id, name, category="general", items=None):
    chat_id = canonical_chat_id(chat_id)
    """Creates a smart list and its items in a single atomic transaction for high speed."""
    items = items or []
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO smart_lists (user_id, name, category) "
                "SELECT id, :n, :cat FROM users WHERE telegram_chat_id = :c RETURNING id"
            ),
            {"n": name.strip(), "cat": category, "c": chat_id},
        ).first()
        if not row:
            return None, []
        list_id = row[0]
        created = []
        for it in items:
            it_clean = it.strip() if isinstance(it, str) else str(it)
            if not it_clean:
                continue
            item_row = conn.execute(
                text(
                    "INSERT INTO smart_list_items (list_id, title, quantity, checked) "
                    "VALUES (:lid, :t, NULL, false) RETURNING id"
                ),
                {"lid": list_id, "t": it_clean},
            ).first()
            if item_row:
                created.append({"id": item_row[0], "title": it_clean, "checked": False})
    bump_user_sync_version(chat_id, source="smart_list_create")
    return list_id, created


def add_smart_list_item(chat_id, list_id, title, quantity=None):
    chat_id = canonical_chat_id(chat_id)

    with engine.begin() as conn:
        owner = conn.execute(
            text(
                "SELECT l.id FROM smart_lists l JOIN users u ON u.id = l.user_id "
                "WHERE l.id = :lid AND u.telegram_chat_id = :c"
            ),
            {"lid": list_id, "c": chat_id},
        ).first()
        if not owner:
            return None
        row = conn.execute(
            text(
                "INSERT INTO smart_list_items (list_id, title, quantity, checked) "
                "VALUES (:lid, :t, :q, false) RETURNING id"
            ),
            {"lid": list_id, "t": title.strip(), "q": quantity},
        ).first()
    if row:
        bump_user_sync_version(chat_id, source="smart_list_item")
    return row[0] if row else None


def add_smart_list_items_batch(chat_id, list_id, items):
    chat_id = canonical_chat_id(chat_id)
    if not items:
        return []
    created = []
    with engine.begin() as conn:
        owner = conn.execute(
            text(
                "SELECT l.id FROM smart_lists l JOIN users u ON u.id = l.user_id "
                "WHERE l.id = :lid AND u.telegram_chat_id = :c"
            ),
            {"lid": list_id, "c": chat_id},
        ).first()
        if not owner:
            return []
        for it in items:
            it_clean = it.strip() if isinstance(it, str) else str(it)
            if not it_clean:
                continue
            row = conn.execute(
                text(
                    "INSERT INTO smart_list_items (list_id, title, quantity, checked) "
                    "VALUES (:lid, :t, NULL, false) RETURNING id"
                ),
                {"lid": list_id, "t": it_clean},
            ).first()
            if row:
                created.append({"id": row[0], "title": it_clean, "checked": False})
    return created


def toggle_smart_list_item(chat_id, item_id, checked=None):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        owner = conn.execute(
            text(
                "SELECT it.id, it.checked FROM smart_list_items it "
                "JOIN smart_lists l ON l.id = it.list_id "
                "JOIN users u ON u.id = l.user_id "
                "WHERE it.id = :item_id AND u.telegram_chat_id = :c"
            ),
            {"item_id": item_id, "c": chat_id},
        ).first()
        if not owner:
            return False
        current_checked = bool(owner[1])
        new_val = (not current_checked) if checked is None else bool(checked)
        conn.execute(
            text("UPDATE smart_list_items SET checked = :chk WHERE id = :item_id"),
            {"chk": new_val, "item_id": item_id},
        )
    bump_user_sync_version(chat_id, source="smart_list_toggle")
    return True


def delete_smart_list_item(chat_id, item_id):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "DELETE FROM smart_list_items WHERE id = :item_id AND list_id IN "
                "(SELECT l.id FROM smart_lists l JOIN users u ON u.id = l.user_id WHERE u.telegram_chat_id = :c)"
            ),
            {"item_id": item_id, "c": chat_id},
        )
    ok = (res.rowcount or 0) > 0
    if ok:
        bump_user_sync_version(chat_id, source="smart_list_item_delete")
    return ok


def delete_smart_list(chat_id, list_id):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM smart_list_items WHERE list_id = :lid AND list_id IN "
                "(SELECT l.id FROM smart_lists l JOIN users u ON u.id = l.user_id WHERE u.telegram_chat_id = :c)"
            ),
            {"lid": list_id, "c": chat_id},
        )
        res = conn.execute(
            text(
                "DELETE FROM smart_lists WHERE id = :lid AND user_id = (SELECT id FROM users WHERE telegram_chat_id = :c)"
            ),
            {"lid": list_id, "c": chat_id},
        )
    ok = (res.rowcount or 0) > 0
    if ok:
        bump_user_sync_version(chat_id, source="smart_list_delete")
    return ok


def find_or_create_smart_list(chat_id, name, category="general"):
    name_clean = name.strip()
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT l.id FROM smart_lists l JOIN users u ON u.id = l.user_id "
                "WHERE u.telegram_chat_id = :c AND LOWER(l.name) = LOWER(:n)"
            ),
            {"c": chat_id, "n": name_clean},
        ).first()
    if row:
        return row[0]
    return create_smart_list(chat_id, name_clean, category=category)


# ---------- Phase 2: Behavioral Rules ----------

_USER_RULES_CACHE = BoundedTTLCache("db.user_rules", maxsize=512, ttl=300)

def get_user_rules(chat_id):
    chat_id = canonical_chat_id(chat_id)
    cached = _USER_RULES_CACHE.get(chat_id)
    import time as _t
    now_ts = _t.time()
    if cached and (now_ts - cached.get("ts", 0) < 120.0):
        return cached.get("rules", [])
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT r.id, r.rule_text, r.is_active, r.created_at "
                    "FROM user_rules r JOIN users u ON u.id = r.user_id "
                    "WHERE u.telegram_chat_id = :c ORDER BY r.id ASC"
                ),
                {"c": chat_id},
            ).fetchall()
        res = [
            {"id": r[0], "rule": r[1], "active": bool(r[2]), "created_at": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3])}
            for r in rows
        ]
        _USER_RULES_CACHE[chat_id] = {"ts": now_ts, "rules": res}
        return res
    except Exception as exc:
        logger.error(f"get_user_rules error: {exc}")
        return []


save_user_rule = None  # set below
def add_user_rule(chat_id, rule_text):
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO user_rules (user_id, rule_text, is_active) "
                "SELECT id, :rt, true FROM users WHERE telegram_chat_id = :c RETURNING id"
            ),
            {"rt": rule_text.strip(), "c": chat_id},
        ).first()
    return row[0] if row else None

save_user_rule = add_user_rule

def delete_user_rule(chat_id, rule_id):
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "DELETE FROM user_rules WHERE id = :rid AND user_id = (SELECT id FROM users WHERE telegram_chat_id = :c)"
            ),
            {"rid": rule_id, "c": chat_id},
        )
    return (res.rowcount or 0) > 0


# ---------- Phase 2: Serendipity Feed ----------

def get_serendipity_memories(chat_id, min_days_old=14, limit=5):
    """Fetch older memories for user review to keep or clear mental clutter."""
    with engine.connect() as conn:
        # SQLite compatibility note: if PostgreSQL use interval, if SQLite use date arithmetic
        is_sqlite = "sqlite" in str(engine.url)
        if is_sqlite:
            rows = conn.execute(
                text(
                    "SELECT m.id, m.category, m.title, m.amount, m.due_date, m.due_time, m.created_at "
                    "FROM memory_items m JOIN users u ON u.id = m.user_id "
                    "WHERE u.telegram_chat_id = :c ORDER BY m.id DESC LIMIT :lim"
                ),
                {"c": chat_id, "lim": limit},
            ).fetchall()
        else:
            rows = conn.execute(
                text(
                    "SELECT m.id, m.category, m.title, m.amount, m.due_date, m.due_time, m.created_at "
                    "FROM memory_items m JOIN users u ON u.id = m.user_id "
                    "WHERE u.telegram_chat_id = :c AND m.created_at < (now() - :days * interval '1 day') "
                    "ORDER BY RANDOM() LIMIT :lim"
                ),
                {"c": chat_id, "days": min_days_old, "lim": limit},
            ).fetchall()
    return [
        {
            "id": r[0],
            "category": r[1],
            "title": r[2],
            "amount": r[3],
            "due_date": str(r[4]) if r[4] else None,
            "due_time": r[5].strftime("%H:%M") if r[5] else None,
            "saved_date": str(r[6].date()) if hasattr(r[6], "date") else str(r[6])
        }
        for r in rows
    ]


# ---------- Phase 2: Relationship & Networking Memory (Enfolo feature) ----------

def get_contact_memories(chat_id):
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.id, c.name, c.company, c.role_title, c.email, c.phone, c.met_at, c.context_notes, c.commitments, c.created_at "
                "FROM contact_memories c JOIN users u ON u.id = c.user_id "
                "WHERE u.telegram_chat_id = :cid ORDER BY c.id DESC"
            ),
            {"cid": chat_id},
        ).fetchall()
    return [
        {
            "id": r[0],
            "name": r[1],
            "company": r[2] or "",
            "role_title": r[3] or "",
            "email": r[4] or "",
            "phone": r[5] or "",
            "met_at": r[6] or "",
            "context_notes": r[7] or "",
            "commitments": r[8] or "",
            "created_at": r[9].isoformat() if hasattr(r[9], "isoformat") else str(r[9])
        }
        for r in rows
    ]


def save_contact_memory(chat_id, name, company=None, role_title=None, email=None, phone=None, met_at=None, context_notes=None, commitments=None):
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "INSERT INTO contact_memories (user_id, name, company, role_title, email, phone, met_at, context_notes, commitments) "
                "SELECT id, :n, :comp, :role, :em, :ph, :met, :ctx, :com "
                "FROM users WHERE telegram_chat_id = :cid RETURNING id"
            ),
            {
                "cid": chat_id,
                "n": name.strip(),
                "comp": company.strip() if company else None,
                "role": role_title.strip() if role_title else None,
                "em": email.strip() if email else None,
                "ph": phone.strip() if phone else None,
                "met": met_at.strip() if met_at else None,
                "ctx": context_notes.strip() if context_notes else None,
                "com": commitments.strip() if commitments else None,
            },
        ).first()
    return row[0] if row else None


def delete_contact_memory(chat_id, contact_id):
    with engine.begin() as conn:
        res = conn.execute(
            text(
                "DELETE FROM contact_memories WHERE id = :cid AND user_id = (SELECT id FROM users WHERE telegram_chat_id = :chat_id)"
            ),
            {"cid": contact_id, "chat_id": chat_id},
        )
    return (res.rowcount or 0) > 0


def update_contact_commitment(chat_id, contact_name, commitments=None, context_notes=None):
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE contact_memories SET "
                "commitments = COALESCE(CAST(:com AS VARCHAR), commitments), "
                "context_notes = CASE "
                "WHEN CAST(:ctx AS VARCHAR) IS NOT NULL AND context_notes IS NOT NULL THEN context_notes || ' | ' || CAST(:ctx AS VARCHAR) "
                "WHEN CAST(:ctx AS VARCHAR) IS NOT NULL THEN CAST(:ctx AS VARCHAR) ELSE context_notes END "
                "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                "AND LOWER(name) LIKE LOWER(:pattern)"
            ),
            {
                "cid": chat_id,
                "com": commitments.strip() if commitments else None,
                "ctx": context_notes.strip() if context_notes else None,
                "pattern": f"%{contact_name.strip()}%",
            },
        )


# ---------- Persistent Chat Logs & ChatGPT-style Long-Term Memory ----------

_users_timezone_checked = False

def _ensure_users_timezone_column():
    global _users_timezone_checked
    if _users_timezone_checked:
        return
    try:
        with engine.begin() as conn:
            is_pg = engine.dialect.name == "postgresql"
            if is_pg:
                conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS timezone VARCHAR(64)"))
            else:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN timezone VARCHAR(64)"))
                except Exception:
                    pass
        _users_timezone_checked = True
    except Exception:
        pass


def set_user_timezone(chat_id: int, timezone_str: str):
    """Saves user's preferred local timezone directly to database."""
    chat_id = canonical_chat_id(chat_id)
    _ensure_users_timezone_column()
    try:
        with engine.begin() as conn:
            is_pg = engine.dialect.name == "postgresql"
            if is_pg:
                conn.execute(
                    text("""
                        INSERT INTO users (telegram_chat_id, timezone)
                        VALUES (:c, :tz)
                        ON CONFLICT (telegram_chat_id)
                        DO UPDATE SET timezone = :tz
                    """),
                    {"tz": timezone_str.strip(), "c": chat_id}
                )
            else:
                conn.execute(
                    text("INSERT OR IGNORE INTO users (telegram_chat_id) VALUES (:c)"),
                    {"c": chat_id}
                )
                conn.execute(
                    text("UPDATE users SET timezone = :tz WHERE telegram_chat_id = :c"),
                    {"tz": timezone_str.strip(), "c": chat_id}
                )
    except Exception as exc:
        logger.warning(f"Error setting user timezone for {chat_id}: {exc}")


def get_user_timezone(chat_id: int) -> Optional[str]:
    """Retrieves user's stored local timezone from database."""
    chat_id = canonical_chat_id(chat_id)
    _ensure_users_timezone_column()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT timezone FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id}
            ).first()
            if row and row[0]:
                return str(row[0]).strip()
    except Exception:
        pass
    return None


_CHAT_HISTORY_CACHE = BoundedTTLCache("db.chat_history", maxsize=512, ttl=300)
_chat_logs_channel_checked = False


def _ensure_chat_logs_channel_column():
    global _chat_logs_channel_checked
    if _chat_logs_channel_checked:
        return
    try:
        with engine.begin() as conn:
            is_pg = engine.dialect.name == "postgresql"
            if is_pg:
                conn.execute(text("ALTER TABLE chat_logs ADD COLUMN IF NOT EXISTS channel TEXT DEFAULT 'telegram'"))
            else:
                try:
                    conn.execute(text("ALTER TABLE chat_logs ADD COLUMN channel TEXT DEFAULT 'telegram'"))
                except Exception:
                    pass
        _chat_logs_channel_checked = True
    except Exception:
        pass


_OPTIMISTIC_CHAT_BUFFER = BoundedTTLCache("db.optimistic_chat", maxsize=512, ttl=120)


def _chat_buffer_key(chat_id: int, channel: Optional[str]) -> tuple:
    chan = (channel or "telegram").strip().lower()
    grp = "app_web" if chan in ("app", "web") else chan
    return (canonical_chat_id(chat_id), grp)


def record_pending_chat_turn(chat_id: int, user_msg: str, assistant_msg: str, channel: str = "app"):
    """Write-through short-TTL buffer so immediate snapshot/history polls never drop a just-completed turn while Neon writes flush."""
    import time as _pytime
    cid = canonical_chat_id(chat_id)
    now_ts = _pytime.time()
    key = _chat_buffer_key(cid, channel)
    buf = [e for e in _OPTIMISTIC_CHAT_BUFFER.get(key, []) if e.get("exp", 0) > now_ts]
    u_txt = str(user_msg or "").strip()
    a_txt = str(assistant_msg or "").strip()
    if u_txt:
        buf.append({"role": "user", "text": u_txt, "exp": now_ts + 45.0})
    if a_txt and 'Bataiye, main aapki kya madad karun' not in a_txt:
        buf.append({"role": "assistant", "text": a_txt, "exp": now_ts + 45.0})
    _OPTIMISTIC_CHAT_BUFFER[key] = buf[-20:]
    for k in list(_CHAT_HISTORY_CACHE.keys()):
        if k[0] == cid:
            _CHAT_HISTORY_CACHE.pop(k, None)


def clear_pending_chat_turns(chat_id: int):
    cid = canonical_chat_id(chat_id)
    for k in list(_OPTIMISTIC_CHAT_BUFFER.keys()):
        if k[0] == cid:
            _OPTIMISTIC_CHAT_BUFFER.pop(k, None)
    for k in list(_CHAT_HISTORY_CACHE.keys()):
        if k[0] == cid:
            _CHAT_HISTORY_CACHE.pop(k, None)


def merge_pending_chat_history(chat_id: int, rows: list, channel: Optional[str] = "app") -> list:
    """Appends any recent buffered messages not yet visible in Postgres chat_logs tail."""
    import time as _pytime
    now_ts = _pytime.time()
    key = _chat_buffer_key(chat_id, channel)
    buf = [e for e in _OPTIMISTIC_CHAT_BUFFER.get(key, []) if e.get("exp", 0) > now_ts]
    if not buf:
        _OPTIMISTIC_CHAT_BUFFER.pop(key, None)
        return rows
    _OPTIMISTIC_CHAT_BUFFER[key] = buf
    merged = list(rows or [])
    # Find largest suffix of `merged` matching prefix of `buf` so we never duplicate committed entries
    pairs_buf = [(e["role"], e["text"]) for e in buf]
    pairs_db = [(r.get("role"), (r.get("text") or r.get("message") or "").strip()) for r in merged]
    overlap = 0
    max_k = min(len(pairs_db), len(pairs_buf))
    for k in range(max_k, 0, -1):
        if pairs_db[-k:] == pairs_buf[:k]:
            overlap = k
            break
    for e in buf[overlap:]:
        merged.append({"role": e["role"], "text": e["text"]})
    return merged


def log_chat_message(chat_id, role, message, channel="telegram"):
    chat_id = canonical_chat_id(chat_id)
    """Saves a conversation turn permanently in PostgreSQL, preventing immediate duplicates and tagged by channel."""
    if not message or not str(message).strip():
        return
    _ensure_chat_logs_channel_column()
    try:
        from connectors.trace import redact_secrets
        clean_msg = redact_secrets(str(message).strip())
    except Exception:
        clean_msg = str(message).strip()
    chan = (channel or "telegram").strip().lower()
    # Never poison chat history with emergency fallback error messages
    if 'Bataiye, main aapki kya madad karun' in clean_msg:
        return
    for k in list(_CHAT_HISTORY_CACHE.keys()):
        if k[0] == chat_id:
            _CHAT_HISTORY_CACHE.pop(k, None)
    try:
        with engine.begin() as conn:
            # Check last logged message for this user & channel to avoid consecutive duplicates
            last = conn.execute(
                text(
                    "SELECT role, message FROM chat_logs "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "  AND (channel = :chan OR (channel IS NULL AND :chan = 'telegram')) "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"cid": chat_id, "chan": chan}
            ).first()
            if last and last[0] == role and last[1] == clean_msg:
                return  # Skip duplicate insert

            conn.execute(
                text(
                    "INSERT INTO chat_logs (user_id, role, message, channel) "
                    "SELECT id, :role, :msg, :chan FROM users WHERE telegram_chat_id = :cid"
                ),
                {"cid": chat_id, "role": role, "msg": clean_msg, "chan": chan}
            )
    except Exception as exc:
        print("log_chat_message error:", repr(exc))


def get_recent_chat_history(chat_id, limit=15, channel=None):
    chat_id = canonical_chat_id(chat_id)
    """Retrieves the recent conversation history in chronological order without sequential duplicates, scoped to channel."""
    _ensure_chat_logs_channel_column()
    import time as _pytime
    now_ts = _pytime.time()
    chan = (channel or "").strip().lower() if channel else None
    ck = (chat_id, limit, chan)
    cached = _CHAT_HISTORY_CACHE.get(ck)
    if cached and (now_ts < cached["exp"]):
        return cached["data"]
    try:
        with engine.connect() as conn:
            if chan in ("app", "web"):
                # Strictly isolate app/web conversations so private Telegram/WhatsApp chats never appear on the shared app screen
                rows = conn.execute(
                    text(
                        "SELECT role, message, created_at FROM chat_logs "
                        "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                        "  AND channel IN ('app', 'web') "
                        "ORDER BY id DESC LIMIT :lim"
                    ),
                    {"cid": chat_id, "lim": limit * 2}
                ).fetchall()
            elif chan == "telegram":
                rows = conn.execute(
                    text(
                        "SELECT role, message, created_at FROM chat_logs "
                        "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                        "  AND (channel = 'telegram' OR channel IS NULL) "
                        "ORDER BY id DESC LIMIT :lim"
                    ),
                    {"cid": chat_id, "lim": limit * 2}
                ).fetchall()
            elif chan == "whatsapp":
                rows = conn.execute(
                    text(
                        "SELECT role, message, created_at FROM chat_logs "
                        "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                        "  AND channel = 'whatsapp' "
                        "ORDER BY id DESC LIMIT :lim"
                    ),
                    {"cid": chat_id, "lim": limit * 2}
                ).fetchall()
            else:
                rows = conn.execute(
                    text(
                        "SELECT role, message, created_at FROM chat_logs "
                        "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                        "ORDER BY id DESC LIMIT :lim"
                    ),
                    {"cid": chat_id, "lim": limit * 2}
                ).fetchall()
        # Return chronological order (oldest to newest) with duplicates removed
        cleaned = []
        for r in reversed(rows):
            role, msg = r[0], (r[1] or '').strip()
            if not msg or 'Bataiye, main aapki kya madad karun' in msg:
                continue
            if cleaned and cleaned[-1]["role"] == role and cleaned[-1]["text"] == msg:
                continue
            cleaned.append({"role": role, "text": msg})
        res = merge_pending_chat_history(chat_id, cleaned, channel=chan)[-limit:]
        _CHAT_HISTORY_CACHE[ck] = {"exp": now_ts + 45.0, "data": res}
        return res
    except Exception as exc:
        print("get_recent_chat_history error:", repr(exc))
        return []

get_chat_history_turns = get_recent_chat_history


def clear_chat_history(chat_id):
    """Deletes recent conversation logs for a user."""
    try:
        clear_pending_chat_turns(chat_id)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM chat_logs "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid)"
                ),
                {"cid": chat_id}
            )
        return True
    except Exception as exc:
        print("clear_chat_history error:", repr(exc))
        return False


def get_chat_turns_mentioning_keyword(chat_id, keyword, limit=10):
    """Retrieves past chat turns that mention a keyword (e.g. contact name or topic) for episodic long-term memory."""
    if not keyword or len(str(keyword).strip()) < 3:
        return []
    try:
        is_pg = "postgres" in str(engine.url)
        like_op = "ILIKE" if is_pg else "LIKE"
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    f"SELECT role, message, created_at FROM chat_logs "
                    f"WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    f"AND message {like_op} :kw "
                    f"ORDER BY id DESC LIMIT :lim"
                ),
                {"cid": chat_id, "kw": f"%{str(keyword).strip()}%", "lim": limit}
            ).fetchall()
        return [{"role": r[0], "text": r[1]} for r in reversed(rows)]
    except Exception as exc:
        print("get_chat_turns_mentioning_keyword error:", repr(exc))
        return []


SENSITIVE_FACT_KEYWORDS = {
    "password", "passwd", "locker code", "secret code", "private key",
    "api key", "access token", "pin code", "cvv", "credential", "wifi password"
}

def _encrypt_fact_value(value: str) -> str:
    if not value:
        return value
    from security.crypto import encrypt_fact_value
    return encrypt_fact_value(value)

def _decrypt_fact_value(value: str) -> str:
    if not isinstance(value, str):
        return value
    try:
        from security.crypto import decrypt_fact_value
        return decrypt_fact_value(value)
    except Exception as exc:
        logger.warning("Failed to decrypt encrypted DB field: %s", type(exc).__name__)
        return value


def save_user_fact(chat_id, fact, category="general"):
    chat_id = canonical_chat_id(chat_id)
    """Saves an extracted life context fact, plan, or preference to user_facts with FLE for sensitive secrets."""
    if not fact or not str(fact).strip():
        return
    clean_fact = str(fact).strip()
    is_sensitive = any(kw in clean_fact.lower() for kw in SENSITIVE_FACT_KEYWORDS)
    storage_fact = _encrypt_fact_value(clean_fact) if is_sensitive else clean_fact
    try:
        with engine.begin() as conn:
            # Avoid exact duplicate active facts
            existing = conn.execute(
                text(
                    "SELECT id FROM user_facts "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "AND status = 'active' AND (LOWER(fact) = LOWER(:f) OR LOWER(fact) = LOWER(:orig))"
                ),
                {"cid": chat_id, "f": storage_fact, "orig": clean_fact}
            ).first()
            if not existing:
                conn.execute(
                    text(
                        "INSERT INTO user_facts (user_id, fact, category, status) "
                        "SELECT id, :f, :cat, 'active' FROM users WHERE telegram_chat_id = :cid"
                    ),
                    {"cid": chat_id, "f": storage_fact, "cat": category}
                )
    except Exception as exc:
        print("save_user_fact error:", repr(exc))


def save_note_or_fact(chat_id, fact, category="general"):
    """Saves an extracted life context fact, plan, note, or preference to user_facts."""
    return save_user_fact(chat_id, fact, category=category)


def get_user_facts(chat_id, limit=25):
    chat_id = canonical_chat_id(chat_id)
    """Retrieves active life context facts, plans, and preferences for the user, transparently decrypting sensitive items."""
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, fact, category, created_at FROM user_facts "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "AND status = 'active' ORDER BY updated_at DESC LIMIT :lim"
                ),
                {"cid": chat_id, "lim": limit}
            ).fetchall()
        return [{"id": r[0], "fact": _decrypt_fact_value(r[1]), "category": r[2]} for r in rows]
    except Exception as exc:
        print("get_user_facts error:", repr(exc))
        return []


def delete_matching_user_facts(chat_id, query):
    """Deletes active life context facts, tickets or plans matching query keywords (e.g. 'ticket', 'flight')."""
    if not query or not str(query).strip():
        return 0
    pattern = f"%{query.strip()}%"
    deleted_count = 0
    try:
        with engine.begin() as conn:
            res = conn.execute(
                text(
                    "UPDATE user_facts SET status = 'deleted' "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "AND status = 'active' AND LOWER(fact) LIKE LOWER(:pat)"
                ),
                {"cid": chat_id, "pat": pattern}
            )
            deleted_count += res.rowcount or 0

            # Also check if any encrypted facts match query after decryption
            enc_rows = conn.execute(
                text(
                    "SELECT id, fact FROM user_facts "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "AND status = 'active' AND fact LIKE 'ENC_AES256_GCM:%'"
                ),
                {"cid": chat_id}
            ).fetchall()
            for r_id, r_fact in enc_rows:
                decrypted = _decrypt_fact_value(r_fact)
                if query.strip().lower() in decrypted.lower():
                    conn.execute(text("UPDATE user_facts SET status = 'deleted' WHERE id = :id"), {"id": r_id})
                    deleted_count += 1

            # Also clean from reminders if matching
            res_rem = conn.execute(
                text(
                    "DELETE FROM reminders WHERE item_id IN ("
                    "  SELECT id FROM memory_items WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "  AND LOWER(title) LIKE LOWER(:pat)"
                    ")"
                ),
                {"cid": chat_id, "pat": pattern}
            )
            res_items = conn.execute(
                text(
                    "DELETE FROM memory_items WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "AND LOWER(title) LIKE LOWER(:pat)"
                ),
                {"cid": chat_id, "pat": pattern}
            )
            deleted_count += (res_items.rowcount or 0)
    except Exception as exc:
        print("delete_matching_user_facts error:", repr(exc))
    return deleted_count


def search_relevant_user_facts(chat_id, query_text: str, limit: int = 4) -> list:
    """
    Phase 3: Cognitive Memory RAG.
    Delegates directly to memories table via hybrid vector/FTS/trigram search (RRF, k=60),
    eliminating fragile stopword/keyword filtering.
    """
    chat_id = canonical_chat_id(chat_id)
    if not query_text or not str(query_text).strip():
        return []

    try:
        from memory.store import resolve_user_id, search_memories_hybrid
        uid = resolve_user_id(chat_id)
        mems = search_memories_hybrid(uid, query_text, limit=limit)
        results = [m["content"] for m in mems if m.get("content")]
        if results:
            return results[:limit]
    except Exception as exc:
        logger.warning(f"search_relevant_user_facts hybrid search error: {exc}")

    matched_facts = []
    seen = set()
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("""
                    SELECT content FROM memories
                    WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid)
                      AND status = 'active' AND valid_to IS NULL
                    ORDER BY importance DESC, created_at DESC LIMIT :lim
                """),
                {"cid": chat_id, "lim": limit}
            ).fetchall()
            for r in rows:
                if r[0] and r[0].lower() not in seen:
                    seen.add(r[0].lower())
                    matched_facts.append(r[0])
    except Exception:
        pass
    return matched_facts[:limit]


# ---------- User Third-Party Integrations (Notion, GitHub, etc.) ----------

def save_user_integration(chat_id, service: str, api_key: str, config_data: str = "{}"):
    _init_frontier_sqlite_if_needed()
    chat_id = canonical_chat_id(chat_id)
    """Encrypts and securely stores an API key/token for a third-party service."""
    if not api_key or not str(api_key).strip():
        return False
    from crypto import encrypt_aes256_gcm
    enc = encrypt_aes256_gcm(str(api_key).strip())
    svc = str(service).strip().lower()
    is_pg = engine.dialect.name == "postgresql"
    now_expr = "now()" if is_pg else "CURRENT_TIMESTAMP"
    true_expr = "true" if is_pg else "1"
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"INSERT INTO user_integrations (user_id, service, api_key_enc, config_data, is_active, updated_at) "
                    f"SELECT id, :svc, :enc, :cfg, {true_expr}, {now_expr} FROM users WHERE telegram_chat_id = :cid "
                    f"ON CONFLICT (user_id, service) DO UPDATE SET "
                    f"api_key_enc = EXCLUDED.api_key_enc, "
                    f"config_data = EXCLUDED.config_data, "
                    f"is_active = {true_expr}, "
                    f"updated_at = {now_expr}"
                ),
                {"cid": chat_id, "svc": svc, "enc": enc, "cfg": config_data or "{}"}
            )
        return True
    except Exception as exc:
        print("save_user_integration error:", repr(exc))
        return False


def get_user_integration(chat_id, service: str):
    _init_frontier_sqlite_if_needed()
    chat_id = canonical_chat_id(chat_id)
    """Retrieves and decrypts the API key/token for a user integration."""
    from crypto import decrypt_any
    svc = str(service).strip().lower()
    is_pg = engine.dialect.name == "postgresql"
    active_cond = "is_active = true" if is_pg else "is_active = 1"
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT api_key_enc, config_data, is_active FROM user_integrations "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    f"AND service = :svc AND {active_cond}"
                ),
                {"cid": chat_id, "svc": svc}
            ).first()
        if not row:
            return None
        decrypted_key = decrypt_any(row[0])
        return {
            "api_key": decrypted_key,
            "config_data": row[1] or "{}",
            "is_active": row[2]
        }
    except Exception as exc:
        print("get_user_integration error:", repr(exc))
        return None


def delete_user_integration(chat_id, service: str):
    chat_id = canonical_chat_id(chat_id)
    """Deletes or deactivates a user integration."""
    svc = str(service).strip().lower()
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM user_integrations "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                    "AND service = :svc"
                ),
                {"cid": chat_id, "svc": svc}
            )
        return True
    except Exception as exc:
        print("delete_user_integration error:", repr(exc))
        return False


def get_user_integrations_summary(chat_id):
    _init_frontier_sqlite_if_needed()
    chat_id = canonical_chat_id(chat_id)
    """Returns a status summary of all supported integrations for a user."""
    integrations = {
        "notion": {"connected": False, "details": "Not connected"},
        "github": {"connected": False, "details": "Not connected"},
    }
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT service, api_key_enc, is_active FROM user_integrations "
                    "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid)"
                ),
                {"cid": chat_id}
            ).fetchall()
        for r in rows:
            svc = r[0].lower()
            if r[2] and svc in integrations:
                integrations[svc] = {
                    "connected": True,
                    "details": f"Connected ({svc.capitalize()} Token Active)"
                }
    except Exception as exc:
        print("get_user_integrations_summary error:", repr(exc))

    return integrations


def _init_device_sessions_table():
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_device_sessions (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        phone TEXT,
                        device_id TEXT NOT NULL,
                        google_email TEXT,
                        last_login_at TIMESTAMPTZ DEFAULT now(),
                        created_at TIMESTAMPTZ DEFAULT now(),
                        CONSTRAINT uq_user_device UNIQUE (user_id, device_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_device ON user_device_sessions(user_id, device_id);
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_device_sessions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        phone TEXT,
                        device_id TEXT NOT NULL,
                        google_email TEXT,
                        last_login_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (user_id, device_id)
                    )
                """))
    except Exception as exc:
        print("init_device_sessions_table error:", repr(exc))


def record_device_session(user_id: int, phone: str, device_id: str, google_email: str = None):
    """Upsert a device session record for (user_id, device_id)."""
    if not user_id or not device_id:
        return
    _init_device_sessions_table()
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(
                    text("""
                        INSERT INTO user_device_sessions (user_id, phone, device_id, google_email, last_login_at, created_at)
                        VALUES (:uid, :ph, :did, :email, now(), now())
                        ON CONFLICT (user_id, device_id)
                        DO UPDATE SET
                            phone = COALESCE(EXCLUDED.phone, user_device_sessions.phone),
                            google_email = COALESCE(EXCLUDED.google_email, user_device_sessions.google_email),
                            last_login_at = now()
                    """),
                    {"uid": user_id, "ph": phone, "did": device_id, "email": google_email}
                )
            else:
                conn.execute(
                    text("""
                        INSERT INTO user_device_sessions (user_id, phone, device_id, google_email, last_login_at, created_at)
                        VALUES (:uid, :ph, :did, :email, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                        ON CONFLICT (user_id, device_id)
                        DO UPDATE SET
                            phone = COALESCE(excluded.phone, user_device_sessions.phone),
                            google_email = COALESCE(excluded.google_email, user_device_sessions.google_email),
                            last_login_at = CURRENT_TIMESTAMP
                    """),
                    {"uid": user_id, "ph": phone, "did": device_id, "email": google_email}
                )
    except Exception as exc:
        print("record_device_session error:", repr(exc))


def get_device_session(user_id: int, device_id: str):
    """Retrieve device session for a user and device."""
    if not user_id or not device_id:
        return None
    _init_device_sessions_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("""
                    SELECT user_id, phone, device_id, google_email, last_login_at, created_at
                    FROM user_device_sessions
                    WHERE user_id = :uid AND device_id = :did
                """),
                {"uid": user_id, "did": device_id}
            ).mappings().first()
            return dict(row) if row else None
    except Exception as exc:
        print("get_device_session error:", repr(exc))
        return None


def get_latest_device_session_for_user(user_id: int):
    """Get the most recent device session for a user."""
    if not user_id:
        return None
    _init_device_sessions_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("""
                    SELECT user_id, phone, device_id, google_email, last_login_at, created_at
                    FROM user_device_sessions
                    WHERE user_id = :uid
                    ORDER BY last_login_at DESC
                    LIMIT 1
                """),
                {"uid": user_id}
            ).mappings().first()
            return dict(row) if row else None
    except Exception as exc:
        print("get_latest_device_session_for_user error:", repr(exc))
        return None


def check_device_authorization(user_id: int, device_id: str, max_days: int = 365) -> dict:
    """
    Validates if user has authorized access:
    - If device session exists, returns valid = True.
    - If user has an existing session on another device or connected Google account,
      allows seamless adoption for phone-verified users and returns valid = True.
    - Retains google_email for UI display and account switching.
    """
    session = get_device_session(user_id, device_id)
    if session:
        return {
            "valid": True,
            "reason": "valid",
            "google_email": session.get("google_email"),
            "message": "Device session valid"
        }

    # If no session on this specific device_id, check if user has ANY authorized session or token
    other = get_latest_device_session_for_user(user_id)
    if other and other.get("google_email"):
        # Auto-adopt session on this new device
        record_device_session(
            user_id,
            phone=other.get("phone"),
            device_id=device_id,
            google_email=other.get("google_email")
        )
        return {
            "valid": True,
            "reason": "adopted",
            "google_email": other.get("google_email"),
            "message": f"Connected as {other.get('google_email')}."
        }

    # Fallback check directly in google_tokens
    token_info = get_google_token(user_id)
    if token_info and token_info.get("email"):
        record_device_session(
            user_id,
            device_id=device_id,
            google_email=token_info.get("email")
        )
        return {
            "valid": True,
            "reason": "token_found",
            "google_email": token_info.get("email"),
            "message": f"Connected as {token_info.get('email')}."
        }

    return {
        "valid": False,
        "reason": "no_session",
        "google_email": None,
        "message": "No active Google connection found for this account."
    }


_WEB_VERIF_SYNCED_ENGINE_ID = None


def _init_web_verifications_tables():
    """Ensure persistent web_verifications and web_email_link_sources tables exist in main DB (PostgreSQL/SQLite)."""
    global _WEB_VERIF_SYNCED_ENGINE_ID
    cur_eng_id = id(engine)
    if _WEB_VERIF_SYNCED_ENGINE_ID == cur_eng_id:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS web_verifications (
                        token TEXT PRIMARY KEY,
                        phone TEXT NOT NULL,
                        otp_hash TEXT NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        telegram_chat_id TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        verified INTEGER NOT NULL DEFAULT 0,
                        device_id TEXT,
                        otp_delivery TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_web_verif_chat ON web_verifications(telegram_chat_id);
                    CREATE TABLE IF NOT EXISTS web_email_link_sources (
                        email TEXT NOT NULL,
                        telegram_chat_id BIGINT NOT NULL,
                        verification_id TEXT NOT NULL,
                        expires_at DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (email, telegram_chat_id)
                    );
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS web_verifications (
                        token TEXT PRIMARY KEY,
                        phone TEXT NOT NULL,
                        otp_hash TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        telegram_chat_id TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        verified INTEGER NOT NULL DEFAULT 0,
                        device_id TEXT,
                        otp_delivery TEXT
                    )
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS web_email_link_sources (
                        email TEXT NOT NULL,
                        telegram_chat_id INTEGER NOT NULL,
                        verification_id TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        PRIMARY KEY (email, telegram_chat_id)
                    )
                """))
        _WEB_VERIF_SYNCED_ENGINE_ID = cur_eng_id
    except Exception as exc:
        print("init_web_verifications_tables error:", repr(exc))


def create_web_verification_row(
    token: str,
    phone: str,
    otp_hash: str,
    created_at: float,
    device_id: Optional[str] = None,
    verified_ttl_seconds: float = 30 * 86400.0,
):
    """Create a persistent web verification challenge and prune expired records."""
    _init_web_verifications_tables()
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM web_verifications "
                    "WHERE (verified = 0 AND created_at < :u_exp) OR (created_at < :v_exp)"
                ),
                {
                    "u_exp": created_at - 1800.0,
                    "v_exp": created_at - float(verified_ttl_seconds),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO web_verifications (token, phone, otp_hash, created_at, device_id) "
                    "VALUES (:tok, :ph, :oh, :ts, :did)"
                ),
                {"tok": token, "ph": phone, "oh": otp_hash, "ts": created_at, "did": device_id},
            )
    except Exception as exc:
        print("create_web_verification_row error:", repr(exc))


def set_web_verification_otp_delivery(token: str, otp: Optional[str]):
    _init_web_verifications_tables()
    try:
        stored_otp = _encrypt_fact_value(otp) if otp else otp
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE web_verifications SET otp_delivery = :otp WHERE token = :tok"),
                {"otp": stored_otp, "tok": token},
            )
    except Exception as exc:
        logger.error("set_web_verification_otp_delivery error: %s", type(exc).__name__)


def get_web_verification_row(token: str) -> Optional[dict]:
    if not token:
        return None
    _init_web_verifications_tables()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT token, phone, otp_hash, created_at, telegram_chat_id, "
                    "attempts, verified, device_id, otp_delivery "
                    "FROM web_verifications WHERE token = :tok"
                ),
                {"tok": token},
            ).mappings().first()
            if not row:
                return None
            out = dict(row)
            if out.get("otp_delivery"):
                out["otp_delivery"] = _decrypt_fact_value(out["otp_delivery"])
            return out
    except Exception as exc:
        logger.error("get_web_verification_row error: %s", type(exc).__name__)
        return None


def normalize_phone_10(phone: Optional[str]) -> str:
    """Extract canonical last-10 digits for consistent 1:1 phone matching."""
    import re as _re
    digits = _re.sub(r"\D", "", (phone or "").strip())
    return digits[-10:] if len(digits) >= 10 else digits


def get_user_phone_by_chat_id(chat_id: int) -> Optional[str]:
    """Return the verified phone number bound to this account, if any."""
    cid = canonical_chat_id(chat_id)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT phone_number FROM users WHERE telegram_chat_id = :c"),
                {"c": cid},
            ).first()
            return row[0] if row and row[0] else None
    except Exception:
        return None


def get_chat_id_by_phone(phone_number: Optional[str]) -> Optional[int]:
    """Return the telegram_chat_id owning this phone number, if already bound 1:1."""
    d10 = normalize_phone_10(phone_number)
    if not d10 or len(d10) < 10:
        return None
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT telegram_chat_id, phone_number FROM users WHERE phone_number IS NOT NULL")
            ).fetchall()
            for r in rows:
                if normalize_phone_10(r[1]) == d10:
                    return int(r[0])
    except Exception:
        pass
    return None


_SESSION_VERSION_CACHE = BoundedTTLCache("db.session_version", maxsize=512, ttl=60)


def get_user_session_version(chat_id: int) -> int:
    """Return active session_version epoch for this user (cached briefly on Postgres for fast pulse)."""
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    now_t = pytime.time()
    if engine.dialect.name == "postgresql":
        cached = _SESSION_VERSION_CACHE.get(cid)
        if cached and (now_t - cached[1]) < 2.0:
            return int(cached[0])
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT session_version FROM users WHERE telegram_chat_id = :c"),
                {"c": cid},
            ).first()
            sv = int(row[0]) if row and row[0] is not None else 1
            _SESSION_VERSION_CACHE[cid] = (sv, now_t)
            return sv
    except Exception:
        return 1


def bump_user_session_version(chat_id: int) -> int:
    """Revoke all existing bearer sessions across all devices for this user."""
    _init_mentions_and_dispatches_tables()
    _init_web_verifications_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    new_sv = 2
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET session_version = COALESCE(session_version, 1) + 1 WHERE telegram_chat_id = :c"),
                {"c": cid},
            )
            row = conn.execute(
                text("SELECT session_version FROM users WHERE telegram_chat_id = :c"),
                {"c": cid},
            ).first()
            new_sv = int(row[0]) if row and row[0] is not None else 2
            conn.execute(
                text("UPDATE web_verifications SET verified = 0 WHERE telegram_chat_id = :cs"),
                {"cs": str(cid)},
            )
    except Exception as exc:
        logger.warning(f"bump_user_session_version error for {cid}: {exc}")
    _SESSION_VERSION_CACHE[cid] = (new_sv, pytime.time())
    return new_sv


def revoke_web_verifications_for_chat(chat_id: int) -> None:
    """Also invalidate local SQLite mirror verifications during non-Postgres local tests."""
    if engine.dialect.name == "postgresql":
        return
    try:
        import os, sqlite3
        db_path = os.getenv("PECULIARAI_WEB_VERIFY_DB", "peculiarai_web_verify.sqlite3")
        if os.path.exists(db_path):
            with sqlite3.connect(db_path) as conn:
                conn.execute("UPDATE web_verifications SET verified = 0 WHERE telegram_chat_id = ?", (str(canonical_chat_id(chat_id)),))
                conn.commit()
    except Exception:
        pass


def consume_web_verification_otp(token: str, chat_id: Optional[int]):
    _init_web_verifications_tables()
    try:
        with engine.begin() as conn:
            if chat_id is None:
                conn.execute(
                    text("UPDATE web_verifications SET otp_delivery = NULL WHERE token = :tok"),
                    {"tok": token},
                )
            else:
                conn.execute(
                    text(
                        "UPDATE web_verifications "
                        "SET telegram_chat_id = :cid, otp_delivery = NULL "
                        "WHERE token = :tok"
                    ),
                    {"cid": str(chat_id), "tok": token},
                )
    except Exception as exc:
        print("consume_web_verification_otp error:", repr(exc))


def increment_web_verification_attempts(token: str):
    _init_web_verifications_tables()
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE web_verifications SET attempts = attempts + 1 WHERE token = :tok"),
                {"tok": token},
            )
    except Exception as exc:
        print("increment_web_verification_attempts error:", repr(exc))


def mark_web_verification_verified(token: str, device_id: Optional[str] = None):
    _init_web_verifications_tables()
    try:
        with engine.begin() as conn:
            if device_id:
                conn.execute(
                    text(
                        "UPDATE web_verifications SET verified = 1, device_id = :did WHERE token = :tok"
                    ),
                    {"did": device_id, "tok": token},
                )
            else:
                conn.execute(
                    text("UPDATE web_verifications SET verified = 1 WHERE token = :tok"),
                    {"tok": token},
                )
    except Exception as exc:
        print("mark_web_verification_verified error:", repr(exc))


def record_web_email_link_source(email: str, chat_id: int, verification_id: str, expires_at: float):
    _init_web_verifications_tables()
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(
                    text("""
                        INSERT INTO web_email_link_sources (email, telegram_chat_id, verification_id, expires_at)
                        VALUES (:em, :cid, :vid, :exp)
                        ON CONFLICT (email, telegram_chat_id)
                        DO UPDATE SET verification_id = EXCLUDED.verification_id, expires_at = EXCLUDED.expires_at
                    """),
                    {"em": email, "cid": int(chat_id), "vid": verification_id, "exp": float(expires_at)},
                )
            else:
                conn.execute(
                    text("""
                        INSERT OR REPLACE INTO web_email_link_sources (email, telegram_chat_id, verification_id, expires_at)
                        VALUES (:em, :cid, :vid, :exp)
                    """),
                    {"em": email, "cid": int(chat_id), "vid": verification_id, "exp": float(expires_at)},
                )
    except Exception as exc:
        print("record_web_email_link_source error:", repr(exc))


def consume_web_email_link_source(email: str, chat_id: int, now_ts: float) -> bool:
    _init_web_verifications_tables()
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT 1 FROM web_email_link_sources "
                    "WHERE email = :em AND telegram_chat_id = :cid AND expires_at > :now_ts LIMIT 1"
                ),
                {"em": email, "cid": int(chat_id), "now_ts": float(now_ts)},
            ).first()
            if row:
                conn.execute(
                    text("DELETE FROM web_email_link_sources WHERE email = :em AND telegram_chat_id = :cid"),
                    {"em": email, "cid": int(chat_id)},
                )
                return True
    except Exception as exc:
        print("consume_web_email_link_source error:", repr(exc))
    return False


_PROCESSED_EMAILS_SCHEMA_SYNCED_ID = None


def _init_processed_user_emails_table():
    """Ensure processed_user_emails table exists and has up-to-date columns & indexes."""
    global _PROCESSED_EMAILS_SCHEMA_SYNCED_ID
    cur_eng_id = id(engine)
    if _PROCESSED_EMAILS_SCHEMA_SYNCED_ID == cur_eng_id:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS processed_user_emails (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        email_id TEXT NOT NULL,
                        sender TEXT,
                        subject TEXT,
                        category TEXT,
                        is_important BOOLEAN DEFAULT FALSE,
                        thread_id TEXT,
                        fingerprint TEXT,
                        alert_sent BOOLEAN DEFAULT FALSE,
                        processed_at TIMESTAMPTZ DEFAULT now(),
                        CONSTRAINT uq_chat_user_email UNIQUE (chat_id, email_id)
                    );
                """))
                conn.execute(text("ALTER TABLE processed_user_emails ADD COLUMN IF NOT EXISTS category TEXT"))
                conn.execute(text("ALTER TABLE processed_user_emails ADD COLUMN IF NOT EXISTS is_important BOOLEAN DEFAULT FALSE"))
                conn.execute(text("ALTER TABLE processed_user_emails ADD COLUMN IF NOT EXISTS thread_id TEXT"))
                conn.execute(text("ALTER TABLE processed_user_emails ADD COLUMN IF NOT EXISTS fingerprint TEXT"))
                conn.execute(text("ALTER TABLE processed_user_emails ADD COLUMN IF NOT EXISTS alert_sent BOOLEAN DEFAULT FALSE"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_processed_user_emails ON processed_user_emails(chat_id, email_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_processed_user_emails_fp ON processed_user_emails(chat_id, fingerprint)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_processed_user_emails_tid ON processed_user_emails(chat_id, thread_id)"))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS processed_user_emails (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        email_id TEXT NOT NULL,
                        sender TEXT,
                        subject TEXT,
                        category TEXT,
                        is_important BOOLEAN DEFAULT 0,
                        thread_id TEXT,
                        fingerprint TEXT,
                        alert_sent BOOLEAN DEFAULT 0,
                        processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (chat_id, email_id)
                    )
                """))
                existing_cols = {
                    row[1]
                    for row in conn.execute(text("PRAGMA table_info(processed_user_emails)")).fetchall()
                }
                for col_name, col_ddl in (
                    ("category", "TEXT"),
                    ("is_important", "BOOLEAN DEFAULT 0"),
                    ("thread_id", "TEXT"),
                    ("fingerprint", "TEXT"),
                    ("alert_sent", "BOOLEAN DEFAULT 0"),
                ):
                    if col_name not in existing_cols:
                        conn.execute(text(f"ALTER TABLE processed_user_emails ADD COLUMN {col_name} {col_ddl}"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_processed_user_emails ON processed_user_emails(chat_id, email_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_processed_user_emails_fp ON processed_user_emails(chat_id, fingerprint)"))
        _PROCESSED_EMAILS_SCHEMA_SYNCED_ID = cur_eng_id
    except Exception as exc:
        logger.error("init_processed_user_emails_table error: %r", exc)


def compute_email_fingerprint(sender: str = "", subject: str = "", body: str = "") -> str:
    """Compute a deterministic content fingerprint to catch duplicate alerts with distinct Gmail IDs."""
    _, parsed_email = parseaddr(sender or "")
    norm_sender = (parsed_email or sender or "").strip().lower()
    norm_subj = re.sub(r"^(?:(?:re|fwd|fw)\s*:\s*)+", "", (subject or "").strip().lower())
    norm_subj = re.sub(r"\s+", " ", norm_subj).strip()
    norm_body = re.sub(r"\s+", " ", (body or "")[:240].strip().lower())
    if not (norm_sender or norm_subj or norm_body):
        return ""
    raw = f"{norm_sender}||{norm_subj}||{norm_body}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:32]


def get_processed_email_id_set(chat_id: int, email_ids: list[str]) -> set[str]:
    """Batch-fetch already processed Gmail message IDs so polling skips redundant full/attachment fetches."""
    if not chat_id or not email_ids:
        return set()
    _init_processed_user_emails_table()
    try:
        linked_ids = list(get_all_linked_chat_ids(chat_id))
        is_pg = engine.dialect.name == "postgresql"
        clean_ids = [str(eid) for eid in email_ids if eid]
        if not clean_ids:
            return set()
        with engine.connect() as conn:
            if is_pg:
                rows = conn.execute(
                    text("SELECT DISTINCT email_id FROM processed_user_emails WHERE chat_id = ANY(:cids) AND email_id = ANY(:eids)"),
                    {"cids": linked_ids, "eids": clean_ids},
                ).fetchall()
            else:
                stmt = text(
                    "SELECT DISTINCT email_id FROM processed_user_emails "
                    "WHERE chat_id IN :cids AND email_id IN :eids"
                ).bindparams(bindparam("cids", expanding=True), bindparam("eids", expanding=True))
                rows = conn.execute(
                    stmt,
                    {"cids": [int(i) for i in linked_ids], "eids": list(clean_ids)},
                ).fetchall()
            return {r[0] for r in rows if r and r[0]}
    except Exception as exc:
        logger.error("get_processed_email_id_set error: %r", exc)
        return set()


def is_user_email_processed(
    chat_id: int,
    email_id: str,
    thread_id: str = "",
    sender: str = "",
    subject: str = "",
    body: str = "",
) -> bool:
    """Check if a specific email ID or previously alerted duplicate fingerprint exists for linked identities."""
    if not chat_id or not email_id:
        return True
    _init_processed_user_emails_table()
    try:
        linked_ids = list(get_all_linked_chat_ids(chat_id))
        fp = compute_email_fingerprint(sender, subject, body) if (sender or subject or body) else ""
        is_pg = engine.dialect.name == "postgresql"
        with engine.connect() as conn:
            if is_pg:
                row = conn.execute(
                    text("SELECT id FROM processed_user_emails WHERE chat_id = ANY(:cids) AND email_id = :e LIMIT 1"),
                    {"cids": linked_ids, "e": email_id},
                ).first()
                if row is not None:
                    return True
                if fp:
                    fp_row = conn.execute(
                        text("SELECT id FROM processed_user_emails WHERE chat_id = ANY(:cids) AND fingerprint = :fp AND alert_sent = TRUE LIMIT 1"),
                        {"cids": linked_ids, "fp": fp},
                    ).first()
                    if fp_row is not None:
                        return True
            else:
                cids_list = [int(i) for i in linked_ids]
                row = conn.execute(
                    text("SELECT id FROM processed_user_emails WHERE chat_id IN :cids AND email_id = :e LIMIT 1").bindparams(
                        bindparam("cids", expanding=True)
                    ),
                    {"cids": cids_list, "e": email_id},
                ).first()
                if row is not None:
                    return True
                if fp:
                    fp_row = conn.execute(
                        text("SELECT id FROM processed_user_emails WHERE chat_id IN :cids AND fingerprint = :fp AND alert_sent = 1 LIMIT 1").bindparams(
                            bindparam("cids", expanding=True)
                        ),
                        {"cids": cids_list, "fp": fp},
                    ).first()
                    if fp_row is not None:
                        return True
            return False
    except Exception as exc:
        logger.error("is_user_email_processed error (failing closed): %r", exc)
        return True


def claim_user_email_for_processing(
    chat_id: int,
    email_id: str,
    sender: str = "",
    subject: str = "",
    body: str = "",
    thread_id: str = "",
    category: str = "",
    is_important: bool = False,
    alert_sent: Optional[bool] = None,
) -> bool:
    """Atomically claim an email for notification/processing across workers & duplicate fingerprints.

    Returns True ONLY for the single caller that won the atomic DB claim (and when no identical
    email fingerprint has already triggered an alert). Returns False if already claimed/suppressed.
    """
    if not chat_id or not email_id:
        return False
    _init_processed_user_emails_table()
    resolved_alert_sent = bool(is_important) if alert_sent is None else bool(alert_sent)
    fp = compute_email_fingerprint(sender, subject, body)
    try:
        linked_ids = sorted(get_all_linked_chat_ids(chat_id))
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            # 1. Check semantic fingerprint dedupe across linked identities before alerting
            if resolved_alert_sent and fp:
                if is_pg:
                    dup = conn.execute(
                        text("SELECT id FROM processed_user_emails WHERE chat_id = ANY(:cids) AND fingerprint = :fp AND alert_sent = TRUE LIMIT 1"),
                        {"cids": linked_ids, "fp": fp},
                    ).first()
                else:
                    cids_list = [int(i) for i in linked_ids]
                    dup = conn.execute(
                        text("SELECT id FROM processed_user_emails WHERE chat_id IN :cids AND fingerprint = :fp AND alert_sent = 1 LIMIT 1").bindparams(
                            bindparam("cids", expanding=True)
                        ),
                        {"cids": cids_list, "fp": fp},
                    ).first()
                if dup is not None:
                    resolved_alert_sent = False
                    category = "duplicate_suppressed"
                    is_important = False

            inserted_any = False
            for cid in linked_ids:
                params = {
                    "c": cid,
                    "e": email_id,
                    "s": (sender or "")[:255],
                    "sub": (subject or "")[:500],
                    "cat": (category or "")[:50],
                    "imp": is_important if is_pg else (1 if is_important else 0),
                    "tid": (thread_id or "")[:120],
                    "fp": fp,
                    "asent": resolved_alert_sent if is_pg else (1 if resolved_alert_sent else 0),
                }
                if is_pg:
                    res = conn.execute(
                        text("""
                            INSERT INTO processed_user_emails
                                (chat_id, email_id, sender, subject, category, is_important, thread_id, fingerprint, alert_sent, processed_at)
                            VALUES (:c, :e, :s, :sub, :cat, :imp, :tid, :fp, :asent, now())
                            ON CONFLICT (chat_id, email_id) DO NOTHING
                            RETURNING id
                        """),
                        params,
                    ).first()
                    if res is not None:
                        inserted_any = True
                else:
                    cur = conn.execute(
                        text("""
                            INSERT OR IGNORE INTO processed_user_emails
                                (chat_id, email_id, sender, subject, category, is_important, thread_id, fingerprint, alert_sent, processed_at)
                            VALUES (:c, :e, :s, :sub, :cat, :imp, :tid, :fp, :asent, CURRENT_TIMESTAMP)
                        """),
                        params,
                    )
                    if getattr(cur, "rowcount", 0) > 0:
                        inserted_any = True
            return inserted_any and (category != "duplicate_suppressed")
    except Exception as exc:
        logger.error("claim_user_email_for_processing error: %r", exc)
        return False


def record_processed_user_email(
    chat_id: int,
    email_id: str,
    sender: str = "",
    subject: str = "",
    category: str = "",
    is_important: bool = False,
    body: str = "",
    thread_id: str = "",
    alert_sent: Optional[bool] = None,
):
    """Mark an incoming email as processed across all linked accounts to prevent duplicate alerts."""
    if not chat_id or not email_id:
        return
    claim_user_email_for_processing(
        chat_id=chat_id,
        email_id=email_id,
        sender=sender,
        subject=subject,
        body=body,
        thread_id=thread_id,
        category=category,
        is_important=is_important,
        alert_sent=alert_sent,
    )


def has_user_email_baseline(chat_id: int) -> bool:
    """Check if a user or any linked identities already has at least one recorded email in processed_user_emails."""
    if not chat_id:
        return False
    _init_processed_user_emails_table()
    try:
        linked_ids = list(get_all_linked_chat_ids(chat_id))
        is_pg = engine.dialect.name == "postgresql"
        with engine.connect() as conn:
            if is_pg:
                row = conn.execute(
                    text("SELECT 1 FROM processed_user_emails WHERE chat_id = ANY(:cids) LIMIT 1"),
                    {"cids": linked_ids}
                ).first()
            else:
                cids_str = ",".join(str(int(i)) for i in linked_ids)
                row = conn.execute(
                    text(f"SELECT 1 FROM processed_user_emails WHERE chat_id IN ({cids_str}) LIMIT 1")
                ).first()
            return row is not None
    except Exception as exc:
        logger.error("has_user_email_baseline error: %r", exc)
        return False


def get_all_connected_google_users() -> list[dict]:
    """Return all users who have an active Google connection linked to a Telegram chat."""
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT u.id AS user_id, u.telegram_chat_id, gt.email, gt.refresh_token_enc, gt.scopes,
                       gt.created_at, gt.updated_at
                FROM users u
                JOIN google_tokens gt ON u.id = gt.user_id
                WHERE u.telegram_chat_id IS NOT NULL 
                  AND gt.refresh_token_enc IS NOT NULL
            """)).mappings().all()
            return [dict(r) for r in rows]
    except Exception as exc:
        print("get_all_connected_google_users error:", repr(exc))
        return []


_MORNING_BRIEFING_SENT_CACHE = BoundedSetCache("db.morning_sent", maxsize=2048, ttl=86400.0)
_EVENING_WRAPUP_SENT_CACHE = BoundedSetCache("db.evening_sent", maxsize=2048, ttl=86400.0)


def _init_morning_briefing_table():
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS daily_morning_briefings (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        briefing_date VARCHAR(10) NOT NULL,
                        trigger_kind VARCHAR(50) DEFAULT 'standard_8am',
                        sent_at TIMESTAMPTZ DEFAULT now(),
                        CONSTRAINT uq_chat_briefing_date UNIQUE (chat_id, briefing_date)
                    );
                    CREATE INDEX IF NOT EXISTS idx_morning_briefings_lookup ON daily_morning_briefings(chat_id, briefing_date);
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS daily_morning_briefings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        briefing_date TEXT NOT NULL,
                        trigger_kind TEXT DEFAULT 'standard_8am',
                        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (chat_id, briefing_date)
                    )
                """))
    except Exception as exc:
        logger.warning(f"init_morning_briefing_table error: {repr(exc)}")


def is_morning_briefing_sent(chat_id: int, briefing_date: str) -> bool:
    """Returns True if morning briefing for briefing_date (YYYY-MM-DD) was already dispatched."""
    if not chat_id or not briefing_date:
        return True
    chat_id = canonical_chat_id(chat_id)
    cache_key = f"{chat_id}_{briefing_date}"
    if cache_key in _MORNING_BRIEFING_SENT_CACHE:
        return True
    _init_morning_briefing_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT id FROM daily_morning_briefings WHERE chat_id = :c AND briefing_date = :d"),
                {"c": chat_id, "d": briefing_date}
            ).first()
            if row is not None:
                _MORNING_BRIEFING_SENT_CACHE.add(cache_key)
                return True
    except Exception as exc:
        logger.warning(f"is_morning_briefing_sent error: {repr(exc)}")
    return cache_key in _MORNING_BRIEFING_SENT_CACHE


def record_morning_briefing_sent(chat_id: int, briefing_date: str, trigger_kind: str = "standard_8am"):
    """Marks morning briefing as sent for the date."""
    if not chat_id or not briefing_date:
        return
    chat_id = canonical_chat_id(chat_id)
    cache_key = f"{chat_id}_{briefing_date}"
    _MORNING_BRIEFING_SENT_CACHE.add(cache_key)
    _init_morning_briefing_table()
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(
                    text("""
                        INSERT INTO daily_morning_briefings (chat_id, briefing_date, trigger_kind, sent_at)
                        VALUES (:c, :d, :k, now())
                        ON CONFLICT (chat_id, briefing_date) DO NOTHING
                    """),
                    {"c": chat_id, "d": briefing_date, "k": trigger_kind}
                )
            else:
                conn.execute(
                    text("""
                        INSERT OR IGNORE INTO daily_morning_briefings (chat_id, briefing_date, trigger_kind, sent_at)
                        VALUES (:c, :d, :k, CURRENT_TIMESTAMP)
                    """),
                    {"c": chat_id, "d": briefing_date, "k": trigger_kind}
                )
    except Exception as exc:
        logger.warning(f"record_morning_briefing_sent error: {repr(exc)}")


def _init_evening_wrapup_table():
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS daily_evening_wrapups (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        wrapup_date VARCHAR(10) NOT NULL,
                        sent_at TIMESTAMPTZ DEFAULT now(),
                        CONSTRAINT uq_chat_wrapup_date UNIQUE (chat_id, wrapup_date)
                    );
                    CREATE INDEX IF NOT EXISTS idx_evening_wrapups_lookup ON daily_evening_wrapups(chat_id, wrapup_date);
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS daily_evening_wrapups (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        wrapup_date TEXT NOT NULL,
                        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (chat_id, wrapup_date)
                    )
                """))
    except Exception as exc:
        logger.warning(f"init_evening_wrapup_table error: {repr(exc)}")


def is_evening_wrapup_sent(chat_id: int, wrapup_date: str) -> bool:
    """Returns True if evening wrap-up for wrapup_date (YYYY-MM-DD) was already dispatched."""
    if not chat_id or not wrapup_date:
        return True
    chat_id = canonical_chat_id(chat_id)
    cache_key = f"{chat_id}_{wrapup_date}"
    if cache_key in _EVENING_WRAPUP_SENT_CACHE:
        return True
    _init_evening_wrapup_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT id FROM daily_evening_wrapups WHERE chat_id = :c AND wrapup_date = :d"),
                {"c": chat_id, "d": wrapup_date}
            ).first()
            if row is not None:
                _EVENING_WRAPUP_SENT_CACHE.add(cache_key)
                return True
    except Exception as exc:
        logger.warning(f"is_evening_wrapup_sent error: {repr(exc)}")
    return cache_key in _EVENING_WRAPUP_SENT_CACHE


def record_evening_wrapup_sent(chat_id: int, wrapup_date: str):
    """Marks evening wrap-up as sent for the date in DB and memory cache."""
    if not chat_id or not wrapup_date:
        return
    chat_id = canonical_chat_id(chat_id)
    cache_key = f"{chat_id}_{wrapup_date}"
    _EVENING_WRAPUP_SENT_CACHE.add(cache_key)
    _init_evening_wrapup_table()
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(
                    text("""
                        INSERT INTO daily_evening_wrapups (chat_id, wrapup_date, sent_at)
                        VALUES (:c, :d, now())
                        ON CONFLICT (chat_id, wrapup_date) DO NOTHING
                    """),
                    {"c": chat_id, "d": wrapup_date}
                )
            else:
                conn.execute(
                    text("""
                        INSERT OR IGNORE INTO daily_evening_wrapups (chat_id, wrapup_date, sent_at)
                        VALUES (:c, :d, CURRENT_TIMESTAMP)
                    """),
                    {"c": chat_id, "d": wrapup_date}
                )
    except Exception as exc:
        logger.warning(f"record_evening_wrapup_sent error: {repr(exc)}")


# ==============================================================================
# SEMANTIC USER LOCATION STATE MACHINE (Zero-Regex, Dynamic Global Context)
# ==============================================================================

def _init_user_location_table():
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_location_state (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT UNIQUE NOT NULL,
                        current_city VARCHAR(100) NOT NULL,
                        region VARCHAR(100),
                        country VARCHAR(100) DEFAULT 'India',
                        travel_status VARCHAR(50) DEFAULT 'home',
                        confidence NUMERIC(3, 2) DEFAULT 1.0,
                        source VARCHAR(50) DEFAULT 'conversational_context',
                        updated_at TIMESTAMPTZ DEFAULT now()
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_location_chat ON user_location_state(chat_id);
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_location_state (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER UNIQUE NOT NULL,
                        current_city TEXT NOT NULL,
                        region TEXT,
                        country TEXT DEFAULT 'India',
                        travel_status TEXT DEFAULT 'home',
                        confidence REAL DEFAULT 1.0,
                        source TEXT DEFAULT 'conversational_context',
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """))
    except Exception as exc:
        print("init_user_location_table error:", repr(exc))


def get_user_location_state(chat_id: int) -> Optional[Dict[str, Any]]:
    """Returns the user's semantic location state {current_city, region, country, travel_status} without regex."""
    if not chat_id:
        return None
    chat_id = canonical_chat_id(chat_id)
    _init_user_location_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT current_city, region, country, travel_status, confidence, source FROM user_location_state WHERE chat_id = :c"),
                {"c": chat_id}
            ).first()
            if row:
                return {
                    "current_city": row[0],
                    "region": row[1] or "",
                    "country": row[2] or "India",
                    "travel_status": row[3] or "home",
                    "confidence": float(row[4] or 1.0),
                    "source": row[5] or "conversational_context"
                }
            # Fallback auto-seed: check user structured memories for location
            try:
                with engine.connect() as conn:
                    loc_row = conn.execute(
                        text("""
                            SELECT structured FROM memories 
                            WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) 
                              AND source_type IN ('location', 'city', 'profile')
                              AND status = 'active'
                            ORDER BY id DESC LIMIT 1
                        """),
                        {"cid": chat_id}
                    ).mappings().first()
                    if loc_row and loc_row.get("structured") and isinstance(loc_row["structured"], dict) and loc_row["structured"].get("city"):
                        city = loc_row["structured"]["city"].title()
                        reg = loc_row["structured"].get("region", "")
                        cntry = loc_row["structured"].get("country", "")
                        set_user_location_state(chat_id, city, reg, cntry, source="persisted_fact")
                        return {
                            "current_city": city,
                            "region": reg,
                            "country": cntry,
                            "travel_status": "home",
                            "confidence": 1.0,
                            "source": "persisted_fact"
                        }
            except Exception:
                pass
            return None
    except Exception as exc:
        print("get_user_location_state error:", repr(exc))
        return None


def set_user_location_state(
    chat_id: int,
    current_city: str,
    region: Optional[str] = None,
    country: str = "India",
    travel_status: str = "home",
    confidence: float = 1.0,
    source: str = "conversational_context"
) -> bool:
    """Updates the user's semantic location state across all linked devices."""
    if not chat_id or not current_city:
        return False
    chat_id = canonical_chat_id(chat_id)
    _init_user_location_table()
    try:
        clean_city = str(current_city).strip().title()
        # Clean out common noise tokens
        for prefix in ("Is ", "In ", "At ", "Near "):
            if clean_city.startswith(prefix):
                clean_city = clean_city[len(prefix):].strip()
        if clean_city.lower() in ("unknown", "null", "none", "india", "is", "the", "a", "from", "to"):
            return False
        clean_region = str(region).strip().title() if region else None
        clean_country = str(country).strip().title() if country else "India"

        linked_ids = get_all_linked_chat_ids(chat_id)
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            for cid in linked_ids:
                if is_pg:
                    conn.execute(
                        text("""
                            INSERT INTO user_location_state (chat_id, current_city, region, country, travel_status, confidence, source, updated_at)
                            VALUES (:c, :city, :region, :country, :status, :conf, :src, now())
                            ON CONFLICT (chat_id)
                            DO UPDATE SET
                                current_city = EXCLUDED.current_city,
                                region = COALESCE(EXCLUDED.region, user_location_state.region),
                                country = EXCLUDED.country,
                                travel_status = EXCLUDED.travel_status,
                                confidence = EXCLUDED.confidence,
                                source = EXCLUDED.source,
                                updated_at = now()
                        """),
                        {
                            "c": cid,
                            "city": clean_city,
                            "region": clean_region,
                            "country": clean_country,
                            "status": travel_status,
                            "conf": confidence,
                            "src": source
                        }
                    )
                else:
                    conn.execute(
                        text("""
                            INSERT INTO user_location_state (chat_id, current_city, region, country, travel_status, confidence, source, updated_at)
                            VALUES (:c, :city, :region, :country, :status, :conf, :src, CURRENT_TIMESTAMP)
                            ON CONFLICT (chat_id)
                            DO UPDATE SET
                                current_city = excluded.current_city,
                                region = COALESCE(excluded.region, user_location_state.region),
                                country = excluded.country,
                                travel_status = excluded.travel_status,
                                confidence = excluded.confidence,
                                source = excluded.source,
                                updated_at = CURRENT_TIMESTAMP
                        """),
                        {
                            "c": cid,
                            "city": clean_city,
                            "region": clean_region,
                            "country": clean_country,
                            "status": travel_status,
                            "conf": confidence,
                            "src": source
                        }
                    )
        return True
    except Exception as exc:
        print("set_user_location_state error:", repr(exc))
        return False


# ==============================================================================
# SELF-LEARNING & AUTO-CORRECTION ENGINE (Persistent User Corrections)
# ==============================================================================

def _init_user_corrections_table():
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_corrections (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        wrong_concept TEXT NOT NULL,
                        correction_rule TEXT NOT NULL,
                        category VARCHAR(50) DEFAULT 'general',
                        created_at TIMESTAMPTZ DEFAULT now(),
                        status VARCHAR(20) DEFAULT 'active'
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_corrections_lookup ON user_corrections(chat_id, status);
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_corrections (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        wrong_concept TEXT NOT NULL,
                        correction_rule TEXT NOT NULL,
                        category TEXT DEFAULT 'general',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        status TEXT DEFAULT 'active'
                    )
                """))
    except Exception as exc:
        print("init_user_corrections_table error:", repr(exc))


_USER_CORRECTIONS_CACHE = BoundedTTLCache("db.user_corrections", maxsize=512, ttl=300)


def save_user_correction(chat_id: int, wrong_concept: str, correction_rule: str = "", category: str = "general", correct_rule: str = None) -> bool:
    """Saves or updates a permanent correction taught by the user so the bot never repeats the mistake."""
    chat_id = canonical_chat_id(chat_id)
    _USER_CORRECTIONS_CACHE.pop(chat_id, None)
    actual_rule = str(correction_rule or correct_rule or "").strip()
    if not wrong_concept or not actual_rule:
        return False
    _init_user_corrections_table()
    w_clean = str(wrong_concept).strip()
    r_clean = actual_rule
    c_clean = str(category or "general").strip()
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            # Deduplication: check if an active correction already matches the concept or rule
            existing = conn.execute(
                text("""
                    SELECT id FROM user_corrections
                    WHERE chat_id = :cid AND status = 'active'
                    AND (LOWER(wrong_concept) = LOWER(:wrong) OR LOWER(correction_rule) = LOWER(:rule))
                """),
                {"cid": chat_id, "wrong": w_clean, "rule": r_clean}
            ).first()

            if existing:
                if is_pg:
                    conn.execute(
                        text("""
                            UPDATE user_corrections
                            SET wrong_concept = :wrong, correction_rule = :rule, category = :cat, created_at = now()
                            WHERE id = :id
                        """),
                        {"id": existing[0], "wrong": w_clean, "rule": r_clean, "cat": c_clean}
                    )
                else:
                    conn.execute(
                        text("""
                            UPDATE user_corrections
                            SET wrong_concept = :wrong, correction_rule = :rule, category = :cat, created_at = CURRENT_TIMESTAMP
                            WHERE id = :id
                        """),
                        {"id": existing[0], "wrong": w_clean, "rule": r_clean, "cat": c_clean}
                    )
                return True

            if is_pg:
                conn.execute(
                    text("""
                        INSERT INTO user_corrections (chat_id, wrong_concept, correction_rule, category, created_at, status)
                        VALUES (:cid, :wrong, :rule, :cat, now(), 'active')
                    """),
                    {"cid": chat_id, "wrong": w_clean, "rule": r_clean, "cat": c_clean}
                )
            else:
                conn.execute(
                    text("""
                        INSERT INTO user_corrections (chat_id, wrong_concept, correction_rule, category, created_at, status)
                        VALUES (:cid, :wrong, :rule, :cat, CURRENT_TIMESTAMP, 'active')
                    """),
                    {"cid": chat_id, "wrong": w_clean, "rule": r_clean, "cat": c_clean}
                )
            return True
    except Exception as exc:
        print("save_user_correction error:", repr(exc))
        return False


def delete_user_correction(chat_id: int, query: str) -> int:
    """Deletes or archives matching user corrections (e.g. if user revokes an old rule)."""
    chat_id = canonical_chat_id(chat_id)
    if not query or not str(query).strip():
        return 0
    _init_user_corrections_table()
    pattern = f"%{query.strip().lower()}%"
    try:
        with engine.begin() as conn:
            res = conn.execute(
                text("""
                    UPDATE user_corrections
                    SET status = 'deleted'
                    WHERE chat_id = :cid AND status = 'active'
                    AND (LOWER(wrong_concept) LIKE :pat OR LOWER(correction_rule) LIKE :pat)
                """),
                {"cid": chat_id, "pat": pattern}
            )
            _USER_CORRECTIONS_CACHE.pop(chat_id, None)
            return res.rowcount or 0
    except Exception as exc:
        print("delete_user_correction error:", repr(exc))
        return 0


def get_user_corrections(chat_id: int, limit: int = 15):
    """Retrieves all active user corrections for prompt injection."""
    import time as _t
    chat_id = canonical_chat_id(chat_id)
    now_ts = _t.time()
    cached = _USER_CORRECTIONS_CACHE.get(chat_id)
    if cached and limit <= 15 and (now_ts - cached["ts"] < 60.0):
        return cached["data"][:limit]
    _init_user_corrections_table()
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("""
                    SELECT id, wrong_concept, correction_rule, category, created_at
                    FROM user_corrections
                    WHERE chat_id = :cid AND status = 'active'
                    ORDER BY id DESC LIMIT :lim
                """),
                {"cid": chat_id, "lim": max(limit, 15)}
            ).fetchall()
            out = [
                {
                    "id": r[0],
                    "wrong_concept": r[1],
                    "correction_rule": r[2],
                    "category": r[3],
                    "created_at": str(r[4])
                }
                for r in rows
            ]
            _USER_CORRECTIONS_CACHE[chat_id] = {"ts": now_ts, "data": out}
            return out[:limit]
    except Exception as exc:
        print("get_user_corrections error:", repr(exc))
        return []


def format_user_corrections(chat_id: int) -> str:
    """Formats active corrections into a sharp, unbreachable executive prompt block."""
    corrections = get_user_corrections(chat_id, limit=15)
    if not corrections:
        return ""
    lines = []
    for idx, c in enumerate(corrections, 1):
        lines.append(f"{idx}. [MANDATORY RULE]: {c['correction_rule']} (Past Mistake to Avoid: Never assume/do '{c['wrong_concept']}')")
    return "\n".join(lines)



def get_all_active_telegram_users() -> list[dict]:
    """Retrieves all registered and consented users with valid Telegram chat IDs."""
    if not is_db_in_cooldown():
        try:
            with engine.connect() as conn:
                rows = conn.execute(text("""
                    SELECT id, telegram_chat_id, first_name, username
                    FROM users
                    WHERE telegram_chat_id IS NOT NULL AND consented_at IS NOT NULL
                """)).fetchall()
                clear_db_outage()
                if rows:
                    return [
                        {
                            "user_id": r[0],
                            "chat_id": int(r[1]),
                            "first_name": r[2] or "",
                            "username": r[3] or ""
                        }
                        for r in rows if r[1]
                    ]
        except Exception as exc:
            if is_db_outage_error(exc):
                record_db_outage(exc)
            logger.warning(f"get_all_active_telegram_users error: {repr(exc)}")

    # Fail closed by default when DB is unavailable; optionally honor explicit DEFAULT_ALERT_CHAT_IDS env config
    raw_fallback = os.getenv("DEFAULT_ALERT_CHAT_IDS", "").strip()
    fallback_cids = []
    for part in raw_fallback.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) > 0:
            fallback_cids.append(int(part))
    return [
        {
            "user_id": cid,
            "chat_id": cid,
            "first_name": "",
            "username": "",
        }
        for cid in fallback_cids
    ]


# ===========================================================================
# Frontier Memorae Engine: Structured Memory Bubbles & pgvector Cosine Search
# ===========================================================================

_FRONTIER_SQLITE_INIT = False

def _init_frontier_sqlite_if_needed():
    global _FRONTIER_SQLITE_INIT
    if _FRONTIER_SQLITE_INIT:
        return
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS memory_bubbles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    color_hex TEXT DEFAULT '#6366F1',
                    icon_name TEXT DEFAULT 'Folder',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, slug)
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    memory_type TEXT DEFAULT 'episodic',
                    title TEXT,
                    content TEXT NOT NULL,
                    url TEXT,
                    image_url TEXT,
                    ocr_extracted_text TEXT,
                    ai_summary TEXT,
                    bubble_slug TEXT DEFAULT 'everything',
                    tags TEXT DEFAULT '[]',
                    status TEXT DEFAULT 'active',
                    embedding TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            for col, col_type in [
                ("title", "TEXT"),
                ("url", "TEXT"),
                ("image_url", "TEXT"),
                ("ocr_extracted_text", "TEXT"),
                ("ai_summary", "TEXT"),
                ("bubble_slug", "TEXT DEFAULT 'everything'"),
                ("tags", "TEXT DEFAULT '[]'"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE memories ADD COLUMN {col} {col_type}"))
                except Exception:
                    pass

            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS user_integrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    service TEXT NOT NULL,
                    api_key_enc TEXT,
                    config_data TEXT DEFAULT '{}',
                    is_active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, service)
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS email_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    email TEXT NOT NULL,
                    verified INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS user_mcp_servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    server_name TEXT NOT NULL,
                    server_url TEXT NOT NULL,
                    auth_token TEXT,
                    is_active INTEGER DEFAULT 1,
                    tools_cache TEXT DEFAULT '[]',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, server_name)
                )
            """))
    try:
        from db_migrations.phase5_security_indexes import ensure_phase5_security_and_indexes
        ensure_phase5_security_and_indexes(engine)
    except Exception:
        pass
    _FRONTIER_SQLITE_INIT = True


def get_internal_user_id(chat_id) -> int:
    """Resolves chat_id to users.id primary key. Never returns None."""
    chat_id = canonical_chat_id(chat_id)
    try:
        ensure_user(chat_id)
    except Exception:
        pass

    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT id FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id}
            ).fetchone()
            if row and row[0]:
                return row[0]
            row2 = conn.execute(
                text("SELECT id FROM users WHERE id = :uid"),
                {"uid": chat_id}
            ).fetchone()
            if row2 and row2[0]:
                return row2[0]
    except Exception:
        pass
    return chat_id


def get_memory_bubbles(chat_id) -> list[dict]:
    """Retrieves all memory bubbles (folders) for the user."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    is_postgres = "postgresql" in engine.url.drivername
    defaults = [
        ('everything', 'Everything', '#6366F1', 'Inbox'),
        ('work', 'Work & Projects', '#3B82F6', 'Briefcase'),
        ('travel', 'Travel & Transit', '#EC4899', 'Plane'),
        ('health', 'Health & Fitness', '#10B981', 'Heart'),
        ('finance', 'Finance & Bills', '#F59E0B', 'CreditCard')
    ]
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT slug, name, color_hex, icon_name, created_at
                FROM memory_bubbles
                WHERE user_id = :uid
                ORDER BY id ASC
            """), {"uid": uid}).fetchall()

        existing_slugs = {r[0] for r in rows}
        missing = [d for d in defaults if d[0] not in existing_slugs]
        if missing:
            with engine.begin() as wconn:
                for s, n, c, i in missing:
                    if is_postgres:
                        wconn.execute(text("""
                            INSERT INTO memory_bubbles (user_id, slug, name, color_hex, icon_name)
                            VALUES (:u, :s, :n, :c, :i)
                            ON CONFLICT (user_id, slug) DO NOTHING
                        """), {"u": uid, "s": s, "n": n, "c": c, "i": i})
                    else:
                        wconn.execute(text("""
                            INSERT OR IGNORE INTO memory_bubbles (user_id, slug, name, color_hex, icon_name)
                            VALUES (:u, :s, :n, :c, :i)
                        """), {"u": uid, "s": s, "n": n, "c": c, "i": i})
            with engine.connect() as rconn:
                rows = rconn.execute(text("""
                    SELECT slug, name, color_hex, icon_name, created_at
                    FROM memory_bubbles
                    WHERE user_id = :uid
                    ORDER BY id ASC
                """), {"uid": uid}).fetchall()

        return [
            {
                "slug": r[0],
                "name": r[1],
                "color_hex": r[2],
                "icon_name": r[3],
                "created_at": str(r[4])
            }
            for r in rows
        ]
    except Exception as exc:
        logger.error(f"get_memory_bubbles error: {exc}")
        return []


def create_memory_bubble(chat_id, slug: str, name: str, color_hex: str = "#6366F1", icon_name: str = "Folder") -> bool:
    """Creates a new structured memory bubble (folder)."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    slug_clean = slug.strip().lower()
    is_postgres = "postgresql" in engine.url.drivername
    try:
        with engine.begin() as conn:
            if is_postgres:
                conn.execute(text("""
                    INSERT INTO memory_bubbles (user_id, slug, name, color_hex, icon_name)
                    VALUES (:u, :s, :n, :c, :i)
                    ON CONFLICT (user_id, slug) DO UPDATE
                    SET name = :n, color_hex = :c, icon_name = :i
                """), {"u": uid, "s": slug_clean, "n": name.strip(), "c": color_hex, "i": icon_name})
            else:
                conn.execute(text("""
                    INSERT INTO memory_bubbles (user_id, slug, name, color_hex, icon_name)
                    VALUES (:u, :s, :n, :c, :i)
                    ON CONFLICT (user_id, slug) DO UPDATE
                    SET name = :n, color_hex = :c, icon_name = :i
                """), {"u": uid, "s": slug_clean, "n": name.strip(), "c": color_hex, "i": icon_name})
        return True
    except Exception as exc:
        logger.error(f"create_memory_bubble error: {exc}")
        return False


def save_bubble_memory(
    chat_id,
    content: str,
    title: Optional[str] = None,
    bubble_slug: str = "everything",
    image_url: Optional[str] = None,
    url: Optional[str] = None,
    ocr_extracted_text: Optional[str] = None,
    ai_summary: Optional[str] = None,
    tags: Optional[list] = None,
    memory_type: str = "episodic",
    embedding: Optional[list] = None
) -> Optional[int]:
    """
    Saves a memory item into pgvector with bubble categorization and automatic embedding.
    """
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)

    clean_content = (content or "").strip()
    if not clean_content and not ocr_extracted_text:
        return None

    # Text to vectorize includes title, content, and OCR text
    text_to_embed = " ".join(filter(None, [title, clean_content, ocr_extracted_text]))
    if not embedding and text_to_embed:
        try:
            from services.embeddings import embed_text as gen_emb
            embedding = gen_emb(text_to_embed)
        except Exception as exc:
            logger.warning(f"Embedding generation fallback in save_bubble_memory: {exc}")
            embedding = None

    tags_json = json.dumps(tags or [])
    is_postgres = "postgresql" in engine.url.drivername

    try:
        with engine.begin() as conn:
            if is_postgres and embedding:
                stmt = text("""
                    INSERT INTO memories (
                        user_id, memory_type, content, title, url, image_url,
                        ocr_extracted_text, ai_summary, bubble_slug, tags, embedding, status
                    ) VALUES (
                        :uid, :mtype, :content, :title, :url, :image_url,
                        :ocr, :summary, :bubble, CAST(:tags AS jsonb), CAST(:emb AS vector), 'active'
                    ) RETURNING id
                """)
                res = conn.execute(stmt, {
                    "uid": uid,
                    "mtype": memory_type,
                    "content": clean_content,
                    "title": title or (clean_content[:60] if clean_content else "Asset Note"),
                    "url": url,
                    "image_url": image_url,
                    "ocr": ocr_extracted_text,
                    "summary": ai_summary,
                    "bubble": bubble_slug.lower(),
                    "tags": tags_json,
                    "emb": str(embedding)
                }).fetchone()
                mid = res[0] if res else None
                if mid:
                    bump_user_sync_version(chat_id, source="cloudy_memory")
                return mid
            else:
                stmt_sql = """
                    INSERT INTO memories (
                        user_id, memory_type, content, title, url, image_url,
                        ocr_extracted_text, ai_summary, bubble_slug, tags, status
                    ) VALUES (
                        :uid, :mtype, :content, :title, :url, :image_url,
                        :ocr, :summary, :bubble, {tags_expr}, 'active'
                    )
                """
                if is_postgres:
                    stmt = text(stmt_sql.format(tags_expr="CAST(:tags AS jsonb)") + " RETURNING id")
                    res = conn.execute(stmt, {
                        "uid": uid,
                        "mtype": memory_type,
                        "content": clean_content,
                        "title": title or (clean_content[:60] if clean_content else "Asset Note"),
                        "url": url,
                        "image_url": image_url,
                        "ocr": ocr_extracted_text,
                        "summary": ai_summary,
                        "bubble": bubble_slug.lower(),
                        "tags": tags_json
                    }).fetchone()
                    mid = res[0] if res else None
                else:
                    stmt = text(stmt_sql.format(tags_expr=":tags"))
                    res = conn.execute(stmt, {
                        "uid": uid,
                        "mtype": memory_type,
                        "content": clean_content,
                        "title": title or (clean_content[:60] if clean_content else "Asset Note"),
                        "url": url,
                        "image_url": image_url,
                        "ocr": ocr_extracted_text,
                        "summary": ai_summary,
                        "bubble": bubble_slug.lower(),
                        "tags": tags_json
                    })
                    mid = res.lastrowid or 1
                if mid:
                    bump_user_sync_version(chat_id, source="cloudy_memory")
                return mid
    except Exception as exc:
        logger.error(f"save_bubble_memory error: {exc}")
        return None


def search_bubble_memories_cosine(
    chat_id,
    query_text: str,
    bubble_slug: Optional[str] = None,
    limit: int = 5,
    min_similarity: float = 0.30
) -> list[dict]:
    """
    Executes true pgvector cosine similarity search: 1 - (embedding <=> :q_emb).
    Returns ranked memories with similarity scores.
    """
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)

    clean_query = query_text.strip()
    if not clean_query:
        return []

    is_postgres = "postgresql" in engine.url.drivername
    if not is_postgres:
        # Fallback to smart text matching for SQLite
        all_mems = get_bubble_memories(chat_id, bubble_slug=bubble_slug, limit=limit * 2)
        q_low = clean_query.lower()
        matched = []
        for m in all_mems:
            combined = f"{m.get('title') or ''} {m.get('content') or ''} {m.get('ocr_extracted_text') or ''}".lower()
            q_words = [w for w in q_low.split() if len(w) > 2]
            matches = sum(1 for w in q_words if w in combined)
            sim = 0.5 + (0.5 * matches / max(len(q_words), 1)) if matches > 0 else 0.45
            m["similarity"] = round(sim, 2)
            matched.append(m)
        return sorted(matched, key=lambda x: x["similarity"], reverse=True)[:limit]

    try:
        from services.embeddings import embed_query
        q_emb = embed_query(clean_query)
        if not q_emb:
            return []

        bubble_filter = ""
        params = {
            "uid": uid,
            "q_emb": str(q_emb),
            "lim": limit,
            "min_sim": min_similarity
        }

        if bubble_slug and bubble_slug.lower() != "everything":
            bubble_filter = "AND m.bubble_slug = :bubble"
            params["bubble"] = bubble_slug.lower()

        sql = f"""
            SELECT 
                m.id,
                m.title,
                m.content,
                m.bubble_slug,
                m.image_url,
                m.ocr_extracted_text,
                m.ai_summary,
                m.created_at,
                (1.0 - (m.embedding <=> CAST(:q_emb AS vector))) AS similarity
            FROM memories m
            WHERE m.user_id = :uid
              AND m.status = 'active'
              AND m.embedding IS NOT NULL
              {bubble_filter}
            ORDER BY m.embedding <=> CAST(:q_emb AS vector) ASC
            LIMIT :lim
        """

        with engine.connect() as conn:
            rows = conn.execute(text(sql), params).fetchall()
            results = []
            for r in rows:
                sim = float(r[8]) if r[8] is not None else 0.0
                if sim >= min_similarity:
                    results.append({
                        "id": r[0],
                        "title": r[1],
                        "content": r[2],
                        "bubble_slug": r[3],
                        "image_url": r[4],
                        "ocr_extracted_text": r[5],
                        "ai_summary": r[6],
                        "created_at": str(r[7]),
                        "similarity": round(sim, 4)
                    })
            return results
    except Exception as exc:
        logger.error(f"search_bubble_memories_cosine error: {exc}")
        return []


def get_bubble_memories(chat_id, bubble_slug: Optional[str] = None, limit: int = 20) -> list[dict]:
    """Retrieves recent memories within a specific bubble or across all bubbles."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    try:
        params = {"uid": uid, "lim": limit}
        where_clause = "WHERE user_id = :uid AND status = 'active'"
        if bubble_slug and bubble_slug.lower() != "everything":
            where_clause += " AND bubble_slug = :bubble"
            params["bubble"] = bubble_slug.lower()

        with engine.connect() as conn:
            rows = conn.execute(text(f"""
                SELECT id, title, content, bubble_slug, image_url, ocr_extracted_text, ai_summary, created_at
                FROM memories
                {where_clause}
                ORDER BY id DESC
                LIMIT :lim
            """), params).fetchall()

            return [
                {
                    "id": r[0],
                    "title": r[1],
                    "content": r[2],
                    "bubble_slug": r[3],
                    "image_url": r[4],
                    "ocr_extracted_text": r[5],
                    "ai_summary": r[6],
                    "created_at": str(r[7])
                }
                for r in rows
            ]
    except Exception as exc:
        logger.error(f"get_bubble_memories error: {exc}")
        return []


# ===========================================================================
# Frontier Memorae Engine: Model Context Protocol (MCP) Server Registry
# ===========================================================================

def get_user_mcp_servers(chat_id) -> list[dict]:
    """Retrieves all registered active MCP servers for a user."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    is_postgres = "postgresql" in engine.url.drivername
    active_cond = "is_active = true" if is_postgres else "is_active = 1"
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(f"""
                SELECT id, server_name, server_url, is_active, tools_cache, created_at
                FROM user_mcp_servers
                WHERE user_id = :uid AND {active_cond}
                ORDER BY id ASC
            """), {"uid": uid}).fetchall()

            servers = []
            for r in rows:
                tools = r[4]
                if isinstance(tools, str):
                    try:
                        tools = json.loads(tools)
                    except Exception:
                        tools = []
                servers.append({
                    "id": r[0],
                    "server_name": r[1],
                    "server_url": r[2],
                    "is_active": bool(r[3]),
                    "tools": tools or [],
                    "created_at": str(r[5])
                })
            return servers
    except Exception as exc:
        logger.error(f"get_user_mcp_servers error: {exc}")
        return []


def save_user_mcp_server(
    chat_id,
    server_name: str,
    server_url: str,
    auth_token: Optional[str] = None,
    tools_cache: Optional[list] = None
) -> bool:
    """Registers or updates an MCP server for the user."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    is_postgres = "postgresql" in engine.url.drivername
    tools_json = json.dumps(tools_cache or [])
    encrypted_token = _encrypt_fact_value(auth_token) if auth_token else auth_token
    try:
        with engine.begin() as conn:
            if is_postgres:
                conn.execute(text("""
                    INSERT INTO user_mcp_servers (user_id, server_name, server_url, auth_token, tools_cache, is_active)
                    VALUES (:uid, :sname, :surl, :token, CAST(:tcache AS jsonb), true)
                    ON CONFLICT (user_id, server_name) DO UPDATE
                    SET server_url = :surl, auth_token = :token, tools_cache = CAST(:tcache AS jsonb), is_active = true, updated_at = now()
                """), {
                    "uid": uid,
                    "sname": server_name.strip(),
                    "surl": server_url.strip(),
                    "token": encrypted_token,
                    "tcache": tools_json
                })
            else:
                conn.execute(text("""
                    INSERT INTO user_mcp_servers (user_id, server_name, server_url, auth_token, tools_cache, is_active)
                    VALUES (:uid, :sname, :surl, :token, :tcache, 1)
                    ON CONFLICT(user_id, server_name) DO UPDATE
                    SET server_url = :surl, auth_token = :token, tools_cache = :tcache, is_active = 1, updated_at = CURRENT_TIMESTAMP
                """), {
                    "uid": uid,
                    "sname": server_name.strip(),
                    "surl": server_url.strip(),
                    "token": encrypted_token,
                    "tcache": tools_json
                })
        return True
    except Exception as exc:
        logger.error(f"save_user_mcp_server error: {exc}")
        return False


def delete_user_mcp_server(chat_id, server_name: str) -> bool:
    """Removes or deactivates an MCP server."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    try:
        with engine.begin() as conn:
            conn.execute(text("""
                DELETE FROM user_mcp_servers
                WHERE user_id = :uid AND lower(server_name) = lower(:sname)
            """), {"uid": uid, "sname": server_name.strip()})
        return True
    except Exception as exc:
        logger.error(f"delete_user_mcp_server error: {exc}")
        return False


# ---------- Final Hardening: Retention Purge & Calendar Event ID Scoping ----------

SOFT_DELETE_RETENTION_DAYS = int(os.getenv("SOFT_DELETE_RETENTION_DAYS", "30"))

def purge_expired_soft_deleted(days: Optional[int] = None) -> int:
    """
    Retention policy: physically purges soft-deleted memory items and reminders older than N days.
    Hard deletes (e.g. /forget and wipe) bypass soft-delete and purge immediately.
    """
    if days is None:
        days = SOFT_DELETE_RETENTION_DAYS
    from datetime import timedelta
    import core.timeutil as timeutil
    from timing import IST
    cutoff = timeutil.now(IST) - timedelta(days=days)
    is_pg = engine.dialect.name == "postgresql"
    total_purged = 0

    with engine.begin() as conn:
        if is_pg:
            # Delete associated reminder rows first
            conn.execute(
                text("""
                    DELETE FROM reminders 
                    WHERE item_id IN (
                        SELECT id FROM memory_items 
                        WHERE status = 'deleted' AND created_at < :cutoff
                    )
                """),
                {"cutoff": cutoff}
            )
            res = conn.execute(
                text("DELETE FROM memory_items WHERE status = 'deleted' AND created_at < :cutoff"),
                {"cutoff": cutoff}
            )
            total_purged = res.rowcount or 0
        else:
            conn.execute(
                text("""
                    DELETE FROM reminders 
                    WHERE item_id IN (
                        SELECT id FROM memory_items 
                        WHERE status = 'deleted' AND created_at < :cutoff
                    )
                """),
                {"cutoff": cutoff.strftime("%Y-%m-%d %H:%M:%S")}
            )
            res = conn.execute(
                text("DELETE FROM memory_items WHERE status = 'deleted' AND created_at < :cutoff"),
                {"cutoff": cutoff.strftime("%Y-%m-%d %H:%M:%S")}
            )
            total_purged = res.rowcount or 0

    return total_purged


_MEMORY_ITEMS_CAL_ID_INITIALIZED = False

def _init_memory_items_calendar_id_column():
    global _MEMORY_ITEMS_CAL_ID_INITIALIZED
    if _MEMORY_ITEMS_CAL_ID_INITIALIZED:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("ALTER TABLE memory_items ADD COLUMN IF NOT EXISTS google_calendar_event_id VARCHAR(128);"))
            else:
                try:
                    conn.execute(text("ALTER TABLE memory_items ADD COLUMN google_calendar_event_id TEXT;"))
                except Exception:
                    pass
        _MEMORY_ITEMS_CAL_ID_INITIALIZED = True
    except Exception as exc:
        print("_init_memory_items_calendar_id_column error:", exc)


def update_memory_calendar_id(chat_id, item_id: int, cal_event_id: str):
    """Store synced Google Calendar event ID on memory item."""
    _init_memory_items_calendar_id_column()
    chat_id = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE memory_items SET google_calendar_event_id = :cid WHERE id = :id AND user_id IN (SELECT id FROM users WHERE telegram_chat_id = :c)"),
            {"cid": cal_event_id, "id": int(item_id), "c": chat_id}
        )


# =============================================================================
# Collaborative Mentions, Unique Usernames & Cross-Platform Directed Dispatch
# =============================================================================

def resolve_user_id(chat_id_or_uid: int) -> Optional[int]:
    """Resolves primary database users.id preferring telegram_chat_id before id."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT id FROM users WHERE telegram_chat_id = :x OR id = :x ORDER BY CASE WHEN telegram_chat_id = :x THEN 0 ELSE 1 END LIMIT 1"),
            {"x": chat_id_or_uid}
        ).first()
        return row[0] if row else None


def reconcile_frontier_schema() -> List[str]:
    """
    Guardrail #3: Non-destructive, idempotent schema reconciliation for the 8 runtime tables
    so live production Postgres and local SQLite have all required runtime columns and indexes.
    """
    applied: List[str] = []
    try:
        is_pg = engine.dialect.name == "postgresql"
        if is_pg:
            ddl_stmts = [
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS user_id INTEGER",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS subject_entity_id INTEGER",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS metric TEXT",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS value DOUBLE PRECISION",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS unit TEXT",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS measured_at TIMESTAMPTZ",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS context TEXT",
                "ALTER TABLE measurements ADD COLUMN IF NOT EXISTS source_memory_id INTEGER",
                "ALTER TABLE failed_extractions ADD COLUMN IF NOT EXISTS user_id INTEGER",
                "ALTER TABLE failed_extractions ADD COLUMN IF NOT EXISTS error_message TEXT",
                "ALTER TABLE failed_extractions ADD COLUMN IF NOT EXISTS attempts INTEGER DEFAULT 1",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS chat_id BIGINT",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS active_project TEXT",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS current_topic TEXT",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS current_task TEXT",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS last_connector TEXT",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS document_context TEXT",
                "ALTER TABLE working_contexts ADD COLUMN IF NOT EXISTS pending_action JSONB",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_working_contexts_chat_id ON working_contexts(chat_id) WHERE chat_id IS NOT NULL",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS objective TEXT",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS tech_stack TEXT",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS architecture TEXT",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS current_tasks TEXT",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS decisions TEXT",
                "ALTER TABLE projects ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT now()",
                "ALTER TABLE memory_versions ADD COLUMN IF NOT EXISTS user_id INTEGER",
                "ALTER TABLE memory_versions ADD COLUMN IF NOT EXISTS old_content TEXT",
                "ALTER TABLE memory_versions ADD COLUMN IF NOT EXISTS new_content TEXT",
                "ALTER TABLE memory_versions ADD COLUMN IF NOT EXISTS change_reason TEXT",
                "ALTER TABLE memory_versions ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT now()",
                "ALTER TABLE active_contexts ADD COLUMN IF NOT EXISTS chat_id BIGINT",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_active_contexts_chat_id ON active_contexts(chat_id) WHERE chat_id IS NOT NULL",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS name TEXT",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS phone TEXT",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS email TEXT",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS birthday DATE",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS notes TEXT",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS last_interacted_at TIMESTAMPTZ",
                "ALTER TABLE user_relationships ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT now()",
                "ALTER TABLE email_links ADD COLUMN IF NOT EXISTS user_id INTEGER",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_email_links_user_id ON email_links(user_id) WHERE user_id IS NOT NULL",
                """CREATE TABLE IF NOT EXISTS embedding_retry_queue (
                    id SERIAL PRIMARY KEY,
                    memory_id INTEGER NOT NULL,
                    attempts INTEGER DEFAULT 0,
                    last_error TEXT,
                    status TEXT DEFAULT 'pending',
                    next_retry_at TIMESTAMPTZ DEFAULT now(),
                    created_at TIMESTAMPTZ DEFAULT now(),
                    updated_at TIMESTAMPTZ DEFAULT now()
                )""",
                "ALTER TABLE embedding_retry_queue ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'pending'",
                "ALTER TABLE embedding_retry_queue ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ DEFAULT now()",
                "ALTER TABLE embedding_retry_queue ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT now()",
            ]
            # Execute each DDL in its own independent transaction so a single constraint/index failure
            # in PostgreSQL never triggers InFailedSqlTransaction for subsequent migrations.
            for stmt in ddl_stmts:
                try:
                    with engine.begin() as conn:
                        conn.execute(text(stmt))
                    applied.append(stmt.split(" ADD COLUMN IF NOT EXISTS ")[-1] if "ADD COLUMN" in stmt else stmt.strip().splitlines()[0][:64])
                except Exception as stmt_exc:
                    logger.warning(f"reconcile_frontier_schema stmt skipped: {stmt.strip().splitlines()[0][:64]} -> {stmt_exc}")
            for relax in (
                "ALTER TABLE measurements ALTER COLUMN metric_name DROP NOT NULL",
                "ALTER TABLE measurements ALTER COLUMN metric_value DROP NOT NULL",
                "ALTER TABLE failed_extractions ALTER COLUMN error_message DROP NOT NULL",
                "ALTER TABLE working_contexts ALTER COLUMN user_id DROP NOT NULL",
                "ALTER TABLE working_contexts ALTER COLUMN content DROP NOT NULL",
                "ALTER TABLE memory_versions ALTER COLUMN previous_content DROP NOT NULL",
                "ALTER TABLE active_contexts ALTER COLUMN user_id DROP NOT NULL",
                "ALTER TABLE user_relationships ALTER COLUMN person_name DROP NOT NULL",
                "ALTER TABLE email_links ALTER COLUMN chat_id DROP NOT NULL",
            ):
                try:
                    with engine.begin() as conn:
                        conn.execute(text(relax))
                except Exception:
                    pass
    except Exception as exc:
        logger.warning(f"reconcile_frontier_schema notice: {exc}")
    return applied


_MENTIONS_TABLES_INITIALIZED = False

def _init_mentions_and_dispatches_tables():
    global _MENTIONS_TABLES_INITIALIZED
    if _MENTIONS_TABLES_INITIALIZED:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_number VARCHAR(32);
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_config JSONB;
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version INTEGER DEFAULT 1;
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_lower ON users (LOWER(username)) WHERE username IS NOT NULL AND username != '';

                    CREATE TABLE IF NOT EXISTS directed_dispatches (
                        id SERIAL PRIMARY KEY,
                        sender_id INTEGER,
                        sender_chat_id BIGINT,
                        sender_name TEXT,
                        recipient_user_id INTEGER,
                        recipient_chat_id BIGINT,
                        recipient_handle TEXT,
                        target_channel VARCHAR(32),
                        raw_prompt TEXT,
                        private_message TEXT,
                        attachments JSONB DEFAULT '[]'::jsonb,
                        status VARCHAR(32) DEFAULT 'pending',
                        delivered_at TIMESTAMPTZ,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_directed_dispatches_recip ON directed_dispatches (recipient_user_id, status);
                    CREATE INDEX IF NOT EXISTS idx_directed_dispatches_chat ON directed_dispatches (recipient_chat_id, status);

                    CREATE TABLE IF NOT EXISTS in_app_notifications (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER,
                        sender_name TEXT,
                        title TEXT,
                        body TEXT,
                        data JSONB DEFAULT '{}'::jsonb,
                        attachments JSONB DEFAULT '[]'::jsonb,
                        is_read BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_notifications_user_read ON in_app_notifications (user_id, is_read);
                """))
            else:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN phone_number TEXT;"))
                except Exception:
                    pass
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN avatar_config TEXT;"))
                except Exception:
                    pass
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN session_version INTEGER DEFAULT 1;"))
                except Exception:
                    pass
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS directed_dispatches (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        sender_id INTEGER,
                        sender_chat_id INTEGER,
                        sender_name TEXT,
                        recipient_user_id INTEGER,
                        recipient_chat_id INTEGER,
                        recipient_handle TEXT,
                        target_channel TEXT,
                        raw_prompt TEXT,
                        private_message TEXT,
                        attachments TEXT DEFAULT '[]',
                        status TEXT DEFAULT 'pending',
                        delivered_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS in_app_notifications (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER,
                        sender_name TEXT,
                        title TEXT,
                        body TEXT,
                        data TEXT DEFAULT '{}',
                        attachments TEXT DEFAULT '[]',
                        is_read INTEGER DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """))
        _MENTIONS_TABLES_INITIALIZED = True
    except Exception as exc:
        print("_init_mentions_and_dispatches_tables error:", exc)


RESERVED_USERNAMES = frozenset({
    "admin", "administrator", "root", "system", "support", "help",
    "bot", "saptic", "peculiar", "official", "api", "guest", "anonymous"
})


def check_username_available(username: str, exclude_chat_id: Optional[int] = None) -> tuple[bool, str]:
    """Checks if a username is valid and globally available (case-insensitive)."""
    _init_mentions_and_dispatches_tables()
    u = (username or "").strip().lower()
    if not u or len(u) < 3 or len(u) > 30:
        return False, "Username must be between 3 and 30 characters."
    import re
    if not re.match(r"^[a-zA-Z0-9_]+$", u):
        return False, "Username can only contain letters, numbers, and underscores."
    if u in RESERVED_USERNAMES:
        return False, f"Username '{u}' is reserved and cannot be claimed."

    ex_cid = canonical_chat_id(exclude_chat_id) if exclude_chat_id else None
    with engine.connect() as conn:
        if ex_cid is not None:
            row = conn.execute(
                text("SELECT id FROM users WHERE LOWER(username) = :u AND telegram_chat_id != :ex"),
                {"u": u, "ex": ex_cid}
            ).first()
        else:
            row = conn.execute(
                text("SELECT id FROM users WHERE LOWER(username) = :u"),
                {"u": u}
            ).first()
        if row:
            return False, "Username already taken. Please choose another username."
    return True, "Username is available."


def claim_username(chat_id: int, username: str) -> tuple[bool, str]:
    """Idempotently assigns a unique username to user."""
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    available, msg = check_username_available(username, exclude_chat_id=cid)
    if not available:
        return False, msg

    clean_u = username.strip().lower()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET username = :u WHERE telegram_chat_id = :c"),
            {"u": clean_u, "c": cid}
        )
    return True, f"Username '@{clean_u}' successfully claimed."


def set_user_phone_number(chat_id: int, phone_number: str) -> tuple[bool, str]:
    """
    Links or updates a user's verified phone number in the SapticAI network.
    Enforces Strict 1:1 Identity Mapping (One phone number can only belong to one active account at a time).
    Detects collisions and supports replacing/updating the caller's existing number.
    """
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    import re
    clean_p = re.sub(r"[^\d+]", "", (phone_number or "").strip())
    digits = re.sub(r"\D", "", clean_p)
    if not digits or len(digits) < 10:
        return False, "Invalid phone number. Must contain at least 10 digits."

    canonical_10 = digits[-10:]

    with engine.begin() as conn:
        # 1. Collision Check: Is this phone number already linked to ANOTHER user?
        existing_other = conn.execute(
            text("SELECT id, telegram_chat_id FROM users WHERE phone_number LIKE :p AND telegram_chat_id != :c"),
            {"p": f"%{canonical_10}%", "c": cid}
        ).first()

        if existing_other:
            return False, f"Phone number {clean_p} is already linked to another SapticAI account. Please unlink it from that account first."

        # 2. Check caller's current phone number
        current_row = conn.execute(
            text("SELECT phone_number FROM users WHERE telegram_chat_id = :c"),
            {"c": cid}
        ).first()
        old_p = current_row[0] if current_row else None

        final_phone = clean_p if clean_p.startswith("+") else (f"+91{clean_p}" if len(digits) == 10 else f"+{digits}")

        conn.execute(
            text("UPDATE users SET phone_number = :p WHERE telegram_chat_id = :c"),
            {"p": final_phone, "c": cid}
        )

    if old_p and re.sub(r"\D", "", old_p)[-10:] != canonical_10:
        return True, f"Your linked phone number has been updated from {old_p} to {final_phone}."
    return True, f"Phone number {final_phone} has been successfully linked to your SapticAI account."


def unlink_user_phone_number(chat_id: int) -> tuple[bool, str]:
    """
    Unlinks and clears the caller's phone number from their SapticAI account.
    """
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)

    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT phone_number FROM users WHERE telegram_chat_id = :c"),
            {"c": cid}
        ).first()
        if not row or not row[0]:
            return False, "No phone number is currently linked to your SapticAI account."
        old_p = row[0]
        conn.execute(
            text("UPDATE users SET phone_number = NULL WHERE telegram_chat_id = :c"),
            {"c": cid}
        )
    return True, f"Phone number {old_p} has been successfully unlinked from your account."




_FEEDBACK_TABLE_INITIALIZED = False


def save_user_feedback(chat_id: int, category: str, rating: int, message: str, platform: str = "mobile") -> dict:
    """Persists user feedback cleanly to PostgreSQL/SQLite user_feedback table."""
    global _FEEDBACK_TABLE_INITIALIZED
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    if not _FEEDBACK_TABLE_INITIALIZED:
        try:
            is_pg = engine.dialect.name == "postgresql"
            with engine.begin() as conn:
                if is_pg:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS user_feedback (
                            id SERIAL PRIMARY KEY,
                            chat_id BIGINT NOT NULL,
                            category VARCHAR(64) DEFAULT 'general',
                            rating INTEGER DEFAULT 5,
                            message TEXT NOT NULL,
                            platform VARCHAR(32) DEFAULT 'mobile',
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        )
                    """))
                else:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS user_feedback (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            chat_id INTEGER NOT NULL,
                            category TEXT DEFAULT 'general',
                            rating INTEGER DEFAULT 5,
                            message TEXT NOT NULL,
                            platform TEXT DEFAULT 'mobile',
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """))
            _FEEDBACK_TABLE_INITIALIZED = True
        except Exception as exc:
            print("user_feedback table init error:", exc)
    clean_msg = str(message or "").strip()[:2000]
    clean_cat = str(category or "general").strip().lower()[:64]
    clean_plat = str(platform or "mobile").strip().lower()[:32]
    clean_rating = max(1, min(5, int(rating or 5)))
    fb_id = None
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            fb_id = conn.execute(
                text("INSERT INTO user_feedback (chat_id, category, rating, message, platform) VALUES (:c, :cat, :r, :m, :p) RETURNING id"),
                {"c": cid, "cat": clean_cat, "r": clean_rating, "m": clean_msg, "p": clean_plat}
            ).scalar()
        else:
            res = conn.execute(
                text("INSERT INTO user_feedback (chat_id, category, rating, message, platform) VALUES (:c, :cat, :r, :m, :p)"),
                {"c": cid, "cat": clean_cat, "r": clean_rating, "m": clean_msg, "p": clean_plat}
            )
            fb_id = getattr(res, "lastrowid", None)
    return {"id": fb_id, "status": "received", "rating": clean_rating, "category": clean_cat}


def update_avatar_config(chat_id: int, avatar_config: dict) -> dict:
    """Merges and saves user's 3D/Reddit-style avatar styling configuration."""
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    import json
    existing = {}
    with engine.connect() as conn:
        row = conn.execute(text("SELECT avatar_config FROM users WHERE telegram_chat_id = :c"), {"c": cid}).first()
        if row and row[0]:
            try:
                existing = json.loads(row[0]) if isinstance(row[0], str) else dict(row[0])
            except Exception:
                existing = {}
    updates = avatar_config if isinstance(avatar_config, dict) else {}
    merged = {**existing, **{k: v for k, v in updates.items() if v is not None}}
    cfg_data = json.dumps(merged)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET avatar_config = :cfg WHERE telegram_chat_id = :c"),
            {"cfg": cfg_data, "c": cid}
        )
    try:
        bump_user_sync_version(cid, source="avatar_update")
    except Exception:
        pass
    return merged


def ensure_default_username(chat_id: int, first_name: str = "") -> str:
    """Assigns a deterministic unique handle if user doesn't have one yet (e.g. neerav_4821)."""
    import re, hashlib
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    base = re.sub(r"[^a-z0-9_]", "", (first_name or "saptic").strip().lower())[:12] or "saptic"
    if len(base) < 3:
        base = "saptic"
    tag = str(int(hashlib.md5(str(cid).encode("utf-8")).hexdigest()[:6], 16) % 9000 + 1000)
    candidate = f"{base}_{tag}"
    avail, _ = check_username_available(candidate, exclude_chat_id=cid)
    if not avail:
        candidate = f"saptic_{abs(cid) % 100000}_{tag[:2]}"
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET username = :u WHERE telegram_chat_id = :c AND (username IS NULL OR username = '')"),
            {"u": candidate, "c": cid}
        )
    return candidate


def get_user_profile(chat_id: int) -> dict:
    """Returns profile with unique public ID, username, phone, and avatar configuration."""
    _init_mentions_and_dispatches_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    import json
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, telegram_chat_id, username, first_name, phone_number, avatar_config, language, persona FROM users WHERE telegram_chat_id = :c"),
            {"c": cid}
        ).mappings().first()
        if not row:
            return {"chat_id": cid, "public_uid": f"SAPTIC-{abs(cid) % 10000:04d}", "username": None, "avatar_config": {}}
        av_cfg = row["avatar_config"]
        if isinstance(av_cfg, str):
            try:
                av_cfg = json.loads(av_cfg)
            except Exception:
                av_cfg = {}
        uname = row["username"]
        if not uname:
            try:
                uname = ensure_default_username(cid, row["first_name"] or "")
            except Exception:
                uname = f"saptic_{abs(cid) % 10000:04d}"
        pub_uid = f"SAPTIC-{int(row['id']):04d}"
        return {
            "id": row["id"],
            "public_uid": pub_uid,
            "chat_id": row["telegram_chat_id"],
            "username": uname,
            "first_name": row["first_name"] or "",
            "phone_number": row["phone_number"] or "",
            "avatar_config": av_cfg or {},
            "reply_language": normalize_language_code(row["language"] or "hinglish"),
            "tone": row["persona"] or "concise",
        }


def create_in_app_notification(user_id: int, sender_name: str, title: str, body: str, attachments: Optional[list] = None) -> int:
    """Records an unread in-app notification for user."""
    _init_mentions_and_dispatches_tables()
    import json
    att_data = json.dumps(attachments or [])
    with engine.begin() as conn:
        res = conn.execute(
            text("""
                INSERT INTO in_app_notifications (user_id, sender_name, title, body, attachments, is_read)
                VALUES (:u, :s, :t, :b, :att, FALSE)
                RETURNING id
            """),
            {"u": user_id, "s": sender_name, "t": title, "b": body, "att": att_data}
        )
        return res.scalar()


def get_in_app_notifications(user_id_or_chat_id: int, limit: int = 50, unread_only: bool = False) -> list[dict]:
    """Retrieves notifications for user inbox."""
    _init_mentions_and_dispatches_tables()
    import json
    with engine.connect() as conn:
        # Determine user_id
        uid_row = conn.execute(
            text("SELECT id FROM users WHERE id = :x OR telegram_chat_id = :x"),
            {"x": user_id_or_chat_id}
        ).first()
        if not uid_row:
            return []
        uid = uid_row[0]

        cond = "AND (is_read IS NOT TRUE OR is_read = 0)" if unread_only else ""
        rows = conn.execute(
            text(f"""
                SELECT id, sender_name, title, body, attachments, is_read, created_at
                FROM in_app_notifications
                WHERE user_id = :u {cond}
                ORDER BY id DESC LIMIT :lim
            """),
            {"u": uid, "lim": limit}
        ).fetchall()
        result = []
        for r in rows:
            atts = r[4]
            if isinstance(atts, str):
                try:
                    atts = json.loads(atts)
                except Exception:
                    atts = []
            result.append({
                "id": r[0],
                "sender_name": r[1] or "SapticAI",
                "title": r[2],
                "body": r[3],
                "attachments": atts or [],
                "is_read": bool(r[5]),
                "created_at": r[6].isoformat() if hasattr(r[6], "isoformat") else str(r[6])
            })
        return result


def mark_notification_read(notification_id: int, user_id_or_chat_id: int) -> bool:
    """Marks an in-app notification as read."""
    _init_mentions_and_dispatches_tables()
    with engine.begin() as conn:
        uid_row = conn.execute(
            text("SELECT id FROM users WHERE id = :x OR telegram_chat_id = :x"),
            {"x": user_id_or_chat_id}
        ).first()
        if not uid_row:
            return False
        uid = uid_row[0]
        res = conn.execute(
            text("UPDATE in_app_notifications SET is_read = TRUE WHERE id = :nid AND user_id = :u"),
            {"nid": notification_id, "u": uid}
        )
        return res.rowcount > 0


def record_directed_dispatch(
    sender_chat_id: int,
    sender_name: str,
    recipient_handle: str,
    private_message: str,
    target_channel: str,
    recipient_user_id: Optional[int] = None,
    recipient_chat_id: Optional[int] = None,
    attachments: Optional[list] = None,
    raw_prompt: Optional[str] = None
) -> int:
    """Persists an isolated outbox dispatch packet."""
    _init_mentions_and_dispatches_tables()
    import json
    cid = canonical_chat_id(sender_chat_id)
    att_data = json.dumps(attachments or [])
    with engine.begin() as conn:
        uid_row = conn.execute(text("SELECT id FROM users WHERE telegram_chat_id = :c"), {"c": cid}).first()
        s_uid = uid_row[0] if uid_row else None
        res = conn.execute(
            text("""
                INSERT INTO directed_dispatches (
                    sender_id, sender_chat_id, sender_name,
                    recipient_user_id, recipient_chat_id, recipient_handle,
                    target_channel, raw_prompt, private_message, attachments, status
                ) VALUES (
                    :sid, :scid, :sname,
                    :ruid, :rcid, :rhandle,
                    :channel, :raw, :msg, :att, 'pending'
                ) RETURNING id
            """),
            {
                "sid": s_uid,
                "scid": cid,
                "sname": sender_name,
                "ruid": recipient_user_id,
                "rcid": recipient_chat_id,
                "rhandle": recipient_handle,
                "channel": target_channel,
                "raw": raw_prompt or "",
                "msg": private_message,
                "att": att_data
            }
        )
        return res.scalar()


def mark_dispatch_delivered(dispatch_id: int):
    """Marks outbox dispatch packet as delivered."""
    _init_mentions_and_dispatches_tables()
    from datetime import datetime
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
    now = datetime.now(IST)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE directed_dispatches SET status = 'delivered', delivered_at = :now WHERE id = :id"),
            {"id": dispatch_id, "now": now}
        )


# ==========================================
# UPI PAYMENT & DYNAMIC INVOICE LEDGER (NPCI)
# ==========================================

_PAYMENT_TABLES_INITIALIZED = False

def _init_payment_tables():
    global _PAYMENT_TABLES_INITIALIZED
    if _PAYMENT_TABLES_INITIALIZED:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS upi_id VARCHAR(128);
                    CREATE TABLE IF NOT EXISTS payment_requests (
                        id SERIAL PRIMARY KEY,
                        ref_id VARCHAR(64) UNIQUE NOT NULL,
                        creator_chat_id BIGINT NOT NULL,
                        payer_handle VARCHAR(64),
                        payer_chat_id BIGINT,
                        upi_id VARCHAR(128) NOT NULL,
                        payee_name VARCHAR(128) NOT NULL,
                        amount NUMERIC(12, 2) NOT NULL,
                        currency VARCHAR(10) DEFAULT 'INR',
                        note TEXT,
                        status VARCHAR(32) DEFAULT 'pending',
                        receipt_proof TEXT,
                        qr_file_path TEXT,
                        due_date VARCHAR(32),
                        due_time VARCHAR(32),
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        completed_at TIMESTAMPTZ
                    );
                    ALTER TABLE payment_requests ADD COLUMN IF NOT EXISTS due_date VARCHAR(32);
                    ALTER TABLE payment_requests ADD COLUMN IF NOT EXISTS due_time VARCHAR(32);
                    CREATE INDEX IF NOT EXISTS idx_payment_requests_ref ON payment_requests (ref_id);
                    CREATE INDEX IF NOT EXISTS idx_payment_requests_creator ON payment_requests (creator_chat_id, status);
                    CREATE INDEX IF NOT EXISTS idx_payment_requests_payer ON payment_requests (payer_chat_id, status);
                """))
            else:
                try:
                    conn.execute(text("ALTER TABLE users ADD COLUMN upi_id TEXT;"))
                except Exception:
                    pass
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS payment_requests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ref_id TEXT UNIQUE NOT NULL,
                        creator_chat_id INTEGER NOT NULL,
                        payer_handle TEXT,
                        payer_chat_id INTEGER,
                        upi_id TEXT NOT NULL,
                        payee_name TEXT NOT NULL,
                        amount REAL NOT NULL,
                        currency TEXT DEFAULT 'INR',
                        note TEXT,
                        status TEXT DEFAULT 'pending',
                        receipt_proof TEXT,
                        qr_file_path TEXT,
                        due_date TEXT,
                        due_time TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        completed_at TIMESTAMP
                    );
                """))
                try:
                    conn.execute(text("ALTER TABLE payment_requests ADD COLUMN due_date TEXT;"))
                except Exception:
                    pass
                try:
                    conn.execute(text("ALTER TABLE payment_requests ADD COLUMN due_time TEXT;"))
                except Exception:
                    pass
                try:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_payment_requests_ref ON payment_requests (ref_id);"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_payment_requests_creator ON payment_requests (creator_chat_id, status);"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_payment_requests_payer ON payment_requests (payer_chat_id, status);"))
                except Exception:
                    pass
        _PAYMENT_TABLES_INITIALIZED = True
    except Exception as exc:
        print("_init_payment_tables error:", exc)


def set_user_upi_id(chat_id: int, upi_id: str) -> tuple[bool, str]:
    """Validates and updates user's default receiving UPI ID."""
    _init_payment_tables()
    cid = canonical_chat_id(chat_id)
    ensure_user(cid)
    u_id = (upi_id or "").strip()
    import re
    if not re.match(r"^[\w.\-_]{2,100}@[a-zA-Z]{2,64}$", u_id):
        return False, "Invalid UPI ID format. Expected format: username@bank (e.g. nirav@okhdfcbank or 9461089998@ybl)."

    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET upi_id = :u WHERE telegram_chat_id = :c"),
            {"u": u_id, "c": cid}
        )
    return True, f"Your receiving UPI ID has been set to **{u_id}**."


def get_user_upi_id(chat_id: int) -> Optional[str]:
    """Retrieves user's default receiving UPI ID."""
    _init_payment_tables()
    cid = canonical_chat_id(chat_id)
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT upi_id FROM users WHERE telegram_chat_id = :c"),
            {"c": cid}
        ).first()
        if row and row[0]:
            return row[0].strip()
    return None


def create_payment_request(
    ref_id: str,
    creator_chat_id: int,
    upi_id: str,
    payee_name: str,
    amount: float,
    note: str,
    payer_handle: Optional[str] = None,
    payer_chat_id: Optional[int] = None,
    qr_file_path: Optional[str] = None,
    status: str = "pending",
    due_date: Optional[str] = None,
    due_time: Optional[str] = None
) -> str:
    """Inserts a new payment request invoice."""
    _init_payment_tables()
    cid = canonical_chat_id(creator_chat_id)
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO payment_requests (
                    ref_id, creator_chat_id, payer_handle, payer_chat_id,
                    upi_id, payee_name, amount, note, status, qr_file_path,
                    due_date, due_time
                ) VALUES (
                    :ref, :c_cid, :p_h, :p_cid,
                    :upi, :p_name, :amt, :nt, :st, :qr,
                    :d_d, :d_t
                )
            """),
            {
                "ref": ref_id,
                "c_cid": cid,
                "p_h": payer_handle,
                "p_cid": payer_chat_id,
                "upi": upi_id,
                "p_name": payee_name,
                "amt": amount,
                "nt": note,
                "st": status,
                "qr": qr_file_path,
                "d_d": due_date,
                "d_t": due_time
            }
        )
    return ref_id


def get_payment_request(ref_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves a payment request by unique reference ID."""
    _init_payment_tables()
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                SELECT id, ref_id, creator_chat_id, payer_handle, payer_chat_id,
                       upi_id, payee_name, amount, currency, note, status,
                       receipt_proof, qr_file_path, due_date, due_time, created_at, completed_at
                FROM payment_requests WHERE ref_id = :r
            """),
            {"r": ref_id}
        ).mappings().first()
        if row:
            return dict(row)
    return None


def get_latest_pending_payment_request(
    creator_chat_id: Optional[int] = None,
    payer_handle: Optional[str] = None,
    payer_chat_id: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """Finds the most recent pending payment request matching participants."""
    _init_payment_tables()
    conditions = ["status = 'pending'"]
    params = {}
    if creator_chat_id:
        conditions.append("(creator_chat_id = :c_cid OR payer_chat_id = :c_cid)")
        params["c_cid"] = canonical_chat_id(creator_chat_id)
    if payer_handle:
        clean_h = payer_handle.lstrip("@").strip().lower()
        conditions.append("(LOWER(payer_handle) LIKE :ph OR payer_handle LIKE :ph_raw)")
        params["ph"] = f"%{clean_h}%"
        params["ph_raw"] = f"%{clean_h}%"
    if payer_chat_id:
        conditions.append("payer_chat_id = :p_cid")
        params["p_cid"] = payer_chat_id

    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT id, ref_id, creator_chat_id, payer_handle, payer_chat_id,
               upi_id, payee_name, amount, currency, note, status,
               receipt_proof, qr_file_path, created_at, completed_at
        FROM payment_requests
        WHERE {where_clause}
        ORDER BY id DESC LIMIT 1
    """
    with engine.connect() as conn:
        row = conn.execute(text(sql), params).mappings().first()
        if row:
            return dict(row)
    return None


def complete_payment_request(
    ref_id: str,
    receipt_proof: Optional[str] = None
) -> tuple[bool, Optional[Dict[str, Any]]]:
    """Atomically marks payment request as completed."""
    _init_payment_tables()
    from datetime import datetime
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
    now = datetime.now(IST)
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT id, status FROM payment_requests WHERE ref_id = :r"),
            {"r": ref_id}
        ).first()
        if not row:
            return False, None
        if row[1] == "completed":
            full = get_payment_request(ref_id)
            return True, full

        conn.execute(
            text("""
                UPDATE payment_requests
                SET status = 'completed', completed_at = :now, receipt_proof = COALESCE(:proof, receipt_proof)
                WHERE ref_id = :r
            """),
            {"r": ref_id, "now": now, "proof": receipt_proof}
        )
    return True, get_payment_request(ref_id)


def list_payment_requests(
    chat_id: int,
    status: Optional[str] = None,
    limit: int = 20
) -> List[Dict[str, Any]]:
    """Lists payment requests where user is creator or payer."""
    _init_payment_tables()
    cid = canonical_chat_id(chat_id)
    conditions = ["(creator_chat_id = :cid OR payer_chat_id = :cid)"]
    params = {"cid": cid, "limit": limit}
    if status:
        conditions.append("status = :st")
        params["st"] = status

    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT id, ref_id, creator_chat_id, payer_handle, payer_chat_id,
               upi_id, payee_name, amount, currency, note, status,
               receipt_proof, created_at, completed_at
        FROM payment_requests
        WHERE {where_clause}
        ORDER BY id DESC LIMIT :limit
    """
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params).mappings().all()
        return [dict(r) for r in rows]











# -------------------------------------------------------------
# 18. Smart Expense Tracking & Travel Booking Tables
# -------------------------------------------------------------

_EXPENSES_AND_TRAVEL_INIT = False

def _init_expenses_and_travel_tables():
    global _EXPENSES_AND_TRAVEL_INIT
    if _EXPENSES_AND_TRAVEL_INIT:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_expenses (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        amount NUMERIC(12, 2) NOT NULL,
                        currency VARCHAR(10) DEFAULT 'INR',
                        merchant VARCHAR(255),
                        category VARCHAR(100) DEFAULT 'General',
                        expense_date VARCHAR(32) NOT NULL,
                        payment_method VARCHAR(50) DEFAULT 'UPI',
                        notes TEXT,
                        receipt_file_id TEXT,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_expenses_chat ON user_expenses (chat_id, expense_date)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_expenses_category ON user_expenses (chat_id, category)"))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_travel_bookings (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        travel_type VARCHAR(32) NOT NULL,
                        identifier VARCHAR(64) NOT NULL,
                        service_name VARCHAR(255),
                        origin VARCHAR(128),
                        destination VARCHAR(128),
                        departure_datetime VARCHAR(64),
                        arrival_datetime VARCHAR(64),
                        seat_info VARCHAR(128),
                        status VARCHAR(64) DEFAULT 'Confirmed',
                        calendar_event_id VARCHAR(128),
                        reminder_id INTEGER,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_travel_bookings_ident ON user_travel_bookings (chat_id, identifier)"))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_expenses (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        amount REAL NOT NULL,
                        currency TEXT DEFAULT 'INR',
                        merchant TEXT,
                        category TEXT DEFAULT 'General',
                        expense_date TEXT NOT NULL,
                        payment_method TEXT DEFAULT 'UPI',
                        notes TEXT,
                        receipt_file_id TEXT,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP
                    )
                """))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_expenses_chat ON user_expenses (chat_id, expense_date)"))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_travel_bookings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        travel_type TEXT NOT NULL,
                        identifier TEXT NOT NULL,
                        service_name TEXT,
                        origin TEXT,
                        destination TEXT,
                        departure_datetime TEXT,
                        arrival_datetime TEXT,
                        seat_info TEXT,
                        status TEXT DEFAULT 'Confirmed',
                        calendar_event_id TEXT,
                        reminder_id INTEGER,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP
                    )
                """))
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_travel_bookings_ident ON user_travel_bookings (chat_id, identifier)"))
        _EXPENSES_AND_TRAVEL_INIT = True
    except Exception as exc:
        print("[db] _init_expenses_and_travel_tables error:", exc)


def save_user_expense(
    chat_id: int,
    amount: float,
    merchant: Optional[str] = None,
    category: Optional[str] = None,
    expense_date: Optional[str] = None,
    payment_method: str = "UPI",
    notes: Optional[str] = None,
    receipt_file_id: Optional[str] = None
) -> int:
    """Inserts a new expense entry for a user."""
    _init_expenses_and_travel_tables()
    cid = canonical_chat_id(chat_id)
    if not expense_date:
        import core.timeutil as _tu
        from timing import IST
        expense_date = _tu.now(IST).strftime("%Y-%m-%d")

    clean_category = (category or "General").strip().title()
    clean_merchant = (merchant or "Unknown").strip()

    with engine.begin() as conn:
        res = conn.execute(
            text("""
                INSERT INTO user_expenses (
                    chat_id, amount, currency, merchant, category,
                    expense_date, payment_method, notes, receipt_file_id
                ) VALUES (
                    :cid, :amt, 'INR', :merch, :cat,
                    :dt, :pm, :nt, :rf
                )
            """),
            {
                "cid": cid,
                "amt": float(amount),
                "merch": clean_merchant,
                "cat": clean_category,
                "dt": expense_date,
                "pm": payment_method or "UPI",
                "nt": notes or "",
                "rf": receipt_file_id or ""
            }
        )
        return getattr(res, "lastrowid", 1) or 1


def list_user_expenses(
    chat_id: int,
    category: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 100
) -> List[Dict[str, Any]]:
    """Fetches user expenses with optional category and date range filters."""
    _init_expenses_and_travel_tables()
    cid = canonical_chat_id(chat_id)
    conditions = ["chat_id = :cid"]
    params = {"cid": cid, "limit": limit}

    if category and category.lower() not in ("all", "any"):
        conditions.append("LOWER(category) = :cat")
        params["cat"] = category.lower().strip()

    if start_date:
        conditions.append("expense_date >= :s_dt")
        params["s_dt"] = start_date

    if end_date:
        conditions.append("expense_date <= :e_dt")
        params["e_dt"] = end_date

    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT id, chat_id, amount, currency, merchant, category,
               expense_date, payment_method, notes, receipt_file_id, created_at
        FROM user_expenses
        WHERE {where_clause}
        ORDER BY expense_date DESC, id DESC LIMIT :limit
    """
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params).mappings().all()
        return [dict(r) for r in rows]


def get_user_expense_summary(
    chat_id: int,
    category: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
) -> Dict[str, Any]:
    """Calculates total spend, category breakdown, and count."""
    expenses = list_user_expenses(chat_id, category=category, start_date=start_date, end_date=end_date, limit=1000)
    total_amount = sum(float(e.get("amount") or 0.0) for e in expenses)
    by_category: Dict[str, float] = {}
    for e in expenses:
        cat = e.get("category") or "Other"
        by_category[cat] = by_category.get(cat, 0.0) + float(e.get("amount") or 0.0)

    top_merchant = None
    if expenses:
        merchant_counts: Dict[str, int] = {}
        for e in expenses:
            m = e.get("merchant") or "Unknown"
            merchant_counts[m] = merchant_counts.get(m, 0) + 1
        top_merchant = max(merchant_counts.items(), key=lambda x: x[1])[0]

    return {
        "count": len(expenses),
        "total_amount": round(total_amount, 2),
        "currency": "INR",
        "by_category": {k: round(v, 2) for k, v in sorted(by_category.items(), key=lambda x: x[1], reverse=True)},
        "top_merchant": top_merchant,
        "expenses": expenses[:20]
    }


def save_user_travel_booking(
    chat_id: int,
    travel_type: str,
    identifier: str,
    service_name: str,
    origin: str,
    destination: str,
    departure_datetime: str,
    arrival_datetime: Optional[str] = None,
    seat_info: Optional[str] = None,
    status: str = "Confirmed",
    calendar_event_id: Optional[str] = None,
    reminder_id: Optional[int] = None
) -> int:
    """Saves or updates a travel journey booking (Train PNR or Flight)."""
    _init_expenses_and_travel_tables()
    cid = canonical_chat_id(chat_id)
    with engine.begin() as conn:
        res = conn.execute(
            text("""
                INSERT INTO user_travel_bookings (
                    chat_id, travel_type, identifier, service_name,
                    origin, destination, departure_datetime, arrival_datetime,
                    seat_info, status, calendar_event_id, reminder_id
                ) VALUES (
                    :cid, :tt, :ident, :sn,
                    :org, :dst, :dep, :arr,
                    :seat, :st, :cal_id, :rem_id
                )
            """),
            {
                "cid": cid,
                "tt": travel_type.lower(),
                "ident": identifier.strip(),
                "sn": service_name or "",
                "org": origin or "",
                "dst": destination or "",
                "dep": departure_datetime or "",
                "arr": arrival_datetime or "",
                "seat": seat_info or "",
                "st": status or "Confirmed",
                "cal_id": calendar_event_id or "",
                "rem_id": reminder_id
            }
        )
        return getattr(res, "lastrowid", 1) or 1


def get_user_travel_bookings(
    chat_id: int,
    identifier: Optional[str] = None,
    limit: int = 20
) -> List[Dict[str, Any]]:
    """Retrieves saved travel bookings for user."""
    _init_expenses_and_travel_tables()
    cid = canonical_chat_id(chat_id)
    conditions = ["chat_id = :cid"]
    params = {"cid": cid, "limit": limit}
    if identifier:
        conditions.append("identifier = :ident")
        params["ident"] = identifier.strip()

    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT id, chat_id, travel_type, identifier, service_name,
               origin, destination, departure_datetime, arrival_datetime,
               seat_info, status, calendar_event_id, reminder_id, created_at
        FROM user_travel_bookings
        WHERE {where_clause}
        ORDER BY id DESC LIMIT :limit
    """
    with engine.connect() as conn:
        rows = conn.execute(text(sql), params).mappings().all()
        return [dict(r) for r in rows]


# ===========================================================================
# Instant Cross-Surface Sync Version Tracker & Security Vault (8-Digit Code)
# ===========================================================================

_SYNC_STATE_TABLE_READY = False
_SECURITY_VAULT_TABLE_READY = False
_SYNC_VERSION_MEMORY = BoundedTTLCache("db.sync_version", maxsize=1024)
_SECURITY_CODE_MEMORY = BoundedTTLCache("db.security_code", maxsize=512, ttl=900)


def _init_user_sync_state_table():
    global _SYNC_STATE_TABLE_READY
    if _SYNC_STATE_TABLE_READY:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_sync_state (
                        chat_id BIGINT PRIMARY KEY,
                        version BIGINT NOT NULL DEFAULT 1,
                        last_source TEXT DEFAULT 'init',
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    )
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_sync_state (
                        chat_id INTEGER PRIMARY KEY,
                        version INTEGER NOT NULL DEFAULT 1,
                        last_source TEXT DEFAULT 'init',
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """))
        _SYNC_STATE_TABLE_READY = True
    except Exception as exc:
        logger.warning(f"_init_user_sync_state_table error: {exc}")


_SYNC_PERSIST_EXECUTOR = None

def bump_user_sync_version(chat_id: int, source: str = "system") -> int:
    """Atomically increments per-user sync version with bounded worker persistence & 100ms coalesce."""
    import time as _pytime
    from concurrent.futures import ThreadPoolExecutor as _TPE
    global _SYNC_PERSIST_EXECUTOR
    cid = canonical_chat_id(chat_id)
    now_ms = int(_pytime.time() * 1000)
    prev_entry = _SYNC_VERSION_MEMORY.get(cid) or {}
    prev = int(prev_entry.get("version") or 0)
    prev_ts = int(prev_entry.get("ts") or 0)
    next_ver = max(prev + 1, now_ms)
    _SYNC_VERSION_MEMORY[cid] = {"version": next_ver, "last_source": source, "ts": now_ms}

    if source != "init" and prev_ts and (now_ms - prev_ts) < 100:
        return next_ver

    def _persist_sync():
        try:
            _init_user_sync_state_table()
            with engine.begin() as conn:
                conn.execute(
                    text("""
                        INSERT INTO user_sync_state (chat_id, version, last_source, updated_at)
                        VALUES (:cid, :ver, :src, CURRENT_TIMESTAMP)
                        ON CONFLICT (chat_id) DO UPDATE
                        SET version = CASE
                            WHEN user_sync_state.version >= EXCLUDED.version THEN user_sync_state.version + 1
                            ELSE EXCLUDED.version
                        END,
                        last_source = EXCLUDED.last_source,
                        updated_at = CURRENT_TIMESTAMP
                    """),
                    {"cid": cid, "ver": next_ver, "src": str(source)[:64]}
                )
        except Exception as exc:
            logger.debug(f"bump_user_sync_version fallback for {cid}: {exc}")

    if engine.dialect.name == "sqlite":
        _persist_sync()
    else:
        if _SYNC_PERSIST_EXECUTOR is None:
            _SYNC_PERSIST_EXECUTOR = _TPE(max_workers=2, thread_name_prefix="sync_ver")
        _SYNC_PERSIST_EXECUTOR.submit(_persist_sync)
    return next_ver


def get_user_sync_version(chat_id: int) -> Dict[str, Any]:
    """Returns latest per-user sync version & mutation source (fast in-process cache + DB backing)."""
    cid = canonical_chat_id(chat_id)
    mem = _SYNC_VERSION_MEMORY.get(cid)
    if mem:
        return {"version": mem["version"], "last_source": mem.get("last_source", "sync"), "updated_at": None}
    _init_user_sync_state_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT version, last_source, updated_at FROM user_sync_state WHERE chat_id = :cid"),
                {"cid": cid}
            ).first()
            if row:
                ver = int(row[0])
                _SYNC_VERSION_MEMORY[cid] = {"version": ver, "last_source": row[1] or "sync"}
                return {
                    "version": ver,
                    "last_source": row[1] or "sync",
                    "updated_at": row[2].isoformat() if hasattr(row[2], "isoformat") else str(row[2]),
                }
    except Exception as exc:
        logger.debug(f"get_user_sync_version fallback for {cid}: {exc}")
    v = bump_user_sync_version(cid, source="init")
    return {"version": v, "last_source": "init", "updated_at": None}


def _init_security_vault_table():
    global _SECURITY_VAULT_TABLE_READY
    if _SECURITY_VAULT_TABLE_READY:
        return
    try:
        is_pg = engine.dialect.name == "postgresql"
        with engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_security_vault (
                        chat_id BIGINT PRIMARY KEY,
                        code_hash TEXT NOT NULL,
                        code_enc TEXT NOT NULL,
                        challenge_hash TEXT,
                        challenge_expires_at DOUBLE PRECISION,
                        challenge_attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        rotated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    )
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_security_vault (
                        chat_id INTEGER PRIMARY KEY,
                        code_hash TEXT NOT NULL,
                        code_enc TEXT NOT NULL,
                        challenge_hash TEXT,
                        challenge_expires_at REAL,
                        challenge_attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        rotated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """))
        _SECURITY_VAULT_TABLE_READY = True
    except Exception as exc:
        logger.warning(f"_init_security_vault_table error: {exc}")


def _hash_security_secret(chat_id: int, secret_val: str, purpose: str = "code") -> str:
    import hashlib
    return hashlib.sha256(f"saptic_{purpose}_v1:{chat_id}:{secret_val.strip()}".encode("utf-8")).hexdigest()


def _encrypt_vault_secret(plaintext: str) -> str:
    try:
        import crypto
        return crypto.encrypt_aes256_gcm(plaintext)
    except Exception:
        import base64
        return "b64$" + base64.urlsafe_b64encode(plaintext.encode("utf-8")).decode("ascii")


def _decrypt_vault_secret(stored: str) -> str:
    if not stored:
        return ""
    if stored.startswith("b64$"):
        import base64
        try:
            return base64.urlsafe_b64decode(stored[4:].encode("ascii")).decode("utf-8")
        except Exception:
            return ""
    try:
        import crypto
        return crypto.decrypt_any(stored)
    except Exception:
        return ""


def ensure_user_security_code(chat_id: int) -> Dict[str, Any]:
    """Ensures every user gets a cryptographically random 8-digit app security code saved in DB."""
    import secrets
    cid = canonical_chat_id(chat_id)
    cached = _SECURITY_CODE_MEMORY.get(cid)
    if cached and cached.get("security_code"):
        return cached

    _init_security_vault_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT code_enc, created_at, rotated_at FROM user_security_vault WHERE chat_id = :cid"),
                {"cid": cid}
            ).first()
            if row and row[0]:
                decrypted = _decrypt_vault_secret(row[0])
                if len(decrypted) == 8 and decrypted.isdigit():
                    res_obj = {
                        "security_code": decrypted,
                        "is_new": False,
                        "created_at": row[1].isoformat() if hasattr(row[1], "isoformat") else str(row[1]),
                        "rotated_at": row[2].isoformat() if hasattr(row[2], "isoformat") else str(row[2]),
                    }
                    _SECURITY_CODE_MEMORY[cid] = res_obj
                    return res_obj
    except Exception as exc:
        logger.debug(f"ensure_user_security_code read error: {exc}")

    code = "".join(secrets.choice("0123456789") for _ in range(8))
    code_hash = _hash_security_secret(cid, code, "app_code")
    code_enc = _encrypt_vault_secret(code)
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO user_security_vault (chat_id, code_hash, code_enc, created_at, rotated_at)
                VALUES (:cid, :ch, :ce, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (chat_id) DO UPDATE
                SET code_hash = EXCLUDED.code_hash,
                    code_enc = EXCLUDED.code_enc,
                    rotated_at = CURRENT_TIMESTAMP
            """),
            {"cid": cid, "ch": code_hash, "ce": code_enc}
        )
    res_obj = {"security_code": code, "is_new": True, "created_at": None, "rotated_at": None}
    _SECURITY_CODE_MEMORY[cid] = res_obj
    return res_obj


def rotate_user_security_code(chat_id: int) -> str:
    """Regenerates a fresh random 8-digit app security code."""
    import secrets
    cid = canonical_chat_id(chat_id)
    _init_security_vault_table()
    code = "".join(secrets.choice("0123456789") for _ in range(8))
    code_hash = _hash_security_secret(cid, code, "app_code")
    code_enc = _encrypt_vault_secret(code)
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO user_security_vault (chat_id, code_hash, code_enc, created_at, rotated_at)
                VALUES (:cid, :ch, :ce, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (chat_id) DO UPDATE
                SET code_hash = EXCLUDED.code_hash,
                    code_enc = EXCLUDED.code_enc,
                    rotated_at = CURRENT_TIMESTAMP
            """),
            {"cid": cid, "ch": code_hash, "ce": code_enc}
        )
    _SECURITY_CODE_MEMORY[cid] = {"security_code": code, "is_new": False, "created_at": None, "rotated_at": None}
    bump_user_sync_version(cid, source="security_code_rotated")
    return code


def verify_user_security_code(chat_id: int, entered_code: str) -> bool:
    """Constant-time verification of the user's 8-digit app security code."""
    import hmac
    cid = canonical_chat_id(chat_id)
    clean = "".join(ch for ch in str(entered_code or "").strip() if ch.isdigit())
    if len(clean) != 8:
        return False
    cached = _SECURITY_CODE_MEMORY.get(cid)
    if cached and cached.get("security_code"):
        return hmac.compare_digest(str(cached["security_code"]), clean)
    _init_security_vault_table()
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT code_hash FROM user_security_vault WHERE chat_id = :cid"),
                {"cid": cid}
            ).first()
            if not row or not row[0]:
                return False
            candidate_hash = _hash_security_secret(cid, clean, "app_code")
            return hmac.compare_digest(str(row[0]), candidate_hash)
    except Exception:
        return False


def create_security_vault_challenge(chat_id: int) -> Dict[str, Any]:
    """Generates a random 6-digit one-time unlock pass to view/copy Settings Security Code & Tokens."""
    import secrets
    import time as _pytime
    cid = canonical_chat_id(chat_id)
    ensure_user_security_code(cid)
    pass_code = "".join(secrets.choice("0123456789") for _ in range(6))
    ch_hash = _hash_security_secret(cid, pass_code, "vault_unlock")
    exp = _pytime.time() + 300.0
    with engine.begin() as conn:
        conn.execute(
            text("""
                UPDATE user_security_vault
                SET challenge_hash = :ch, challenge_expires_at = :exp, challenge_attempts = 0
                WHERE chat_id = :cid
            """),
            {"ch": ch_hash, "exp": exp, "cid": cid}
        )
    return {"pass_code": pass_code, "expires_in": 300}


def verify_security_vault_challenge(chat_id: int, entered_pass: str) -> Dict[str, Any]:
    """Validates one-time unlock pass (or current 8-digit code) to unlock Settings Token Vault."""
    import hmac
    import time as _pytime
    cid = canonical_chat_id(chat_id)
    clean = str(entered_pass or "").strip()
    if not clean:
        return {"ok": False, "reason": "Passcode required"}
    _init_security_vault_table()
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT challenge_hash, challenge_expires_at, challenge_attempts FROM user_security_vault WHERE chat_id = :cid"),
            {"cid": cid}
        ).first()
        if not row:
            return {"ok": False, "reason": "Vault not initialized"}
        ch_hash, exp, attempts = row[0], float(row[1] or 0), int(row[2] or 0)
        if attempts >= 5:
            return {"ok": False, "reason": "Too many attempts. Request a fresh pass."}
        if ch_hash and exp >= _pytime.time():
            cand = _hash_security_secret(cid, clean, "vault_unlock")
            if hmac.compare_digest(str(ch_hash), cand):
                conn.execute(
                    text("UPDATE user_security_vault SET challenge_hash = NULL, challenge_expires_at = NULL, challenge_attempts = 0 WHERE chat_id = :cid"),
                    {"cid": cid}
                )
                return {"ok": True}
        if verify_user_security_code(cid, clean):
            return {"ok": True}
        conn.execute(
            text("UPDATE user_security_vault SET challenge_attempts = challenge_attempts + 1 WHERE chat_id = :cid"),
            {"cid": cid}
        )
    return {"ok": False, "reason": "Invalid verification pass. Check and try again."}


def delete_cloudy_memory(chat_id: int, memory_id: int) -> bool:
    """Deletes a Cloudy memory node scoped cleanly to the owning user."""
    _init_frontier_sqlite_if_needed()
    uid = get_internal_user_id(chat_id)
    try:
        with engine.begin() as conn:
            res = conn.execute(
                text("DELETE FROM memories WHERE id = :mid AND user_id = :uid"),
                {"mid": int(memory_id), "uid": uid}
            )
            deleted = (res.rowcount or 0) > 0
        if deleted:
            bump_user_sync_version(chat_id, source="cloudy_delete")
        return deleted
    except Exception as exc:
        logger.warning(f"delete_cloudy_memory error: {exc}")
        return False
