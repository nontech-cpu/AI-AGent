"""
SapticAI Admin Control Plane API (/api/v1/admin/*)
--------------------------------------------------
Industry-grade administrative control plane with:
- PBKDF2-HMAC-SHA256 salted password hashing (zero hardcoded plain credentials)
- First-time secure setup flow OR environment-seeded admin account (ADMIN_ID / ADMIN_PASSWORD)
- HMAC-SHA256 signed Bearer tokens with expiry verification
- Immutable Admin Audit Log for every login and administrative action
- Live PostgreSQL/SQLite telemetry across Users, Memories, Tasks, Traces, Feedback & LLM Health
"""

import os
import time
import hmac
import json
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

import db
from timing import IST
import core.timeutil as timeutil
from admin.audit_log import ensure_admin_audit_table, record_admin_audit
from admin.auth import (
    authenticate_admin_request,
    clear_admin_auth_cookies,
    decode_admin_token,
    get_admin_signing_secret,
    hash_admin_password,
    is_account_locked,
    issue_admin_token,
    record_failed_admin_login,
    reset_admin_login_failures,
    set_admin_auth_cookies,
    verify_admin_password,
    verify_bootstrap_token,
)
from db_migrations.phase5_security_indexes import ensure_phase5_security_and_indexes
from security.rate_limiter import get_trusted_client_ip
from security.schemas import StrictModel
from security.two_factor import (
    build_provisioning_uri,
    consume_recovery_backup_code,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_backup_codes,
    generate_totp_secret,
    verify_totp_code,
)


router = APIRouter(prefix="/api/v1/admin", tags=["SapticAI Admin"])

_ADMIN_TABLES_INIT = False


def _signing_secret() -> bytes:
    return get_admin_signing_secret()


def _hash_password(password: str, salt_hex: Optional[str] = None) -> str:
    return hash_admin_password(password, salt_hex=salt_hex)


def _verify_password(password: str, stored_hash: str) -> bool:
    return verify_admin_password(password, stored_hash)


def _issue_admin_token(admin_id: int, username: str, ttl_seconds: int = 43200, session_version: int = 1) -> str:
    return issue_admin_token(admin_id, username, session_version=session_version, ttl_seconds=ttl_seconds)


def _decode_admin_token(token: str) -> Optional[Dict[str, Any]]:
    return decode_admin_token(token, expected_type="session")


def _ensure_admin_tables() -> None:
    global _ADMIN_TABLES_INIT
    is_pg = db.engine.dialect.name == "postgresql"
    if _ADMIN_TABLES_INIT and is_pg:
        return
    try:
        with db.engine.begin() as conn:
            if is_pg:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS admin_accounts (
                        id SERIAL PRIMARY KEY,
                        username VARCHAR(80) UNIQUE NOT NULL,
                        display_name VARCHAR(120),
                        password_hash TEXT NOT NULL,
                        role VARCHAR(32) DEFAULT 'superadmin',
                        is_active BOOLEAN DEFAULT TRUE,
                        failed_attempts INTEGER NOT NULL DEFAULT 0,
                        locked_until TIMESTAMPTZ,
                        session_version INTEGER NOT NULL DEFAULT 1,
                        totp_secret_enc TEXT,
                        totp_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                        backup_codes_hash TEXT DEFAULT '[]',
                        last_login_at TIMESTAMPTZ,
                        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                    );
                """))
            else:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS admin_accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT UNIQUE NOT NULL,
                        display_name TEXT,
                        password_hash TEXT NOT NULL,
                        role TEXT DEFAULT 'superadmin',
                        is_active INTEGER DEFAULT 1,
                        failed_attempts INTEGER NOT NULL DEFAULT 0,
                        locked_until TIMESTAMP,
                        session_version INTEGER NOT NULL DEFAULT 1,
                        totp_secret_enc TEXT,
                        totp_enabled INTEGER NOT NULL DEFAULT 0,
                        backup_codes_hash TEXT DEFAULT '[]',
                        last_login_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """))
        ensure_admin_audit_table(db.engine)
        ensure_phase5_security_and_indexes(db.engine)

        # Seed from environment if explicitly configured via ADMIN_ID & ADMIN_PASSWORD
        env_user = (os.getenv("ADMIN_ID") or os.getenv("ADMIN_USERNAME") or "").strip().lower()
        env_pass = os.getenv("ADMIN_PASSWORD") or ""
        if env_user and env_pass:
            with db.engine.begin() as conn:
                existing = conn.execute(
                    text("SELECT id FROM admin_accounts WHERE LOWER(username) = :u"),
                    {"u": env_user},
                ).first()
                if not existing:
                    conn.execute(
                        text("INSERT INTO admin_accounts (username, display_name, password_hash, role) VALUES (:u, :dn, :ph, 'superadmin')"),
                        {"u": env_user, "dn": "SapticAI Admin", "ph": _hash_password(env_pass)},
                    )
        _ADMIN_TABLES_INIT = True
    except Exception as exc:
        print("_ensure_admin_tables error:", type(exc).__name__)


def _record_audit(admin_username: str, action: str, target: Optional[str] = None, details: Optional[Dict[str, Any]] = None, ip_address: Optional[str] = None) -> None:
    _ensure_admin_tables()
    record_admin_audit(db.engine, admin_username, action, target=target, details=details, ip_address=ip_address)


async def require_admin(request: Request, authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    _ensure_admin_tables()
    return authenticate_admin_request(request, db.engine, authorization=authorization)


def _verify_admin_2fa_code_or_backup(admin_id: int, code: Optional[str]) -> bool:
    if not code or not code.strip():
        return False
    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT totp_secret_enc, backup_codes_hash, totp_enabled FROM admin_accounts WHERE id = :id"),
            {"id": int(admin_id)},
        ).mappings().first()
    if not row or not row.get("totp_secret_enc"):
        return False
    secret_b32 = decrypt_totp_secret(row["totp_secret_enc"])
    if verify_totp_code(secret_b32, code):
        return True
    matched, updated_hashes = consume_recovery_backup_code(code, row.get("backup_codes_hash") or "[]")
    if matched:
        with db.engine.begin() as conn:
            conn.execute(
                text("UPDATE admin_accounts SET backup_codes_hash = :bch WHERE id = :id"),
                {"bch": updated_hashes, "id": int(admin_id)},
            )
        return True
    return False


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------

class AdminLoginReq(StrictModel):
    admin_id: str = Field(..., min_length=2, max_length=80)
    password: str = Field(..., min_length=4, max_length=128)
    totp_code: Optional[str] = Field(None, max_length=32)


