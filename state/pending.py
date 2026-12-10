"""
PeculiarAI Persistent Multi-Turn State (Phase 5)
Database-backed persistence for pending confirmations and multi-turn conversational actions.
Allows user cross-questions without losing pending action state, surviving server restarts.
"""
import json
import re
import uuid
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple, List
from sqlalchemy import text

import db
from timing import IST
import core.timeutil as timeutil

logger = logging.getLogger("peculiar_state")

_PENDING_SYNCED_ENGINE_ID: Optional[int] = None


def ensure_pending_table():
    """Ensure pending_action_groups & pending_actions tables exist and include multi-action columns."""
    global _PENDING_SYNCED_ENGINE_ID
    cur_eng_id = id(db.engine)
    if _PENDING_SYNCED_ENGINE_ID == cur_eng_id:
        return
    dialect = db.engine.dialect.name
    with db.engine.begin() as conn:
        if dialect == "sqlite":
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS pending_action_groups (
                    group_id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    request_id TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS pending_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    action_kind TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP,
                    group_id TEXT,
                    action_uid TEXT,
                    risk_level TEXT DEFAULT 'external_or_irreversible',
                    idempotency_key TEXT,
                    execution_result TEXT,
                    error_code TEXT,
                    slot_index INTEGER DEFAULT 0
                )
            """))
            existing_cols = {
                r[1] for r in conn.execute(text("PRAGMA table_info(pending_actions)")).fetchall()
            }
            for col_name, col_ddl in (
                ("group_id", "TEXT"),
                ("action_uid", "TEXT"),
                ("risk_level", "TEXT DEFAULT 'external_or_irreversible'"),
                ("idempotency_key", "TEXT"),
                ("execution_result", "TEXT"),
                ("error_code", "TEXT"),
                ("slot_index", "INTEGER DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE pending_actions ADD COLUMN {col_name} {col_ddl}"))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_pending_chat_status ON pending_actions (chat_id, status)
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_pending_group_id ON pending_actions (chat_id, group_id, status)
            """))
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS pending_action_groups (
                    group_id TEXT PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    request_id TEXT,
                    status VARCHAR(32) NOT NULL DEFAULT 'active',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP WITH TIME ZONE
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS pending_actions (
                    id SERIAL PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    action_kind VARCHAR(64) NOT NULL,
                    payload JSONB NOT NULL DEFAULT '{}',
                    status VARCHAR(32) NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP WITH TIME ZONE,
                    group_id TEXT,
                    action_uid TEXT,
                    risk_level TEXT DEFAULT 'external_or_irreversible',
                    idempotency_key TEXT,
                    execution_result TEXT,
                    error_code TEXT,
                    slot_index INTEGER DEFAULT 0
                )
            """))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS group_id TEXT"))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS action_uid TEXT"))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS risk_level TEXT DEFAULT 'external_or_irreversible'"))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS idempotency_key TEXT"))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS execution_result TEXT"))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS error_code TEXT"))
            conn.execute(text("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS slot_index INTEGER DEFAULT 0"))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_pending_chat_status ON pending_actions (chat_id, status)
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_pending_group_id ON pending_actions (chat_id, group_id, status)
            """))
    _PENDING_SYNCED_ENGINE_ID = cur_eng_id


def _parse_utc_datetime(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        except Exception:
            return None
    elif isinstance(val, datetime):
        dt = val
    else:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=timezone.utc)


def save_pending_action(
    chat_id: int,
    action_kind: str,
    payload: dict,
    expires_minutes: int = 10,
    group_id: Optional[str] = None,
    slot_index: int = 0,
    risk_level: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    request_id: Optional[str] = None,
) -> int:
    """Save a pending confirmation action in DB.

    When group_id is None (single-slot legacy calls across turns), previous pending actions
    for chat_id are marked 'superseded'. When group_id is provided, sibling pending actions
    sharing the same group_id are preserved side-by-side without overwriting one another.
    """
    ensure_pending_table()
    now_utc = timeutil.now(timezone.utc)
    expires_utc = now_utc + timedelta(minutes=expires_minutes)
    dialect = db.engine.dialect.name

    payload_clean = dict(payload or {})
    if "created_at" in payload_clean and isinstance(payload_clean["created_at"], datetime):
        payload_clean["created_at"] = payload_clean["created_at"].isoformat()

    if not risk_level:
        try:
            from agent.tool_metadata import get_tool_metadata
            risk_level = get_tool_metadata(action_kind).get("risk", "external_or_irreversible")
        except Exception:
            risk_level = "external_or_irreversible"

    if not idempotency_key:
        try:
            from core.idempotency import compute_idempotency_key
            key_basis = {k: v for k, v in payload_clean.items() if k not in ("created_at", "action_uid", "group_id")}
            idempotency_key = compute_idempotency_key(int(chat_id), action_kind, key_basis)
        except Exception:
            idempotency_key = uuid.uuid4().hex

    action_uid = payload_clean.get("action_uid") or f"act_{uuid.uuid4().hex[:10]}"
    payload_json = json.dumps(payload_clean, default=str)

    with db.engine.begin() as conn:
        if group_id:
            conn.execute(text("""
                UPDATE pending_actions
                SET status = 'superseded'
                WHERE chat_id = :chat_id AND status = 'pending' AND (group_id IS NULL OR group_id != :gid)
            """), {"chat_id": chat_id, "gid": group_id})
            if dialect == "sqlite":
                conn.execute(text("""
                    INSERT OR IGNORE INTO pending_action_groups (group_id, chat_id, request_id, status, created_at, expires_at)
                    VALUES (:gid, :chat_id, :rid, 'active', :created_at, :expires_at)
                """), {
                    "gid": group_id,
                    "chat_id": chat_id,
                    "rid": request_id or group_id,
                    "created_at": now_utc,
                    "expires_at": expires_utc,
                })
            else:
                conn.execute(text("""
                    INSERT INTO pending_action_groups (group_id, chat_id, request_id, status, created_at, expires_at)
                    VALUES (:gid, :chat_id, :rid, 'active', :created_at, :expires_at)
                    ON CONFLICT (group_id) DO NOTHING
                """), {
                    "gid": group_id,
                    "chat_id": chat_id,
                    "rid": request_id or group_id,
                    "created_at": now_utc,
                    "expires_at": expires_utc,
                })
        else:
            conn.execute(text("""
                UPDATE pending_actions
                SET status = 'superseded'
                WHERE chat_id = :chat_id AND status = 'pending'
            """), {"chat_id": chat_id})

        params = {
            "chat_id": chat_id,
            "action_kind": action_kind,
            "payload": payload_json,
            "created_at": now_utc,
            "expires_at": expires_utc,
            "gid": group_id,
            "auid": action_uid,
            "risk": risk_level,
            "ikey": idempotency_key,
            "slot": int(slot_index or 0),
        }
        if dialect == "sqlite":
            conn.execute(text("""
                INSERT INTO pending_actions
                    (chat_id, action_kind, payload, status, created_at, expires_at, group_id, action_uid, risk_level, idempotency_key, slot_index)
                VALUES (:chat_id, :action_kind, :payload, 'pending', :created_at, :expires_at, :gid, :auid, :risk, :ikey, :slot)
            """), params)
            action_id = conn.execute(text("SELECT last_insert_rowid()")).scalar()
        else:
            action_id = conn.execute(text("""
                INSERT INTO pending_actions
                    (chat_id, action_kind, payload, status, created_at, expires_at, group_id, action_uid, risk_level, idempotency_key, slot_index)
                VALUES (:chat_id, :action_kind, CAST(:payload AS jsonb), 'pending', :created_at, :expires_at, :gid, :auid, :risk, :ikey, :slot)
                RETURNING id
            """), params).scalar()

    _PENDING_ACTION_CACHE.pop(chat_id, None)
    return action_id


