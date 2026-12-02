"""
SapticAI Production Security Controls
------------------------------------
- Cryptographic HMAC-SHA256 signed user session tokens (sapp_...)
- Environment-controlled dev/test bypass flags (strict & closed by default)
- Brute-force rate limiters for Admin Login & Telegram OTP verification
- Real client IP extraction behind Render/Cloudflare proxies
"""

import os
import time
import hmac
import json
import base64
import hashlib
import secrets
from typing import Optional, Dict, Any

from fastapi import Request
from core.rate_limiter import WebhookRateLimiter

_EPHEMERAL_APP_SECRET = secrets.token_hex(32)


def _truthy_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def is_unverified_chat_id_allowed() -> bool:
    """
    Production default MUST remain False.
    Only returns True when ALLOW_UNVERIFIED_CHAT_ID=true is explicitly set for local dev/legacy unit tests.
    """
    return _truthy_env("ALLOW_UNVERIFIED_CHAT_ID", default=False)


def is_debug_routes_enabled() -> bool:
    """Debug endpoints are dark in production unless ENABLE_DEBUG_ROUTES=true."""
    return _truthy_env("ENABLE_DEBUG_ROUTES", default=False)


def is_admin_panel_enabled() -> bool:
    """Admin console can be disabled on public edge tiers via ENABLE_ADMIN_PANEL=false."""
    return _truthy_env("ENABLE_ADMIN_PANEL", default=True)


def get_client_ip(request: Optional[Request]) -> str:
    if not request:
        return "unknown"
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded:
        first_hop = forwarded.split(",")[0].strip()
        if first_hop:
            return first_hop
    real_ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Real-IP")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    return request.client.host if request.client and request.client.host else "unknown"


def is_admin_ip_allowed(request: Optional[Request]) -> bool:
    """
    If ADMIN_ALLOWED_IPS (comma-separated) is configured, enforce strict IP allowlist.
    If unset/empty, IP allowlisting is not active.
    """
    raw = os.getenv("ADMIN_ALLOWED_IPS", "").strip()
    if not raw:
        return True
    allowed = {ip.strip() for ip in raw.split(",") if ip.strip()}
    if not allowed:
        return True
    return get_client_ip(request) in allowed


def _app_signing_secret() -> bytes:
    sec = (
        os.getenv("APP_SESSION_SECRET")
        or os.getenv("ADMIN_JWT_SECRET")
        or os.getenv("AES_SECRET_KEY")
        or os.getenv("WEBHOOK_SECRET")
        or _EPHEMERAL_APP_SECRET
    )
    return sec.encode("utf-8")


def issue_user_token(chat_id: int, scope: str = "app", ttl_seconds: int = 2592000, session_version: int = 1) -> str:
    """Issue a signed HMAC-SHA256 user session Bearer token (`sapp_...`) bound to session_version."""
    now = int(time.time())
    payload = {
        "cid": int(chat_id),
        "scope": scope,
        "sv": int(session_version),
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    raw_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    sig = hmac.new(_app_signing_secret(), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"sapp_{raw_b64}.{sig}"


def decode_user_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify signature and expiration of an issued `sapp_...` user session token."""
    if not token or not token.startswith("sapp_") or "." not in token:
        return None
    try:
        body_part, sig = token[5:].split(".", 1)
        expected_sig = hmac.new(_app_signing_secret(), body_part.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        pad = "=" * ((4 - len(body_part) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(body_part + pad).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        if data.get("cid") is None:
            return None
        return data
    except Exception:
        return None


# Shared rate limiters (reusing thread-safe WebhookRateLimiter)
admin_login_limiter = WebhookRateLimiter(max_requests=5, window_seconds=300)
otp_start_limiter = WebhookRateLimiter(max_requests=8, window_seconds=600)
otp_verify_limiter = WebhookRateLimiter(max_requests=12, window_seconds=300)
