"""
Centralized Multi-Tenant Ownership, Session Verification & Webhook HMAC Helpers (`security/access_control.py`).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from typing import Any, Optional

from fastapi import HTTPException, Request

from core.security import _app_signing_secret, decode_user_token, is_production_env, is_unverified_chat_id_allowed


def resolve_verified_chat_id(request: Request) -> int:
    """
    Synchronously resolves the verified caller `chat_id` for Frontier/API routers.
    Verifies HMAC signature AND checks `session_version` in the DB against revoked sessions.
    """
    auth_hdr = request.headers.get("authorization") or ""
    bearer_raw = None
    if auth_hdr:
        parts = auth_hdr.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            bearer_raw = parts[1].strip()

    supplied_raw = request.headers.get("x-chat-id") or request.query_params.get("chat_id")
    supplied_cid: Optional[int] = None
    if supplied_raw is not None and str(supplied_raw).strip() != "":
        try:
            supplied_cid = int(str(supplied_raw).strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid chat_id parameter.")

    if bearer_raw and bearer_raw.startswith("sapp_"):
        decoded = decode_user_token(bearer_raw)
        if not decoded or decoded.get("cid") is None:
            raise HTTPException(status_code=401, detail="Invalid or expired session token.")
        cid_val = int(decoded["cid"])
        tok_sv = int(decoded.get("sv", 1))
        import db
        cur_sv = db.get_user_session_version(cid_val)
        if tok_sv != cur_sv:
            raise HTTPException(status_code=401, detail="Session has been revoked. Please sign in again.")
        if supplied_cid is not None and int(supplied_cid) != cid_val:
            raise HTTPException(status_code=403, detail="Access denied: chat_id mismatch.")
        return cid_val

    if bearer_raw and is_unverified_chat_id_allowed() and bearer_raw.isdigit():
        cid_val = int(bearer_raw)
        if supplied_cid is not None and int(supplied_cid) != cid_val:
            raise HTTPException(status_code=403, detail="Access denied: chat_id mismatch.")
        return cid_val

    if is_unverified_chat_id_allowed() and supplied_cid is not None:
        return supplied_cid

    raise HTTPException(
        status_code=401,
        detail="Authentication required: please provide a valid Bearer session token.",
    )


def verify_reminder_ownership(conn: Any, item_id: int, chat_id: int) -> bool:
    """Checks strictly whether `item_id` belongs to `chat_id` (or its canonical/linked IDs)."""
    import db
    from sqlalchemy import bindparam, text

    linked = [int(c) for c in db.get_all_linked_chat_ids(chat_id)]
    if not linked:
        linked = [int(chat_id)]
    stmt = text(
        "SELECT mi.id FROM memory_items mi "
        "JOIN users u ON mi.user_id = u.id "
        "WHERE mi.id = :item_id AND u.telegram_chat_id IN :cids"
    ).bindparams(bindparam("cids", expanding=True))
    row = conn.execute(stmt, {"item_id": int(item_id), "cids": linked}).first()
    return row is not None


def verify_document_ownership(doc_entry: Optional[dict], chat_id: int) -> bool:
    """Verifies that a transient document entry in DOCUMENT_TRUNK belongs to the caller."""
    if not doc_entry or doc_entry.get("chat_id") is None:
        return False
    import db

    return int(db.canonical_chat_id(doc_entry["chat_id"])) == int(db.canonical_chat_id(chat_id))


def sign_bubble_invite_code(owner_chat_id: int, bubble_slug: str) -> str:
    """
    Generates an unforgeable `SAPTIC-...` invite code bound to owner + bubble_slug via HMAC-SHA256.
    """
    nonce = secrets.token_hex(6).upper()
    slug_clean = "".join(ch for ch in (bubble_slug or "BUBBLE") if ch.isalnum())[:12].upper() or "BUBBLE"
    payload = f"{int(owner_chat_id)}:{bubble_slug}:{nonce}"
    sig = hmac.new(_app_signing_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:10].upper()
    return f"SAPTIC-{slug_clean}-{nonce}-{sig}"


def verify_bubble_invite_signature(owner_chat_id: int, bubble_slug: str, invite_code: str) -> bool:
    """Verifies full invite code format and HMAC suffix when structured, rejecting tampered codes."""
    parts = (invite_code or "").strip().split("-")
    if len(parts) == 4 and parts[0] == "SAPTIC":
        _, _, nonce, given_sig = parts
        payload = f"{int(owner_chat_id)}:{bubble_slug}:{nonce}"
        expected_sig = hmac.new(_app_signing_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:10].upper()
        return hmac.compare_digest(given_sig.upper(), expected_sig)
    # Reject malformed/truncated codes rather than bypassing
    return False


def verify_payment_webhook_signature(
    raw_body: bytes,
    signature_header: Optional[str],
    secret: Optional[str] = None,
) -> bool:
    """
    Verifies HMAC-SHA256 payment webhook signature (fails closed in production
    or whenever webhook secret is configured).
    """
    resolved_secret = (
        secret
        or os.getenv("PAYMENT_WEBHOOK_SECRET")
        or os.getenv("RAZORPAY_WEBHOOK_SECRET")
        or ""
    ).strip()

    if not resolved_secret:
        if is_production_env():
            return False
        # In local unit tests without a secret env var configured, require either non-prod mode
        return False if os.getenv("REQUIRE_PAYMENT_WEBHOOK_SIGNATURE", "").strip() == "1" else True

    if not signature_header:
        return False
    expected = hmac.new(resolved_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    cleaned_sig = signature_header.strip()
    if cleaned_sig.startswith("sha256="):
        cleaned_sig = cleaned_sig[7:]
    return hmac.compare_digest(cleaned_sig.lower(), expected.lower())
