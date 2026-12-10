"""
Trusted Proxy IP Parsing & Persistent Multi-Layer Rate Limiting (`security/rate_limiter.py`).
- Right-to-left `X-Forwarded-For` inspection prevents client header spoofing.
- Lightweight PostgreSQL/SQLite `rate_limit_buckets` store + bounded L1 memory cache (<1 MB RAM)
  so counters persist across Render restarts and enforce HTTP 429 + `Retry-After`.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Dict, Optional, Tuple

from fastapi import HTTPException, Request
from sqlalchemy import text

from core.cache import BoundedTTLCache

logger = logging.getLogger("security.rate_limiter")

_RATE_TABLE_ENGINE_ID: Optional[int] = None
_TABLE_LOCK = threading.Lock()
_LAST_PRUNE_TS = 0.0


def get_trusted_client_ip(request: Optional[Request]) -> str:
    """
    Extracts real client IP safely behind trusted reverse proxies (Render / Cloudflare).
    Parses `X-Forwarded-For` from **right to left** skipping `TRUSTED_PROXY_COUNT` hops
    so an attacker prepending fake `X-Forwarded-For: 1.2.3.4` cannot spoof their identity.
    """
    if not request:
        return "unknown"

    cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if cf_ip and _truthy_env_flag("TRUST_CLOUDFLARE_IP", False):
        return cf_ip

    try:
        trusted_hops = max(1, int(os.getenv("TRUSTED_PROXY_COUNT", "1")))
    except (TypeError, ValueError):
        trusted_hops = 1

    forwarded = (request.headers.get("X-Forwarded-For") or "").strip()
    if forwarded:
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if hops:
            # Right-to-left selection: last `trusted_hops` entries are proxy appends;
            # pick the client hop right before them (or leftmost if fewer hops exist).
            idx = max(0, len(hops) - trusted_hops)
            return hops[idx]

    x_real = (request.headers.get("X-Real-IP") or "").strip()
    if x_real:
        return x_real

    return request.client.host if request.client and request.client.host else "unknown"


def _truthy_env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _ensure_rate_limit_table() -> None:
    global _RATE_TABLE_ENGINE_ID
    import db

    cur_id = id(db.engine)
    if _RATE_TABLE_ENGINE_ID == cur_id:
        return
    with _TABLE_LOCK:
        if _RATE_TABLE_ENGINE_ID == cur_id:
            return
        try:
            is_pg = db.engine.dialect.name == "postgresql"
            with db.engine.begin() as conn:
                if is_pg:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS rate_limit_buckets (
                            bucket_key VARCHAR(128) PRIMARY KEY,
                            window_start DOUBLE PRECISION NOT NULL,
                            hit_count INTEGER NOT NULL DEFAULT 1,
                            expires_at DOUBLE PRECISION NOT NULL
                        )
                    """))
                else:
                    conn.execute(text("""
                        CREATE TABLE IF NOT EXISTS rate_limit_buckets (
                            bucket_key TEXT PRIMARY KEY,
                            window_start REAL NOT NULL,
                            hit_count INTEGER NOT NULL DEFAULT 1,
                            expires_at REAL NOT NULL
                        )
                    """))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS idx_rate_limit_expires "
                    "ON rate_limit_buckets (expires_at)"
                ))
            _RATE_TABLE_ENGINE_ID = cur_id
        except Exception as exc:
            logger.warning("_ensure_rate_limit_table notice: %s", type(exc).__name__)