class AdminSetupReq(StrictModel):
    admin_id: str = Field(..., min_length=3, max_length=60)
    password: str = Field(..., min_length=12, max_length=128)
    display_name: Optional[str] = Field("Platform Admin", max_length=120)
    bootstrap_token: Optional[str] = Field(None, max_length=256)


class AdminChangePasswordReq(StrictModel):
    current_password: str = Field(..., min_length=4, max_length=128)
    new_password: str = Field(..., min_length=12, max_length=128)
    totp_code: Optional[str] = Field(None, max_length=32)


class Admin2FAVerifyReq(StrictModel):
    challenge_token: str = Field(..., min_length=10, max_length=1024)
    code: str = Field(..., min_length=6, max_length=32)


class Admin2FAEnableReq(StrictModel):
    code: str = Field(..., min_length=6, max_length=12)


class AdminUserActionReq(StrictModel):
    action: str = Field(..., pattern="^(grant_consent|revoke_consent|rotate_security_code|clear_cache|wipe_user_data)$")
    confirm: bool = False
    totp_code: Optional[str] = Field(None, max_length=32)


class AdminFeedbackUpdateReq(StrictModel):
    status: str = Field(..., pattern="^(new|reviewed|resolved)$")


# ---------------------------------------------------------------------------
# Auth Endpoints
# ---------------------------------------------------------------------------

@router.get("/auth/status")
async def admin_auth_status(request: Request):
    from core.security import is_admin_panel_enabled, is_admin_ip_allowed

    if not is_admin_panel_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if not is_admin_ip_allowed(request):
        raise HTTPException(status_code=403, detail="Access restricted for this IP address.")
    _ensure_admin_tables()
    cnt = 0
    try:
        with db.engine.connect() as conn:
            cnt = int(conn.execute(text("SELECT COUNT(*) FROM admin_accounts")).scalar() or 0)
    except Exception:
        cnt = 0
    return {
        "initialized": cnt > 0,
        "admin_count": cnt,
        "has_env_admin": bool((os.getenv("ADMIN_ID") or os.getenv("ADMIN_USERNAME")) and os.getenv("ADMIN_PASSWORD")),
        "requires_bootstrap_token": bool((os.getenv("ADMIN_BOOTSTRAP_TOKEN") or "").strip()),
    }


@router.post("/auth/setup")
async def admin_first_time_setup(body: AdminSetupReq, request: Request, response: Response):
    from core.security import is_admin_panel_enabled, is_admin_ip_allowed

    if not is_admin_panel_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if not is_admin_ip_allowed(request):
        raise HTTPException(status_code=403, detail="Access restricted for this IP address.")
    verify_bootstrap_token(request, body.bootstrap_token)
    _ensure_admin_tables()
    clean_id = body.admin_id.strip().lower()
    if not clean_id.replace("_", "").replace("-", "").replace(".", "").isalnum():
        raise HTTPException(status_code=400, detail="Admin ID may only contain letters, digits, '_', '-', '.'.")
    with db.engine.begin() as conn:
        existing_cnt = int(conn.execute(text("SELECT COUNT(*) FROM admin_accounts")).scalar() or 0)
        if existing_cnt > 0:
            raise HTTPException(status_code=403, detail="Admin account already configured. Please sign in.")
        ph = _hash_password(body.password)
        if db.engine.dialect.name == "postgresql":
            aid = conn.execute(
                text("INSERT INTO admin_accounts (username, display_name, password_hash, role, session_version, last_login_at) VALUES (:u, :dn, :ph, 'superadmin', 1, CURRENT_TIMESTAMP) RETURNING id"),
                {"u": clean_id, "dn": body.display_name or clean_id, "ph": ph},
            ).scalar()
        else:
            res = conn.execute(
                text("INSERT INTO admin_accounts (username, display_name, password_hash, role, session_version, last_login_at) VALUES (:u, :dn, :ph, 'superadmin', 1, CURRENT_TIMESTAMP)"),
                {"u": clean_id, "dn": body.display_name or clean_id, "ph": ph},
            )
            aid = res.lastrowid
    tok = _issue_admin_token(int(aid), clean_id, session_version=1)
    csrf_token = set_admin_auth_cookies(response, tok)
    _record_audit(clean_id, "admin_setup", target=clean_id, ip_address=get_trusted_client_ip(request))
    return {
        "token": tok,
        "csrf_token": csrf_token,
        "admin": {
            "id": aid,
            "username": clean_id,
            "display_name": body.display_name or clean_id,
            "role": "superadmin",
            "totp_enabled": False,
        },
    }


@router.post("/auth/login")
async def admin_login(body: AdminLoginReq, request: Request, response: Response):
    from core.security import (
        is_admin_panel_enabled,
        is_admin_ip_allowed,
        admin_login_limiter,
    )

    if not is_admin_panel_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if not is_admin_ip_allowed(request):
        raise HTTPException(status_code=403, detail="Access restricted for this IP address.")

    _ensure_admin_tables()
    clean_id = body.admin_id.strip().lower()
    client_ip = get_trusted_client_ip(request)
    rate_key = f"{client_ip}:{clean_id}"

    allowed, retry_after = admin_login_limiter.is_allowed(rate_key)
    if not allowed:
        _record_audit(clean_id, "admin_login_rate_limited", ip_address=client_ip)
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed login attempts. Try again in {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )

    with db.engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT id, username, display_name, password_hash, role, is_active, "
                "locked_until, session_version, totp_enabled "
                "FROM admin_accounts WHERE LOWER(username) = :u"
            ),
            {"u": clean_id},
        ).mappings().first()

    if row:
        locked_secs = is_account_locked(row.get("locked_until"))
        if locked_secs:
            _record_audit(clean_id, "admin_login_locked", ip_address=client_ip)
            raise HTTPException(
                status_code=429,
                detail=f"Account temporarily locked due to repeated failures. Try again in {locked_secs}s.",
                headers={"Retry-After": str(locked_secs)},
            )

    if not row or not row["is_active"] or not _verify_password(body.password, row["password_hash"]):
        if row:
            record_failed_admin_login(db.engine, clean_id)
        _record_audit(clean_id, "admin_login_failed", ip_address=client_ip)
        raise HTTPException(status_code=401, detail="Invalid Admin ID or Password.")

    sv = int(row.get("session_version") or 1)
    totp_enabled = bool(row.get("totp_enabled"))

    # Enforce TOTP / recovery backup code when 2FA is enabled on this admin account
    if totp_enabled:
        if not body.totp_code:
            challenge_tok = issue_admin_token(
                int(row["id"]),
                row["username"],
                session_version=sv,
                ttl_seconds=300,
                token_type="pending_2fa",
                two_fa_verified=False,
            )
            _record_audit(row["username"], "admin_login_2fa_challenge", ip_address=client_ip)
            return {
                "requires_2fa": True,
                "challenge_token": challenge_tok,
                "message": "Enter your 6-digit Authenticator TOTP code or a single-use backup code.",
            }
        if not _verify_admin_2fa_code_or_backup(int(row["id"]), body.totp_code):
            record_failed_admin_login(db.engine, clean_id)
            _record_audit(row["username"], "admin_login_2fa_failed", ip_address=client_ip)
            raise HTTPException(status_code=401, detail="Invalid 2FA verification code.")

    reset_admin_login_failures(db.engine, int(row["id"]))
    tok = _issue_admin_token(int(row["id"]), row["username"], session_version=sv)
    csrf_token = set_admin_auth_cookies(response, tok)
    _record_audit(row["username"], "admin_login", ip_address=client_ip)
    return {
        "requires_2fa": False,
        "token": tok,
        "csrf_token": csrf_token,
        "admin": {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"] or row["username"],
            "role": row["role"],
            "totp_enabled": totp_enabled,
        },
    }