from core.cache import BoundedTTLCache

_PENDING_ACTION_CACHE = BoundedTTLCache("state.pending_action", maxsize=512, ttl=120)


def get_pending_actions(chat_id: int) -> List[Dict[str, Any]]:
    """Retrieve all active non-expired pending actions for chat_id ordered by slot/id."""
    ensure_pending_table()
    now_utc = timeutil.now(timezone.utc)
    results: List[Dict[str, Any]] = []
    expired_ids: List[int] = []
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT id, chat_id, action_kind, payload, status, created_at, expires_at,
                   group_id, action_uid, risk_level, idempotency_key, slot_index
            FROM pending_actions
            WHERE chat_id = :chat_id AND status = 'pending'
            ORDER BY COALESCE(slot_index, 0) ASC, id ASC
        """), {"chat_id": chat_id}).fetchall()

        for row in rows:
            action_id, c_id, action_kind, payload_raw, status, created_at, expires_at, gid, auid, risk, ikey, slot = row
            exp_utc = _parse_utc_datetime(expires_at)
            if exp_utc is not None and now_utc > exp_utc:
                expired_ids.append(action_id)
                continue

            if isinstance(payload_raw, str):
                try:
                    payload = json.loads(payload_raw)
                except Exception:
                    payload = {}
            elif isinstance(payload_raw, dict):
                payload = payload_raw
            else:
                payload = {}

            results.append({
                "id": action_id,
                "chat_id": c_id,
                "action_kind": action_kind,
                "payload": payload,
                "status": status,
                "created_at": created_at,
                "expires_at": expires_at,
                "group_id": gid,
                "action_uid": auid,
                "risk_level": risk,
                "idempotency_key": ikey,
                "slot_index": slot or 0,
            })

    if expired_ids:
        try:
            with db.engine.begin() as upd_conn:
                for eid in expired_ids:
                    upd_conn.execute(text("UPDATE pending_actions SET status = 'expired' WHERE id = :id"), {"id": eid})
        except Exception:
            pass
    return results


def get_pending_action(chat_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve the active pending action (or head of multi-action group) for chat_id."""
    import time as _pytime
    now_ts = _pytime.time()
    cached = _PENDING_ACTION_CACHE.get(chat_id)
    if cached and (now_ts < cached["exp"]):
        return cached["val"]

    actions = get_pending_actions(chat_id)
    if not actions:
        _PENDING_ACTION_CACHE[chat_id] = {"exp": now_ts + 60.0, "val": None}
        return None

    res = dict(actions[0])
    if len(actions) > 1:
        res["group_actions"] = actions
        res["sibling_count"] = len(actions)
    _PENDING_ACTION_CACHE[chat_id] = {"exp": now_ts + 60.0, "val": res}
    return res


def complete_pending_action(
    action_id: int,
    status: str = "confirmed",
    execution_result: Optional[Any] = None,
    error_code: Optional[str] = None,
    chat_id: Optional[int] = None,
) -> None:
    """Mark a pending action with its final lifecycle state and structured result in DB."""
    ensure_pending_table()
    res_json = None
    if execution_result is not None:
        try:
            res_json = json.dumps(execution_result, default=str, ensure_ascii=False)
        except Exception:
            res_json = str(execution_result)
    with db.engine.begin() as conn:
        if chat_id is None:
            row = conn.execute(text("SELECT chat_id FROM pending_actions WHERE id = :id"), {"id": action_id}).first()
            if row and row[0] is not None:
                chat_id = row[0]
        conn.execute(text("""
            UPDATE pending_actions
            SET status = :status,
                execution_result = COALESCE(:res_json, execution_result),
                error_code = COALESCE(:err_code, error_code)
            WHERE id = :id
        """), {
            "id": action_id,
            "status": status,
            "res_json": res_json,
            "err_code": error_code[:120] if error_code else None,
        })
    if chat_id is not None:
        _PENDING_ACTION_CACHE.pop(chat_id, None)
    else:
        _PENDING_ACTION_CACHE.clear()


