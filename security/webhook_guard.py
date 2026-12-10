"""
Webhook Signature Verification, Freshness Validation & Replay Idempotency (`security/webhook_guard.py`).
- Constant-time Telegram main & OTP webhook secret validation
- WhatsApp X-Hub-Signature-256 HMAC-SHA256 verification
- Bounded PostgreSQL/SQLite `processed_webhook_events` deduplication with automatic TTL cleanup
- Single-use OAuth `jti` nonce consumption
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import text

from core.cache import BoundedTTLCache
from core.security import is_production_env

logger = logging.getLogger("security.webhook_guard")

_WEBHOOK_TABLE_ENGINE_ID: Optional[int] = None
_TABLE_LOCK = threading.Lock()
_REPLAY_L1_CACHE = BoundedTTLCache("security.webhook_replay_l1", maxsize=512, ttl=900)
_LAST_CLEANUP_TS = 0.0


def ensure_webhook_events_table() -> None:
    """Idempotently creates the bounded `processed_webhook_events` deduplication table."""
    global _WEBHOOK_TABLE_ENGINE_ID
    import db

    cur_id = id(db.engine)
    if _WEBHOOK_TABLE_ENGINE_ID == cur_id:
        return
    with _TABLE_LOCK:
        if _WEBHOOK_TABLE_ENGINE_ID == cur_id:
            return
        try:
            is_pg = db.engine.dialect.name == "postgresql"
            with db.engine.begin() as conn:
                if is_pg:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS processed_webhook_events (
                            event_key VARCHAR(160) PRIMARY KEY,
                            channel VARCHAR(32) NOT NULL DEFAULT 'telegram',
                            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            expires_at TIMESTAMPTZ NOT NULL
                        )
                    """))
                else:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS processed_webhook_events (
                            event_key TEXT PRIMARY KEY,
                            channel TEXT NOT NULL DEFAULT 'telegram',
                            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            expires_at TIMESTAMP NOT NULL
                        )
                    """))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS idx_processed_webhook_expires "
                    "ON processed_webhook_events (expires_at)"
                ))
            _WEBHOOK_TABLE_ENGINE_ID = cur_id
        except Exception as exc:
            logger.warning("ensure_webhook_events_table notice: %s", type(exc).__name__)


def verify_telegram_webhook_secret(header_secret: Optional[str], expected_secret: Optional[str] = None) -> bool:
    """Verifies Telegram `X-Telegram-Bot-Api-Secret-Token` in constant time (fails closed)."""
    secret = (expected_secret if expected_secret is not None else os.getenv("WEBHOOK_SECRET") or "").strip()
    if not secret or not header_secret:
        return False
    return secrets.compare_digest(header_secret.strip(), secret)


def verify_otp_webhook_secret(header_secret: Optional[str]) -> bool:
    """
    Verifies OTP webhook `X-Telegram-Bot-Api-Secret-Token`.
    In production, strictly fails closed if neither TELEGRAM_OTP_WEBHOOK_SECRET nor WEBHOOK_SECRET is set.
    """
    secret = (
        os.getenv("TELEGRAM_OTP_WEBHOOK_SECRET")
        or os.getenv("OTP_WEBHOOK_SECRET")
        or ""
    ).strip()
    if not secret:
        # In production require explicit secret (TELEGRAM_OTP_WEBHOOK_SECRET or WEBHOOK_SECRET)
        fallback = (os.getenv("WEBHOOK_SECRET") or "").strip() if is_production_env() else ""
        secret = fallback
    if not secret:
        return not is_production_env()
    if not header_secret:
        return False
    return secrets.compare_digest(header_secret.strip(), secret)


def verify_whatsapp_signature(
    raw_body: bytes,
    signature_header: Optional[str],
    app_secret: Optional[str] = None,
) -> bool:
    """
    Verifies Meta / WhatsApp Cloud API `X-Hub-Signature-256: sha256=<hex>` over raw request body.
    Fails closed when secret is missing or signature mismatches.
    """
    secret = (app_secret if app_secret is not None else os.getenv("WHATSAPP_APP_SECRET") or "").strip()
    if not secret or not signature_header:
        return False
    hdr = signature_header.strip()
    if not hdr.lower().startswith("sha256="):
        return False
    supplied_hex = hdr[7:].strip().lower()
    expected_hex = hmac.new(secret.encode("utf-8"), raw_body or b"", hashlib.sha256).hexdigest().lower()
    return hmac.compare_digest(supplied_hex, expected_hex)


def validate_webhook_timestamp_strict(
    update_dict: dict,
    max_age_seconds: int = 300,
    max_future_skew_seconds: int = 30,
    require_timestamp: Optional[bool] = None,
) -> bool:
    """
    Strict timestamp freshness validation for webhook updates.
    In production (`require_timestamp=True`), missing timestamps are rejected rather than passed blindly.
    """
    if not isinstance(update_dict, dict):
        return False
    must_have_ts = is_production_env() if require_timestamp is None else bool(require_timestamp)
    msg = (
        update_dict.get("message")
        or update_dict.get("edited_message")
        or (update_dict.get("callback_query") or {}).get("message")
    )
    if not isinstance(msg, dict):
        return not must_have_ts

    msg_date = msg.get("date")
    if msg_date is None or not isinstance(msg_date, (int, float)):
        return not must_have_ts

    now_ts = time.time()
    age = now_ts - float(msg_date)
    if age > max_age_seconds or age < -abs(max_future_skew_seconds):
        return False
    return True


def _maybe_prune_expired_events(now_utc: datetime) -> None:
    global _LAST_CLEANUP_TS
    now_mono = time.time()
    if now_mono - _LAST_CLEANUP_TS < 60.0:
        return
    _LAST_CLEANUP_TS = now_mono
    try:
        import db
        with db.engine.begin() as conn:
            conn.execute(
                text("DELETE FROM processed_webhook_events WHERE expires_at <= :now"),
                {"now": now_utc},
            )
    except Exception:
        pass


def claim_webhook_event(
    event_key: str,
    *,
    channel: str = "telegram",
    ttl_seconds: int = 86400,
    fail_closed_on_db_error: bool = False,
) -> bool:
    """
    Atomically claims a unique webhook event key or single-use OAuth nonce (`jti`).
    Returns True if newly claimed (process it), False if duplicate replay (skip/reject).
    """
    clean_key = (event_key or "").strip()[:160]
    if not clean_key:
        return True

    now_ts = time.time()
    if clean_key in _REPLAY_L1_CACHE:
        return False

    ensure_webhook_events_table()
    now_utc = datetime.now(timezone.utc)
    exp_utc = now_utc + timedelta(seconds=max(60, int(ttl_seconds)))

    try:
        import db
        is_pg = db.engine.dialect.name == "postgresql"
        with db.engine.begin() as conn:
            # Purge if an old key with the exact same event_key already expired
            conn.execute(
                text("DELETE FROM processed_webhook_events WHERE event_key = :k AND expires_at <= :now"),
                {"k": clean_key, "now": now_utc},
            )
            params = {"k": clean_key, "ch": channel[:32], "now": now_utc, "exp": exp_utc}
            if is_pg:
                row = conn.execute(
                    text("""
                        INSERT INTO processed_webhook_events (event_key, channel, created_at, expires_at)
                        VALUES (:k, :ch, :now, :exp)
                        ON CONFLICT (event_key) DO NOTHING
                        RETURNING event_key
                    """),
                    params,
                ).first()
                claimed = row is not None
            else:
                cur = conn.execute(
                    text("""
                        INSERT OR IGNORE INTO processed_webhook_events (event_key, channel, created_at, expires_at)
                        VALUES (:k, :ch, :now, :exp)
                    """),
                    params,
                )
                claimed = getattr(cur, "rowcount", 0) > 0

        _maybe_prune_expired_events(now_utc)
        if claimed:
            _REPLAY_L1_CACHE[clean_key] = now_ts
        return claimed
    except Exception as exc:
        logger.warning("claim_webhook_event error: %s", type(exc).__name__)
        if fail_closed_on_db_error:
            return False
        # Safe single-instance L1 fallback if DB unavailable
        if clean_key in _REPLAY_L1_CACHE:
            return False
        _REPLAY_L1_CACHE[clean_key] = now_ts
        return True


def consume_oauth_jti(jti: str, provider: str, ttl_seconds: int = 700) -> bool:
    """
    Single-use OAuth `jti` nonce consumer.
    Returns True on first valid callback consumption, False on replay.
    """
    clean_jti = (jti or "").strip()
    if not clean_jti:
        return False
    event_key = f"oauth:{provider.lower()}:{clean_jti}"
    return claim_webhook_event(
        event_key,
        channel=f"oauth_{provider.lower()}",
        ttl_seconds=ttl_seconds,
        fail_closed_on_db_error=is_production_env(),
    )


def clear_webhook_replay_cache() -> None:
    """Clears L1 and DB deduplication state (used between isolated unit tests)."""
    _REPLAY_L1_CACHE.clear()
    try:
        import db
        with db.engine.begin() as conn:
            conn.execute(text("DELETE FROM processed_webhook_events"))
    except Exception:
        pass