@router.post("/auth/2fa/verify")
async def admin_verify_2fa(body: Admin2FAVerifyReq, request: Request, response: Response):
    """Completes a pending 2FA admin login challenge and sets HttpOnly session + CSRF cookies."""
    _ensure_admin_tables()
    client_ip = get_trusted_client_ip(request)
    decoded = decode_admin_token(body.challenge_token, expected_type="pending_2fa")
    if not decoded:
        raise HTTPException(status_code=401, detail="2FA challenge token expired or invalid.")

    admin_id = int(decoded["aid"])
    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, username, display_name, role, is_active, session_version, totp_enabled FROM admin_accounts WHERE id = :id"),
            {"id": admin_id},
        ).mappings().first()
    if not row or not row["is_active"] or int(row.get("session_version") or 1) != int(decoded.get("sv", 1)):
        raise HTTPException(status_code=401, detail="Admin session invalidated.")
    if not _verify_admin_2fa_code_or_backup(admin_id, body.code):
        _record_audit(row["username"], "admin_2fa_verify_failed", ip_address=client_ip)
        raise HTTPException(status_code=401, detail="Invalid 2FA verification code.")

    reset_admin_login_failures(db.engine, admin_id)
    tok = _issue_admin_token(admin_id, row["username"], session_version=int(row.get("session_version") or 1))
    csrf_token = set_admin_auth_cookies(response, tok)
    _record_audit(row["username"], "admin_login_2fa_verified", ip_address=client_ip)
    return {
        "token": tok,
        "csrf_token": csrf_token,
        "admin": {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"] or row["username"],
            "role": row["role"],
            "totp_enabled": True,
        },
    }


@router.post("/auth/2fa/setup")
async def admin_setup_2fa(request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    """Generates an encrypted TOTP secret, otpauth URI, and single-use recovery backup codes."""
    secret_b32 = generate_totp_secret()
    secret_enc = encrypt_totp_secret(secret_b32)
    backup_plain, backup_hashes_json = generate_recovery_backup_codes(8)
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE admin_accounts SET totp_secret_enc = :se, backup_codes_hash = :bh WHERE id = :id"),
            {"se": secret_enc, "bh": backup_hashes_json, "id": int(admin["aid"])},
        )
    uri = build_provisioning_uri(secret_b32, admin["sub"])
    _record_audit(admin["sub"], "admin_2fa_setup", target=admin["sub"], ip_address=get_trusted_client_ip(request))
    return {
        "secret": secret_b32,
        "otpauth_uri": uri,
        "backup_codes": backup_plain,
        "message": "Scan the provisioning URI with your Authenticator app and confirm with a 6-digit code.",
    }


@router.post("/auth/2fa/enable")
async def admin_enable_2fa(body: Admin2FAEnableReq, request: Request, response: Response, admin: Dict[str, Any] = Depends(require_admin)):
    """Verifies TOTP setup code and activates mandatory 2FA on the admin account (rotating session_version)."""
    admin_id = int(admin["aid"])
    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT totp_secret_enc, session_version FROM admin_accounts WHERE id = :id"),
            {"id": admin_id},
        ).mappings().first()
    if not row or not row.get("totp_secret_enc"):
        raise HTTPException(status_code=400, detail="Initiate 2FA setup first before enabling.")
    secret_b32 = decrypt_totp_secret(row["totp_secret_enc"])
    if not verify_totp_code(secret_b32, body.code):
        raise HTTPException(status_code=400, detail="Invalid 6-digit TOTP verification code.")

    new_sv = int(row.get("session_version") or 1) + 1
    true_val = True if db.engine.dialect.name == "postgresql" else 1
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE admin_accounts SET totp_enabled = :te, session_version = :sv WHERE id = :id"),
            {"te": true_val, "sv": new_sv, "id": admin_id},
        )
    tok = _issue_admin_token(admin_id, admin["sub"], session_version=new_sv)
    csrf_token = set_admin_auth_cookies(response, tok)
    _record_audit(admin["sub"], "admin_2fa_enabled", target=admin["sub"], ip_address=get_trusted_client_ip(request))
    return {
        "status": "ok",
        "totp_enabled": True,
        "token": tok,
        "csrf_token": csrf_token,
        "message": "Two-Factor Authentication enabled successfully.",
    }


@router.post("/auth/logout")
async def admin_logout(request: Request, response: Response, admin: Dict[str, Any] = Depends(require_admin)):
    """Revokes current session by incrementing DB session_version and clearing cookies."""
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE admin_accounts SET session_version = COALESCE(session_version, 1) + 1 WHERE id = :id"),
            {"id": int(admin["aid"])},
        )
    clear_admin_auth_cookies(response)
    _record_audit(admin["sub"], "admin_logout", ip_address=get_trusted_client_ip(request))
    return {"status": "ok", "message": "Signed out cleanly."}


@router.get("/auth/me")
async def admin_me(admin: Dict[str, Any] = Depends(require_admin)):
    return {
        "admin": {
            "id": admin["aid"],
            "username": admin["sub"],
            "role": admin.get("role", "superadmin"),
            "totp_enabled": bool(admin.get("totp_enabled")),
            "exp": admin["exp"],
        }
    }