def cancel_pending_action(chat_id: int, action_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Cancel one targeted pending action (if action_id given) or all active pending actions for chat_id."""
    _PENDING_ACTION_CACHE.pop(chat_id, None)
    actions = get_pending_actions(chat_id)
    if not actions:
        return None
    if action_id is not None:
        for act in actions:
            if act.get("id") == action_id:
                complete_pending_action(action_id, status="cancelled")
                return act
        return None
    for act in actions:
        if act.get("id"):
            complete_pending_action(act["id"], status="cancelled")
    return actions[0]


# Deterministic structural commands (Telegram callback buttons & slash commands & explicit system actions)
STRUCTURAL_CONFIRM_COMMANDS = {
    "confirm", "action_confirm", "cb:confirm", "/confirm", "yes"
}
STRUCTURAL_CANCEL_COMMANDS = {
    "cancel", "action_cancel", "cb:cancel", "/cancel", "no"
}


async def classify_confirmation_intent_with_llm(
    user_text: str,
    pending_action: dict,
    last_assistant_text: Optional[str] = None
) -> Tuple[str, Optional[Any]]:
    """
    Classifies the user's intent when a pending action is waiting using LLM semantic understanding.
    Zero meaning regexes. Deterministic structural buttons/commands are handled upfront.
    Returns:
        ("confirm", None)           -> User confirmed action
        ("cancel", None)            -> User cancelled action
        ("update_time", parsed_res) -> User requested a new time for the meeting
        ("cross_question", None)    -> User asked a cross-question (preserves pending state)
        ("unrelated", None)         -> Unrelated command, greeting or fresh task
    """
    clean = user_text.strip()
    low = clean.lower()

    # 1. Deterministic Structural / Button Commands (ALLOWED)
    if low in STRUCTURAL_CONFIRM_COMMANDS:
        if last_assistant_text:
            p_title = (pending_action.get("payload", {}).get("title") or "").strip().lower()
            last_low = last_assistant_text.lower()
            # If the assistant asked a clarifying question for missing parameters (e.g. 'which day', 'when', 'what time'),
            # the user's reply is not an action confirmation; it's continuing the dialogue!
            is_parameter_query = any(q in last_low for q in ("which day", "what time", "when would you", "kis din", "kab karni", "kis time"))
            is_confirmation_prompt = (
                "pending confirmation" in last_low or
                "kya main ise confirm" in last_low or
                "confirm" in last_low or
                "time aage-peeche" in last_low or
                "schedule buffer" in last_low or
                "clash" in last_low or
                "conflict" in last_low
            )
            if is_parameter_query or not is_confirmation_prompt:
                return ("unrelated", None)
        return ("confirm", None)

    if low in STRUCTURAL_CANCEL_COMMANDS:
        return ("cancel", None)

    # 2. LLM Semantic Classification for Free-Text Nuances (Zero Pre-LLM Regex Hijacking)
    kind = pending_action.get("action_kind") or pending_action.get("payload", {}).get("action") or pending_action.get("payload", {}).get("kind")
    try:
        import llm.provider as llm_provider
        action_desc = f"{kind}: {pending_action.get('payload', {})}"
        ctx_clause = f"\nLast Assistant Message: \"{last_assistant_text}\"" if last_assistant_text else ""
        prompt = (
            f"A pending action is awaiting user confirmation: {action_desc}{ctx_clause}\n"
            f"User message: \"{clean}\"\n\n"
            "Classify user confirmation intent into exactly one category:\n"
            "- 'confirm': User clearly agrees, approves, confirms, or says yes to executing THIS exact pending action (e.g. 'yes', 'haan', 'proceed', 'sure', 'confirm').\n"
            "- 'cancel': User rejects, declines, cancels, aborts, or says to drop it (e.g. 'chhodo use', 'cancel', 'nahi', 'drop', 'rehne de').\n"
            "- 'cross_question': User asks an informational question, clarification, context check (e.g. 'Wait, did you get my earlier message?'), schedule query, attendee/participant inquiry (e.g. asking for person's email, phone, details, or meeting info), or schedule check regarding THIS pending action or dialogue before deciding (e.g. 'is meeting se pehle free time milega kya?', 'Ananya ka email address kya hai?', 'kya us samay koi aur meeting hai?', 'mera schedule batao').\n"
            "- 'unrelated': User is starting an entirely separate, unrelated task (e.g. 'Notion page banao', 'buy milk reminder', 'play music'), providing parameters for a different command, or switching to an unrelated topic.\n\n"
            "Return JSON only: {\"intent\": \"confirm\"|\"cancel\"|\"cross_question\"|\"unrelated\", \"has_replacement_instruction\": true|false}"
        )

        resp = await llm_provider.chat(
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0.0,
            timeout=4.0,
            max_retries_per_provider=0,
            tier="nano",
            max_tokens=80,
            stage="pending_classifier",
        )
        data = json.loads(resp.text or "{}")
        intent = data.get("intent", "unrelated")
        has_replacement = bool(data.get("has_replacement_instruction", False))
        if intent in ("confirm", "cancel", "cross_question", "unrelated"):
            extra_payload = {"replacement_instruction": True} if (intent == "cancel" and has_replacement) else None
            return (intent, extra_payload)
    except Exception as exc:
        logger.warning(f"Confirmation intent LLM classification error: {exc}")
        if "?" in clean or re.search(r"\b(?:kya|kab|kaise|what|when|how|details|schedule|free\s+time)\b", low):
            return ("cross_question", None)
        if re.search(r"\b(?:haan|haanji|yes|sure|proceed|kar\s*do|kardo|theek\s+hai|bilkul|create\s+it|confirm\s+it|send\s+it|save\s+it|schedule\s+it|go\s+ahead)\b", low):
            return ("confirm", None)
        if re.search(r"\b(?:nahi|nahin|no|cancel|mat\s+karo|rehne\s+de|rehne\s+do|rehnde|chhoro|drop|stop|galat|wrong|abort|never\s+mind)\b", low):
            return ("cancel", None)

    return ("unrelated", None)


def classify_confirmation_intent(
    user_text: str,
    pending_action: dict,
    last_assistant_text: Optional[str] = None
) -> Tuple[str, Optional[Any]]:
    """
    Synchronous compatibility facade backed by classify_confirmation_intent_with_llm.
    """
    clean = user_text.strip()
    low = clean.lower()

    if low in STRUCTURAL_CONFIRM_COMMANDS:
        if last_assistant_text:
            p_title = (pending_action.get("payload", {}).get("title") or "").strip().lower()
            last_low = last_assistant_text.lower()
            is_pending_prompt = (
                (bool(p_title) and p_title in last_low) or
                "pending confirmation" in last_low or
                "kya main ise confirm" in last_low or
                "confirm" in last_low or
                "time aage-peeche" in last_low or
                "schedule buffer" in last_low or
                "clash" in last_low or
                "conflict" in last_low
            )
            if not is_pending_prompt:
                return ("unrelated", None)
        return ("confirm", None)

    if low in STRUCTURAL_CANCEL_COMMANDS:
        return ("cancel", None)

    try:
        import asyncio
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(
                    lambda: asyncio.run(
                        classify_confirmation_intent_with_llm(user_text, pending_action, last_assistant_text=last_assistant_text)
                    )
                ).result(timeout=6.0)
        else:
            return asyncio.run(
                classify_confirmation_intent_with_llm(user_text, pending_action, last_assistant_text=last_assistant_text)
            )
    except Exception:
        pass

    # Graceful offline / timeout fallback (strict word-boundary checks):
    if "?" in clean or re.search(r"\b(?:kya|kab|kaise|what|when|how|details)\b", low):
        return ("cross_question", None)
    if re.search(r"\b(?:haan|haanji|yes|sure|proceed|kar\s*do|kardo|theek\s+hai|bilkul)\b", low):
        return ("confirm", None)
    if re.search(r"\b(?:nahi|nahin|no|cancel|mat\s+karo|rehne\s+de|rehnde|chhoro|drop)\b", low):
        return ("cancel", None)
    return ("unrelated", None)


def _acquire_pending_action_lock(chat_id: int, pending: dict) -> Tuple[bool, Optional[str]]:
    """Enforce ownership, expiration, non-replay, and atomic pending -> executing claim."""
    p_chat = pending.get("chat_id")
    if p_chat is not None:
        try:
            linked = db.get_all_linked_chat_ids(chat_id)
            if int(p_chat) not in linked and int(p_chat) != int(chat_id):
                return False, "Confirmation refused: action belongs to a different user."
        except Exception:
            if int(p_chat) != int(chat_id):
                return False, "Confirmation refused: action ownership mismatch."

    now_utc = timeutil.now(timezone.utc)
    exp_utc = _parse_utc_datetime(pending.get("expires_at"))
    action_id = pending.get("id")
    if exp_utc is not None and now_utc > exp_utc:
        if action_id:
            complete_pending_action(action_id, status="expired", error_code="expired")
        return False, "This pending confirmation has expired. Please submit your request again."

    if action_id is not None:
        ensure_pending_table()
        _PENDING_ACTION_CACHE.pop(chat_id, None)
        with db.engine.begin() as conn:
            row = conn.execute(
                text("SELECT status, expires_at FROM pending_actions WHERE id = :id"),
                {"id": action_id},
            ).first()
            if row is not None:
                cur_st, db_exp = row
                db_exp_utc = _parse_utc_datetime(db_exp)
                if db_exp_utc is not None and now_utc > db_exp_utc:
                    conn.execute(text("UPDATE pending_actions SET status = 'expired', error_code = 'expired' WHERE id = :id"), {"id": action_id})
                    return False, "This pending confirmation has expired. Please submit your request again."
                if cur_st in ("confirmed", "succeeded"):
                    return False, "This action has already been confirmed and executed."
                if cur_st == "cancelled":
                    return False, "This action was already cancelled."
                if cur_st == "expired":
                    return False, "This pending confirmation has expired. Please submit your request again."
                if cur_st == "unknown_outcome":
                    return False, "This external action had an uncertain outcome previously. Please verify before retrying."
                if cur_st != "pending":
                    return False, "This action is already in progress."
                upd = conn.execute(
                    text("UPDATE pending_actions SET status = 'executing' WHERE id = :id AND status = 'pending'"),
                    {"id": action_id},
                )
                if getattr(upd, "rowcount", 0) != 1:
                    return False, "This action is already being executed or was handled."
    return True, None


def select_target_pending_actions(
    actions: List[Dict[str, Any]],
    user_text: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Partition active pending actions into (selected_to_execute, remaining_pending) from user text."""
    if not actions or len(actions) == 1:
        return list(actions), []

    low = (user_text or "").strip().lower()
    if re.search(r"\b(?:both|all|sab|dono|saare)\b", low):
        return list(actions), []

    num_hits: set[int] = set()
    for m in re.finditer(r"#?(\d+)\b", low):
        idx = int(m.group(1))
        if 1 <= idx <= len(actions):
            num_hits.add(idx - 1)
    if "first" in low or "pehla" in low:
        num_hits.add(0)
    if ("second" in low or "dusra" in low) and len(actions) >= 2:
        num_hits.add(1)
    if ("third" in low or "teesra" in low) and len(actions) >= 3:
        num_hits.add(2)
    if num_hits and len(num_hits) < len(actions):
        sel = [act for i, act in enumerate(actions) if i in num_hits]
        rem = [act for i, act in enumerate(actions) if i not in num_hits]
        return sel, rem

    domain_map = {
        "create_meeting": {"meeting", "meet", "calendar", "call", "invite"},
        "create_calendar_event": {"event", "calendar"},
        "delete_meeting": {"delete meeting", "meeting"},
        "send_email": {"email", "mail", "gmail"},
        "upload_file": {"drive", "upload", "file"},
        "create_reminder": {"reminder"},
        "update_reminder": {"reminder"},
        "delete_reminder": {"reminder"},
    }
    matched_indices: set[int] = set()
    for i, act in enumerate(actions):
        ak = str(act.get("action_kind") or "").lower()
        kws = domain_map.get(ak, {ak.replace("_", " ")})
        if any(re.search(rf"\b{re.escape(kw)}\b", low) for kw in kws):
            matched_indices.add(i)

    if matched_indices and len(matched_indices) < len(actions):
        sel = [act for i, act in enumerate(actions) if i in matched_indices]
        rem = [act for i, act in enumerate(actions) if i not in matched_indices]
        return sel, rem

    return list(actions), []


async def execute_pending_group(
    chat_id: int,
    actions: List[Dict[str, Any]],
    user_text: str = "",
) -> Tuple[bool, str, List[Dict[str, Any]]]:
    """Execute selected pending actions in a multi-action group with independent receipts."""
    selected, remaining = select_target_pending_actions(actions, user_text)
    receipts: List[str] = []
    any_ok = False

    for act in selected:
        ok, msg = await execute_pending_action(chat_id, act)
        if ok:
            any_ok = True
        receipts.append(msg)

    if remaining:
        rem_labels = []
        for r_act in remaining:
            r_kind = r_act.get("action_kind", "action")
            r_pay = r_act.get("payload") or {}
            r_desc = r_pay.get("title") or r_pay.get("subject") or r_pay.get("filename") or r_kind
            rem_labels.append(f"• **{r_kind}**: {r_desc}")
        receipts.append(
            "⏳ **Still awaiting confirmation:**\n"
            + "\n".join(rem_labels)
            + "\nReply `yes` to confirm remaining action(s) or `cancel` to discard."
        )

    return any_ok, "\n\n".join(p for p in receipts if p), remaining


async def execute_pending_action(chat_id: int, pending: dict) -> Tuple[bool, str]:
    """
    Executes a confirmed pending action through Google Services with ownership, expiry,
    atomic single-execution claim, and durable idempotency protection.
    """
    kind = pending.get("action_kind") or pending.get("kind") or pending.get("payload", {}).get("kind") or pending.get("payload", {}).get("action")
    payload = pending.get("payload") if isinstance(pending.get("payload"), dict) else pending
    action_id = pending.get("id")

    locked, lock_err = _acquire_pending_action_lock(chat_id, pending)
    if not locked:
        return False, lock_err or "Action cannot be executed."

    idem_key = pending.get("idempotency_key")
    if action_id is not None and not idem_key:
        idem_key = f"pending_act_{action_id}_{chat_id}_{kind}"

    idem_claimed = False
    if kind in ("create_meeting", "meeting", "create_calendar_event", "calendar_event", "send_email", "email", "upload_file", "drive_file", "delete_meeting"):
        try:
            from core.idempotency import claim_execution_slot
            slot_state, existing_res, computed_key = claim_execution_slot(
                chat_id=chat_id,
                tool_name=kind,
                arguments={k: v for k, v in (payload or {}).items() if k not in ("created_at",)},
                explicit_key=idem_key,
            )
            idem_key = computed_key
            if slot_state == "replay" and existing_res:
                if action_id:
                    complete_pending_action(action_id, status="confirmed", execution_result=existing_res)
                return True, existing_res.get("message") or "✅ Action already completed cleanly."
            if slot_state == "unknown_outcome":
                if action_id:
                    complete_pending_action(action_id, status="unknown_outcome", error_code="uncertain_external_outcome")
                return False, (existing_res or {}).get("message") or "⚠️ External operation outcome is uncertain; refusing blind duplicate retry."
            if slot_state == "in_flight":
                return False, (existing_res or {}).get("message") or "This action is already executing."
            idem_claimed = (slot_state == "acquired")
        except Exception:
            idem_claimed = False

    def _finish_idem_success(msg_text: str, extra: Optional[dict] = None) -> None:
        res_obj = {"status": "success", "action": kind, "message": msg_text}
        if extra:
            res_obj.update(extra)
        if action_id:
            complete_pending_action(action_id, status="confirmed", execution_result=res_obj)
        if idem_claimed and idem_key:
            try:
                from core.idempotency import record_idempotency
                record_idempotency(chat_id, kind, payload or {}, res_obj, explicit_key=idem_key)
            except Exception:
                pass

    try:
        import google_services
        from timing import format_event_clock_ist

        if kind in ("create_meeting", "meeting"):
            title = payload.get("title", "Meeting")
            start_iso = payload.get("start_iso") or payload.get("start")
            duration_minutes = payload.get("duration_minutes") or payload.get("duration", 30)
            attendees = payload.get("attendees", [])

            # Industry-grade date sanity: Ensure start_iso is not anchored to a past year due to LLM date hallucination
            try:
                from datetime import datetime as _dt, timedelta as _td
                from zoneinfo import ZoneInfo
                from timing import IST
                user_tz_str = await google_services.get_user_calendar_timezone(chat_id)
                try:
                    u_tz = ZoneInfo(user_tz_str)
                except Exception:
                    u_tz = IST
                cur_now = _dt.now(u_tz)
                parsed_dt = _dt.fromisoformat(start_iso)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=u_tz)
                else:
                    parsed_dt = parsed_dt.astimezone(u_tz)
                if parsed_dt.year < cur_now.year:
                    target_d = cur_now.date() + _td(days=1)
                    parsed_dt = _dt.combine(target_d, parsed_dt.time(), tzinfo=u_tz)
                    start_iso = parsed_dt.isoformat()
                elif parsed_dt < cur_now - _td(minutes=2):
                    if action_id:
                        complete_pending_action(action_id, status="expired", error_code="past_time", chat_id=chat_id)
                    return False, "⚠️ The scheduled time for this meeting has already passed. Please confirm the exact date and time you want instead."
            except Exception:
                pass

            result = await google_services.create_meeting(
                chat_id=chat_id,
                title=title,
                start_iso=start_iso,
                duration_minutes=duration_minutes,
                attendees=attendees
            )

            clock_str = format_event_clock_ist(start_iso)
            meet_url = result.get("meet_url") or result.get("hangoutLink", "")
            calendar_link = result.get("htmlLink", "")

            try:
                from memory.store import record_action_event
                import time as _t
                cal_src_id = f"cal_{result.get('id') or action_id or int(_t.time())}"
                record_action_event(
                    chat_id,
                    action_type="create_meeting",
                    summary=f"Scheduled Google Calendar meeting '{title}' for {clock_str} ({duration_minutes} mins)",
                    details={"title": title, "start": start_iso, "duration": duration_minutes, "meet_url": meet_url},
                    source_type="calendar",
                    source_id=cal_src_id,
                    importance=3
                )
            except Exception:
                pass

            msg = f"✅ **Meeting successfully scheduled!**\n\n📌 **Title:** {title}\n🕒 **Time:** {clock_str} (India Time)\n⏱️ **Duration:** {duration_minutes} mins"
            if meet_url:
                msg += f"\n📹 **Google Meet:** {meet_url}"
            if calendar_link:
                msg += f"\n📅 **Calendar Event:** [Google Calendar]({calendar_link})"

            _finish_idem_success(msg, {"event_id": result.get("id") if isinstance(result, dict) else None})
            return True, msg

        elif kind in ("create_calendar_event", "calendar_event"):
            title = payload.get("title", "Event")
            start_iso = payload.get("start_iso") or payload.get("start")
            duration_minutes = payload.get("duration_minutes") or payload.get("duration", 30)
            rec = payload.get("recurrence") or "none"
            g_rec = ["RRULE:FREQ=DAILY"] if rec == "daily" else (["RRULE:FREQ=WEEKLY"] if rec == "weekly" else None)

            result = await google_services.create_calendar_event(
                chat_id=chat_id,
                summary=title,
                start_time=start_iso,
                duration_minutes=duration_minutes,
                is_video_meeting=False,
                recurrence=g_rec
            )

            clock_str = format_event_clock_ist(start_iso)
            calendar_link = result.get("htmlLink", "") if isinstance(result, dict) else ""

            try:
                from memory.store import record_action_event
                import time as _t
                cal_src_id = f"cal_{result.get('id') if isinstance(result, dict) else action_id or int(_t.time())}"
                record_action_event(
                    chat_id,
                    action_type="create_calendar_event",
                    summary=f"Added event to Google Calendar '{title}' for {clock_str} ({duration_minutes} mins)",
                    details={"title": title, "start": start_iso, "duration": duration_minutes, "recurrence": rec},
                    source_type="calendar",
                    source_id=cal_src_id,
                    importance=3
                )
            except Exception:
                pass

            user_lang = db.get_user_language(chat_id)
            if user_lang == "english":
                msg = f"✅ **Event added to Google Calendar!**\n\n📌 **Title:** {title}\n🕒 **Time:** {clock_str} (India Time)\n⏱️ **Duration:** {duration_minutes} mins"
            else:
                msg = f"✅ **Calendar event successfully scheduled!**\n\n📌 **Title:** {title}\n🕒 **Time:** {clock_str} (India Time)\n⏱️ **Duration:** {duration_minutes} mins"
            if calendar_link:
                msg += f"\n📅 **Calendar Event:** [Google Calendar]({calendar_link})"

            _finish_idem_success(msg, {"event_id": result.get("id") if isinstance(result, dict) else None})
            return True, msg

        elif kind in ("send_email", "email"):
            to = payload.get("to")
            subject = payload.get("subject", "No Subject")
            body = payload.get("body", "")

            msg_id = await google_services.send_email(
                chat_id=chat_id,
                to=to,
                subject=subject,
                body=body
            )
            reply = f"✅ **Email sent successfully!**\n\n📤 **To:** {to}\n📝 **Subject:** {subject}"
            try:
                from memory.store import record_action_event
                import time as _t
                email_src_id = f"email_{action_id or msg_id or int(_t.time())}"
                record_action_event(
                    chat_id,
                    action_type="send_email",
                    summary=f"Sent email to {to} with Subject: '{subject}'",
                    details={"to": to, "subject": subject, "body_preview": (body or "")[:200]},
                    subject_name=to,
                    source_type="email",
                    source_id=email_src_id,
                    importance=3
                )
            except Exception:
                pass
            _finish_idem_success(reply, {"message_id": msg_id})
            return True, reply

        elif kind in ("master_privacy_wipe", "wipe"):
            import secrets, time as _time
            from main import PENDING_WIPE_CODES, BOT_EMAIL
            code = "".join(secrets.choice("0123456789") for _ in range(6))
            expires_at = _time.time() + 300  # 5 minutes
            connected_email = None
            try:
                from main import get_valid_google_connection_by_chat_id
                is_conn, g_email = await get_valid_google_connection_by_chat_id(chat_id)
                if is_conn and g_email:
                    connected_email = g_email.strip().lower()
            except Exception:
                pass
            if not connected_email:
                try:
                    linked = db.get_linked_email(chat_id)
                    if linked and linked[0]:
                        connected_email = linked[0].strip().lower()
                except Exception:
                    pass

            PENDING_WIPE_CODES[chat_id] = {
                "code": code,
                "expires_at": expires_at,
                "email": connected_email
            }
            db.set_state(chat_id, "awaiting_wipe_chat_otp", {"code": code, "expires_at": expires_at, "email": connected_email})
            if action_id:
                complete_pending_action(action_id, status="confirmed")

            user_lang = (db.get_user_language(chat_id) or "").strip().lower()
            if user_lang == "english":
                msg = (
                    f"🔐 **Security Verification Required (Valid for 5 mins)**\n\n"
                    f"Reply with this 6-digit verification code within the next 5 minutes to confirm permanent memory deletion:\n\n"
                    f"🔑 **Verification Code: `{code}`**\n\n"
                    f"Reply `cancel` to abort."
                )
            else:
                msg = (
                    f"🔐 **Security Verification Required (Valid for 5 mins)**\n\n"
                    f"Permanent memory deletion ke liye agle 5 minute ke andar ye 6-digit verification code yahan chat me reply karein:\n\n"
                    f"🔑 **Verification Code: `{code}`**\n\n"
                    f"Reply `cancel` to abort."
                )
            return True, msg

        elif kind in ("upload_file", "drive_file"):
            filename = payload.get("filename", "notes.txt")
            content = payload.get("content", "")
            folder_id = payload.get("folder_id")
            folder_name = payload.get("folder_name")

            try:
                res = await google_services.upload_file_to_drive(
                    chat_id=chat_id,
                    filename=filename,
                    content=content,
                    folder_name=folder_name,
                    folder_id=folder_id
                )
                file_link = res.get("webViewLink") or ""
                folder_str = f" in folder **{folder_name}**" if folder_name else ""
                reply = f"✅ **File successfully uploaded to Google Drive!**\n📄 **Name:** {filename}{folder_str}"
                if file_link:
                    reply += f"\n🔗 **Link:** {file_link}"

                _finish_idem_success(reply, {"webViewLink": file_link})
                return True, reply
            except google_services.GoogleDriveQuotaExceededError:
                if action_id:
                    complete_pending_action(action_id, status="error", error_code="drive_quota_exceeded")
                if idem_claimed and idem_key:
                    from core.idempotency import release_idempotency_slot
                    release_idempotency_slot(chat_id, kind, payload or {}, explicit_key=idem_key)
                user_lang = (db.get_user_language(chat_id) or "").strip().lower()
                if user_lang == "english":
                    return True, "⚠️ **Google Drive Storage Full:** Your Google Drive storage quota is full (100% used). Free up space or upgrade storage to upload new files."
                return True, "⚠️ **Google Drive Storage Full:** Aapka Google Drive storage quota full ho chuka hai (100% space used). Nayi files upload karne ke liye Google Drive se kuch files delete karein ya storage upgrade karein."
            except Exception as exc:
                err_low = str(exc).lower()
                is_uncertain = any(w in err_low for w in ("timeout", "timed out", "connection", "eof", "reset", "502", "503", "504"))
                if action_id:
                    complete_pending_action(
                        action_id,
                        status="unknown_outcome" if is_uncertain else "error",
                        error_code=str(exc)[:100],
                    )
                if idem_claimed and idem_key:
                    from core.idempotency import mark_idempotency_unknown, release_idempotency_slot
                    if is_uncertain:
                        mark_idempotency_unknown(chat_id, kind, payload or {}, reason=str(exc)[:100], explicit_key=idem_key)
                    else:
                        release_idempotency_slot(chat_id, kind, payload or {}, explicit_key=idem_key)
                return False, f"⚠️ **Google Drive Upload Failed:** {str(exc)}"

        elif kind in ("save_expense", "expense"):
            exp = payload.get("expense") if isinstance(payload.get("expense"), dict) else payload
            from services.expense_service import record_user_expense
            res = record_user_expense(
                chat_id=chat_id,
                amount=float(exp.get("amount") or 0.0),
                merchant=exp.get("merchant"),
                category=exp.get("category"),
                expense_date=exp.get("date") or exp.get("expense_date"),
                payment_method=exp.get("payment_method", "UPI"),
                notes=exp.get("notes")
            )
            if action_id:
                complete_pending_action(action_id, status="confirmed")
            return True, f"✅ **Expense Saved:** ₹{res['amount']:.2f} at {res['merchant']} ({res['category']})."

        elif kind in ("book_travel", "travel_booking"):
            booking = payload.get("booking") if isinstance(payload.get("booking"), dict) else payload
            from services.travel_service import save_and_schedule_travel
            res = await save_and_schedule_travel(chat_id, booking)
            icon = "🚆" if res.get("travel_type") == "train" else "✈️"
            if action_id:
                complete_pending_action(action_id, status="confirmed")
            return True, f"✅ **Journey Tracked!** {icon} {res['service_name']} ({res['origin']} -> {res['destination']}) — Google Calendar & 2-hour alert active."

        elif kind in ("delete_meeting",):
            event_id = payload.get("event_id")
            title = payload.get("title", "Meeting")
            if event_id:
                await google_services.delete_calendar_event(chat_id, event_id)
            user_lang = (db.get_user_language(chat_id) or "").strip().lower()
            if user_lang == "english":
                reply = f"✅ **Meeting deleted!**\n🗑️ '{title}' has been removed from your Google Calendar."
            else:
                reply = f"✅ **Meeting successfully deleted!**\n🗑️ '{title}' aapke Google Calendar se remove kar di gayi hai."
            _finish_idem_success(reply, {"event_id": event_id})
            return True, reply

        elif kind in ("delete_reminder", "reminder_delete"):
            target_ids = payload.get("target_ids")
            if not target_ids and payload.get("reminder_id"):
                target_ids = [payload.get("reminder_id")]
            from agent.tools import execute_tool
            res = await execute_tool(
                chat_id,
                "delete_reminder",
                {"target_ids": target_ids},
                user_context={"_from_pending_executor": True, "bypass_quote_check": True}
            )
            if action_id:
                complete_pending_action(action_id, status="confirmed")
            user_lang = db.get_user_language(chat_id)
            if res.get("status") == "success":
                del_count = res.get("facts", {}).get("deleted_count", len(target_ids) if target_ids else 1)
                if user_lang == "english":
                    msg = f"✅ Successfully deleted {del_count} reminder(s)."
                else:
                    msg = f"✅ {del_count} reminder(s) delete kar diye gaye hain."
                return True, msg
            else:
                if user_lang == "english":
                    msg = "Reminder(s) could not be deleted."
                else:
                    msg = "Reminder delete nahi ho saka."
                return False, msg

        elif kind in ("create_reminder", "reminder_create", "update_reminder", "reminder_update"):
            title = payload.get("title", "")
            due_date = payload.get("due_date")
            due_time = payload.get("due_time")
            tool_name = "update_reminder" if "update" in kind else "create_reminder"
            from agent.tools import execute_tool
            res = await execute_tool(
                chat_id,
                tool_name,
                {
                    "title": title,
                    "due_date": due_date,
                    "due_time": due_time,
                    "force": True
                },
                user_context={"_from_pending_executor": True, "bypass_quote_check": True}
            )
            if action_id:
                complete_pending_action(action_id, status="confirmed")
            user_lang = (db.get_user_language(chat_id) or "").strip().lower()
            if res.get("status") in ("success", "conflict_detected"):
                msg = res.get("message")
                if not msg:
                    if user_lang == "english":
                        action_word = "updated" if "update" in kind else "set"
                        msg = f"✅ Done! '{title}' reminder has been {action_word}."
                    else:
                        action_word = "update" if "update" in kind else "set"
                        msg = f"✅ Done! '{title}' reminder {action_word} kar diya hai."
                return True, msg
            else:
                fallback_err = "Could not update reminder." if user_lang == "english" else "Reminder update nahi ho saka."
                return False, res.get("message") or fallback_err

        elif kind in ("brain_dump", "multi_action", "multi_reminder"):
            from services.brain_dump_service import execute_staged_brain_dump
            success, msg = await execute_staged_brain_dump(chat_id, pending)
            if action_id:
                complete_pending_action(action_id, status="confirmed" if success else "failed")
            return success, msg

        else:
            from agent.tools import execute_tool
            clean_payload = {k: v for k, v in payload.items() if k not in ("action", "kind", "created_at")}
            res = await execute_tool(
                chat_id,
                kind,
                clean_payload,
                user_context={"_from_pending_executor": True, "trusted_internal": True, "bypass_quote_check": True}
            )
            if action_id:
                complete_pending_action(action_id, status="confirmed")
            if isinstance(res, dict) and res.get("status") in ("success", "ok", "dispatched", "scheduled"):
                msg = res.get("message") or res.get("summary") or "✅ Action successfully completed."
                _finish_idem_success(msg)
                return True, msg
            elif isinstance(res, dict) and (res.get("message") or res.get("summary")):
                return False, res.get("message") or res.get("summary")
            user_lang = (db.get_user_language(chat_id) or "").strip().lower()
            return True, ("✅ Action completed." if user_lang == "english" else "✅ Action complete kar diya gaya hai.")

    except Exception as exc:
        logger.error(f"Error executing pending action {action_id}: {exc}", exc_info=True)
        err_str = str(exc)
        err_low = err_str.lower()
        is_uncertain = any(w in err_low for w in ("timeout", "timed out", "connection", "eof", "reset", "502", "503", "504"))
        if action_id:
            try:
                complete_pending_action(
                    action_id,
                    status="unknown_outcome" if (is_uncertain and idem_claimed) else "failed",
                    error_code=err_str[:100],
                )
            except Exception:
                pass
        if idem_claimed and idem_key:
            try:
                from core.idempotency import mark_idempotency_unknown, release_idempotency_slot
                if is_uncertain:
                    mark_idempotency_unknown(chat_id, kind, payload or {}, reason=err_str[:100], explicit_key=idem_key)
                else:
                    release_idempotency_slot(chat_id, kind, payload or {}, explicit_key=idem_key)
            except Exception:
                pass
        if "not connected" in err_low or "token" in err_low:
            try:
                from google_auth import build_auth_url
                auth_url = build_auth_url(int(chat_id), source="tg")
                return False, f"⚠️ Google account connected nahi hai. Action complete karne ke liye pehle is link se Google connect karein:\n\n{auth_url}"
            except Exception:
                return False, "⚠️ Google account connected nahi hai. Kripya pehle Google account connect karein."
        if is_uncertain and idem_claimed:
            return False, (
                f"⚠️ External operation timed out or lost connection ({err_str}). "
                f"To prevent duplicate sends, this action has been marked uncertain — please verify before retrying."
            )
        return False, f"Failed to execute action: {err_str}"


