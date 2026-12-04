"""
SapticAI Selective Batch Waitlist, Engagement Streak & Atomic Invite Engine
--------------------------------------------------------------------------
Industry-standard implementation featuring:
- Zero hardcoded invite thresholds: stored & edited dynamically in `invite_tier_rules` + `invite_system_config`
- Anti-spam daily streak & engagement scoring (filters empty greetings/spam)
- Monotonic unlocked invite tiers (earned rewards never vanish on a rest day)
- Atomic SQL Compare-And-Swap (`WHERE uses_count < max_uses`) preventing double-booking / race conditions
- Full referral attribution, self-invite protection, revocation, and Admin controls
"""

import os
import re
import secrets
import string
import logging
import threading
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple

from sqlalchemy import text

import db
from timing import IST
import core.timeutil as timeutil

logger = logging.getLogger("saptic_invites")

_INVITE_TABLES_READY = False
_REDEEM_LOCKS_GUARD = threading.Lock()
_REDEEM_LOCKS: Dict[str, threading.Lock] = {}


def _get_code_lock(code: str) -> threading.Lock:
    with _REDEEM_LOCKS_GUARD:
        if len(_REDEEM_LOCKS) > 2000:
            _REDEEM_LOCKS.clear()
        lock = _REDEEM_LOCKS.get(code)
        if lock is None:
            lock = threading.Lock()
            _REDEEM_LOCKS[code] = lock
        return lock

_TRIVIAL_SPAM_SET = {
    "hi", "hii", "hiii", "hey", "hello", "ok", "okay", "kk", "k", "yes", "no",
    "hmm", "hm", "lol", "nice", "good", "cool", "thanks", "thank you", "ty", "bye",
}

DEFAULT_PUBLIC_APP_URL = "https://nontech-cpu.github.io/AI-AGent/app-ui.html"


def _default_app_base_url() -> str:
    env_url = (os.getenv("PUBLIC_APP_URL") or "").strip().rstrip("/")
    return env_url or DEFAULT_PUBLIC_APP_URL