@router.post("/auth/change-password")
async def admin_change_password(
    body: AdminChangePasswordReq,
    request: Request,
    response: Response,
    admin: Dict[str, Any] = Depends(require_admin),
):
    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, password_hash, session_version, totp_enabled FROM admin_accounts WHERE id = :id"),
            {"id": admin["aid"]},
        ).mappings().first()
    if not row or not _verify_password(body.current_password, row["password_hash"]):
        raise HTTPException(status_code=403, detail="Current password is incorrect.")
    if bool(row.get("totp_enabled")):
        step_code = body.totp_code or request.headers.get("X-Admin-2FA-Code")
        if not _verify_admin_2fa_code_or_backup(int(admin["aid"]), step_code):
            raise HTTPException(status_code=403, detail="2FA code required to change admin password.")
    new_hash = _hash_password(body.new_password)
    new_sv = int(row.get("session_version") or 1) + 1
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE admin_accounts SET password_hash = :ph, session_version = :sv WHERE id = :id"),
            {"ph": new_hash, "sv": new_sv, "id": admin["aid"]},
        )
    tok = _issue_admin_token(int(admin["aid"]), admin["sub"], session_version=new_sv)
    csrf_token = set_admin_auth_cookies(response, tok)
    _record_audit(admin["sub"], "admin_change_password", target=admin["sub"], ip_address=get_trusted_client_ip(request))
    return {
        "status": "ok",
        "token": tok,
        "csrf_token": csrf_token,
        "message": "Admin password updated successfully.",
    }


# ---------------------------------------------------------------------------
# System Telemetry & Overview
# ---------------------------------------------------------------------------

def _safe_scalar(conn, sql_str: str, default=0):
    try:
        val = conn.execute(text(sql_str)).scalar()
        return val if val is not None else default
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return default


