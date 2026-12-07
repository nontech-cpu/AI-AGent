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


def is_production_env() -> bool:
    """True when running in a deployed production environment (Render or explicit prod env)."""
    return (
        os.getenv("ENV", "").strip().lower() == "production"
        or os.getenv("RENDER", "").strip().lower() == "true"
        or os.getenv("ENVIRONMENT", "").strip().lower() == "production"
        or os.getenv("APP_ENV", "").strip().lower() == "production"
    )


def get_allowed_cors_origins() -> list:
    """Build explicit CORS origin allowlist from configuration without wildcard hosting domains."""
    from urllib.parse import urlparse

    origins: list[str] = []

    def _add(origin_or_url: str) -> None:
        raw = (origin_or_url or "").strip().rstrip("/")
        if not raw:
            return
        parsed = urlparse(raw)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            norm = f"{parsed.scheme}://{parsed.netloc}"
        else:
            norm = raw
        if norm and norm not in origins:
            origins.append(norm)

    if not is_production_env() or _truthy_env("ALLOW_LOCALHOST_CORS", default=False):
        for local in (
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ):
            _add(local)

    for env_key in ("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL", "FRONTEND_URL", "FRONTEND_CONNECT_URL"):
        _add(os.getenv(env_key, ""))

    _add("https://sapticai.shapebytes.com")

    for item in os.getenv("ALLOWED_ORIGINS", "").split(","):
        _add(item)

    return origins


def get_allowed_cors_origin_regex() -> Optional[str]:
    """
    Never enable wildcard hosting platform regexes (*.netlify.app, *.vercel.app, etc.) by default.
    Allows localhost/127.0.0.1 in non-production unless overridden by ALLOWED_ORIGIN_REGEX.
    """
    explicit = os.getenv("ALLOWED_ORIGIN_REGEX", "").strip()
    if explicit:
        return explicit
    if not is_production_env():
        return r"^http://(localhost|127\.0\.0\.1)(:\d+)?$"
    return None


def get_frontend_connect_url() -> str:
    """Resolve the connect page URL purely from configured environment variables."""
    explicit = os.getenv("FRONTEND_CONNECT_URL", "").strip()
    if explicit:
        return explicit
    frontend = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    if frontend:
        return f"{frontend}/connect.html"
    public_base = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if public_base:
        return f"{public_base}/connect.html"
    return "/connect.html"


def _app_signing_secret() -> bytes:
    sec = (
        os.getenv("APP_SESSION_SECRET")
        or os.getenv("ADMIN_JWT_SECRET")
        or os.getenv("AES_SECRET_KEY")
        or os.getenv("WEBHOOK_SECRET")
    )
    if sec and sec.strip():
        return sec.strip().encode("utf-8")
    if is_production_env():
        raise RuntimeError(
            "Production security requirement: signing secret missing "
            "(set APP_SESSION_SECRET, ADMIN_JWT_SECRET, AES_SECRET_KEY, or WEBHOOK_SECRET)."
        )
    return _EPHEMERAL_APP_SECRET.encode("utf-8")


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