class PersistentPendingDict(dict):
    """
    A dict-compatible proxy that mirrors pending actions to the DB pending_actions table.
    Ensures 100% backward-compatibility with main.PENDING_GOOGLE_ACTIONS and existing tests,
    while persisting across server restarts.
    """
    def __setitem__(self, chat_id, val):
        if len(self) >= 512 and chat_id not in self:
            try:
                oldest = next(iter(self))
                super().__delitem__(oldest)
            except Exception:
                pass
        super().__setitem__(chat_id, val)
        try:
            if isinstance(val, dict):
                action_kind = val.get("kind") or val.get("action") or "pending_action"
                save_pending_action(int(chat_id), action_kind, val)
        except Exception:
            pass

    def __getitem__(self, chat_id):
        if chat_id in self:
            return super().__getitem__(chat_id)
        try:
            db_act = get_pending_action(int(chat_id))
            if db_act:
                payload = db_act.get("payload") or {}
                super().__setitem__(chat_id, payload)
                return payload
        except Exception:
            pass
        return super().__getitem__(chat_id)

    def get(self, chat_id, default=None):
        if chat_id in self:
            return super().get(chat_id, default)
        try:
            db_act = get_pending_action(int(chat_id))
            if db_act:
                payload = db_act.get("payload") or {}
                super().__setitem__(chat_id, payload)
                return payload
        except Exception:
            pass
        return default

    def __contains__(self, chat_id):
        if super().__contains__(chat_id):
            return True
        try:
            db_act = get_pending_action(int(chat_id))
            if db_act:
                super().__setitem__(chat_id, db_act.get("payload") or {})
                return True
        except Exception:
            pass
        return False

    def pop(self, chat_id, default=None):
        val = super().pop(chat_id, None)
        try:
            db_act = cancel_pending_action(int(chat_id))
            if val is None and db_act:
                val = db_act.get("payload")
        except Exception:
            pass
        return val if val is not None else default

    def clear(self):
        super().clear()
        try:
            ensure_pending_table()
            with db.engine.begin() as conn:
                conn.execute(text("UPDATE pending_actions SET status = 'cancelled' WHERE status = 'pending'"))
        except Exception:
            pass


_PROXY_INSTANCE = None

def get_pending_actions_proxy() -> PersistentPendingDict:
    global _PROXY_INSTANCE
    if _PROXY_INSTANCE is None:
        _PROXY_INSTANCE = PersistentPendingDict()
    return _PROXY_INSTANCE