@router.get("/overview")
async def admin_overview(admin: Dict[str, Any] = Depends(require_admin)):
    t0 = time.perf_counter()
    try:
        from connectors.trace import init_trace_tables
        init_trace_tables()
    except Exception:
        pass
    is_pg = db.engine.dialect.name == "postgresql"
    true_lit = "TRUE" if is_pg else "1"
    metrics: Dict[str, Any] = {}
    with db.engine.connect() as conn:
        metrics["total_users"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM users", 0))
        metrics["active_memories"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM memories WHERE status = 'active'", 0))
        metrics["total_reminders"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM memory_items WHERE (status IS NULL OR status != 'deleted')", 0))
        metrics["total_tasks"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM board_cards", 0))
        metrics["total_lists"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM smart_lists", 0))
        metrics["total_chat_messages"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM chat_logs", 0))
        metrics["google_connected_users"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM google_tokens WHERE refresh_token_enc IS NOT NULL", 0))
        metrics["verified_email_links"] = int(_safe_scalar(conn, f"SELECT COUNT(*) FROM email_links WHERE verified = {true_lit}", 0))
        metrics["github_connected_users"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM user_integrations WHERE service = 'github'", 0))
        metrics["notion_connected_users"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM user_integrations WHERE service = 'notion'", 0))
        metrics["feedback_count"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM user_feedback", 0))
        avg_r = _safe_scalar(conn, "SELECT AVG(rating) FROM user_feedback", 0)
        metrics["avg_feedback_rating"] = round(float(avg_r), 2) if avg_r else 0.0
        metrics["total_traces"] = int(_safe_scalar(conn, "SELECT COUNT(*) FROM turn_traces", 0))
        avg_lat = _safe_scalar(
            conn,
            "SELECT AVG(COALESCE(NULLIF(latency_ms, 0), duration_ms)) FROM turn_traces WHERE latency_ms IS NOT NULL OR duration_ms IS NOT NULL"
            if is_pg else
            "SELECT AVG(latency_ms) FROM turn_traces WHERE latency_ms IS NOT NULL",
            0,
        )
        metrics["avg_turn_latency_ms"] = int(round(float(avg_lat))) if avg_lat else 0
        metrics["suspect_traces"] = int(_safe_scalar(conn, f"SELECT COUNT(*) FROM turn_traces WHERE is_suspect = {true_lit}", 0))

        token_telemetry: Dict[str, Any] = {
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "total_tokens": 0,
            "total_cached_tokens": 0,
            "cache_hit_pct": 0.0,
            "estimated_cost_usd": 0.0,
            "cache_savings_usd": 0.0,
            "verifier_skipped_turns": 0,
            "recent_sample_count": 0,
            "stage_totals": {
                "system_static_tokens": 0,
                "dynamic_context_tokens": 0,
                "memory_tokens": 0,
                "schedule_tokens": 0,
                "history_tokens": 0,
                "tool_schema_tokens": 0,
                "tool_result_tokens": 0,
                "verifier_tokens": 0,
                "completion_tokens": 0,
            },
        }
        try:
            from core.token_budget import estimate_cost_and_savings, evaluate_turn_token_health, list_token_benchmarks
            user_map: Dict[int, Dict[str, str]] = {}
            try:
                for ur in conn.execute(text("SELECT id, telegram_chat_id, first_name, username FROM users ORDER BY id DESC LIMIT 1000")).mappings().all():
                    info = {
                        "first_name": ur.get("first_name") or "",
                        "username": ur.get("username") or "",
                    }
                    if ur.get("telegram_chat_id") is not None:
                        user_map[int(ur["telegram_chat_id"])] = info
                    if ur.get("id") is not None:
                        user_map.setdefault(int(ur["id"]), info)
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

            tt_rows = conn.execute(
                text("SELECT * FROM turn_traces ORDER BY id DESC LIMIT 250")
            ).mappings().all()
            token_telemetry["recent_sample_count"] = len(tt_rows)
            recent_prompt_audits: List[Dict[str, Any]] = []
            for idx_row, r in enumerate(tt_rows):
                pt = int(r.get("prompt_tokens") or r.get("input_tokens") or 0)
                ct = int(r.get("completion_tokens") or r.get("output_tokens") or 0)
                tot = int(r.get("tokens") or r.get("total_tokens") or 0) or (pt + ct)
                cached = int(r.get("cached_tokens") or 0)
                token_telemetry["total_prompt_tokens"] += pt
                token_telemetry["total_completion_tokens"] += ct
                token_telemetry["total_tokens"] += tot
                token_telemetry["total_cached_tokens"] += cached
                tb = r.get("token_breakdown")
                if isinstance(tb, str):
                    try:
                        tb = json.loads(tb)
                    except Exception:
                        tb = {}
                tb_dict = tb if isinstance(tb, dict) else {}
                if tb_dict:
                    if tb_dict.get("verifier_skipped"):
                        token_telemetry["verifier_skipped_turns"] += 1
                    for sk in token_telemetry["stage_totals"]:
                        token_telemetry["stage_totals"][sk] += int(tb_dict.get(sk) or 0)
                    if tb_dict.get("estimated_cost_usd") is not None:
                        token_telemetry["estimated_cost_usd"] += float(tb_dict.get("estimated_cost_usd") or 0.0)
                        token_telemetry["cache_savings_usd"] += float(tb_dict.get("cache_savings_usd") or 0.0)
                    else:
                        cu, su = estimate_cost_and_savings(r.get("provider") or "", r.get("model") or "", pt, ct, cached)
                        token_telemetry["estimated_cost_usd"] += cu
                        token_telemetry["cache_savings_usd"] += su
                else:
                    cu, su = estimate_cost_and_savings(r.get("provider") or "", r.get("model") or "", pt, ct, cached)
                    token_telemetry["estimated_cost_usd"] += cu
                    token_telemetry["cache_savings_usd"] += su

                if idx_row < 20:
                    tools_v = r.get("tools_called")
                    if isinstance(tools_v, str):
                        try:
                            tools_v = json.loads(tools_v)
                        except Exception:
                            tools_v = []
                    cid_val = int(r.get("chat_id") or r.get("user_id") or 0)
                    u_info = user_map.get(cid_val, {})
                    u_disp = (
                        f"{u_info.get('first_name') or 'User'}" + (f" (@{u_info['username']})" if u_info.get("username") else "")
                        if u_info else str(cid_val)
                    )
                    bm = evaluate_turn_token_health(
                        message=r.get("message") or "",
                        tools_called=tools_v if isinstance(tools_v, list) else [],
                        prompt_tokens=pt,
                        completion_tokens=ct,
                        total_tokens=tot,
                        token_breakdown=tb_dict,
                    )
                    recent_prompt_audits.append({
                        "chat_id": cid_val,
                        "user_display": u_disp,
                        "message": (r.get("message") or "")[:120],
                        "assistant_reply": (r.get("assistant_reply") or "")[:240],
                        "tools_called": tools_v if isinstance(tools_v, list) else [],
                        "prompt_tokens": pt,
                        "completion_tokens": ct,
                        "total_tokens": tot,
                        "cached_tokens": cached,
                        "provider": r.get("provider") or "-",
                        "model": r.get("model") or "-",
                        "created_at": str(r.get("created_at") or ""),
                        **bm,
                    })
            token_telemetry["benchmarks"] = list_token_benchmarks()
            token_telemetry["recent_prompt_audits"] = recent_prompt_audits
            if token_telemetry["total_prompt_tokens"] > 0:
                token_telemetry["cache_hit_pct"] = round(
                    (token_telemetry["total_cached_tokens"] / token_telemetry["total_prompt_tokens"]) * 100.0, 1
                )
            token_telemetry["estimated_cost_usd"] = round(token_telemetry["estimated_cost_usd"], 4)
            token_telemetry["cache_savings_usd"] = round(token_telemetry["cache_savings_usd"], 4)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        metrics["total_tokens"] = token_telemetry["total_tokens"]
        metrics["cache_hit_pct"] = token_telemetry["cache_hit_pct"]
        metrics["estimated_cost_usd"] = token_telemetry["estimated_cost_usd"]
    db_ms = round((time.perf_counter() - t0) * 1000, 1)

    # Live LLM Provider & Cooldown state
    llm_info: Dict[str, Any] = {"providers": [], "model_cooldowns": [], "provider_cooldowns": []}
    try:
        from llm import provider as llm_prov
        now_s = time.time()
        llm_info["providers"] = [p.name for p in llm_prov.get_available_providers()]
        llm_info["model_cooldowns"] = [
            {"provider": k[0], "model": k[1], "remaining_s": round(v - now_s, 1)}
            for k, v in getattr(llm_prov, "_MODEL_COOLDOWNS", {}).items()
            if v > now_s
        ]
        llm_info["provider_cooldowns"] = [
            {"provider": k, "remaining_s": round(v - now_s, 1)}
            for k, v in getattr(llm_prov, "_PROVIDER_COOLDOWNS", {}).items()
            if v > now_s
        ]
    except Exception:
        pass

    from core.resource_profile import get_resource_snapshot
    from core.cache import get_all_cache_metrics

    return {
        "status": "healthy",
        "timestamp": timeutil.now(IST).isoformat(),
        "db_dialect": db.engine.dialect.name,
        "db_query_ms": db_ms,
        "metrics": metrics,
        "token_telemetry": token_telemetry,
        "llm": llm_info,
        "resources": get_resource_snapshot(),
        "db_pool": db.get_db_pool_metrics(),
        "caches": get_all_cache_metrics(),
    }


# ---------------------------------------------------------------------------
# Users Directory & Management
# ---------------------------------------------------------------------------

@router.get("/users")
async def admin_list_users(
    q: Optional[str] = Query(None),
    limit: int = Query(60, ge=1, le=200),
    admin: Dict[str, Any] = Depends(require_admin),
):
    db._init_mentions_and_dispatches_tables()
    rows = []
    with db.engine.connect() as conn:
        sql = """
            SELECT id, telegram_chat_id, username, first_name, phone_number, language, persona, consented_at, created_at
            FROM users
        """
        params: Dict[str, Any] = {"lim": limit}
        if q and q.strip():
            pat = f"%{q.strip().lower()}%"
            sql += """
                WHERE LOWER(COALESCE(username, '')) LIKE :pat
                   OR LOWER(COALESCE(first_name, '')) LIKE :pat
                   OR LOWER(COALESCE(phone_number, '')) LIKE :pat
                   OR CAST(telegram_chat_id AS TEXT) LIKE :pat
            """
            params["pat"] = pat
        sql += " ORDER BY id DESC LIMIT :lim"
        user_rows = conn.execute(text(sql), params).mappings().all()

        google_uids = set()
        try:
            for r in conn.execute(text("SELECT user_id FROM google_tokens WHERE refresh_token_enc IS NOT NULL")).fetchall():
                google_uids.add(r[0])
        except Exception:
            pass
        svc_map: Dict[int, set] = {}
        try:
            for r in conn.execute(text("SELECT user_id, service FROM user_integrations")).fetchall():
                svc_map.setdefault(r[0], set()).add(str(r[1]).lower())
        except Exception:
            pass
        email_uids = set()
        try:
            for r in conn.execute(text("SELECT user_id FROM email_links WHERE verified = TRUE OR verified = 1")).fetchall():
                email_uids.add(r[0])
        except Exception:
            pass

        mem_counts: Dict[int, int] = {}
        task_counts: Dict[int, int] = {}
        rem_counts: Dict[int, int] = {}
        for tbl_sql, target_map in [
            ("SELECT user_id, COUNT(*) FROM memories WHERE status = 'active' GROUP BY user_id", mem_counts),
            ("SELECT user_id, COUNT(*) FROM board_cards GROUP BY user_id", task_counts),
            ("SELECT user_id, COUNT(*) FROM memory_items WHERE (status IS NULL OR status != 'deleted') GROUP BY user_id", rem_counts),
        ]:
            try:
                for cr in conn.execute(text(tbl_sql)).fetchall():
                    if cr[0] is not None:
                        target_map[int(cr[0])] = int(cr[1] or 0)
            except Exception:
                pass

        for u in user_rows:
            uid = u["id"]
            mem_cnt = mem_counts.get(int(uid), 0)
            task_cnt = task_counts.get(int(uid), 0)
            rem_cnt = rem_counts.get(int(uid), 0)
            svcs = svc_map.get(uid, set())
            rows.append({
                "id": uid,
                "public_uid": f"SAPTIC-{int(uid):04d}",
                "chat_id": u["telegram_chat_id"],
                "username": u["username"] or f"saptic_{abs(int(u['telegram_chat_id'])) % 10000:04d}",
                "first_name": u["first_name"] or "",
                "phone_number": u["phone_number"] or "",
                "language": u["language"] or "hinglish",
                "persona": u["persona"] or "General",
                "has_consent": u["consented_at"] is not None,
                "created_at": str(u["created_at"]) if u["created_at"] else "",
                "counts": {"memories": mem_cnt, "tasks": task_cnt, "reminders": rem_cnt},
                "integrations": {
                    "google": uid in google_uids,
                    "github": "github" in svcs,
                    "notion": "notion" in svcs,
                    "email": uid in email_uids,
                },
            })
    return {"users": rows, "count": len(rows)}


@router.get("/users/{chat_id}")
async def admin_user_detail(chat_id: int, request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    cid = db.canonical_chat_id(chat_id)
    _record_audit(admin["sub"], "admin_view_user_detail", target=str(cid), ip_address=get_trusted_client_ip(request))
    prof = db.get_user_profile(cid)
    with db.engine.connect() as conn:
        uid = prof.get("id")
        recent_rems = []
        recent_tasks = []
        recent_traces = []
        if uid:
            try:
                for r in conn.execute(text("SELECT id, title, due_date, due_time, category FROM memory_items WHERE user_id = :u ORDER BY id DESC LIMIT 10"), {"u": uid}).fetchall():
                    recent_rems.append({"id": r[0], "title": r[1], "due_date": str(r[2] or ""), "due_time": str(r[3] or ""), "category": r[4]})
            except Exception:
                pass
            try:
                for r in conn.execute(text("SELECT id, title, status, priority FROM board_cards WHERE user_id = :u ORDER BY id DESC LIMIT 10"), {"u": uid}).fetchall():
                    recent_tasks.append({"id": r[0], "title": r[1], "status": r[2], "priority": r[3]})
            except Exception:
                pass
        try:
            for r in conn.execute(text("SELECT trace_id, message, provider, model, latency_ms, is_suspect, created_at FROM turn_traces WHERE chat_id = :c ORDER BY id DESC LIMIT 10"), {"c": cid}).fetchall():
                recent_traces.append({"trace_id": r[0], "message": r[1], "provider": r[2], "model": r[3], "latency_ms": r[4], "is_suspect": bool(r[5]), "created_at": str(r[6])})
        except Exception:
            pass
    return {
        "profile": prof,
        "recent_reminders": recent_rems,
        "recent_tasks": recent_tasks,
        "recent_traces": recent_traces,
    }


@router.post("/users/{chat_id}/action")
async def admin_user_action(chat_id: int, body: AdminUserActionReq, request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    cid = db.canonical_chat_id(chat_id)
    if body.action == "grant_consent":
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE users SET consented_at = CURRENT_TIMESTAMP WHERE telegram_chat_id = :c"), {"c": cid})
        res_msg = f"Consent granted for user {cid}."
    elif body.action == "revoke_consent":
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE users SET consented_at = NULL WHERE telegram_chat_id = :c"), {"c": cid})
        res_msg = f"Consent revoked for user {cid}."
    elif body.action == "rotate_security_code":
        new_code = db.rotate_user_security_code(cid)
        res_msg = f"Security code rotated for user {cid} (ends with {new_code[-2:]})."
    elif body.action == "clear_cache":
        from api.v1.endpoints import _invalidate_all_app_caches
        _invalidate_all_app_caches(cid)
        db.bump_user_sync_version(cid, source="admin_clear_cache")
        res_msg = f"All caches cleared & sync bumped for user {cid}."
    elif body.action == "wipe_user_data":
        if not body.confirm:
            raise HTTPException(status_code=400, detail="Explicit confirm=true required to wipe user data.")
        if bool(admin.get("totp_enabled")):
            step_code = body.totp_code or request.headers.get("X-Admin-2FA-Code")
            if not _verify_admin_2fa_code_or_backup(int(admin["aid"]), step_code):
                raise HTTPException(status_code=403, detail="2FA step-up code required before wiping user data.")
        db.wipe_all_user_memories(cid)
        from api.v1.endpoints import _invalidate_all_app_caches
        _invalidate_all_app_caches(cid)
        res_msg = f"All user data permanently wiped for {cid}."
    else:
        raise HTTPException(status_code=400, detail="Unsupported action.")

    _record_audit(admin["sub"], f"user_action:{body.action}", target=str(cid), ip_address=get_trusted_client_ip(request))
    return {"status": "ok", "message": res_msg}


# ---------------------------------------------------------------------------
# Observability: Turn Traces, Feedback Inbox, Integrations & Audit Logs
# ---------------------------------------------------------------------------

@router.get("/traces")
async def admin_traces(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    suspect_only: bool = Query(False),
    admin: Dict[str, Any] = Depends(require_admin),
):
    _record_audit(admin["sub"], "admin_view_traces", details={"limit": limit, "suspect_only": suspect_only}, ip_address=get_trusted_client_ip(request))
    try:
        from connectors.trace import init_trace_tables
        init_trace_tables()
    except Exception:
        pass
    traces = []
    is_pg = db.engine.dialect.name == "postgresql"
    true_lit = "TRUE" if is_pg else "1"
    with db.engine.connect() as conn:
        try:
            from core.token_budget import evaluate_turn_token_health
            user_map: Dict[int, Dict[str, str]] = {}
            try:
                for ur in conn.execute(text("SELECT id, telegram_chat_id, first_name, username FROM users ORDER BY id DESC LIMIT 1000")).mappings().all():
                    info = {"first_name": ur.get("first_name") or "", "username": ur.get("username") or ""}
                    if ur.get("telegram_chat_id") is not None:
                        user_map[int(ur["telegram_chat_id"])] = info
                    if ur.get("id") is not None:
                        user_map.setdefault(int(ur["id"]), info)
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

            sql = "SELECT * FROM turn_traces"
            if suspect_only:
                sql += f" WHERE is_suspect = {true_lit}"
            sql += " ORDER BY id DESC LIMIT :lim"
            rows = conn.execute(text(sql), {"lim": limit}).mappings().all()

            for r in rows:
                tools_v = r.get("tools_called")
                if isinstance(tools_v, str):
                    try:
                        tools_v = json.loads(tools_v)
                    except Exception:
                        tools_v = []
                tb_v = r.get("token_breakdown")
                if isinstance(tb_v, str):
                    try:
                        tb_v = json.loads(tb_v)
                    except Exception:
                        tb_v = {}
                tb_dict = tb_v if isinstance(tb_v, dict) else {}
                pt = int(r.get("prompt_tokens") or r.get("input_tokens") or 0)
                ct = int(r.get("completion_tokens") or r.get("output_tokens") or 0)
                tot = int(r.get("tokens") or r.get("total_tokens") or 0) or (pt + ct)
                lat = int(float(r.get("latency_ms") or r.get("duration_ms") or 0))
                cid_val = int(r.get("chat_id") or r.get("user_id") or 0)
                u_info = user_map.get(cid_val, {})
                u_disp = (
                    f"{u_info.get('first_name') or 'User'}" + (f" (@{u_info['username']})" if u_info.get("username") else "")
                    if u_info else str(cid_val)
                )
                bm = evaluate_turn_token_health(
                    message=r.get("message") or "",
                    tools_called=tools_v if isinstance(tools_v, list) else [],
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    total_tokens=tot,
                    token_breakdown=tb_dict,
                )
                traces.append({
                    "trace_id": r.get("trace_id") or "",
                    "chat_id": cid_val,
                    "user_display": u_disp,
                    "message": r.get("message") or "",
                    "assistant_reply": (r.get("assistant_reply") or "")[:360],
                    "tools_called": tools_v or [],
                    "latency_ms": lat,
                    "tokens": tot,
                    "prompt_tokens": pt,
                    "completion_tokens": ct,
                    "cached_tokens": int(r.get("cached_tokens") or 0),
                    "token_breakdown": tb_dict,
                    "benchmark": bm,
                    "provider": r.get("provider") or "-",
                    "model": r.get("model") or "-",
                    "fallback_used": bool(r.get("fallback_used")),
                    "fallback_reason": r.get("fallback_reason") or "",
                    "is_suspect": bool(r.get("is_suspect")),
                    "suspect_reason": r.get("suspect_reason") or "",
                    "created_at": str(r.get("created_at") or ""),
                })
        except Exception as exc:
            print("admin_traces warning:", repr(exc))
    return {"traces": traces, "count": len(traces)}


@router.get("/feedback")
async def admin_list_feedback(limit: int = Query(50, ge=1, le=200), admin: Dict[str, Any] = Depends(require_admin)):
    items = []
    with db.engine.connect() as conn:
        try:
            for r in conn.execute(
                text("SELECT id, chat_id, category, rating, message, platform, created_at FROM user_feedback ORDER BY id DESC LIMIT :lim"),
                {"lim": limit},
            ).mappings().all():
                items.append({
                    "id": r["id"],
                    "chat_id": r["chat_id"],
                    "category": r["category"] or "general",
                    "rating": r["rating"] or 5,
                    "message": r["message"],
                    "platform": r["platform"] or "web",
                    "created_at": str(r["created_at"] or ""),
                })
        except Exception:
            pass
    return {"feedback": items, "count": len(items)}


@router.get("/audit")
async def admin_audit_logs(limit: int = Query(60, ge=1, le=200), admin: Dict[str, Any] = Depends(require_admin)):
    _ensure_admin_tables()
    logs = []
    with db.engine.connect() as conn:
        for r in conn.execute(
            text("SELECT id, admin_username, action, target, details, ip_address, created_at FROM admin_audit_logs ORDER BY id DESC LIMIT :lim"),
            {"lim": limit},
        ).mappings().all():
            det = r["details"]
            if isinstance(det, str):
                try:
                    det = json.loads(det)
                except Exception:
                    det = {}
            logs.append({
                "id": r["id"],
                "admin_username": r["admin_username"],
                "action": r["action"],
                "target": r["target"] or "",
                "details": det or {},
                "ip_address": r["ip_address"] or "",
                "created_at": str(r["created_at"] or ""),
            })
    return {"logs": logs, "count": len(logs)}


@router.post("/system/clear-cooldowns")
async def admin_clear_llm_cooldowns(request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    cleared = 0
    try:
        from llm import provider as llm_prov
        cleared += len(getattr(llm_prov, "_MODEL_COOLDOWNS", {})) + len(getattr(llm_prov, "_PROVIDER_COOLDOWNS", {}))
        getattr(llm_prov, "_MODEL_COOLDOWNS", {}).clear()
        getattr(llm_prov, "_PROVIDER_COOLDOWNS", {}).clear()
    except Exception:
        pass
    _record_audit(admin["sub"], "clear_llm_cooldowns", details={"cleared": cleared}, ip_address=get_trusted_client_ip(request))
    return {"status": "ok", "cleared": cleared, "message": f"Cleared {cleared} active LLM provider/model cooldowns."}


@router.post("/system/clear-caches")
async def admin_clear_all_caches(request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    from api.v1.endpoints import _invalidate_all_app_caches
    _invalidate_all_app_caches(None)
    _record_audit(admin["sub"], "clear_all_app_caches", ip_address=get_trusted_client_ip(request))
    return {"status": "ok", "message": "All application snapshot & calendar caches cleared."}


# ---------------------------------------------------------------------------
# Selective Batch Waitlist & Dynamic Invite Rules Controls
# ---------------------------------------------------------------------------

class AdminInviteRuleSchema(StrictModel):
    tier_name: str = Field(..., min_length=2, max_length=80)
    min_streak_days: int = Field(..., ge=1, le=365)
    min_engagement_score: int = Field(0, ge=0, le=10000)
    min_active_days: int = Field(0, ge=0, le=365)
    min_tasks_saved: int = Field(0, ge=0, le=10000)
    grant_invites: int = Field(..., ge=0, le=500)
    is_active: bool = True


class AdminInviteConfigReq(StrictModel):
    invite_only_mode: Optional[bool] = None
    default_batch_name: Optional[str] = Field(None, max_length=64)
    min_daily_turns_for_streak: Optional[int] = Field(None, ge=1, le=20)
    app_base_url: Optional[str] = Field(None, max_length=300)
    rules: Optional[List[AdminInviteRuleSchema]] = Field(None, max_length=30)


class AdminInviteUserActionReq(StrictModel):
    chat_id: int
    action: str = Field(..., pattern="^(approve_batch|waitlist_user|revoke_access|grant_bonus_invites|freeze_invites|unfreeze_invites)$")
    bonus_invites: int = Field(0, ge=0, le=500)
    batch_name: Optional[str] = Field(None, max_length=64)


@router.get("/invites/overview")
async def admin_invites_overview(admin: Dict[str, Any] = Depends(require_admin)):
    from services.invite_service import admin_get_invites_overview
    return admin_get_invites_overview()


@router.post("/invites/config")
async def admin_invites_update_config(body: AdminInviteConfigReq, request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    from services.invite_service import update_invite_system_config
    rules_dicts = [r.model_dump() for r in body.rules] if body.rules is not None else None
    updated = update_invite_system_config(
        invite_only_mode=body.invite_only_mode,
        default_batch_name=body.default_batch_name,
        min_daily_turns_for_streak=body.min_daily_turns_for_streak,
        app_base_url=body.app_base_url,
        rules=rules_dicts,
    )
    _record_audit(
        admin["sub"],
        "update_invite_config",
        details={"invite_only_mode": updated["invite_only_mode"], "rules_count": len(updated["rules"])},
        ip_address=get_trusted_client_ip(request),
    )
    return {"status": "ok", "config": updated, "message": "Selective batch & invite rules updated."}


@router.post("/invites/user-action")
async def admin_invites_user_action(body: AdminInviteUserActionReq, request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    from services.invite_service import admin_user_invite_action
    from api.v1.endpoints import _invalidate_all_app_caches
    ok, msg = admin_user_invite_action(
        body.chat_id,
        body.action,
        bonus_invites=body.bonus_invites,
        batch_name=body.batch_name,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _invalidate_all_app_caches(body.chat_id)
    db.bump_user_sync_version(body.chat_id, source="admin_invite_action")
    _record_audit(
        admin["sub"],
        f"invite_user:{body.action}",
        target=str(body.chat_id),
        details={"bonus_invites": body.bonus_invites, "batch_name": body.batch_name},
        ip_address=get_trusted_client_ip(request),
    )
    return {"status": "ok", "message": msg}


@router.get("/system/health")
async def admin_system_health(admin: Dict[str, Any] = Depends(require_admin)):
    """Detailed runtime resource profile, DB pool, bounded cache, pending queue, and idempotency observability."""
    from core.resource_profile import get_resource_snapshot
    from core.cache import get_all_cache_metrics

    pending_counts: Dict[str, int] = {}
    idem_counts: Dict[str, int] = {}
    with db.engine.connect() as conn:
        try:
            for st, cnt in conn.execute(text("SELECT status, COUNT(*) FROM pending_actions GROUP BY status")).fetchall():
                pending_counts[str(st or "unknown")] = int(cnt)
        except Exception:
            pass
        try:
            for st, cnt in conn.execute(text("SELECT status, COUNT(*) FROM action_idempotency_keys GROUP BY status")).fetchall():
                idem_counts[str(st or "unknown")] = int(cnt)
        except Exception:
            pass

    return {
        "status": "ok",
        "timestamp": timeutil.now(IST).isoformat(),
        "resources": get_resource_snapshot(),
        "db_pool": db.get_db_pool_metrics(),
        "caches": get_all_cache_metrics(),
        "pending_actions_by_status": pending_counts,
        "idempotency_keys_by_status": idem_counts,
    }


class AdminQuotaUpdateReq(StrictModel):
    daily_token_limit: Optional[int] = Field(None, ge=0, le=50_000_000)
    monthly_token_limit: Optional[int] = Field(None, ge=0, le=500_000_000)
    daily_request_limit: Optional[int] = Field(None, ge=0, le=1_000_000)
    monthly_cost_limit_usd: Optional[float] = Field(None, ge=0.0, le=10_000.0)
    is_blocked: Optional[bool] = None


@router.get("/quotas/{chat_id}")
async def admin_get_user_quota(chat_id: int, request: Request, admin: Dict[str, Any] = Depends(require_admin)):
    """Inspect a user's daily/monthly token, request, and cost quota state."""
    from security.quota_manager import get_user_quota_status
    cid = db.canonical_chat_id(chat_id)
    _record_audit(admin["sub"], "admin_view_user_quota", target=str(cid), ip_address=get_trusted_client_ip(request))
    return {"status": "ok", "quota": get_user_quota_status(cid)}


@router.post("/quotas/{chat_id}")
async def admin_update_user_quota(
    chat_id: int,
    body: AdminQuotaUpdateReq,
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
):
    """Override a user's daily/monthly token, request, cost quota, or block status."""
    from security.quota_manager import set_user_quota_override
    cid = db.canonical_chat_id(chat_id)
    updated = set_user_quota_override(
        cid,
        daily_token_limit=body.daily_token_limit,
        monthly_token_limit=body.monthly_token_limit,
        daily_request_limit=body.daily_request_limit,
        monthly_cost_limit_usd=body.monthly_cost_limit_usd,
        is_blocked=body.is_blocked,
        updated_by=admin["sub"],
    )
    _record_audit(
        admin["sub"],
        "admin_update_user_quota",
        target=str(cid),
        details=body.model_dump(exclude_none=True),
        ip_address=get_trusted_client_ip(request),
    )
    return {"status": "ok", "quota": updated}
