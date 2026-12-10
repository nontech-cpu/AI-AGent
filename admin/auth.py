"""
Admin Authentication, Cookie/CSRF Enforcement, Bootstrap Guard, Lockout & Session Revocation (`admin/auth.py`).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response
from sqlalchemy import text

from core.security import is_admin_ip_allowed, is_admin_panel_enabled, is_production_env
from security.rate_limiter import get_trusted_client_ip

ADMIN_SESSION_COOKIE = "saptic_admin_session"
ADMIN_CSRF_COOKIE = "saptic_admin_csrf"
_EPHEMERAL_ADMIN_SECRET = secrets.token_hex(32)
_LOCKOUT_THRESHOLD = 5
_LOCKOUT_SECONDS = 300


def get_admin_signing_secret() -> bytes:
    """
    Returns HMAC signing key for admin sessions.
    In production, strictly requires dedicated `ADMIN_JWT_SECRET` (fails closed).
    """
    dedicated = (os.getenv("ADMIN_JWT_SECRET") or "").strip()
    if dedicated:
        return dedicated.encode("utf-8")
    if is_production_env():
        raise RuntimeError("CRITICAL SECURITY ERROR: ADMIN_JWT_SECRET must be set in production.")
    fallback = (
        os.getenv("AES_SECRET_KEY")
        or os.getenv("WEBHOOK_SECRET")
        or _EPHEMERAL_ADMIN_SECRET
    )
    return fallback.encode("utf-8")


def hash_admin_password(password: str, salt_hex: Optional[str] = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 150_000)
    return f"pbkdf2_sha256$150000${salt.hex()}${dk.hex()}"


def verify_admin_password(password: str, stored_hash: str) -> bool:
    try:
        alg, iters_s, salt_hex, expected_hex = stored_hash.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters_s))
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def verify_bootstrap_token(request: Request, body_bootstrap_token: Optional[str] = None) -> None:
    """
    Guards first-time `/admin/auth/setup` against unauthenticated takeover races.
    - When `ADMIN_BOOTSTRAP_TOKEN` is set in env, caller must match it via
      `X-Admin-Bootstrap-Token` header or `bootstrap_token` body field.
    - In production, refuses `/setup` entirely if `ADMIN_BOOTSTRAP_TOKEN` is unset.
    """
    expected = (os.getenv("ADMIN_BOOTSTRAP_TOKEN") or "").strip()
    if not expected:
        if is_production_env():
            raise HTTPException(
                status_code=403,
                detail="Admin setup disabled in production without ADMIN_BOOTSTRAP_TOKEN.",
            )
        return
    supplied = (
        request.headers.get("X-Admin-Bootstrap-Token")
        or body_bootstrap_token
        or ""
    ).strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=403, detail="Invalid or missing ADMIN_BOOTSTRAP_TOKEN.")


def issue_admin_token(
    admin_id: int,
    username: str,
    *,
    session_version: int = 1,
    ttl_seconds: int = 43200,
    token_type: str = "session",
    two_fa_verified: bool = True,
) -> str:
    now = int(time.time())
    payload = {
        "aid": int(admin_id),
        "sub": str(username),
        "sv": int(session_version),
        "typ": token_type,
        "2fa": bool(two_fa_verified),
        "iat": now,
        "exp": now + int(ttl_seconds),
        "jti": secrets.token_hex(8),
    }
    raw_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    sig = hmac.new(get_admin_signing_secret(), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"sadm_{raw_b64}.{sig}"


def decode_admin_token(token: str, *, expected_type: Optional[str] = "session") -> Optional[Dict[str, Any]]:
    if not token or not token.startswith("sadm_") or "." not in token:
        return None
    try:
        body_part, sig = token[5:].split(".", 1)
        expected_sig = hmac.new(get_admin_signing_secret(), body_part.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        pad = "=" * ((4 - len(body_part) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(body_part + pad).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        if expected_type and data.get("typ", "session") != expected_type:
            return None
        return data
    except Exception:
        return None


def set_admin_auth_cookies(response: Response, session_token: str, max_age: int = 43200) -> str:
    """Sets `HttpOnly` session cookie + `SameSite=Strict` double-submit CSRF cookie."""
    secure_flag = is_production_env()
    csrf_token = secrets.token_urlsafe(24)
    response.set_cookie(
        key=ADMIN_SESSION_COOKIE,
        value=session_token,
        httponly=True,
        secure=secure_flag,
        samesite="strict",
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        key=ADMIN_CSRF_COOKIE,
        value=csrf_token,
        httponly=False,
        secure=secure_flag,
        samesite="strict",
        max_age=max_age,
        path="/",
    )
    return csrf_token


def clear_admin_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=ADMIN_SESSION_COOKIE, path="/")
    response.delete_cookie(key=ADMIN_CSRF_COOKIE, path="/")


def is_account_locked(locked_until_val: Any) -> Optional[int]:
    """Returns remaining lockout seconds if locked, else None."""
    if not locked_until_val:
        return None
    now = datetime.now(timezone.utc)
    if isinstance(locked_until_val, str):
        try:
            dt = datetime.fromisoformat(locked_until_val.replace("Z", "+00:00"))
        except Exception:
            return None
    elif isinstance(locked_until_val, datetime):
        dt = locked_until_val
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    diff = (dt - now).total_seconds()
    return int(diff) + 1 if diff > 0 else None


def record_failed_admin_login(engine_obj: Any, username: str) -> None:
    """Increments DB-backed failure counter and applies time-lockout at threshold."""
    try:
        now = datetime.now(timezone.utc)
        lock_dt = now + timedelta(seconds=_LOCKOUT_SECONDS)
        with engine_obj.begin() as conn:
            row = conn.execute(
                text("SELECT id, failed_attempts FROM admin_accounts WHERE LOWER(username) = :u"),
                {"u": username.strip().lower()},
            ).first()
            if not row:
                return
            fails = int(row[1] or 0) + 1
            if fails >= _LOCKOUT_THRESHOLD:
                conn.execute(
                    text("UPDATE admin_accounts SET failed_attempts = :f, locked_until = :lu WHERE id = :id"),
                    {"f": fails, "lu": lock_dt, "id": int(row[0])},
                )
            else:
                conn.execute(
                    text("UPDATE admin_accounts SET failed_attempts = :f WHERE id = :id"),
                    {"f": fails, "id": int(row[0])},
                )
    except Exception:
        pass


def reset_admin_login_failures(engine_obj: Any, admin_id: int) -> None:
    try:
        with engine_obj.begin() as conn:
            conn.execute(
                text("UPDATE admin_accounts SET failed_attempts = 0, locked_until = NULL, last_login_at = :ts WHERE id = :id"),
                {"ts": datetime.now(timezone.utc), "id": int(admin_id)},
            )
    except Exception:
        pass


def authenticate_admin_request(
    request: Request,
    engine_obj: Any,
    authorization: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Validates admin session from Bearer header OR HttpOnly cookie (+ double-submit CSRF on writes)
    and checks live DB `is_active` + `session_version`.
    """
    if not is_admin_panel_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if not is_admin_ip_allowed(request):
        raise HTTPException(status_code=403, detail="Access restricted for this IP address.")

    tok = None
    via_cookie = False
    if authorization and authorization.lower().startswith("bearer "):
        tok = authorization.split(" ", 1)[1].strip()
    elif ADMIN_SESSION_COOKIE in request.cookies:
        tok = (request.cookies.get(ADMIN_SESSION_COOKIE) or "").strip()
        via_cookie = True

    if not tok:
        raise HTTPException(status_code=401, detail="Admin authentication required.")

    decoded = decode_admin_token(tok, expected_type="session")
    if not decoded:
        raise HTTPException(status_code=401, detail="Admin session expired or invalid.")

    # Cookie-based sessions MUST validate double-submit CSRF token on mutating requests
    if via_cookie and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        csrf_cookie = (request.cookies.get(ADMIN_CSRF_COOKIE) or "").strip()
        csrf_hdr = (request.headers.get("X-CSRF-Token") or "").strip()
        if not csrf_cookie or not csrf_hdr or not hmac.compare_digest(csrf_cookie, csrf_hdr):
            raise HTTPException(status_code=403, detail="Invalid or missing CSRF token.")

    # Live DB check for active flag & session_version (immediate revocation support)
    with engine_obj.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, username, role, is_active, session_version, totp_enabled "
                "FROM admin_accounts WHERE id = :id"
            ),
            {"id": int(decoded["aid"])},
        ).mappings().first()

    if not row or not bool(row["is_active"]):
        raise HTTPException(status_code=401, detail="Admin account inactive or removed.")

    db_sv = int(row["session_version"] or 1)
    tok_sv = int(decoded.get("sv", 1))
    if db_sv != tok_sv:
        raise HTTPException(status_code=401, detail="Admin session has been revoked. Please sign in again.")

    decoded["role"] = row["role"] or "superadmin"
    decoded["totp_enabled"] = bool(row["totp_enabled"])
    decoded["client_ip"] = get_trusted_client_ip(request)
    return decoded