def _env_default_invite_only() -> bool:
    raw = os.getenv("INVITE_ONLY_MODE")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _ensure_invite_tables() -> None:
    global _INVITE_TABLES_READY
    is_pg = db.engine.dialect.name == "postgresql"
    if _INVITE_TABLES_READY and is_pg:
        return
    try:
        with db.engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS access_status VARCHAR(24) DEFAULT 'active';
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS cohort_batch VARCHAR(64) DEFAULT 'founder_batch';
                    ALTER TABLE users ADD COLUMN IF NOT EXISTS invited_by_user_id INTEGER;

                    CREATE TABLE IF NOT EXISTS invite_system_config (
                        id INTEGER PRIMARY KEY,
                        invite_only_mode BOOLEAN DEFAULT TRUE,
                        default_batch_name VARCHAR(64) DEFAULT 'Batch 1',
                        min_daily_turns_for_streak INTEGER DEFAULT 2,
                        app_base_url TEXT,
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    ALTER TABLE invite_system_config ADD COLUMN IF NOT EXISTS app_base_url TEXT;

                    CREATE TABLE IF NOT EXISTS invite_tier_rules (
                        id SERIAL PRIMARY KEY,
                        tier_name VARCHAR(80) NOT NULL,
                        min_streak_days INTEGER NOT NULL,
                        min_engagement_score INTEGER NOT NULL DEFAULT 0,
                        grant_invites INTEGER NOT NULL,
                        is_active BOOLEAN DEFAULT TRUE,
                        sort_order INTEGER DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS user_engagement_stats (
                        user_id INTEGER PRIMARY KEY,
                        current_streak_days INTEGER DEFAULT 0,
                        longest_streak_days INTEGER DEFAULT 0,
                        last_qualified_date VARCHAR(16),
                        today_date VARCHAR(16),
                        today_meaningful_turns INTEGER DEFAULT 0,
                        today_actions_count INTEGER DEFAULT 0,
                        total_meaningful_turns INTEGER DEFAULT 0,
                        total_actions_saved INTEGER DEFAULT 0,
                        engagement_score INTEGER DEFAULT 0,
                        unlocked_invites INTEGER DEFAULT 0,
                        manual_invite_bonus INTEGER DEFAULT 0,
                        invites_frozen BOOLEAN DEFAULT FALSE,
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );

                    CREATE TABLE IF NOT EXISTS invite_codes (
                        id SERIAL PRIMARY KEY,
                        code VARCHAR(32) UNIQUE NOT NULL,
                        owner_user_id INTEGER NOT NULL,
                        max_uses INTEGER DEFAULT 1,
                        uses_count INTEGER DEFAULT 0,
                        redeemed_by_user_id INTEGER,
                        status VARCHAR(24) DEFAULT 'active',
                        expires_at TIMESTAMPTZ,
                        redeemed_at TIMESTAMPTZ,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    CREATE INDEX IF NOT EXISTS idx_invite_codes_owner ON invite_codes(owner_user_id, status);
                """))
            else:
                for col_sql in (
                    "ALTER TABLE users ADD COLUMN access_status TEXT DEFAULT 'active';",
                    "ALTER TABLE users ADD COLUMN cohort_batch TEXT DEFAULT 'founder_batch';",
                    "ALTER TABLE users ADD COLUMN invited_by_user_id INTEGER;",
                ):
                    try:
                        conn.execute(text(col_sql))
                    except Exception:
                        pass

                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS invite_system_config (
                        id INTEGER PRIMARY KEY,
                        invite_only_mode INTEGER DEFAULT 1,
                        default_batch_name TEXT DEFAULT 'Batch 1',
                        min_daily_turns_for_streak INTEGER DEFAULT 2,
                        app_base_url TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """))
                try:
                    conn.execute(text("ALTER TABLE invite_system_config ADD COLUMN app_base_url TEXT;"))
                except Exception:
                    pass
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS invite_tier_rules (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tier_name TEXT NOT NULL,
                        min_streak_days INTEGER NOT NULL,
                        min_engagement_score INTEGER NOT NULL DEFAULT 0,
                        grant_invites INTEGER NOT NULL,
                        is_active INTEGER DEFAULT 1,
                        sort_order INTEGER DEFAULT 0
                    );
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_engagement_stats (
                        user_id INTEGER PRIMARY KEY,
                        current_streak_days INTEGER DEFAULT 0,
                        longest_streak_days INTEGER DEFAULT 0,
                        last_qualified_date TEXT,
                        today_date TEXT,
                        today_meaningful_turns INTEGER DEFAULT 0,
                        today_actions_count INTEGER DEFAULT 0,
                        total_meaningful_turns INTEGER DEFAULT 0,
                        total_actions_saved INTEGER DEFAULT 0,
                        engagement_score INTEGER DEFAULT 0,
                        unlocked_invites INTEGER DEFAULT 0,
                        manual_invite_bonus INTEGER DEFAULT 0,
                        invites_frozen INTEGER DEFAULT 0,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS invite_codes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT UNIQUE NOT NULL,
                        owner_user_id INTEGER NOT NULL,
                        max_uses INTEGER DEFAULT 1,
                        uses_count INTEGER DEFAULT 0,
                        redeemed_by_user_id INTEGER,
                        status TEXT DEFAULT 'active',
                        expires_at TIMESTAMP,
                        redeemed_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """))

            # Seed initial system config row id=1 if absent
            cfg_exists = conn.execute(text("SELECT id, app_base_url FROM invite_system_config WHERE id = 1")).mappings().first()
            if not cfg_exists:
                init_mode = _env_default_invite_only()
                conn.execute(
                    text("""
                        INSERT INTO invite_system_config (id, invite_only_mode, default_batch_name, min_daily_turns_for_streak, app_base_url)
                        VALUES (1, :iom, 'Batch 1', 2, :abu)
                    """),
                    {"iom": (bool(init_mode) if is_pg else (1 if init_mode else 0)), "abu": _default_app_base_url()},
                )
            elif not (cfg_exists["app_base_url"] or "").strip():
                conn.execute(
                    text("UPDATE invite_system_config SET app_base_url = :abu WHERE id = 1"),
                    {"abu": _default_app_base_url()},
                )

            # Seed default progressive tier rules if empty (Admin can edit live anytime)
            rule_cnt = int(conn.execute(text("SELECT COUNT(*) FROM invite_tier_rules")).scalar() or 0)
            if rule_cnt == 0:
                default_tiers = [
                    ("2-Day Continuity", 2, 4, 5, 1),
                    ("4-Day Momentum", 4, 10, 10, 2),
                    ("7-Day High Engagement", 7, 25, 20, 3),
                ]
                for t_name, d_req, s_req, grants, order in default_tiers:
                    conn.execute(
                        text("""
                            INSERT INTO invite_tier_rules (tier_name, min_streak_days, min_engagement_score, grant_invites, is_active, sort_order)
                            VALUES (:tn, :dr, :sr, :g, :act, :ord)
                        """),
                        {"tn": t_name, "dr": d_req, "sr": s_req, "g": grants, "act": (True if is_pg else 1), "ord": order},
                    )
        _INVITE_TABLES_READY = True
    except Exception as exc:
        logger.warning(f"_ensure_invite_tables warning: {exc}")


def get_invite_system_config() -> Dict[str, Any]:
    _ensure_invite_tables()
    with db.engine.connect() as conn:
        cfg = conn.execute(
            text("SELECT invite_only_mode, default_batch_name, min_daily_turns_for_streak, app_base_url, updated_at FROM invite_system_config WHERE id = 1")
        ).mappings().first()
        rules = [
            {
                "id": int(r["id"]),
                "tier_name": r["tier_name"],
                "min_streak_days": int(r["min_streak_days"]),
                "min_engagement_score": int(r["min_engagement_score"]),
                "grant_invites": int(r["grant_invites"]),
                "is_active": bool(r["is_active"]),
                "sort_order": int(r["sort_order"] or 0),
            }
            for r in conn.execute(
                text("SELECT id, tier_name, min_streak_days, min_engagement_score, grant_invites, is_active, sort_order FROM invite_tier_rules ORDER BY min_streak_days ASC, id ASC")
            ).mappings().all()
        ]
    # Explicit env override if test sets INVITE_ONLY_MODE=false dynamically
    env_override = os.getenv("INVITE_ONLY_MODE")
    iom = bool(cfg["invite_only_mode"]) if cfg else True
    if env_override is not None and env_override.strip():
        iom = env_override.strip().lower() in {"1", "true", "yes", "on"}
    base_url = ((cfg["app_base_url"] if cfg else None) or _default_app_base_url()).strip().rstrip("/")
    return {
        "invite_only_mode": iom,
        "default_batch_name": (cfg["default_batch_name"] if cfg else "Batch 1") or "Batch 1",
        "min_daily_turns_for_streak": int(cfg["min_daily_turns_for_streak"] if cfg else 2) or 2,
        "app_base_url": base_url,
        "rules": rules,
    }


def build_invite_share_url(code: str, app_base_url: Optional[str] = None) -> str:
    base = (app_base_url or get_invite_system_config().get("app_base_url") or _default_app_base_url()).strip().rstrip("/")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}invite={code}"


def update_invite_system_config(
    invite_only_mode: Optional[bool] = None,
    default_batch_name: Optional[str] = None,
    min_daily_turns_for_streak: Optional[int] = None,
    app_base_url: Optional[str] = None,
    rules: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    _ensure_invite_tables()
    is_pg = db.engine.dialect.name == "postgresql"
    with db.engine.begin() as conn:
        if invite_only_mode is not None:
            conn.execute(
                text("UPDATE invite_system_config SET invite_only_mode = :iom, updated_at = CURRENT_TIMESTAMP WHERE id = 1"),
                {"iom": (bool(invite_only_mode) if is_pg else (1 if invite_only_mode else 0))},
            )
        if default_batch_name is not None and default_batch_name.strip():
            conn.execute(
                text("UPDATE invite_system_config SET default_batch_name = :bn, updated_at = CURRENT_TIMESTAMP WHERE id = 1"),
                {"bn": default_batch_name.strip()[:64]},
            )
        if min_daily_turns_for_streak is not None:
            conn.execute(
                text("UPDATE invite_system_config SET min_daily_turns_for_streak = :mt, updated_at = CURRENT_TIMESTAMP WHERE id = 1"),
                {"mt": max(1, min(20, int(min_daily_turns_for_streak)))},
            )
        if app_base_url is not None and app_base_url.strip():
            clean_url = app_base_url.strip().rstrip("/")[:300]
            if clean_url.startswith(("http://", "https://")):
                conn.execute(
                    text("UPDATE invite_system_config SET app_base_url = :abu, updated_at = CURRENT_TIMESTAMP WHERE id = 1"),
                    {"abu": clean_url},
                )
        if isinstance(rules, list) and len(rules) > 0:
            conn.execute(text("DELETE FROM invite_tier_rules"))
            for idx, r in enumerate(rules, start=1):
                t_name = str(r.get("tier_name") or f"Tier {idx}").strip()[:80]
                d_req = max(1, int(r.get("min_streak_days") or 1))
                s_req = max(0, int(r.get("min_engagement_score") or 0))
                grants = max(0, int(r.get("grant_invites") or 0))
                act = bool(r.get("is_active", True))
                conn.execute(
                    text("""
                        INSERT INTO invite_tier_rules (tier_name, min_streak_days, min_engagement_score, grant_invites, is_active, sort_order)
                        VALUES (:tn, :dr, :sr, :g, :act, :ord)
                    """),
                    {"tn": t_name, "dr": d_req, "sr": s_req, "g": grants, "act": (act if is_pg else (1 if act else 0)), "ord": idx},
                )
    return get_invite_system_config()


def _resolve_uid_and_access(chat_id: int) -> Tuple[Optional[int], str, str]:
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, access_status, cohort_batch FROM users WHERE telegram_chat_id = :c"),
            {"c": cid},
        ).first()
    if not row:
        return None, "active", "founder_batch"
    return int(row[0]), str(row[1] or "active").lower(), str(row[2] or "founder_batch")


def is_user_batch_active(chat_id: int) -> Tuple[bool, str]:
    """
    Determine if user can access AI & workspace features.
    Demo sandbox (100000001) is always active for product exploration.
    When invite_only_mode is False, all users except explicitly 'revoked' are active.
    """
    cid = db.canonical_chat_id(chat_id)
    if cid == 100000001:
        return True, "active"
    cfg = get_invite_system_config()
    _, status, _ = _resolve_uid_and_access(cid)
    if status == "revoked":
        return False, "revoked"
    if not cfg["invite_only_mode"]:
        return True, status
    return status == "active", status


def ensure_user_access_on_signup(chat_id: int, is_brand_new_user: bool = False) -> str:
    """
    When invite_only_mode is ON and a brand-new user registers via OTP (excluding sandbox 100000001),
    place them on 'waitlisted' until they redeem an invite code or get approved in Admin.
    """
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    if cid == 100000001:
        return "active"
    cfg = get_invite_system_config()
    if not is_brand_new_user or not cfg["invite_only_mode"]:
        _, st, _ = _resolve_uid_and_access(cid)
        return st
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET access_status = 'waitlisted', cohort_batch = 'waitlist' WHERE telegram_chat_id = :c AND (access_status IS NULL OR access_status = 'active') AND invited_by_user_id IS NULL"),
            {"c": cid},
        )
    return "waitlisted"


def _is_meaningful_message(user_text: str, action_count: int) -> bool:
    if action_count > 0:
        return True
    cleaned = re.sub(r"[^\w\s]", "", (user_text or "").strip().lower())
    if not cleaned or len(cleaned) < 4:
        return False
    if cleaned in _TRIVIAL_SPAM_SET:
        return False
    return True


def record_user_engagement(
    chat_id: int,
    user_text: str = "",
    actions_saved: int = 0,
    custom_points: int = 0,
) -> Dict[str, Any]:
    """
    Anti-spam streak & engagement progression engine.
    Evaluates daily qualification and atomically unlocks higher invite tiers cleanly.
    """
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    db.ensure_user(cid)
    uid, _, _ = _resolve_uid_and_access(cid)
    if not uid:
        return {}

    meaningful_turn = 1 if (user_text and _is_meaningful_message(user_text, actions_saved)) else 0
    if meaningful_turn == 0 and actions_saved == 0 and custom_points == 0:
        return {}

    now_ist = timeutil.now(IST)
    today_iso = now_ist.strftime("%Y-%m-%d")
    yesterday_iso = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")

    cfg = get_invite_system_config()
    min_turns_req = int(cfg["min_daily_turns_for_streak"] or 2)
    points_delta = (meaningful_turn * 2) + (int(actions_saved) * 3) + int(custom_points)

    with db.engine.begin() as conn:
        row = conn.execute(
            text("""
                SELECT current_streak_days, longest_streak_days, last_qualified_date,
                       today_date, today_meaningful_turns, today_actions_count,
                       total_meaningful_turns, total_actions_saved, engagement_score,
                       unlocked_invites, manual_invite_bonus, invites_frozen
                FROM user_engagement_stats WHERE user_id = :u
            """),
            {"u": uid},
        ).mappings().first()

        if not row:
            conn.execute(
                text("INSERT INTO user_engagement_stats (user_id, today_date) VALUES (:u, :td)"),
                {"u": uid, "td": today_iso},
            )
            cur_streak = 0
            longest = 0
            last_q = None
            t_turns = 0
            t_actions = 0
            tot_turns = 0
            tot_actions = 0
            score = 0
            unlocked = 0
        else:
            cur_streak = int(row["current_streak_days"] or 0)
            longest = int(row["longest_streak_days"] or 0)
            last_q = row["last_qualified_date"]
            prev_td = row["today_date"]
            t_turns = int(row["today_meaningful_turns"] or 0) if prev_td == today_iso else 0
            t_actions = int(row["today_actions_count"] or 0) if prev_td == today_iso else 0
            tot_turns = int(row["total_meaningful_turns"] or 0)
            tot_actions = int(row["total_actions_saved"] or 0)
            score = int(row["engagement_score"] or 0)
            unlocked = int(row["unlocked_invites"] or 0)

        t_turns += meaningful_turn
        t_actions += int(actions_saved)
        tot_turns += meaningful_turn
        tot_actions += int(actions_saved)
        score += points_delta

        # Qualify today for streak ONLY when anti-spam daily activity bar is reached
        qualified_today = (t_turns >= min_turns_req) or (t_actions >= 1) or (custom_points >= 5)
        if qualified_today and last_q != today_iso:
            if last_q == yesterday_iso:
                cur_streak += 1
            else:
                cur_streak = 1
            longest = max(longest, cur_streak)
            last_q = today_iso

        # Evaluate dynamic admin rules from invite_tier_rules (never hardcoded!)
        prev_unlocked = unlocked
        newly_unlocked_tier_name = None
        for rule in cfg["rules"]:
            if not rule["is_active"]:
                continue
            if cur_streak >= rule["min_streak_days"] and score >= rule["min_engagement_score"]:
                if rule["grant_invites"] > unlocked:
                    unlocked = rule["grant_invites"]
                    newly_unlocked_tier_name = rule["tier_name"]
        newly_unlocked_delta = max(0, unlocked - prev_unlocked)

        conn.execute(
            text("""
                UPDATE user_engagement_stats
                SET current_streak_days = :cs,
                    longest_streak_days = :ls,
                    last_qualified_date = :lq,
                    today_date = :td,
                    today_meaningful_turns = :tt,
                    today_actions_count = :ta,
                    total_meaningful_turns = :tot_t,
                    total_actions_saved = :tot_a,
                    engagement_score = :sc,
                    unlocked_invites = :un,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = :u
            """),
            {
                "cs": cur_streak,
                "ls": longest,
                "lq": last_q,
                "td": today_iso,
                "tt": t_turns,
                "ta": t_actions,
                "tot_t": tot_turns,
                "tot_a": tot_actions,
                "sc": score,
                "un": unlocked,
                "u": uid,
            },
        )
    return {
        "current_streak_days": cur_streak,
        "engagement_score": score,
        "unlocked_invites": unlocked,
        "prev_unlocked_invites": prev_unlocked,
        "newly_unlocked_invites": newly_unlocked_delta,
        "newly_unlocked_tier_name": newly_unlocked_tier_name,
        "app_base_url": cfg["app_base_url"],
    }


def get_user_invite_status(chat_id: int) -> Dict[str, Any]:
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    db.ensure_user(cid)
    uid, access_status, cohort_batch = _resolve_uid_and_access(cid)
    cfg = get_invite_system_config()

    stats = {
        "current_streak_days": 0,
        "longest_streak_days": 0,
        "last_qualified_date": None,
        "today_meaningful_turns": 0,
        "today_actions_count": 0,
        "engagement_score": 0,
        "unlocked_invites": 0,
        "manual_invite_bonus": 0,
        "invites_frozen": False,
    }
    codes = []
    used_or_reserved = 0
    redeemed_referrals = 0

    with db.engine.connect() as conn:
        if uid:
            s_row = conn.execute(
                text("""
                    SELECT current_streak_days, longest_streak_days, last_qualified_date,
                           today_date, today_meaningful_turns, today_actions_count,
                           engagement_score, unlocked_invites, manual_invite_bonus, invites_frozen
                    FROM user_engagement_stats WHERE user_id = :u
                """),
                {"u": uid},
            ).mappings().first()
            today_iso = timeutil.now(IST).strftime("%Y-%m-%d")
            if s_row:
                is_same_day = s_row["today_date"] == today_iso
                stats = {
                    "current_streak_days": int(s_row["current_streak_days"] or 0),
                    "longest_streak_days": int(s_row["longest_streak_days"] or 0),
                    "last_qualified_date": s_row["last_qualified_date"],
                    "today_meaningful_turns": int(s_row["today_meaningful_turns"] or 0) if is_same_day else 0,
                    "today_actions_count": int(s_row["today_actions_count"] or 0) if is_same_day else 0,
                    "engagement_score": int(s_row["engagement_score"] or 0),
                    "unlocked_invites": int(s_row["unlocked_invites"] or 0),
                    "manual_invite_bonus": int(s_row["manual_invite_bonus"] or 0),
                    "invites_frozen": bool(s_row["invites_frozen"]),
                }

            for r in conn.execute(
                text("""
                    SELECT code, status, uses_count, max_uses, redeemed_at, created_at
                    FROM invite_codes WHERE owner_user_id = :u ORDER BY id DESC LIMIT 40
                """),
                {"u": uid},
            ).mappings().all():
                c_status = str(r["status"] or "active")
                if c_status in ("active", "redeemed"):
                    used_or_reserved += 1
                if c_status == "redeemed":
                    redeemed_referrals += 1
                codes.append({
                    "code": r["code"],
                    "share_url": build_invite_share_url(r["code"], cfg["app_base_url"]),
                    "status": c_status,
                    "uses_count": int(r["uses_count"] or 0),
                    "max_uses": int(r["max_uses"] or 1),
                    "redeemed_at": str(r["redeemed_at"] or ""),
                    "created_at": str(r["created_at"] or ""),
                })

    total_quota = 0 if stats["invites_frozen"] else (stats["unlocked_invites"] + stats["manual_invite_bonus"])
    remaining = max(0, total_quota - used_or_reserved)

    # Next milestone hint from live rules
    next_tier = None
    for rule in cfg["rules"]:
        if not rule["is_active"]:
            continue
        if rule["grant_invites"] > stats["unlocked_invites"] or (
            stats["current_streak_days"] < rule["min_streak_days"] or stats["engagement_score"] < rule["min_engagement_score"]
        ):
            next_tier = rule
            break

    active_allowed, _ = is_user_batch_active(cid)
    return {
        "access_status": "active" if active_allowed else access_status,
        "raw_access_status": access_status,
        "cohort_batch": cohort_batch,
        "invite_only_mode": cfg["invite_only_mode"],
        "app_base_url": cfg["app_base_url"],
        "min_daily_turns_for_streak": cfg["min_daily_turns_for_streak"],
        "streak_days": stats["current_streak_days"],
        "longest_streak_days": stats["longest_streak_days"],
        "engagement_score": stats["engagement_score"],
        "today_qualified": stats["last_qualified_date"] == timeutil.now(IST).strftime("%Y-%m-%d"),
        "unlocked_invites": stats["unlocked_invites"],
        "manual_invite_bonus": stats["manual_invite_bonus"],
        "invites_frozen": stats["invites_frozen"],
        "total_invite_quota": total_quota,
        "invites_issued_or_used": used_or_reserved,
        "invites_remaining": remaining,
        "redeemed_referrals": redeemed_referrals,
        "next_tier": next_tier,
        "rules": [r for r in cfg["rules"] if r["is_active"]],
        "codes": codes,
    }


def generate_invite_code(chat_id: int) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    Atomically generates a single-use cryptographic invite code if the user has remaining quota.
    Prevents concurrent over-minting under an ACID transaction.
    """
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    uid, access_status, _ = _resolve_uid_and_access(cid)
    if not uid:
        return False, "Account not found.", None
    active_allowed, _ = is_user_batch_active(cid)
    if not active_allowed:
        return False, "Activate your batch access before generating invites.", None

    is_pg = db.engine.dialect.name == "postgresql"
    alphabet = string.ascii_uppercase + string.digits
    code = "SAPTIC-" + "".join(secrets.choice(alphabet) for _ in range(6))

    with db.engine.begin() as conn:
        if is_pg:
            s_row = conn.execute(
                text("SELECT unlocked_invites, manual_invite_bonus, invites_frozen FROM user_engagement_stats WHERE user_id = :u FOR UPDATE"),
                {"u": uid},
            ).mappings().first()
        else:
            s_row = conn.execute(
                text("SELECT unlocked_invites, manual_invite_bonus, invites_frozen FROM user_engagement_stats WHERE user_id = :u"),
                {"u": uid},
            ).mappings().first()

        if not s_row:
            return False, "Keep chatting continuously to unlock your first invite tier!", None
        if bool(s_row["invites_frozen"]):
            return False, "Invite generation is paused on this account by an administrator.", None

        total_quota = int(s_row["unlocked_invites"] or 0) + int(s_row["manual_invite_bonus"] or 0)
        used = int(conn.execute(
            text("SELECT COUNT(*) FROM invite_codes WHERE owner_user_id = :u AND status IN ('active', 'redeemed')"),
            {"u": uid},
        ).scalar() or 0)
        if used >= total_quota:
            return False, f"Invite quota reached ({used}/{total_quota}). Continue your daily streak to unlock more invites!", None

        conn.execute(
            text("INSERT INTO invite_codes (code, owner_user_id, max_uses, uses_count, status) VALUES (:c, :u, 1, 0, 'active')"),
            {"c": code, "u": uid},
        )
    share_url = build_invite_share_url(code)
    return True, f"Invite {code} generated.", {
        "code": code,
        "share_url": share_url,
        "status": "active",
        "total_quota": total_quota,
        "remaining_after": max(0, total_quota - used - 1),
    }


def redeem_invite_code(chat_id: int, raw_code: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    Atomically redeems a single-use invite code using Compare-And-Swap (`WHERE uses_count < max_uses`)
    so concurrent simultaneous clicks NEVER double-book or race-condition redeem one invite.
    """
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    db.ensure_user(cid)
    uid, cur_status, _ = _resolve_uid_and_access(cid)
    if not uid:
        return False, "Account not found.", None

    code = (raw_code or "").strip().upper()
    if not code or len(code) < 5:
        return False, "Enter a valid invite code.", None

    cfg = get_invite_system_config()
    batch_name = cfg.get("default_batch_name") or "Batch 1"

    with _get_code_lock(code):
        with db.engine.begin() as conn:
            if cur_status == "revoked":
                return False, "This account's access was revoked by an administrator.", None
            # Check if already invited by someone earlier
            existing_u = conn.execute(
                text("SELECT access_status, invited_by_user_id FROM users WHERE id = :u"),
                {"u": uid},
            ).mappings().first()
            if existing_u and existing_u["access_status"] == "active" and existing_u["invited_by_user_id"] is not None:
                return True, "Your account is already active!", {"access_status": "active", "already_active": True}

            # Atomic Compare-And-Swap Update: guarantees only ONE caller succeeds even on simultaneous clicks
            upd = conn.execute(
                text("""
                    UPDATE invite_codes
                    SET uses_count = uses_count + 1,
                        redeemed_by_user_id = :uid,
                        status = CASE WHEN uses_count + 1 >= max_uses THEN 'redeemed' ELSE 'active' END,
                        redeemed_at = CURRENT_TIMESTAMP
                    WHERE code = :code
                      AND status = 'active'
                      AND uses_count < max_uses
                      AND owner_user_id != :uid
                      AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)
                """),
                {"uid": uid, "code": code},
            )
            if upd.rowcount != 1:
                row = conn.execute(
                    text("SELECT owner_user_id, status, uses_count, max_uses FROM invite_codes WHERE code = :code"),
                    {"code": code},
                ).mappings().first()
                if not row:
                    return False, "Invalid invite code.", None
                if int(row["owner_user_id"]) == uid:
                    return False, "You cannot redeem your own invite code.", None
                if row["status"] == "revoked":
                    return False, "This invite code was revoked by the sender.", None
                return False, "This invite code has already been redeemed.", None

            row_owner = conn.execute(
                text("SELECT owner_user_id FROM invite_codes WHERE code = :code"),
                {"code": code},
            ).scalar()

            conn.execute(
                text("UPDATE users SET access_status = 'active', cohort_batch = :bn, invited_by_user_id = :inv WHERE id = :u"),
                {"bn": batch_name, "inv": row_owner, "u": uid},
            )

    return True, f"Welcome to {batch_name}! Your invite has been activated.", {"access_status": "active", "cohort_batch": batch_name}


def revoke_invite_code(chat_id: int, raw_code: str) -> Tuple[bool, str]:
    """Cancel an unredeemed invite code so its quota slot returns to the owner."""
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    uid, _, _ = _resolve_uid_and_access(cid)
    if not uid:
        return False, "Account not found."
    code = (raw_code or "").strip().upper()
    with db.engine.begin() as conn:
        upd = conn.execute(
            text("""
                UPDATE invite_codes
                SET status = 'revoked'
                WHERE code = :c AND owner_user_id = :u AND status = 'active' AND uses_count = 0
            """),
            {"c": code, "u": uid},
        )
        if upd.rowcount != 1:
            return False, "Invite could not be revoked (may already be redeemed or not owned by you)."
    return True, f"Invite {code} revoked; slot restored."


def admin_get_invites_overview() -> Dict[str, Any]:
    _ensure_invite_tables()
    cfg = get_invite_system_config()
    waitlist = []
    users_invites = []
    leaderboard = []
    counts = {"active": 0, "waitlisted": 0, "revoked": 0, "total_codes": 0, "redeemed_codes": 0}

    with db.engine.connect() as conn:
        for r in conn.execute(text("SELECT COALESCE(access_status, 'active') as st, COUNT(*) as cnt FROM users GROUP BY COALESCE(access_status, 'active')")).mappings().all():
            st = str(r["st"] or "active").lower()
            counts[st] = int(r["cnt"] or 0)
        c_row = conn.execute(
            text("SELECT COUNT(*) as tot, SUM(CASE WHEN status = 'redeemed' THEN 1 ELSE 0 END) as red FROM invite_codes")
        ).mappings().first()
        if c_row:
            counts["total_codes"] = int(c_row["tot"] or 0)
            counts["redeemed_codes"] = int(c_row["red"] or 0)

        for r in conn.execute(
            text("""
                SELECT u.id, u.telegram_chat_id, u.username, u.first_name, u.phone_number,
                       u.access_status, u.cohort_batch, u.created_at,
                       s.current_streak_days, s.engagement_score, s.unlocked_invites,
                       s.manual_invite_bonus, s.invites_frozen
                FROM users u
                LEFT JOIN user_engagement_stats s ON s.user_id = u.id
                ORDER BY CASE WHEN u.access_status = 'waitlisted' THEN 0 ELSE 1 END,
                         COALESCE(s.engagement_score, 0) DESC,
                         u.id DESC
                LIMIT 80
            """)
        ).mappings().all():
            item = {
                "id": int(r["id"]),
                "chat_id": int(r["telegram_chat_id"]),
                "username": r["username"] or "",
                "first_name": r["first_name"] or "",
                "phone_number": r["phone_number"] or "",
                "access_status": str(r["access_status"] or "active"),
                "cohort_batch": r["cohort_batch"] or "founder_batch",
                "streak_days": int(r["current_streak_days"] or 0),
                "engagement_score": int(r["engagement_score"] or 0),
                "unlocked_invites": int(r["unlocked_invites"] or 0),
                "manual_invite_bonus": int(r["manual_invite_bonus"] or 0),
                "invites_frozen": bool(r["invites_frozen"]),
                "created_at": str(r["created_at"] or ""),
            }
            if item["access_status"] == "waitlisted":
                waitlist.append(item)
            users_invites.append(item)

        for r in conn.execute(
            text("""
                SELECT u.telegram_chat_id, u.username, u.first_name,
                       COUNT(ic.id) as generated_cnt,
                       SUM(CASE WHEN ic.status = 'redeemed' THEN 1 ELSE 0 END) as redeemed_cnt
                FROM invite_codes ic
                JOIN users u ON u.id = ic.owner_user_id
                GROUP BY u.id, u.telegram_chat_id, u.username, u.first_name
                ORDER BY redeemed_cnt DESC, generated_cnt DESC
                LIMIT 15
            """)
        ).mappings().all():
            leaderboard.append({
                "chat_id": int(r["telegram_chat_id"]),
                "username": r["username"] or "",
                "first_name": r["first_name"] or "",
                "generated": int(r["generated_cnt"] or 0),
                "redeemed": int(r["redeemed_cnt"] or 0),
            })

    return {
        "config": cfg,
        "counts": counts,
        "waitlist": waitlist,
        "users": users_invites,
        "leaderboard": leaderboard,
    }


def admin_user_invite_action(
    chat_id: int,
    action: str,
    bonus_invites: int = 0,
    batch_name: Optional[str] = None,
) -> Tuple[bool, str]:
    _ensure_invite_tables()
    cid = db.canonical_chat_id(chat_id)
    db.ensure_user(cid)
    uid, _, _ = _resolve_uid_and_access(cid)
    if not uid:
        return False, "User not found."

    is_pg = db.engine.dialect.name == "postgresql"
    with db.engine.begin() as conn:
        if action == "approve_batch":
            bn = (batch_name or get_invite_system_config()["default_batch_name"] or "Batch 1").strip()[:64]
            conn.execute(
                text("UPDATE users SET access_status = 'active', cohort_batch = :bn WHERE id = :u"),
                {"bn": bn, "u": uid},
            )
            return True, f"User {cid} approved into {bn}."
        if action == "waitlist_user":
            conn.execute(text("UPDATE users SET access_status = 'waitlisted', cohort_batch = 'waitlist' WHERE id = :u"), {"u": uid})
            return True, f"User {cid} moved to waitlist."
        if action == "revoke_access":
            conn.execute(text("UPDATE users SET access_status = 'revoked' WHERE id = :u"), {"u": uid})
            return True, f"Access revoked for user {cid}."
        if action in ("grant_bonus_invites", "freeze_invites", "unfreeze_invites"):
            exists = conn.execute(text("SELECT user_id FROM user_engagement_stats WHERE user_id = :u"), {"u": uid}).first()
            if not exists:
                conn.execute(text("INSERT INTO user_engagement_stats (user_id) VALUES (:u)"), {"u": uid})
            if action == "grant_bonus_invites":
                delta = int(bonus_invites)
                conn.execute(
                    text("""
                        UPDATE user_engagement_stats
                        SET manual_invite_bonus = CASE
                            WHEN COALESCE(manual_invite_bonus, 0) + :d < 0 THEN 0
                            ELSE COALESCE(manual_invite_bonus, 0) + :d
                        END,
                        updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = :u
                    """),
                    {"d": delta, "u": uid},
                )
                return True, f"Adjusted bonus invites by {delta:+d} for user {cid}."
            frozen_val = True if action == "freeze_invites" else False
            conn.execute(
                text("UPDATE user_engagement_stats SET invites_frozen = :fv, updated_at = CURRENT_TIMESTAMP WHERE user_id = :u"),
                {"fv": (frozen_val if is_pg else (1 if frozen_val else 0)), "u": uid},
            )
            return True, f"Invites {'frozen' if frozen_val else 'unfrozen'} for user {cid}."

    return False, "Unsupported invite admin action."