class PersistentRateLimiter:
    """
    Thread-safe rate limiter backed by PostgreSQL/SQLite fixed/sliding buckets
    plus bounded in-memory fast tracking (512 MB Render friendly).
    """

    def __init__(self, max_requests: int = 60, window_seconds: int = 60, namespace: str = "default"):
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1, int(window_seconds))
        self.namespace = namespace
        self._l1 = BoundedTTLCache(
            f"rate_limiter.{namespace}.{self.max_requests}.{self.window_seconds}",
            maxsize=256,
            ttl=max(float(self.window_seconds) * 2.0, 120.0),
        )
        self._lock = threading.Lock()

    def _bucket_id(self, key: str) -> str:
        digest = hashlib.sha256(f"{self.namespace}:{key}".encode("utf-8")).hexdigest()[:40]
        return f"rl:{self.namespace[:16]}:{digest}"

    def is_allowed(self, key: str) -> Tuple[bool, int]:
        """Returns (allowed, retry_after_seconds)."""
        now = time.time()
        cutoff = now - self.window_seconds

        # Optional fast L1 tracking combined with durable DB persistence
        persist = _truthy_env_flag("PERSISTENT_RATE_LIMITER_DB", default=True)
        if not persist:
            return self._check_memory_only(key, now, cutoff)

        bucket_key = self._bucket_id(key)
        _ensure_rate_limit_table()
        try:
            import db
            global _LAST_PRUNE_TS
            with self._lock:
                with db.engine.begin() as conn:
                    row = conn.execute(
                        text("SELECT window_start, hit_count, expires_at FROM rate_limit_buckets WHERE bucket_key = :k"),
                        {"k": bucket_key},
                    ).first()

                    if row is None or float(row[2]) <= now or float(row[0]) <= cutoff:
                        new_exp = now + self.window_seconds
                        conn.execute(
                            text("""
                                INSERT INTO rate_limit_buckets (bucket_key, window_start, hit_count, expires_at)
                                VALUES (:k, :ws, 1, :exp)
                                ON CONFLICT (bucket_key) DO UPDATE
                                SET window_start = :ws, hit_count = 1, expires_at = :exp
                            """),
                            {"k": bucket_key, "ws": now, "exp": new_exp},
                        )
                        if now - _LAST_PRUNE_TS > 120.0:
                            _LAST_PRUNE_TS = now
                            conn.execute(
                                text("DELETE FROM rate_limit_buckets WHERE expires_at <= :now"),
                                {"now": now},
                            )
                        return True, 0

                    win_start = float(row[0])
                    cur_hits = int(row[1])
                    if cur_hits >= self.max_requests:
                        retry_after = max(1, int(win_start + self.window_seconds - now))
                        return False, retry_after

                    conn.execute(
                        text("UPDATE rate_limit_buckets SET hit_count = hit_count + 1 WHERE bucket_key = :k"),
                        {"k": bucket_key},
                    )
                    return True, 0
        except Exception as exc:
            logger.debug("PersistentRateLimiter fallback to memory (%s)", type(exc).__name__)
            return self._check_memory_only(key, now, cutoff)

    def _check_memory_only(self, key: str, now: float, cutoff: float) -> Tuple[bool, int]:
        with self._lock:
            timestamps = self._l1.get(key) or []
            fresh = [t for t in timestamps if t > cutoff]
            if len(fresh) >= self.max_requests:
                oldest = fresh[0]
                retry_after = max(1, int(oldest + self.window_seconds - now))
                self._l1[key] = fresh
                return False, retry_after
            fresh.append(now)
            self._l1[key] = fresh
            return True, 0

    def check_request(self, request: Optional[Request], key_override: Optional[str] = None) -> None:
        key = key_override or get_trusted_client_ip(request)
        allowed, retry_after = self.is_allowed(key)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Maximum {self.max_requests} requests per {self.window_seconds}s.",
                headers={"Retry-After": str(retry_after)},
            )

    def reset(self) -> None:
        with self._lock:
            self._l1.clear()
            try:
                import db
                prefix = f"rl:{self.namespace[:16]}:%"
                with db.engine.begin() as conn:
                    conn.execute(
                        text("DELETE FROM rate_limit_buckets WHERE bucket_key LIKE :p"),
                        {"p": prefix},
                    )
            except Exception:
                pass


# Tiered multi-layer limiters (strictest on auth/OTP/AI/upload, relaxed on reads)
admin_auth_limiter = PersistentRateLimiter(max_requests=5, window_seconds=300, namespace="admin_auth")
otp_start_limiter = PersistentRateLimiter(max_requests=8, window_seconds=600, namespace="otp_start")
otp_verify_limiter = PersistentRateLimiter(max_requests=12, window_seconds=300, namespace="otp_verify")
ai_chat_limiter = PersistentRateLimiter(max_requests=30, window_seconds=60, namespace="ai_chat")
upload_limiter = PersistentRateLimiter(max_requests=15, window_seconds=60, namespace="upload")
tts_limiter = PersistentRateLimiter(max_requests=20, window_seconds=60, namespace="tts")
webhook_route_limiter = PersistentRateLimiter(max_requests=60, window_seconds=60, namespace="webhook")
read_route_limiter = PersistentRateLimiter(max_requests=120, window_seconds=60, namespace="api_read")

_ROUTE_TIER_LIMITERS: Dict[str, PersistentRateLimiter] = {
    "admin_auth": admin_auth_limiter,
    "ai_chat": ai_chat_limiter,
    "upload": upload_limiter,
    "tts": tts_limiter,
    "read": read_route_limiter,
}


def check_tiered_route_limit(request: Request, chat_id: Optional[int] = None) -> None:
    """Applies per-IP and per-user tiered rate limiting based on HTTP route sensitivity."""
    if os.getenv("DISABLE_ROUTE_RATE_LIMITS", "").strip() == "1":
        return
    if os.getenv("TESTING", "").strip() == "1" and os.getenv("ENABLE_ROUTE_RATE_LIMITS", "").strip() != "1":
        return
    path = request.url.path.lower()
    method = request.method.upper()
    client_ip = get_trusted_client_ip(request)

    if path.startswith("/api/v1/admin/auth/login") or path.startswith("/api/v1/admin/auth/setup"):
        return  # Handled specifically per admin_id+IP in admin router
    if path.startswith("/api/v1/chat/document") or path.startswith("/api/v1/chat/scan") or path.startswith("/api/v1/chat/voice") or path.startswith("/api/memories/upload"):
        tier = "upload"
    elif path.startswith("/api/v1/chat") or path == "/web/chat" or path == "/api/chat":
        tier = "ai_chat"
    elif path.startswith("/api/assistant/tts") or path.startswith("/api/assistant/briefing/audio"):
        tier = "tts"
    elif method == "GET" and path.startswith("/api/"):
        tier = "read"
    else:
        return

    limiter = _ROUTE_TIER_LIMITERS[tier]
    # Per-IP limit always enforced
    limiter.check_request(request, key_override=f"{tier}:ip:{client_ip}")
    # Per-user limit enforced when authenticated chat_id known
    if chat_id is not None:
        limiter.check_request(request, key_override=f"{tier}:uid:{int(chat_id)}")
