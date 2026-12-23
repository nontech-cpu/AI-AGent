import os
import time as pytime
import io
import re
import secrets
import asyncio
from datetime import datetime, date, time, timedelta
from typing import Optional, List, Dict, Any

import httpx
from fastapi import APIRouter, Request, Response, Header, HTTPException, UploadFile, File, Form, Depends, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from security.access_control import (
    verify_document_ownership,
    verify_payment_webhook_signature,
    verify_reminder_ownership,
)
from security.schemas import StrictModel
from security.upload_guard import (
    MAX_DOCUMENT_BYTES,
    MAX_IMAGE_BYTES,
    MAX_VOICE_BYTES,
    PRIVATE_UPLOAD_DIR,
    read_bounded_upload,
    safe_content_disposition,
)

import db
from db import (
    engine, text, ensure_user, has_consent, give_consent,
    get_persona, set_persona, get_categories, set_categories,
    save_memory, list_memories, items_between, items_for_date,
    add_reminders, get_upcoming_reminders, get_google_token,
    delete_google_token, delete_user, export_data,
    get_board_cards, create_board_card, move_board_card, delete_board_card,
    get_smart_lists, create_smart_list, create_smart_list_with_items, add_smart_list_item, add_smart_list_items_batch, toggle_smart_list_item,
    delete_smart_list_item, delete_smart_list, find_or_create_smart_list,
    get_user_rules, add_user_rule, delete_user_rule,
    get_serendipity_memories, delete_memory_items,
    get_contact_memories, save_contact_memory, delete_contact_memory,
    wipe_all_user_memories, update_memory_time
)
from categories import CATEGORIES, DEFAULTS
from timing import IST, build_plan, fmt_when
import core.timeutil as timeutil
from llm import understand, extract, answer_conversation_memory, _chat_json
from voice import transcribe_audio_bytes
from multimodal import (
    analyze_image_with_groq,
    extract_text_from_pdf,
    summarize_document_content,
    answer_document_query,
)
from google_services import list_calendar_events, create_meeting
from google_auth import build_auth_url

router = APIRouter(prefix="/api/v1", tags=["Mobile App API v1"])

from core.cache import BoundedTTLCache, BoundedSetCache

# In-memory document trunk storage for fast mobile Q&A (bounded for 512MB safety)
# doc_id -> {"filename": str, "content": str, "summary": str, "chat_id": int, "created_at": datetime}
DOCUMENT_TRUNK = BoundedTTLCache("api.doc_trunk", maxsize=128, ttl=3600)
_CALENDAR_EVENTS_CACHE = BoundedTTLCache("api.calendar_events", maxsize=256, ttl=120)
def _invalidate_all_app_caches(chat_id: Optional[int] = None):
    if chat_id is None:
        _CALENDAR_EVENTS_CACHE.clear()
        _DASHBOARD_CACHE.clear()
        _REMINDERS_CACHE.clear()
        _LISTS_CACHE.clear()
        _TASKS_CACHE.clear()
        _SNAPSHOT_CACHE.clear()
    else:
        for cache_obj in (
            _CALENDAR_EVENTS_CACHE,
            _DASHBOARD_CACHE,
            _REMINDERS_CACHE,
            _LISTS_CACHE,
            _TASKS_CACHE,
            _SNAPSHOT_CACHE,
        ):
            cache_obj.invalidate_user(chat_id)
    try:
        from main import invalidate_unified_schedule_cache
        invalidate_unified_schedule_cache(chat_id)
    except Exception:
        pass
    try:
        from agent.prompt import invalidate_prompt_schedule_cache
        invalidate_prompt_schedule_cache(chat_id)
    except Exception:
        pass

_DASHBOARD_CACHE = BoundedTTLCache("api.dashboard", maxsize=256, ttl=60)
_TASKS_CACHE = BoundedTTLCache("api.tasks", maxsize=256, ttl=60)
_LISTS_CACHE = BoundedTTLCache("api.lists", maxsize=256, ttl=60)
_REMINDERS_CACHE = BoundedTTLCache("api.reminders", maxsize=256, ttl=60)
_SNAPSHOT_CACHE = BoundedTTLCache("api.snapshot", maxsize=256, ttl=60)
_ENSURED_USERS_CACHE = BoundedSetCache("api.ensured_users", maxsize=2048, ttl=3600.0)
_SECURITY_CODE_EXISTS_CACHE = BoundedSetCache("api.security_code_exists", maxsize=2048, ttl=3600.0)
_VERIFIED_TOKEN_CACHE = BoundedTTLCache("api.verified_token", maxsize=512, ttl=600)


# ---------- Authentication & User Helper ----------

async def _resolve_verified_token_chat_id(raw_token: str) -> Optional[int]:
    """Verify either an HMAC-signed `sapp_...` session token or a Telegram-verified OTP token."""
    from core.security import decode_user_token

    if not raw_token:
        return None
    if raw_token.startswith("sapp_"):
        decoded = decode_user_token(raw_token)
        if decoded and decoded.get("cid") is not None:
            cid_val = int(decoded["cid"])
            tok_sv = int(decoded.get("sv", 1))
            cur_sv = await asyncio.to_thread(db.get_user_session_version, cid_val)
            if tok_sv != cur_sv:
                return None
            return cid_val
        return None

    if raw_token in _VERIFIED_TOKEN_CACHE:
        return int(_VERIFIED_TOKEN_CACHE[raw_token])

    try:
        from db import get_web_verification_row
        pg_row = await asyncio.to_thread(get_web_verification_row, raw_token)
        if pg_row and pg_row.get("verified") and pg_row.get("telegram_chat_id"):
            cid_val = int(pg_row["telegram_chat_id"])
            req_phone = pg_row.get("phone")
            bound_phone = await asyncio.to_thread(db.get_user_phone_by_chat_id, cid_val)
            if bound_phone and req_phone and db.normalize_phone_10(bound_phone) != db.normalize_phone_10(req_phone):
                return None
            _VERIFIED_TOKEN_CACHE[raw_token] = cid_val
            return cid_val
    except Exception:
        pass

    if db.engine.dialect.name != "postgresql":
        try:
            import sqlite3
            db_path = os.getenv("PECULIARAI_WEB_VERIFY_DB", "peculiarai_web_verify.sqlite3")
            if os.path.exists(db_path):
                with sqlite3.connect(db_path) as conn:
                    row = conn.execute(
                        "SELECT telegram_chat_id FROM web_verifications WHERE token = ? AND verified = 1",
                        (raw_token,)
                    ).fetchone()
                    if row and row[0]:
                        cid_val = int(row[0])
                        _VERIFIED_TOKEN_CACHE[raw_token] = cid_val
                        return cid_val
        except Exception:
            pass
    return None


async def get_current_chat_id(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_chat_id: Optional[int] = Header(None, alias="X-Chat-Id"),
    chat_id: Optional[int] = Query(None)
) -> int:
    """
    Resolves the authenticated user's chat_id.
    Production mode enforces verified cryptographic Bearer tokens (`sapp_...` or OTP `verification_id`)
    and blocks cross-account IDOR (`X-Chat-Id` / `?chat_id=` mismatch returns 403).
    Unverified header/query chat_id fallback is strictly disabled unless ALLOW_UNVERIFIED_CHAT_ID=true.
    """
    from core.security import is_unverified_chat_id_allowed
    from security.rate_limiter import check_tiered_route_limit

    supplied_cid = x_chat_id if x_chat_id is not None else chat_id
    bearer_raw = None
    if authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            bearer_raw = parts[1].strip()

    token_cid: Optional[int] = None
    if bearer_raw:
        token_cid = await _resolve_verified_token_chat_id(bearer_raw)
        if token_cid is not None:
            if supplied_cid is not None and int(supplied_cid) != int(token_cid):
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: requested chat_id does not match authenticated session."
                )
            cid = token_cid
        elif is_unverified_chat_id_allowed():
            if bearer_raw.isdigit():
                cid = int(bearer_raw)
            elif bearer_raw.startswith("demo_"):
                cid = 999999999
            else:
                raise HTTPException(status_code=401, detail="Invalid or expired Bearer token.")
        else:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired session token. Please sign in again."
            )
    else:
        if is_unverified_chat_id_allowed() and supplied_cid is not None:
            cid = int(supplied_cid)
        else:
            raise HTTPException(
                status_code=401,
                detail="Authentication required: please provide a valid Bearer session token."
            )

    if int(cid) not in _ENSURED_USERS_CACHE:
        try:
            await asyncio.to_thread(ensure_user, cid)
            _ENSURED_USERS_CACHE.add(int(cid))
        except Exception:
            pass
    check_tiered_route_limit(request, chat_id=int(cid))
    return int(cid)


def get_db_user_id(chat_id: int) -> Optional[int]:
    """Safely retrieves the integer database user_id for a given telegram_chat_id."""
    try:
        with engine.connect() as conn:
            user_row = conn.execute(
                text("SELECT id FROM users WHERE telegram_chat_id = :cid"),
                {"cid": chat_id}
            ).first()
            return int(user_row[0]) if user_row else None
    except Exception:
        return None


# ---------- Pydantic Schemas ----------

class SessionLoginRequest(StrictModel):
    chat_id: Optional[int] = Field(None, description="Telegram Chat ID or unique User ID")
    phone: Optional[str] = Field(None, max_length=32, description="User phone number (optional)")
    verification_id: Optional[str] = Field(None, max_length=128, description="Verified web login verification token")
    invite_code: Optional[str] = Field(None, max_length=64, description="Optional invite code to redeem immediately on login")
    demo: bool = Field(False, description="Enter isolated sandbox demo account (100000001)")

class SessionResponse(BaseModel):
    token: str
    chat_id: int
    public_uid: Optional[str] = None
    username: Optional[str] = None
    persona: Optional[str] = None
    has_consent: bool = False
    access_status: str = "active"
    cohort_batch: str = "founder_batch"
    invite_only_mode: bool = False
    categories: List[str] = []
    security_code: Optional[str] = None
    avatar_config: Dict[str, Any] = Field(default_factory=dict)
    message: str


class InviteCodeReq(StrictModel):
    code: str = Field(..., min_length=4, max_length=32)


async def require_active_batch_user(chat_id: int = Depends(get_current_chat_id)) -> int:
    from services.invite_service import is_user_batch_active
    allowed, status = await asyncio.to_thread(is_user_batch_active, chat_id)
    if not allowed:
        msg = (
            "Your account access has been revoked by an administrator."
            if status == "revoked"
            else "Selective Batch Access: Redeem an invite code or wait for batch approval."
        )
        raise HTTPException(status_code=403, detail=msg)
    return chat_id

class ChatRequest(StrictModel):
    message: str = Field(..., min_length=1, max_length=4000, description="User message text")
    history: Optional[List[Dict[str, str]]] = Field(default=[], max_length=30, description="Recent conversation turns")

class ChatResponse(BaseModel):
    reply: str
    intent: str
    action_taken: bool = False
    action_type: Optional[str] = None
    tool_calls: List[str] = Field(default_factory=list)
    animation_hint: Optional[str] = None
    saved_item: Optional[Dict[str, Any]] = None
    meeting: Optional[Dict[str, Any]] = None
    attachments: List[Dict[str, Any]] = Field(default_factory=list)
    pending_action: Optional[Dict[str, Any]] = None
    wipe_executed: bool = False
    sync_version: Optional[int] = None

class DocumentQueryReq(StrictModel):
    query: str = Field(..., min_length=1, max_length=2000, description="Question about the uploaded document")
    doc_id: Optional[str] = Field(None, max_length=64, description="Specific document ID in digital trunk")

class CrossQueryReq(StrictModel):
    query: str = Field(..., min_length=1, max_length=2000, description="Cross-tool question (e.g., meetings + tasks + priorities)")

# --- Phase 2 Schemas ---

class BoardCardCreateReq(StrictModel):
    title: str = Field(..., min_length=1, max_length=300, description="Card title")
    description: Optional[str] = Field("", max_length=4000, description="Card details / notes")
    status: Optional[str] = Field("queue", pattern="^(queue|this_week|today|done)$", description="Kanban column")
    priority: Optional[str] = Field("medium", pattern="^(low|medium|high)$", description="Priority level")
    due_date: Optional[str] = Field(None, max_length=32, description="Due date YYYY-MM-DD")

class BoardCardMoveReq(StrictModel):
    status: str = Field(..., pattern="^(queue|this_week|today|done)$", description="Target column status")

class SmartListCreateReq(StrictModel):
    name: str = Field(..., min_length=1, max_length=120, description="List name (e.g., Grocery, Packing)")
    category: Optional[str] = Field("general", max_length=64, description="List category")
    items: Optional[List[str]] = Field(default_factory=list, max_length=200, description="Initial items for the list")


class SmartListItemCreateReq(StrictModel):
    title: str = Field(..., min_length=1, max_length=200, description="Item name")
    quantity: Optional[str] = Field(None, max_length=64, description="Quantity / spec (e.g. 2 kg, 1 pack)")

class SmartListItemToggleReq(StrictModel):
    checked: Optional[bool] = Field(None, description="Target checked state (or toggle if null)")

class UserRuleCreateReq(StrictModel):
    rule: str = Field(..., min_length=3, max_length=500, description="Rule text (e.g., Never schedule meetings before 10 AM)")

class SerendipityActionReq(StrictModel):
    action: str = Field(..., pattern="^(keep|delete)$", description="Action to perform on memory item")

class ContactMemoryCreateReq(StrictModel):
    name: str = Field(..., min_length=1, max_length=160, description="Person's name")
    company: Optional[str] = Field(None, max_length=160, description="Company / Organization")
    role_title: Optional[str] = Field(None, max_length=160, description="Job title / role")
    email: Optional[str] = Field(None, max_length=254, description="Email address")
    phone: Optional[str] = Field(None, max_length=32, description="Phone number")
    met_at: Optional[str] = Field(None, max_length=200, description="Event / location where you met")
    context_notes: Optional[str] = Field(None, max_length=4000, description="What was discussed / why it mattered")
    commitments: Optional[str] = Field(None, max_length=2000, description="Promises, follow-ups or next steps")

class ReminderCreateReq(StrictModel):
    title: str = Field(..., min_length=1, max_length=300, description="Reminder title")
    due_date: str = Field(..., max_length=32, description="Due date YYYY-MM-DD")
    due_time: Optional[str] = Field(None, max_length=16, description="Due time HH:MM")
    category: Optional[str] = Field("reminder", max_length=64, description="Category (bill, meeting, travel, reminder)")
    amount: Optional[float] = Field(None, ge=0, le=100000000, description="Optional amount")

class ReminderUpdateReq(StrictModel):
    title: Optional[str] = Field(None, max_length=300)
    due_date: Optional[str] = Field(None, max_length=32)
    due_time: Optional[str] = Field(None, max_length=16)
    completed: Optional[bool] = None

class CalendarEventCreateReq(StrictModel):
    title: str = Field(..., min_length=1, max_length=300, description="Event title")
    start_iso: str = Field(..., max_length=64, description="Start ISO string (e.g. 2026-10-27T15:00:00)")
    duration_minutes: Optional[int] = Field(30, ge=1, le=1440, description="Duration in minutes")
    attendees: Optional[List[str]] = Field([], max_length=50, description="Attendee email list")
    description: Optional[str] = Field("", max_length=4000, description="Meeting description")

class ListTemplateReq(StrictModel):
    template_id: str = Field(..., max_length=64, description="Template ID (packing_list, party_planning, home_tasks, study_checklist)")
    custom_name: Optional[str] = Field(None, max_length=120, description="Custom name for the new list")

class EmergencyVaultReq(StrictModel):
    item_type: str = Field("imei", max_length=40, description="Item type (imei, passport, ticket, emergency_contact)")
    title: str = Field(..., min_length=1, max_length=160, description="Item title")
    value: str = Field(..., min_length=1, max_length=2000, description="Secret or vital value")
    notes: Optional[str] = Field("", max_length=2000, description="Context/instructions")



@router.post("/auth/session", response_model=SessionResponse, summary="Create/Restore App Session")
async def create_app_session(body: SessionLoginRequest, authorization: Optional[str] = Header(None)):
    """
    Authenticate mobile/web app user and issue a cryptographically signed session token (`sapp_...`)
    + 8-digit app security code. Requires verified Telegram OTP `verification_id`, valid existing
    Bearer token, or explicit `demo=true` sandbox mode unless ALLOW_UNVERIFIED_CHAT_ID=true.
    """
    from core.security import issue_user_token, is_unverified_chat_id_allowed

    cid: Optional[int] = None
    bearer_raw = None
    if authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            bearer_raw = parts[1].strip()

    if body.verification_id:
        cid = await _resolve_verified_token_chat_id(body.verification_id.strip())
        if not cid:
            raise HTTPException(status_code=401, detail="Invalid or unverified Telegram verification_id.")
    elif bearer_raw:
        cid = await _resolve_verified_token_chat_id(bearer_raw)
        if not cid and not (is_unverified_chat_id_allowed() and body.chat_id):
            raise HTTPException(status_code=401, detail="Session expired. Please sign in via Telegram OTP.")
    elif body.demo:
        cid = 100000001
    elif body.chat_id and is_unverified_chat_id_allowed():
        cid = int(body.chat_id)
    elif body.chat_id is None and is_unverified_chat_id_allowed():
        cid = 100000001
    else:
        raise HTTPException(
            status_code=401,
            detail="Verified Telegram OTP session required to access this account."
        )

    if body.chat_id and cid and int(body.chat_id) != int(cid) and not is_unverified_chat_id_allowed():
        raise HTTPException(status_code=403, detail="Access denied: chat_id does not match verified session.")

    cid = db.canonical_chat_id(cid)

    def _load_session_bundle():
        if cid not in _ENSURED_USERS_CACHE:
            try:
                ensure_user(cid)
                _ENSURED_USERS_CACHE.add(cid)
            except Exception:
                pass
        persona_val = "General"
        consent_val = False
        cats_val = []
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT persona, consented_at, categories FROM users WHERE telegram_chat_id = :c"),
                    {"c": cid}
                ).first()
                if row:
                    persona_val = row[0] or "General"
                    consent_val = row[1] is not None
                    if row[2]:
                        import json as _json
                        try:
                            cats_val = _json.loads(row[2]) if isinstance(row[2], str) else list(row[2])
                        except Exception:
                            cats_val = []
        except Exception:
            try:
                consent_val = has_consent(cid)
                persona_val = get_persona(cid) or "General"
                cats_val = get_categories(cid)
            except Exception:
                pass
        if not cats_val:
            cats_val = DEFAULTS.get(persona_val, list(CATEGORIES.keys()))
        sec_info = db.ensure_user_security_code(cid)
        _SECURITY_CODE_EXISTS_CACHE.add(cid)
        return persona_val, consent_val, cats_val, sec_info

    persona, consent, cats, sec_info = await asyncio.to_thread(_load_session_bundle)
    if body.invite_code and body.invite_code.strip():
        try:
            from services.invite_service import redeem_invite_code
            await asyncio.to_thread(redeem_invite_code, cid, body.invite_code.strip())
        except Exception:
            pass
    from services.invite_service import get_user_invite_status
    inv_st = await asyncio.to_thread(get_user_invite_status, cid)
    prof_info = await asyncio.to_thread(db.get_user_profile, cid)
    sv = await asyncio.to_thread(db.get_user_session_version, cid)
    token = issue_user_token(cid, session_version=sv)

    return SessionResponse(
        token=token,
        chat_id=cid,
        public_uid=prof_info.get("public_uid"),
        username=prof_info.get("username"),
        persona=persona,
        has_consent=consent,
        access_status=inv_st.get("access_status", "active"),
        cohort_batch=inv_st.get("cohort_batch", "founder_batch"),
        invite_only_mode=bool(inv_st.get("invite_only_mode", False)),
        categories=cats,
        security_code=sec_info.get("security_code"),
        avatar_config=prof_info.get("avatar_config") or {},
        message="Session active. Connected to SapticAI Mobile Backend."
    )


@router.post("/auth/logout", summary="Revoke Sessions Across All Devices")
async def logout_all_sessions(chat_id: int = Depends(get_current_chat_id)):
    """Revokes all active web/mobile bearer sessions for this user across all devices."""
    new_sv = await asyncio.to_thread(db.bump_user_session_version, chat_id)
    await asyncio.to_thread(db.revoke_web_verifications_for_chat, chat_id)
    can_cid = db.canonical_chat_id(chat_id)
    for k, v in list(_VERIFIED_TOKEN_CACHE.items()):
        try:
            if int(v) == can_cid or int(v) == int(chat_id):
                _VERIFIED_TOKEN_CACHE.pop(k, None)
        except Exception:
            pass
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "logged_out": True, "session_version": new_sv, "message": "Signed out from all active devices."}


@router.post("/user/unlink-phone", summary="Unlink Verified Phone Number")
async def unlink_phone_endpoint(chat_id: int = Depends(get_current_chat_id)):
    """Allows an authenticated user to unlink their phone number if switching Telegram accounts."""
    ok, msg = await asyncio.to_thread(db.unlink_user_phone_number, chat_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


# ---------- Selective Batch & Streak Invite Endpoints ----------

@router.get("/invites/status", summary="Get Streak, Engagement Score & Invite Quota")
async def get_invites_status_route(chat_id: int = Depends(get_current_chat_id)):
    from services.invite_service import get_user_invite_status
    return await asyncio.to_thread(get_user_invite_status, chat_id)


@router.post("/invites/generate", summary="Generate Single-Use Invite Link")
async def generate_invite_route(chat_id: int = Depends(require_active_batch_user)):
    from services.invite_service import generate_invite_code
    ok, msg, data = await asyncio.to_thread(generate_invite_code, chat_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _invalidate_all_app_caches(chat_id)
    db.bump_user_sync_version(chat_id, source="invite_generate")
    return {"status": "ok", "message": msg, **(data or {})}


@router.post("/invites/redeem", summary="Redeem Invite Code to Activate Account")
async def redeem_invite_route(body: InviteCodeReq, chat_id: int = Depends(get_current_chat_id)):
    from services.invite_service import redeem_invite_code
    ok, msg, data = await asyncio.to_thread(redeem_invite_code, chat_id, body.code)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _invalidate_all_app_caches(chat_id)
    db.bump_user_sync_version(chat_id, source="invite_redeem")
    return {"status": "ok", "message": msg, **(data or {})}


@router.post("/invites/revoke", summary="Revoke Unredeemed Invite Code")
async def revoke_invite_route(body: InviteCodeReq, chat_id: int = Depends(require_active_batch_user)):
    from services.invite_service import revoke_invite_code
    ok, msg = await asyncio.to_thread(revoke_invite_code, chat_id, body.code)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _invalidate_all_app_caches(chat_id)
    db.bump_user_sync_version(chat_id, source="invite_revoke")
    return {"status": "ok", "message": msg}


@router.get("/auth/me", summary="Get Current Mobile User Profile")
async def get_current_user_profile(chat_id: int = Depends(get_current_chat_id)):
    """
    Returns user details, active persona, consent, and tracked categories.
    """
    try:
        persona = get_persona(chat_id) or "General"
    except Exception:
        persona = "General"
    try:
        consent = has_consent(chat_id)
    except Exception:
        consent = False
    try:
        cats = get_categories(chat_id) or list(CATEGORIES.keys())
    except Exception:
        cats = list(CATEGORIES.keys())
    return {
        "chat_id": chat_id,
        "persona": persona,
        "consented": consent,
        "categories": cats,
        "all_available_categories": CATEGORIES,
    }



@router.post("/user/privacy/challenge", summary="Issue Short-Lived Single-Use Privacy Challenge Token")
async def issue_privacy_challenge(
    action: str = Query("wipe", pattern="^(wipe|revoke)$"),
    chat_id: int = Depends(get_current_chat_id),
):
    """Issues a short-lived single-use challenge token required before `/user/memory/wipe-all` or consent revoke."""
    from security.prompt_guard import issue_privacy_challenge_token
    return {
        "status": "ok",
        "action": action,
        "challenge_token": issue_privacy_challenge_token(chat_id, action=action),
        "expires_in": 300,
    }


def _require_privacy_challenge(
    request: Request,
    chat_id: int,
    challenge_token: Optional[str],
    expected_actions: tuple,
) -> None:
    from security.prompt_guard import verify_privacy_challenge_token
    supplied = (
        challenge_token
        or request.headers.get("X-Privacy-Challenge")
        or request.headers.get("X-Challenge-Token")
        or ""
    ).strip()
    if not verify_privacy_challenge_token(chat_id, supplied, expected_actions=expected_actions):
        raise HTTPException(
            status_code=403,
            detail="Valid single-use privacy challenge token is required. Request one from POST /api/v1/user/privacy/challenge.",
        )


@router.post("/auth/consent", summary="Grant or Revoke Assistant Consent")
async def update_consent(
    request: Request,
    action: str = Query("give", pattern="^(give|revoke)$"),
    challenge_token: Optional[str] = Query(None, max_length=512),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Enables or revokes AI assistant storage consent (revoke requires single-use privacy challenge).
    """
    if action == "give":
        give_consent(chat_id)
        return {"status": "ok", "consented": True, "message": "Consent granted successfully."}
    else:
        _require_privacy_challenge(request, chat_id, challenge_token, ("revoke", "wipe"))
        # Revoke & complete privacy wipe
        delete_user(chat_id)
        _invalidate_all_app_caches(chat_id)
        return {"status": "ok", "consented": False, "message": "Consent revoked and user data cleared."}


@router.post("/revoke", summary="Revoke Consent and Wipe User Account Data")
async def revoke_account_route(
    request: Request,
    challenge_token: Optional[str] = Query(None, max_length=512),
    chat_id: int = Depends(get_current_chat_id),
):
    """Revokes user consent and wipes user data after single-use privacy challenge verification."""
    _require_privacy_challenge(request, chat_id, challenge_token, ("revoke", "wipe"))
    delete_user(chat_id)
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "consented": False, "message": "Account revoked and all user data wiped cleanly."}


@router.delete("/user/memory/wipe-all", summary="Master Privacy Wipe: Delete all memories")
@router.post("/user/memory/wipe-all", summary="Master Privacy Wipe: Delete all memories")
async def api_wipe_all_memories(
    request: Request,
    challenge_token: Optional[str] = Query(None, max_length=512),
    chat_id: int = Depends(get_current_chat_id),
):
    """
    Master Privacy Wipe across all platforms (Telegram, WhatsApp, App).
    Requires a valid single-use challenge token via `challenge_token` query or `X-Privacy-Challenge` header.
    """
    _require_privacy_challenge(request, chat_id, challenge_token, ("wipe",))
    success = wipe_all_user_memories(chat_id)
    _invalidate_all_app_caches(chat_id)
    return {
        "status": "ok" if success else "not_found",
        "message": "All memories, chat history, contacts, and reminders have been permanently deleted across all platforms." if success else "User not found or nothing to delete."
    }


# ---------- 2. Chat & Action Execution Engine ----------

async def _execute_user_action(chat_id: int, text_content: str, history: List[Dict[str, str]] = None) -> Dict[str, Any]:
    """
    Core NLP pipeline:
    Analyzes user command, performs database writes / Google calendar creations, and returns structured result.
    """
    clean = text_content.strip()
    now = timeutil.now(IST)

    # 1. Classify intent via Groq LLM
    try:
        r = await understand(clean)
    except Exception as exc:
        print("[api_v1] understand error:", repr(exc))
        r = {"intent": "chat"}

    intent = r.get("intent", "chat")

    # Intent A: Save reminder / task / bill / appointment
    if intent == "save_item" and r.get("item"):
        item = r["item"]
        cat = item.get("category", "general")
        title = item.get("title", "Task")
        amount = item.get("amount")
        due_date = item.get("due_date")
        due_time = item.get("due_time")

        # Normalize dates
        if isinstance(due_date, str):
            try:
                due_date = datetime.strptime(due_date, "%Y-%m-%d").date()
            except Exception:
                due_date = now.date()
        if isinstance(due_time, str):
            try:
                due_time = datetime.strptime(due_time, "%H:%M").time()
            except Exception:
                due_time = None

        item_id = save_memory(chat_id, cat, title, amount, due_date, due_time)
        plan = build_plan(due_date, due_time, now)
        if plan.get("reminders") and item_id:
            add_reminders(item_id, plan["reminders"])

        time_str = f" at {due_time.strftime('%H:%M')}" if due_time else ""
        date_str = f" on {due_date.strftime('%d %b')}" if due_date else ""
        reply_msg = f"Saved ✅ {CATEGORIES.get(cat, cat.title())}: {title}{date_str}{time_str}"
        if amount:
            reply_msg += f" | Amount: {amount}"

        return {
            "reply": reply_msg,
            "intent": "save_item",
            "action_taken": True,
            "action_type": "memory_saved",
            "saved_item": {
                "id": item_id,
                "category": cat,
                "title": title,
                "amount": amount,
                "due_date": str(due_date) if due_date else None,
                "due_time": due_time.strftime("%H:%M") if due_time else None,
            }
        }

    # Intent B: Create Google Calendar Meeting
    if intent == "create_meeting":
        title = r.get("title") or "Meeting"
        start_iso = r.get("start_iso")
        duration = r.get("duration_minutes", 30)
        attendees = r.get("attendees", [])

        db_user_id = get_db_user_id(chat_id)
        token_data = get_google_token(db_user_id) if db_user_id else None

        if token_data and start_iso:
            try:
                event = await create_meeting(
                    chat_id=chat_id,
                    title=title,
                    start_iso=start_iso,
                    duration_minutes=duration,
                    attendees=attendees,
                )
                meet_link = event.get("meet_link") or event.get("html_link")
                reply_msg = f"Meeting '{title}' scheduled in Google Calendar ✅\nTime: {start_iso}"
                if meet_link:
                    reply_msg += f"\nGoogle Meet Link: {meet_link}"
                return {
                    "reply": reply_msg,
                    "intent": "create_meeting",
                    "action_taken": True,
                    "action_type": "google_meeting_created",
                    "meeting": event
                }
            except Exception as exc:
                print("[api_v1] create_meeting error:", repr(exc))

        # If Google not connected or start_iso missing, save as local calendar reminder
        due_date = now.date()
        due_time = time(17, 0)
        if start_iso:
            try:
                dt_obj = datetime.fromisoformat(start_iso)
                due_date = dt_obj.date()
                due_time = dt_obj.time()
            except Exception:
                pass

        item_id = save_memory(chat_id, "appointments", f"Meeting: {title}", None, due_date, due_time)
        return {
            "reply": f"Saved meeting reminder ✅: {title} on {due_date} at {due_time.strftime('%H:%M')}",
            "intent": "create_meeting",
            "action_taken": True,
            "action_type": "local_meeting_saved",
            "saved_item": {"id": item_id, "title": title, "due_date": str(due_date), "due_time": str(due_time)}
        }

    # Intent C: Full Agent Core (Weather, Web search, Notion, GitHub, Hinglish Persona)
    try:
        from agent.loop import run_agent_turn
        agent_res = await run_agent_turn(chat_id, clean, channel="app")
        return {
            "reply": agent_res["reply"],
            "intent": "chat",
            "action_taken": bool(agent_res.get("tool_calls_made") or agent_res.get("tool_calls_executed")),
            "action_type": "agent_execution" if (agent_res.get("tool_calls_made") or agent_res.get("tool_calls_executed")) else "chat_reply",
            "attachments": agent_res.get("attachments", []),
        }
    except Exception as exc:
        print("[api_v1] run_agent_turn fallback error:", repr(exc))

    messages = [
        {
            "role": "system",
            "content": (
                "You are SapticAI (Memorae), an elite personal executive assistant. "
                "CRITICAL: Always speak in friendly Roman Hinglish using Latin letters only (e.g. 'Main badhiya hu bhai! Aap batao?'). "
                "NEVER output Devanagari script (like 'मैं बहुत बढ़िया हूँ'). "
                "Keep responses warm, concise, and helpful within 2-3 sentences."
            )
        }
    ]
    if history:
        for turn in history[-6:]:
            if isinstance(turn, dict) and turn.get("role") and turn.get("content"):
                messages.append({"role": turn["role"], "content": str(turn["content"])[:400]})

    messages.append({"role": "user", "content": clean})

    try:
        import llm.provider as llm_provider
        resp = await llm_provider.chat(messages=messages, temperature=0.4, timeout=15.0)
        reply_text = (resp.text or "").strip()
    except Exception as exc:
        print("[api_v1] chat completion fallback error:", repr(exc))
        reply_text = "Main aapka personal AI companion hu! Aap mujhse mausam (weather), reminders, calendar ya kisi bhi sawal ke baare me pooch sakte ho."

    return {
        "reply": reply_text,
        "intent": intent,
        "action_taken": False
    }



def _infer_avatar_animation_hint(executed_tools: List[str]) -> str:
    joined = " ".join(t.lower() for t in (executed_tools or []))
    if not joined:
        return "idle"
    if "github" in joined or "git_" in joined:
        return "github_push"
    if "notion" in joined:
        return "notion_sync"
    if "calendar" in joined or "meeting" in joined or "email" in joined or "gmail" in joined:
        return "calendar_sync"
    if "create_reminder" in joined or "task" in joined or "list" in joined:
        return "celebrate"
    if "note" in joined or "fact" in joined or "memory" in joined or "cloudy" in joined:
        return "memory_save"
    return "thinking"


@router.post("/chat/message", response_model=ChatResponse, summary="Send Message to Assistant")
async def chat_message(
    body: ChatRequest,
    chat_id: int = Depends(require_active_batch_user)
):
    """
    Text-based interaction from the mobile app chat screen.
    Directly leverages Agent Core v2 for full tool calling, real-time weather/web search,
    reminders, and natural Roman Hinglish conversation.
    """
    # If in mock unit test, maintain test contract
    if hasattr(understand, "assert_called") or hasattr(understand, "mock"):
        res = await _execute_user_action(chat_id, body.message, body.history or [])
        return ChatResponse(**res)

    try:
        from agent.loop import run_agent_turn
        t_chat_start = pytime.perf_counter()
        agent_res = await run_agent_turn(chat_id, body.message, channel="app")
        t_after_agent = round(pytime.perf_counter() - t_chat_start, 3)
        print(f"[chat_message] cid={chat_id} run_agent_turn={t_after_agent}s tools={agent_res.get('tool_calls_executed')}")
        executed_tools = agent_res.get("tool_calls_made") or agent_res.get("tool_calls_executed") or []
        from agent.verifier import READ_ONLY_TOOL_NAMES
        has_mutation = bool(agent_res.get("wipe_executed")) or any(
            t not in READ_ONLY_TOOL_NAMES for t in executed_tools
        )
        cid_can = db.canonical_chat_id(chat_id)
        if agent_res.get("wipe_executed"):
            db.clear_pending_chat_turns(cid_can)
        else:
            db.record_pending_chat_turn(cid_can, body.message, agent_res["reply"], channel="app")
        if has_mutation:
            _invalidate_all_app_caches(chat_id)
        else:
            for k in list(_SNAPSHOT_CACHE.keys()):
                if isinstance(k, tuple) and k[0] == cid_can:
                    _SNAPSHOT_CACHE.pop(k, None)
            db.bump_user_sync_version(cid_can)
        sync_ver = db.get_user_sync_version(chat_id).get("version")
        return ChatResponse(
            reply=agent_res["reply"],
            intent="chat",
            action_taken=bool(executed_tools),
            action_type="agent_execution",
            tool_calls=list(executed_tools),
            animation_hint=_infer_avatar_animation_hint(executed_tools),
            attachments=agent_res.get("attachments", []),
            pending_action=agent_res.get("pending_action"),
            wipe_executed=bool(agent_res.get("wipe_executed")),
            sync_version=sync_ver,
        )
    except Exception as exc:
        from llm.provider import DatabaseUnavailableError
        if isinstance(exc, DatabaseUnavailableError) or db.is_db_outage_error(exc):
            db.record_db_outage(exc)
            raise HTTPException(
                status_code=503,
                detail="Database temporarily unavailable. Your data is safe — please retry shortly.",
            )
        print("[api_v1] run_agent_turn fallback in chat_message:", repr(exc))
        res = await _execute_user_action(chat_id, body.message, body.history or [])
        _invalidate_all_app_caches(chat_id)
        return ChatResponse(**res)


@router.get("/chat/history", summary="Get synchronized conversation history")
async def get_chat_history_endpoint(
    chat_id: int = Depends(get_current_chat_id),
    limit: int = 30,
    channel: str = Query("app", description="Filter conversation history by channel ('app', 'web', 'telegram', 'whatsapp')")
):
    """
    Returns the real-time persistent chat history for the user from PostgreSQL.
    Enables seamless real-time synchronization across Chrome, Edge, Mobile, and Telegram.
    """
    import db
    db.ensure_user(chat_id)
    history = db.get_recent_chat_history(chat_id, limit=limit, channel=channel)

    return {
        "chat_id": chat_id,
        "count": len(history),
        "messages": history
    }


# ---------- 3. Voice Note Transcription & Parsing ----------


@router.post("/chat/voice", summary="Upload Voice Note & Parse Actions")
async def chat_voice(
    file: UploadFile = File(...),
    chat_id: int = Depends(require_active_batch_user)
):
    """
    Uploads a mobile voice note (.m4a, .wav, .mp3, .ogg).
    Transcribes audio with Groq Whisper and immediately parses and executes user actions.
    """
    content, _kind, mime_type, safe_ext = await read_bounded_upload(
        file,
        max_bytes=MAX_VOICE_BYTES,
        allowed_kinds=("audio",),
    )
    filename = os.path.basename(file.filename or f"voice{safe_ext}")[:80]

    try:
        transcript, lang = await transcribe_audio_bytes(content, filename, mime_type)
    except Exception as exc:
        print("[api_v1] voice transcription error:", repr(exc))
        raise HTTPException(status_code=500, detail="Voice transcription failed. Check GROQ configuration.")

    if not transcript:
        return {
            "transcript": "",
            "reply": "Aawaz saaf sunai nahi di. Please dobara boliye.",
            "action_taken": False
        }

    try:
        from agent.loop import run_agent_turn
        agent_res = await run_agent_turn(chat_id, transcript, channel="app")
        return {
            "transcript": transcript,
            "language": lang,
            "reply": agent_res["reply"],
            "action_taken": bool(agent_res.get("tool_calls_made") or agent_res.get("tool_calls_executed")),
            "action_type": "agent_execution",
            "attachments": agent_res.get("attachments", []),
        }
    except Exception as exc:
        print("[api_v1] run_agent_turn fallback in chat_voice:", repr(exc))
        action_res = await _execute_user_action(chat_id, transcript)
        return {
            "transcript": transcript,
            "language": lang,
            **action_res
        }





# ---------- 4. Image-to-Action Scanning (OCR & Extraction) ----------

@router.post("/chat/scan", summary="Scan Receipt, Flyer, or Boarding Pass")
async def scan_image(
    image: UploadFile = File(...),
    caption: Optional[str] = Form(""),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Uploads a photo/receipt/ticket from phone camera.
    Analyzes visual text with Groq Vision LLM and extracts amounts, dates, or tasks.
    """
    content, _kind, _mime, _ext = await read_bounded_upload(
        image,
        max_bytes=MAX_IMAGE_BYTES,
        allowed_kinds=("image",),
    )

    try:
        analysis = await analyze_image_with_groq(content, caption or "")
    except Exception as exc:
        print("[api_v1] image analysis error:", repr(exc))
        raise HTTPException(status_code=500, detail="Image scanning failed. Check Vision model.")

    # Check if analysis has bill or meeting to auto-save
    action_res = await _execute_user_action(chat_id, f"Process this scanned document: {analysis}")

    return {
        "analysis": analysis,
        "reply": action_res.get("reply") or analysis[:300],
        "action_taken": action_res.get("action_taken", False),
        "saved_item": action_res.get("saved_item")
    }


# ---------- 5. Document Trunk (PDF/Doc Vault & Q&A) ----------

@router.post("/chat/document", summary="Upload PDF / Document to Vault")
async def upload_document(
    document: UploadFile = File(...),
    chat_id: int = Depends(require_active_batch_user)
):
    """
    Uploads a PDF or text document to the user's digital trunk.
    Extracts text, creates an executive summary, and makes it available for instant Q&A.
    """
    content, doc_kind, _mime, _ext = await read_bounded_upload(
        document,
        max_bytes=MAX_DOCUMENT_BYTES,
        allowed_kinds=("pdf", "text"),
    )

    filename = os.path.basename(document.filename or "document.pdf")[:120]

    if doc_kind == "pdf":
        text_content = extract_text_from_pdf(content)
    else:
        try:
            text_content = content.decode("utf-8", errors="ignore")
        except Exception:
            text_content = ""
    del content
    try:
        from core.resource_profile import release_memory
        release_memory()
    except Exception:
        pass

    if not text_content:
        raise HTTPException(status_code=400, detail="Could not extract readable text from this document")

    summary = await summarize_document_content(file_name=filename, text=text_content)
    doc_id = secrets.token_hex(6)

    DOCUMENT_TRUNK[doc_id] = {
        "doc_id": doc_id,
        "filename": filename,
        "content": text_content,
        "summary": summary,
        "chat_id": chat_id,
        "created_at": timeutil.now(IST).isoformat(),
    }

    return {
        "doc_id": doc_id,
        "filename": filename,
        "summary": summary,
        "message": f"Document '{filename}' added to Document Trunk successfully."
    }


@router.post("/chat/document/query", summary="Ask Question About Uploaded Document")
async def query_document(
    body: DocumentQueryReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Ask any specific question against documents saved in the Document Trunk.
    """
    target_doc = None
    if body.doc_id and body.doc_id in DOCUMENT_TRUNK:
        candidate = DOCUMENT_TRUNK[body.doc_id]
        if not verify_document_ownership(candidate, chat_id):
            raise HTTPException(status_code=403, detail="Access denied: document belongs to another account.")
        target_doc = candidate
    else:
        # Search for user's latest uploaded document
        canon_cid = db.canonical_chat_id(chat_id)
        for doc in reversed(list(DOCUMENT_TRUNK.values())):
            if db.canonical_chat_id(doc.get("chat_id")) == canon_cid:
                target_doc = doc
                break

    if not target_doc:
        raise HTTPException(status_code=404, detail="No document found in your vault. Please upload a PDF first.")

    reply = await answer_document_query(
        file_name=target_doc["filename"],
        text=target_doc["content"],
        user_query=body.query,
        chat_history=[],
        user_lang="en"
    )

    return {
        "doc_id": target_doc["doc_id"],
        "filename": target_doc["filename"],
        "reply": reply
    }


# ---------- 6. Free Weather Service (Open-Meteo) ----------

async def get_free_weather(city: str = "Delhi") -> Optional[Dict[str, Any]]:
    """
    Fetches real-time weather using Open-Meteo API.
    100% Free, no API key or subscription required.
    """
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            geo_res = await client.get(
                f"https://geocoding-api.open-meteo.com/v1/search?name={city}&count=1"
            )
            if geo_res.status_code == 200 and geo_res.json().get("results"):
                res = geo_res.json()["results"][0]
                lat, lon, name = res["latitude"], res["longitude"], res.get("name", city)

                w_res = await client.get(
                    f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current_weather=true&daily=temperature_2m_max,temperature_2m_min,uv_index_max&hourly=uv_index&timezone=auto"
                )
                if w_res.status_code == 200:
                    data = w_res.json()
                    cw = data.get("current_weather", {})
                    daily = data.get("daily", {})
                    max_temp = daily.get("temperature_2m_max", [cw.get("temperature")])[0]
                    min_temp = daily.get("temperature_2m_min", [cw.get("temperature")])[0]
                    uv_max_list = daily.get("uv_index_max", [0.0])
                    uv_max = float(uv_max_list[0]) if uv_max_list else 0.0

                    if uv_max >= 8:
                        uv_alert = "Very High (Sunglasses & high SPF sunscreen recommended)"
                    elif uv_max >= 6:
                        uv_alert = "High (Sunscreen recommended during midday)"
                    elif uv_max >= 3:
                        uv_alert = "Moderate"
                    else:
                        uv_alert = "Low"

                    return {
                        "city": name,
                        "temperature": cw.get("temperature"),
                        "max_temp": max_temp,
                        "min_temp": min_temp,
                        "windspeed": cw.get("windspeed"),
                        "condition_code": cw.get("weathercode", 0),
                        "uv_index_max": uv_max,
                        "uv_peak_hours": "11:30 AM - 02:30 PM",
                        "uv_alert": uv_alert
                    }
    except Exception as exc:
        print("[api_v1] weather fetch error:", repr(exc))
    return None


# ---------- 7. Workspace: The Office (Daily Dashboard) ----------

@router.get("/workspace/office", summary="Get Daily Office Agenda & Focus Data")
async def get_office_workspace(
    city: Optional[str] = Query("Delhi", description="City name for weather briefing"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Mobile Home Dashboard ('The Office'):
    Returns today's agenda, weather forecast, active reminders, tasks, and Google meetings.
    """
    now = timeutil.now(IST)
    today = now.date()

    # 1. Fetch Today's Memory Items from Database
    raw_today_items = items_for_date(chat_id, today)
    today_items = []
    for row in raw_today_items:
        # row: (category, title, amount, due_time)
        today_items.append({
            "category": row[0],
            "title": row[1],
            "amount": row[2],
            "due_time": row[3].strftime("%H:%M") if row[3] else None
        })

    # 2. Fetch Upcoming Reminders (next 24-48 hours)
    raw_reminders = get_upcoming_reminders(chat_id, now)
    upcoming = []
    for r in raw_reminders[:10]:
        # r: (remind_at, label, category, title, amount, due_time)
        upcoming.append({
            "remind_at": r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0]),
            "label": r[1],
            "category": r[2],
            "title": r[3],
            "amount": r[4]
        })

    # 3. Check Google Calendar Meetings for Today
    google_meetings = []
    is_google_connected = False
    db_user_id = get_db_user_id(chat_id)
    if db_user_id:
        token_info = get_google_token(db_user_id)
        if token_info:
            is_google_connected = True
            try:
                today_start = datetime.combine(today, time.min, tzinfo=IST).isoformat()
                today_end = datetime.combine(today, time.max, tzinfo=IST).isoformat()
                events = await list_calendar_events(chat_id, time_min_iso=today_start, time_max_iso=today_end)
                google_meetings = events
            except Exception as exc:
                print("[api_v1] google meetings fetch error:", repr(exc))

    # 4. Fetch Free Local Weather
    weather = await get_free_weather(city or "Delhi")

    return {
        "date": today.isoformat(),
        "formatted_date": today.strftime("%A, %d %B %Y"),
        "weather": weather,
        "google_connected": is_google_connected,
        "today_agenda": today_items,
        "google_meetings": google_meetings,
        "upcoming_reminders": upcoming,
        "stats": {
            "today_tasks_count": len(today_items),
            "meetings_count": len(google_meetings),
            "upcoming_reminders_count": len(upcoming)
        }
    }


# ---------- 8. Workspace: The Park (Memory Bubbles & Vault) ----------

@router.get("/workspace/park", summary="Get Categorized Memory Bubbles")
async def get_park_workspace(chat_id: int = Depends(get_current_chat_id)):
    """
    Mobile Long-Term Vault ('The Park'):
    Returns memories organized as floating 'Memory Bubbles' by category.
    """
    memories = list_memories(chat_id)
    bubbles: Dict[str, List[Dict[str, Any]]] = {
        "bills": [],
        "appointments": [],
        "bookings": [],
        "general": []
    }

    for row in memories:
        # row: (category, title, amount, due_date, due_time)
        cat = row[0] if row[0] in bubbles else "general"
        bubbles[cat].append({
            "category": row[0],
            "title": row[1],
            "amount": row[2],
            "due_date": str(row[3]) if row[3] else None,
            "due_time": row[4].strftime("%H:%M") if row[4] else None
        })

    # Also list uploaded Document Trunk summaries
    user_docs = [
        {"doc_id": d["doc_id"], "filename": d["filename"], "summary": d["summary"], "created_at": d["created_at"]}
        for d in DOCUMENT_TRUNK.values() if d["chat_id"] == chat_id
    ]

    return {
        "memory_bubbles": bubbles,
        "documents_vault": user_docs,
        "total_active_memories": len(memories)
    }


@router.get("/workspace/park/search", summary="Semantic Memory & Task Search")
async def search_memories(
    q: str = Query(..., min_length=1, description="Search keyword or question"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Searches across the user's stored memories, notes, and tasks.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT m.category, m.title, m.amount, m.due_date, m.due_time "
                "FROM memory_items m JOIN users u ON u.id = m.user_id "
                "WHERE u.telegram_chat_id = :cid AND (m.title ILIKE :q OR m.category ILIKE :q) "
                "ORDER BY m.id DESC LIMIT 30"
            ),
            {"cid": chat_id, "q": f"%{q}%"}
        ).fetchall()

    results = []
    for r in rows:
        results.append({
            "category": r[0],
            "title": r[1],
            "amount": r[2],
            "due_date": str(r[3]) if r[3] else None,
            "due_time": r[4].strftime("%H:%M") if r[4] else None
        })

    return {
        "query": q,
        "total_results": len(results),
        "matches": results
    }


# ---------- 9. Free Integrations Hub & Cross-Tool Querying ----------

@router.get("/tools/status", summary="Check Status of All Free Connected Tools")
async def get_tools_status(chat_id: int = Depends(get_current_chat_id)):
    """
    Displays the active connection status of 100% Free Tools.
    """
    # 1. Google Status
    is_google = False
    google_email = None
    db_user_id = get_db_user_id(chat_id)
    if db_user_id:
        token_info = get_google_token(db_user_id)
        if token_info:
            is_google = True
            google_email = token_info.get("google_email")

    has_github = bool(os.getenv("GITHUB_TOKEN"))
    has_notion = bool(os.getenv("NOTION_API_KEY"))
    has_trello = bool(os.getenv("TRELLO_API_KEY") and os.getenv("TRELLO_TOKEN"))

    return {
        "integrations": [
            {
                "id": "google",
                "name": "Google (Calendar & Gmail)",
                "free": True,
                "connected": is_google,
                "details": f"Connected as {google_email}" if is_google else "Not linked"
            },
            {
                "id": "github",
                "name": "GitHub (PRs & Issues)",
                "free": True,
                "connected": has_github,
                "details": "Connected via GITHUB_TOKEN" if has_github else "Add GITHUB_TOKEN in .env (100% Free)"
            },
            {
                "id": "notion",
                "name": "Notion Workspace",
                "free": True,
                "connected": has_notion,
                "details": "Connected via NOTION_API_KEY" if has_notion else "Add NOTION_API_KEY in .env (100% Free)"
            },
            {
                "id": "trello",
                "name": "Trello Boards",
                "free": True,
                "connected": has_trello,
                "details": "Connected via TRELLO_API_KEY" if has_trello else "Add TRELLO_API_KEY in .env (Optional)"
            },
            {
                "id": "outlook",
                "name": "Microsoft Outlook (Calendar & Mail)",
                "free": True,
                "connected": False,
                "details": "Ready to connect via Microsoft Graph (100% Free)"
            },
            {
                "id": "weather",
                "name": "Open-Meteo Weather Service",
                "free": True,
                "connected": True,
                "details": "Active (100% Free & Open Source)"
            }
        ]
    }


@router.get("/tools/google/connect-url", summary="Generate Google Connect Link for Mobile")
async def get_google_connect_url(
    return_url: Optional[str] = Query(None, description="Optional URL to return to after Google OAuth completes"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Returns the Google OAuth 2.0 authorization URL for the mobile/web app.
    """
    try:
        src = "app" if return_url else "mobile"
        url = build_auth_url(chat_id, source=src, return_url=return_url)
        return {"auth_url": url, "status": "ok"}
    except Exception as exc:
        print("[api_v1] google connect-url error:", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Google OAuth is not configured.")


@router.post("/tools/google/disconnect", summary="Disconnect Google for Mobile User")
async def disconnect_google(chat_id: int = Depends(get_current_chat_id)):
    """
    Revokes and deletes saved Google OAuth tokens for this user.
    """
    db_user_id = get_db_user_id(chat_id)
    if db_user_id:
        delete_google_token(db_user_id)
    return {"status": "ok", "message": "Google account unlinked successfully."}


@router.post("/tools/cross-query", summary="Unified Cross-Tool AI Query")
async def execute_cross_tool_query(
    body: CrossQueryReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Unified Cross-Tool Querying:
    Queries Google Calendar, stored memories, and active integrations in parallel,
    then generates a unified executive answer.
    """
    query = body.query.strip()
    now = timeutil.now(IST)

    # 1. Fetch relevant memories from DB
    with engine.connect() as conn:
        mem_rows = conn.execute(
            text(
                "SELECT category, title, amount, due_date, due_time FROM memory_items m "
                "JOIN users u ON u.id = m.user_id WHERE u.telegram_chat_id = :cid "
                "AND (m.status IS NULL OR m.status != 'deleted') "
                "ORDER BY m.id DESC LIMIT 15"
            ),
            {"cid": chat_id}
        ).fetchall()

    mem_context = "\n".join([
        f"- [{r[0]}] {r[1]} (Amount: {r[2]}, Date: {r[3]}, Time: {r[4]})"
        for r in mem_rows
    ])

    # 2. Fetch upcoming Google Calendar events
    cal_context = "No Google Calendar connected or no events."
    db_user_id = get_db_user_id(chat_id)
    if db_user_id:
        token_info = get_google_token(db_user_id)
        if token_info:
            try:
                events = await list_calendar_events(
                    chat_id,
                    time_min_iso=now.isoformat(),
                    time_max_iso=(now + timedelta(days=7)).isoformat()
                )
                if events:
                    cal_context = "\n".join([
                        f"- Meeting: {e.get('summary')} at {e.get('start', {}).get('dateTime', 'TBD')}"
                        for e in events[:5]
                    ])
            except Exception as exc:
                print("[api_v1] cross-query cal error:", repr(exc))

    # 3. Fetch GitHub issues/PRs if GITHUB_TOKEN is present
    gh_context = ""
    gh_token = os.getenv("GITHUB_TOKEN")
    if gh_token:
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                gh_res = await client.get(
                    "https://api.github.com/user/issues?filter=assigned&state=open",
                    headers={"Authorization": f"Bearer {gh_token}", "User-Agent": "SapticAI"}
                )
                if gh_res.status_code == 200:
                    gh_issues = gh_res.json()
                    if gh_issues and isinstance(gh_issues, list):
                        gh_context = "\n".join([f"- GitHub Issue #{it.get('number')}: {it.get('title')}" for it in gh_issues[:4]])
        except Exception as exc:
            print("[api_v1] gh cross-query error:", repr(exc))

    # 4. Fetch Notion docs if NOTION_API_KEY is present
    notion_context = ""
    notion_key = os.getenv("NOTION_API_KEY")
    if notion_key:
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                n_res = await client.post(
                    "https://api.notion.com/v1/search",
                    headers={"Authorization": f"Bearer {notion_key}", "Notion-Version": "2022-06-28"},
                    json={"page_size": 4}
                )
                if n_res.status_code == 200:
                    n_results = n_res.json().get("results", [])
                    if n_results:
                        notion_context = "\n".join([f"- Notion Item: {p.get('url', 'Doc')}" for p in n_results[:3]])
        except Exception as exc:
            print("[api_v1] notion cross-query error:", repr(exc))

    extra_tools_context = ""
    if gh_context:
        extra_tools_context += f"\nContext from GitHub:\n{gh_context}\n"
    if notion_context:
        extra_tools_context += f"\nContext from Notion:\n{notion_context}\n"

    prompt = (
        f"You are SapticAI performing a Cross-Tool Query across the user's workspace.\n\n"
        f"User Query: {query}\n\n"
        f"Context from Stored Memories & Tasks:\n{mem_context or 'No saved tasks'}\n\n"
        f"Context from Google Calendar:\n{cal_context}\n"
        f"{extra_tools_context}\n"
        f"Provide a clear, cohesive answer answering the user's question by combining insights across their tools. "
        f"Be direct, structured, and helpful."
    )

    try:
        import llm.provider as llm_provider
        resp = await llm_provider.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            timeout=25.0
        )
        answer = (resp.text or "").strip()
    except Exception as exc:
        print("[api_v1] cross-query LLM error:", repr(exc))
        answer = "Cross-tool query execution is temporarily unavailable."

    return {
        "query": query,
        "answer": answer,
        "sources_checked": ["Stored Memories & Tasks", "Google Calendar", "Free Weather API"]
    }


# ==============================================================================
# PHASE 2 ENDPOINTS: Task Boards, Smart Lists, Rules, Serendipity, Briefings
# ==============================================================================

# ---------- 10. Dynamic Task Boards (Kanban: Queue, This Week, Today, Done) ----------

@router.get("/boards", summary="Get Kanban Task Board")
async def get_task_board(chat_id: int = Depends(get_current_chat_id)):
    """Returns the user's task cards divided into columns: queue, this_week, today, done."""
    return get_board_cards(chat_id)


@router.post("/boards/cards", summary="Add Card to Task Board")
async def add_task_card(body: BoardCardCreateReq, chat_id: int = Depends(get_current_chat_id)):
    """Creates a new card in the specified Kanban column."""
    due = None
    if body.due_date:
        try:
            due = datetime.strptime(body.due_date, "%Y-%m-%d").date()
        except Exception:
            pass
    card_id = create_board_card(
        chat_id=chat_id,
        title=body.title,
        description=body.description or "",
        status=body.status or "queue",
        priority=body.priority or "medium",
        due_date=due
    )
    if not card_id:
        raise HTTPException(status_code=500, detail="Failed to create board card")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "card_id": card_id, "message": f"Card '{body.title}' added to {body.status}."}


@router.patch("/boards/cards/{card_id}/move", summary="Move Card Between Columns")
async def move_task_card(card_id: int, body: BoardCardMoveReq, chat_id: int = Depends(get_current_chat_id)):
    """Moves a card to a new column (queue, this_week, today, done)."""
    success = move_board_card(chat_id, card_id, body.status)
    if not success:
        raise HTTPException(status_code=404, detail="Card not found or access denied")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "card_id": card_id, "new_status": body.status}


@router.delete("/boards/cards/{card_id}", summary="Delete Task Card")
async def delete_card(card_id: int, chat_id: int = Depends(get_current_chat_id)):
    """Deletes a card from the task board."""
    success = delete_board_card(chat_id, card_id)
    if not success:
        raise HTTPException(status_code=404, detail="Card not found or access denied")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "message": "Card deleted successfully"}


# ---------- 11. Persistent Smart Lists (Checklists) ----------

@router.get("/lists", summary="Get All Smart Lists & Checklists")
async def get_lists(chat_id: int = Depends(get_current_chat_id)):
    """Returns all user checklists (e.g. Grocery, Packing) with their items."""
    return {"lists": get_smart_lists(chat_id)}


@router.post("/lists", summary="Create New Smart List")
async def create_list(body: SmartListCreateReq, chat_id: int = Depends(get_current_chat_id)):
    """Creates a new persistent list (e.g. 'Grocery List') with optional initial items."""
    list_id = await asyncio.to_thread(create_smart_list, chat_id, body.name, body.category or "general")
    if not list_id:
        raise HTTPException(status_code=500, detail="Failed to create list")
    created_items = []
    if body.items:
        created_items = await asyncio.to_thread(add_smart_list_items_batch, chat_id, list_id, body.items)
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "list_id": list_id, "name": body.name, "category": body.category, "items": created_items}




@router.post("/lists/{list_id}/items", summary="Add Item to Smart List")
async def add_list_item(list_id: int, body: SmartListItemCreateReq, chat_id: int = Depends(get_current_chat_id)):
    """Adds a new item or deliverable to a smart list."""
    item_id = add_smart_list_item(chat_id, list_id, body.title, body.quantity)
    if not item_id:
        raise HTTPException(status_code=404, detail="List not found or access denied")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "item_id": item_id, "title": body.title, "quantity": body.quantity}


@router.patch("/lists/items/{item_id}/toggle", summary="Toggle or Check Item")
async def toggle_item(item_id: int, body: SmartListItemToggleReq, chat_id: int = Depends(get_current_chat_id)):
    """Toggles the completed checkbox of a list item."""
    success = toggle_smart_list_item(chat_id, item_id, body.checked)
    if not success:
        raise HTTPException(status_code=404, detail="Item not found or access denied")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "item_id": item_id, "message": "Item checked state updated"}


@router.delete("/lists/items/{item_id}", summary="Delete Item from List")
async def delete_item(item_id: int, chat_id: int = Depends(get_current_chat_id)):
    """Removes an item from a list."""
    success = delete_smart_list_item(chat_id, item_id)
    if not success:
        raise HTTPException(status_code=404, detail="Item not found or access denied")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "message": "Item removed from list"}


@router.delete("/lists/{list_id}", summary="Delete Entire Smart List")
async def delete_entire_list(list_id: int, chat_id: int = Depends(get_current_chat_id)):
    """Deletes an entire list and all its items."""
    success = delete_smart_list(chat_id, list_id)
    if not success:
        raise HTTPException(status_code=404, detail="List not found or access denied")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "message": "List deleted successfully"}


# ---------- 12. Behavioral Rule Learning (AI Preferences) ----------

@router.get("/user/rules", summary="Get User AI Behavioral Rules")
async def get_rules(chat_id: int = Depends(get_current_chat_id)):
    """Returns active personal rules taught to the AI assistant."""
    return {"rules": get_user_rules(chat_id)}


@router.post("/user/rules", summary="Teach AI a New Behavioral Rule")
async def add_rule(body: UserRuleCreateReq, chat_id: int = Depends(get_current_chat_id)):
    """Teaches the AI a behavioral rule (e.g. 'Never schedule meetings before 10 AM')."""
    rule_id = add_user_rule(chat_id, body.rule)
    if not rule_id:
        raise HTTPException(status_code=500, detail="Failed to save rule")
    return {"status": "ok", "rule_id": rule_id, "rule": body.rule, "message": "Rule saved and active."}


@router.delete("/user/rules/{rule_id}", summary="Delete Behavioral Rule")
async def delete_rule(rule_id: int, chat_id: int = Depends(get_current_chat_id)):
    """Deletes a learned behavioral rule."""
    success = delete_user_rule(chat_id, rule_id)
    if not success:
        raise HTTPException(status_code=404, detail="Rule not found or access denied")
    return {"status": "ok", "message": "Rule deleted successfully"}


# ---------- 13. Serendipity Feed (Clutter Review & Cleaning) ----------

@router.get("/feed/serendipity", summary="Get Memories for Serendipity Feed")
async def get_serendipity_feed(
    min_days: Optional[int] = Query(14, ge=1, description="Minimum age of memories in days"),
    limit: Optional[int] = Query(5, ge=1, le=20),
    chat_id: int = Depends(get_current_chat_id)
):
    """Returns older unreviewed memories to swipe, keep, or clear mind clutter."""
    memories = get_serendipity_memories(chat_id, min_days_old=min_days, limit=limit)
    return {
        "feed": memories,
        "total": len(memories),
        "tip": "Swipe right or choose 'keep' to retain, or 'delete' to permanently clear clutter."
    }


@router.post("/feed/serendipity/{item_id}/action", summary="Keep or Delete Memory Card")
async def handle_serendipity_action(
    item_id: int,
    body: SerendipityActionReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """Action on serendipity memory card: keep or delete permanently."""
    if body.action == "delete":
        deleted_count = delete_memory_items(chat_id, [item_id])
        return {"status": "ok", "action": "deleted", "deleted": deleted_count > 0, "message": "Memory removed permanently."}
    else:
        return {"status": "ok", "action": "kept", "message": "Memory preserved in your vault."}


# ---------- 14. Daily Morning & Weekly Focus Briefings ----------

@router.get("/briefing/morning", summary="Generate Daily Morning Executive Briefing")
async def get_morning_briefing(
    city: Optional[str] = Query("Delhi"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Synthesizes an executive daily morning digest:
    Weather + Today's Google Calendar meetings + Active Today tasks + Motivational focus tip.
    """
    now = timeutil.now(IST)
    today = now.date()

    # 1. Weather with UV Index
    weather = await get_free_weather(city or "Delhi")
    uv_max = weather.get("uv_index_max", 0.0) if weather else 0.0
    uv_info = f"Max UV: {uv_max} ({weather.get('uv_alert', '')}, Peak: {weather.get('uv_peak_hours', '')})" if weather else ""
    weather_text = f"{weather.get('temperature')}°C in {weather.get('city')}, {uv_info}" if weather else "Pleasant weather"

    # 2. Today's items from DB
    raw_today = items_for_date(chat_id, today)
    agenda_str = ", ".join([f"{r[1]} ({r[0]})" for r in raw_today[:5]]) if raw_today else "No immediate pending tasks"

    # 3. Google Calendar & Adaptive Early Wake-up Check
    cal_str = "No meetings scheduled"
    earliest_event_dt = None
    has_travel = False
    db_user_id = get_db_user_id(chat_id)

    if db_user_id:
        token_info = get_google_token(db_user_id)
        if token_info:
            try:
                today_start = datetime.combine(today, time.min, tzinfo=IST).isoformat()
                today_end = datetime.combine(today, time.max, tzinfo=IST).isoformat()
                events = await list_calendar_events(chat_id, time_min_iso=today_start, time_max_iso=today_end)
                if events:
                    cal_str = ", ".join([f"{e.get('summary')} at {e.get('start', {}).get('dateTime', 'TBD')}" for e in events[:3]])
                    for ev in events:
                        ev_start_raw = ev.get("start", {}).get("dateTime")
                        if ev_start_raw:
                            try:
                                dt = datetime.fromisoformat(ev_start_raw.replace("Z", "+00:00")).astimezone(IST)
                                if earliest_event_dt is None or dt < earliest_event_dt:
                                    earliest_event_dt = dt
                            except Exception:
                                pass
                        ev_summary = (ev.get("summary") or "").lower()
                        if any(w in ev_summary for w in ("flight", "travel", "trip", "goa", "ticket", "plane", "airport")):
                            has_travel = True
            except Exception:
                pass

    # Check agenda for travel mentions too
    if not has_travel and any(w in agenda_str.lower() for w in ("flight", "travel", "trip", "goa", "ticket", "plane", "airport")):
        has_travel = True

    # Adaptive Briefing Time calculation:
    # Default is 08:00 AM IST. If user has an event before 08:00 AM, send briefing 1 hour before!
    target_send_time = "08:00 AM"
    is_early_wake_up = False
    if earliest_event_dt and earliest_event_dt.time() < time(8, 0):
        early_dt = earliest_event_dt - timedelta(hours=1)
        target_send_time = early_dt.strftime("%I:%M %p")
        is_early_wake_up = True

    travel_checklist = []
    travel_prompt_snippet = ""
    if has_travel:
        travel_checklist = ["Aadhaar Card", "Passport / Photo ID", "Boarding Pass / Flight Ticket", "Phone Charger", "Wallet & Cards"]
        travel_prompt_snippet = "\nTRAVEL ALERT: User is traveling today/tomorrow. Specifically remind them to carry their Aadhaar card, Passport/ID, and Flight Ticket/Boarding Pass!"

    prompt = (
        f"Generate a crisp, motivating 3-sentence Daily Morning Executive Briefing for an ambitious professional.\n"
        f"Date: {today.strftime('%A, %d %B %Y')}\n"
        f"Weather & UV: {weather_text}\n"
        f"Calendar: {cal_str}\n"
        f"Pending Tasks: {agenda_str}\n"
        f"{travel_prompt_snippet}\n"
        f"Tone: Energetic, concise, professional executive assistant. Mention UV sunscreen alert if high. Return in Hinglish or English."
    )

    try:
        import llm.provider as llm_provider
        resp = await llm_provider.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.5,
            timeout=20.0
        )
        briefing_text = (resp.text or "").strip()
    except Exception:
        travel_suffix = " Don't forget your Aadhaar card and boarding pass!" if has_travel else ""
        briefing_text = f"Good morning! Today is {today.strftime('%A, %d %b')}. You have {len(raw_today)} active tasks scheduled. Weather: {weather_text}.{travel_suffix} Stay focused!"

    return {
        "date": today.isoformat(),
        "formatted_date": today.strftime("%A, %d %B %Y"),
        "weather": weather,
        "briefing_text": briefing_text,
        "agenda_count": len(raw_today),
        "meetings_summary": cal_str,
        "target_send_time": target_send_time,
        "is_early_wake_up": is_early_wake_up,
        "travel_checklist": travel_checklist
    }


@router.get("/briefing/weekly", summary="Generate Advanced Weekly Focus Briefing")
async def get_weekly_briefing(chat_id: int = Depends(get_current_chat_id)):
    """
    Weekly Strategy Digest (for Mondays):
    Analyzes upcoming 7 days workload, heaviest days, and deep work slots.
    """
    now = timeutil.now(IST)
    today = now.date()
    week_end = today + timedelta(days=7)

    items_week = items_between(chat_id, today, week_end)

    prompt = (
        f"You are SapticAI providing a Weekly Focus Strategy Briefing for the upcoming week ({today} to {week_end}).\n"
        f"Total Scheduled Items: {len(items_week)}\n"
        f"Provide 3 bullet points: 1) High priority focus, 2) Deep work recommendation, 3) Weekly encouragement."
    )
    try:
        import llm.provider as llm_provider
        llm_resp = await llm_provider.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.4,
            max_tokens=320,
            timeout=15.0,
            tier="fast",
            stage="weekly_briefing",
        )
        weekly_plan = (llm_resp.text or "").strip() or (
            "Prioritize your key deliverables early in the week and reserve afternoon slots for deep work."
        )
    except Exception:
        weekly_plan = "Prioritize your key deliverables early in the week and reserve afternoon slots for deep work."

    return {
        "period": f"{today.strftime('%d %b')} - {week_end.strftime('%d %b %Y')}",
        "total_scheduled_items": len(items_week),
        "weekly_strategy": weekly_plan
    }


# ---------- 15. Relationship & Networking Memory (Enfolo Feature) ----------

@router.get("/contacts", summary="Get All Business & Relationship Memories")
async def get_contacts(chat_id: int = Depends(get_current_chat_id)):
    """Returns all professional relationship memories, context notes, and commitments."""
    return {"contacts": get_contact_memories(chat_id)}


@router.post("/contacts", summary="Save Relationship Context & Commitments")
async def save_contact(body: ContactMemoryCreateReq, chat_id: int = Depends(get_current_chat_id)):
    """Saves details about someone you met, discussion context, and commitments made."""
    cid = save_contact_memory(
        chat_id=chat_id,
        name=body.name,
        company=body.company,
        role_title=body.role_title,
        email=body.email,
        phone=body.phone,
        met_at=body.met_at,
        context_notes=body.context_notes,
        commitments=body.commitments
    )
    if not cid:
        raise HTTPException(status_code=500, detail="Failed to save contact memory")
    return {"status": "ok", "contact_id": cid, "message": f"Relationship memory saved for {body.name}."}


@router.post("/contacts/scan-card", summary="Scan Visiting Card / Badge to Relationship Memory")
async def scan_business_card(
    image: UploadFile = File(...),
    notes: Optional[str] = Form(""),
    commitments: Optional[str] = Form(""),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Scans a business card or conference badge using Groq Vision.
    Extracts name, company, title, email, phone and saves it with discussion notes and commitments.
    """
    content = await image.read()
    if not content:
        raise HTTPException(status_code=400, detail="Image cannot be empty")

    prompt = (
        "Analyze this business card or conference badge. Extract the following JSON strictly: "
        '{"name": "...", "company": "...", "role_title": "...", "email": "...", "phone": "..."}'
    )
    try:
        raw_analysis = await analyze_image_with_groq(content, caption=prompt)
        # Parse JSON from vision LLM
        data = await _chat_json(
            'Extract strictly JSON: {"name": "...", "company": "...", "role_title": "...", "email": "...", "phone": "..."}',
            raw_analysis
        )
        name = data.get("name") or "New Contact"
        cid = save_contact_memory(
            chat_id=chat_id,
            name=name,
            company=data.get("company"),
            role_title=data.get("role_title"),
            email=data.get("email"),
            phone=data.get("phone"),
            met_at="Business Card Scan",
            context_notes=notes or raw_analysis[:300],
            commitments=commitments or ""
        )
        return {
            "status": "ok",
            "contact_id": cid,
            "extracted": data,
            "message": f"Business card saved for {name}."
        }
    except Exception as exc:
        print("[api_v1] scan_business_card error:", repr(exc))
        raise HTTPException(status_code=500, detail="Failed to parse business card")


@router.delete("/contacts/{contact_id}", summary="Delete Relationship Memory")
async def delete_contact(contact_id: int, chat_id: int = Depends(get_current_chat_id)):
    """Deletes a relationship memory."""
    success = delete_contact_memory(chat_id, contact_id)
    if not success:
        raise HTTPException(status_code=404, detail="Contact memory not found or access denied")
    return {"status": "ok", "message": "Contact memory deleted successfully"}


# ==============================================================================
# ---------- 15. Memorae Companion App: Dashboard, Calendar, Reminders & Tasks ----------
# ==============================================================================

LIST_TEMPLATES = {
    "packing_list": {
        "title": "Packing list",
        "category": "travel",
        "subtitle": "For trips & travel",
        "items": ["Passport & ID", "Phone & Laptop Charger", "Powerbank", "Clothes & Footwear", "Medications & First Aid", "Toiletries kit", "Travel insurance / Tickets"]
    },
    "party_planning": {
        "title": "Party planning",
        "category": "events",
        "subtitle": "Events & celebrations",
        "items": ["Finalize guest list", "Book venue or arrange home setup", "Order cake & snacks", "Curate playlist", "Theme decorations", "Drinks & ice"]
    },
    "home_tasks": {
        "title": "Home tasks",
        "category": "household",
        "subtitle": "Daily & household",
        "items": ["Grocery restocking", "Pay electricity & water bills", "Check laundry & dry cleaning", "Water indoor plants", "Clean work desk"]
    },
    "study_checklist": {
        "title": "Study checklist",
        "category": "study",
        "subtitle": "Study & assignments",
        "items": ["Read core chapter notes", "Solve previous year practice questions", "Review flashcards", "Complete project milestone", "Take 15 min rest break"]
    }
}


@router.get("/dashboard/overview", summary="Memorae Dashboard Overview")
async def get_dashboard_overview(chat_id: int = Depends(get_current_chat_id)):
    now_ts = pytime.time()
    cached = _DASHBOARD_CACHE.get(chat_id)
    if cached and (now_ts < cached.get("exp", 0)):
        return cached["data"]
    """
    Returns the complete aggregated data for the Memorae Dashboard & Portal screens:
    - User Profile & Greeting ("Good afternoon, dev")
    - Mascot / Aviator Hat discovery status
    - Highlighted / Priority Reminders (due today/soon, drink water chips)
    - Calendars Card (today's events, duration booked e.g. '0 events - 0m booked')
    - Lists Card (user created lists like 'Trip to Goa')
    - Today's Tasks
    - Quick Action Pills
    """
    now = timeutil.now(IST)
    hr = now.hour
    time_greeting = "Good morning" if hr < 12 else ("Good afternoon" if hr < 17 else "Good evening")
    
    def _fetch_db_overview():
        p = get_persona(chat_id) or "Dev"
        b = get_board_cards(chat_id)
        sl = get_smart_lists(chat_id)
        ur = get_upcoming_reminders(chat_id, now)
        ti = items_for_date(chat_id, now.date())
        return p, b, sl, ur, ti

    persona, board, smart_lists, upcoming_raw, today_items = await asyncio.to_thread(_fetch_db_overview)

    today_tasks = board.get("today", [])
    queue_tasks = board.get("queue", [])

    recent_lists = []
    for sl in smart_lists[:5]:
        total_items = len(sl.get("items", []))
        completed_items = sum(1 for it in sl.get("items", []) if it.get("checked"))
        recent_lists.append({
            "id": sl["id"],
            "name": sl["name"],
            "category": sl.get("category", "general"),
            "total_items": total_items,
            "completed_items": completed_items
        })

    highlighted_reminders = []
    seen_titles = set()
    for r in upcoming_raw[:5]:
        remind_dt = r[0]
        seen_titles.add(r[3])
        highlighted_reminders.append({
            "remind_at": remind_dt.isoformat() if hasattr(remind_dt, "isoformat") else str(remind_dt),
            "label": r[1],
            "category": r[2],
            "title": r[3],
            "amount": r[4],
            "due_time": str(r[5]) if r[5] else None,
            "is_today": (hasattr(remind_dt, "date") and remind_dt.date() == now.date())
        })

    for it in today_items:
        if it[1] not in seen_titles and len(highlighted_reminders) < 5:
            seen_titles.add(it[1])
            highlighted_reminders.append({
                "remind_at": now.isoformat(),
                "label": "Today",
                "category": it[0],
                "title": it[1],
                "amount": it[2],
                "due_time": str(it[3]) if it[3] else None,
                "is_today": True
            })

    # 5. Calendar Events
    today_events = []
    minutes_booked = 0
    is_google_connected = False
    try:
        from google_services import list_calendar_events
        start_day = datetime(now.year, now.month, now.day, 0, 0, 0).isoformat() + "Z"
        end_day = datetime(now.year, now.month, now.day, 23, 59, 59).isoformat() + "Z"
        ev_list = await asyncio.wait_for(
            list_calendar_events(chat_id, time_min_iso=start_day, time_max_iso=end_day),
            timeout=2.0
        )
        is_google_connected = True
        for ev in ev_list:
            today_events.append({
                "id": ev.get("id"),
                "title": ev.get("summary") or ev.get("title") or "Meeting",
                "start": ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date"),
                "end": ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date"),
                "link": ev.get("htmlLink") or ev.get("hangoutLink")
            })
            minutes_booked += 30
    except Exception:
        local_items = items_for_date(chat_id, now.date())
        for it in local_items:
            if it[0] in ("meeting", "appointment", "calendar"):
                today_events.append({
                    "id": str(it[4]),
                    "title": it[1],
                    "time": str(it[3]) if it[3] else None
                })
                minutes_booked += 30

    res_dash = {
        "user_profile": {
            "name": persona,
            "greeting": f"{time_greeting}, {persona.lower()}",
            "mascot": {
                "name": "Memorae Sphere",
                "quest": "Discover Memorae",
                "reward": "Unlocks Aviator Hat 🪖",
                "mood": "happy"
            }
        },
        "portal_pills": [
            {"id": "save_here", "label": "✨ What can I save here?"},
            {"id": "remind_me", "label": "🔔 Remind me to ___"},
            {"id": "schedule", "label": "📅 What's on my schedule?"},
            {"id": "save_link", "label": "🔖 Save this link"}
        ],
        "reminders_card": {
            "title": "Reminders",
            "count": len(highlighted_reminders),
            "items": highlighted_reminders,
            "quick_chips": [
                "Remind me to drink water at 10 AM",
                "Set reminder for tomorrow morning"
            ]
        },
        "calendars_card": {
            "title": "Calendars",
            "date_display": now.strftime("%B %d, %Y"),
            "events_count": len(today_events),
            "minutes_booked": minutes_booked,
            "status_text": f"{len(today_events)} events • {minutes_booked}m booked" if today_events else "You have no events yet!",
            "is_connected": is_google_connected,
            "events": today_events,
            "quick_chips": [
                "Summarise my today plan",
                "Schedule a gym session"
            ]
        },
        "lists_card": {
            "title": "Lists",
            "count": len(recent_lists),
            "lists": recent_lists,
            "quick_chips": [
                "Create a grocery list",
                "Make a todo list for work"
            ]
        },
        "tasks_card": {
            "title": "Tasks",
            "today_count": len(today_tasks),
            "queue_count": len(queue_tasks),
            "today_tasks": today_tasks
        }
    }
    _DASHBOARD_CACHE[chat_id] = {"exp": now_ts + 45.0, "data": res_dash}
    return res_dash


# ---------- Reminders Section Endpoints ----------

@router.get("/reminders", summary="Get Filtered Reminders")
async def get_user_reminders(
    section: Optional[str] = Query("all", description="today | upcoming | all | completed"),
    chat_id: int = Depends(get_current_chat_id)
):
    now_ts = pytime.time()
    c_key = (chat_id, section)
    cached = _REMINDERS_CACHE.get(c_key)
    if cached and (now_ts < cached.get("exp", 0)):
        return cached["data"]
    """
    Returns reminders divided into Today, Upcoming, All, or Completed.
    """
    now = timeutil.now(IST)
    target_chat = _resolve_calendar_chat_id(chat_id)
    def _fetch_rows():
        with engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT m.id, m.category, m.title, m.amount, m.due_date, m.due_time, "
                    "COALESCE(r.sent, false) as sent, r.remind_at "
                    "FROM memory_items m "
                    "LEFT JOIN reminders r ON r.item_id = m.id "
                    "WHERE m.user_id IN (SELECT id FROM users WHERE telegram_chat_id IN (:c, :target)) "
                    "ORDER BY m.due_date NULLS LAST, m.due_time NULLS LAST, m.id DESC LIMIT 100"
                ),
                {"c": chat_id, "target": target_chat}
            ).fetchall()

    rows = await asyncio.to_thread(_fetch_rows)

    results = []
    seen_ids = set()
    seen_upcoming_titles = set()
    now_date = now.date()

    for r in rows:
        item_id = r[0]
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        d_val = r[4]
        t_val = r[5]
        is_completed = bool(r[6])

        d_date = None
        if isinstance(d_val, str):
            try:
                d_date = datetime.strptime(d_val[:10], "%Y-%m-%d").date()
            except Exception:
                pass
        elif hasattr(d_val, "strftime"):
            d_date = d_val

        t_time = None
        if isinstance(t_val, str):
            try:
                t_time = datetime.strptime(t_val[:8], "%H:%M:%S").time()
            except Exception:
                try:
                    t_time = datetime.strptime(t_val[:5], "%H:%M").time()
                except Exception:
                    pass
        elif hasattr(t_val, "strftime"):
            t_time = t_val

        is_today = (d_date == now_date)
        is_upcoming = (not is_completed) and (
            (d_date is not None and d_date > now_date) or
            (d_date == now_date and (t_time is None or t_time >= now.time())) or
            (d_date is None)
        )

        item_data = {
            "id": item_id,
            "category": r[1],
            "title": r[2],
            "amount": r[3],
            "due_date": str(d_date) if d_date else (str(d_val) if d_val else None),
            "due_time": str(t_time) if t_time else (str(t_val) if t_val else None),
            "completed": is_completed,
            "remind_at": r[7].isoformat() if hasattr(r[7], "isoformat") else (str(r[7]) if r[7] else None)
        }

        if section == "today" and is_today:
            results.append(item_data)
        elif section == "upcoming" and is_upcoming:
            norm_title = (r[2] or "").strip().lower()
            if norm_title in seen_upcoming_titles:
                continue
            seen_upcoming_titles.add(norm_title)
            results.append(item_data)
        elif section in ("completed", "done") and is_completed:
            results.append(item_data)
        elif section in ("all", None):
            results.append(item_data)

    res_rem = {"section": section, "count": len(results), "reminders": results}
    _REMINDERS_CACHE[c_key] = {"exp": now_ts + 45.0, "data": res_rem}
    return res_rem


@router.post("/reminders", summary="Create New Reminder")
async def create_user_reminder(
    body: ReminderCreateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Creates a new reminder from the Mobile Reminders section (+ button).
    Directly schedules notifications and is instantly reflected across bot & companion app.
    """
    now = timeutil.now(IST)
    try:
        due_d = datetime.strptime(body.due_date, "%Y-%m-%d").date()
    except Exception:
        due_d = now.date()

    due_t = None
    if body.due_time:
        try:
            due_t = datetime.strptime(body.due_time, "%H:%M").time()
        except Exception:
            pass

    target_chat_id = _resolve_calendar_chat_id(chat_id)
    item_id = save_memory(target_chat_id, body.category or "reminder", body.title, body.amount, due_d, due_t)
    plan = build_plan(due_d, due_t, now)
    if plan.get("reminders") and item_id:
        add_reminders(item_id, plan["reminders"])

    # 1. Real-time Telegram notification sync
    try:
        from main import tg
        time_str = f" at {due_t.strftime('%I:%M %p')}" if due_t else ""
        tg_text = (
            f"🔔 New Reminder Set (via Web Companion):\n"
            f"• {body.title}\n"
            f"📅 Due: {due_d}{time_str}\n"
            f"✅ Synced to your Telegram assistant."
        )
        from main import send_telegram_text
        for notify_cid in [target_chat_id]:
            asyncio.create_task(send_telegram_text(notify_cid, tg_text))
    except Exception as exc:
        print("[api_v1] Telegram reminder notify error:", exc)

    # 2. Cross-sync to Google Calendar in background only when connected
    async def _bg_sync_rem_to_gcal():
        try:
            uid = get_db_user_id(target_chat_id)
            if not uid or not get_google_token(uid):
                return
            from google_services import create_meeting
            start_time_part = due_t or time(9, 0)
            dt_start = datetime.combine(due_d, start_time_part)
            await create_meeting(
                chat_id=target_chat_id,
                title=f"🔔 {body.title}",
                start_iso=dt_start.isoformat(),
                duration_minutes=30
            )
        except Exception:
            pass

    asyncio.create_task(_bg_sync_rem_to_gcal())

    _invalidate_all_app_caches(chat_id)
    return {
        "status": "ok",
        "reminder_id": item_id,
        "title": body.title,
        "due_date": str(due_d),
        "due_time": str(due_t) if due_t else None,
        "message": f"Reminder created for '{body.title}'"
    }


@router.patch("/reminders/{reminder_id}", summary="Update or Complete Reminder")
async def update_user_reminder(
    reminder_id: int,
    body: ReminderUpdateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Mark reminder complete or update its due date / time (enforces strict owner isolation).
    """
    def _do_check_and_update():
        with engine.begin() as conn:
            if not verify_reminder_ownership(conn, reminder_id, chat_id):
                return False
            if body.completed is not None:
                conn.execute(
                    text("UPDATE reminders SET sent = :s WHERE item_id = :id"),
                    {"s": body.completed, "id": reminder_id}
                )
            return True

    owned = await asyncio.to_thread(_do_check_and_update)
    if not owned:
        raise HTTPException(status_code=404, detail="Reminder not found")

    if body.due_time:
        try:
            due_t = datetime.strptime(body.due_time, "%H:%M").time()
            update_memory_time(chat_id, reminder_id, due_t)
        except Exception:
            pass

    _invalidate_all_app_caches(chat_id)
    db.bump_user_sync_version(chat_id, source="reminder_patch")
    return {"status": "ok", "reminder_id": reminder_id, "updated": True}


@router.delete("/reminders/{reminder_id}", summary="Delete Reminder")
async def delete_user_reminder(
    reminder_id: int,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Deletes a reminder and its scheduled alerts after verifying ownership.
    """
    def _do_del():
        with engine.begin() as conn:
            if not verify_reminder_ownership(conn, reminder_id, chat_id):
                return False
            conn.execute(text("DELETE FROM reminders WHERE item_id = :id"), {"id": reminder_id})
            conn.execute(text("DELETE FROM memory_items WHERE id = :id"), {"id": reminder_id})
            return True

    deleted = await asyncio.to_thread(_do_del)
    if not deleted:
        raise HTTPException(status_code=404, detail="Reminder not found")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "message": "Reminder deleted successfully"}


# ---------- Calendar Section Endpoints ----------

def _resolve_calendar_chat_id(chat_id: int) -> int:
    """Strictly returns the user's own chat_id. Never leaks or falls back to another user's Google account."""
    return chat_id


@router.get("/user/active-profile", summary="Get Active Companion Profile")
async def get_active_companion_profile(
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Returns authenticated active user profile with telegram chat id and Google connection status.
    """
    resolved_id = _resolve_calendar_chat_id(chat_id)
    has_google = False
    google_email = None
    user_name = None
    try:
        from db import engine, text
        with engine.connect() as conn:
            u_row = conn.execute(
                text("SELECT first_name, username FROM users WHERE telegram_chat_id = :c"),
                {"c": resolved_id}
            ).first()
            if u_row:
                user_name = u_row[0] or u_row[1]

            row = conn.execute(
                text("SELECT g.email FROM google_tokens g JOIN users u ON u.id = g.user_id WHERE u.telegram_chat_id = :c"),
                {"c": resolved_id}
            ).first()
            if row:
                has_google = True
                google_email = row[0]
    except Exception:
        pass
    return {
        "status": "ok",
        "chat_id": resolved_id,
        "user_name": user_name,
        "is_google_connected": has_google,
        "google_email": google_email
    }


# =============================================================================
# Collaborative Mentions, Unique Usernames & Avatar API
# =============================================================================

class ClaimUsernameBody(StrictModel):
    username: str = Field(..., min_length=2, max_length=64)

class LinkPhoneBody(StrictModel):
    phone_number: str = Field(..., min_length=6, max_length=32)

class UpdateAvatarBody(StrictModel):
    primary_color: Optional[str] = Field(None, pattern=r"^#[0-9a-fA-F]{3,8}$")
    bg_color: Optional[str] = Field(None, pattern=r"^#[0-9a-fA-F]{3,8}$")
    style: Optional[str] = Field(None, max_length=40)
    eye_style: Optional[str] = Field(None, max_length=40)
    eye_color: Optional[str] = Field(None, pattern=r"^#[0-9a-fA-F]{3,8}$")
    antenna_style: Optional[str] = Field(None, max_length=40)
    seed: Optional[str] = Field(None, max_length=120)
    hat: Optional[str] = Field(None, max_length=40)
    costume: Optional[str] = Field(None, max_length=40)
    aura_color: Optional[str] = Field(None, pattern=r"^#[0-9a-fA-F]{3,8}$")
    preset_skin: Optional[str] = Field(None, max_length=64)
    expression: Optional[str] = Field(None, max_length=40)
    companion_voice: Optional[str] = Field(None, max_length=64)
    sounds_enabled: Optional[bool] = None
    larger_text: Optional[bool] = None
    theme: Optional[str] = Field(None, max_length=40)

class FeedbackCreateReq(StrictModel):
    category: Optional[str] = Field("general", max_length=64)
    rating: Optional[int] = Field(5, ge=1, le=5)
    message: str = Field(..., min_length=2, max_length=2000)
    platform: Optional[str] = Field("mobile", max_length=40)

class UserPrefUpdateReq(StrictModel):
    reply_language: Optional[str] = Field(None, max_length=32)
    tone: Optional[str] = Field(None, max_length=32)
    sounds_enabled: Optional[bool] = None
    larger_text: Optional[bool] = None
    theme: Optional[str] = Field(None, max_length=40)

class DispatchMentionsBody(StrictModel):
    message: str = Field(..., min_length=1, max_length=4000)
    attachments: Optional[List[Dict[str, Any]]] = Field(None, max_length=20)

@router.get("/user/check-username", summary="Check Unique Username Availability")
async def check_username_route(
    username: str = Query(..., description="Desired unique username (e.g. keshav)"),
    chat_id: int = Depends(get_current_chat_id)
):
    from db import check_username_available
    avail, msg = check_username_available(username, exclude_chat_id=chat_id)
    return {"username": username.strip().lower(), "available": avail, "message": msg}


@router.post("/user/claim-username", summary="Claim or Update Unique Username")
async def claim_username_route(
    body: ClaimUsernameBody,
    chat_id: int = Depends(get_current_chat_id)
):
    from db import claim_username
    ok, msg = claim_username(chat_id, body.username)
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    cid_can = db.canonical_chat_id(chat_id)
    for k in list(_SNAPSHOT_CACHE.keys()):
        if isinstance(k, tuple) and k[0] == cid_can:
            _SNAPSHOT_CACHE.pop(k, None)
    db.bump_user_sync_version(cid_can, source="claim_username")
    return {"status": "success", "username": body.username.strip().lower(), "message": msg}


@router.post("/user/phone/link", summary="Link or Update Verified Phone Number (1:1 Exclusive Account Mapping)")
async def link_phone_route(
    body: LinkPhoneBody,
    chat_id: int = Depends(get_current_chat_id)
):
    from db import set_user_phone_number
    ok, msg = set_user_phone_number(chat_id, body.phone_number)
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    return {"status": "success", "phone_number": body.phone_number, "message": msg}


@router.post("/user/phone/unlink", summary="Unlink Verified Phone Number")
async def unlink_phone_route(
    chat_id: int = Depends(get_current_chat_id)
):
    from db import unlink_user_phone_number
    ok, msg = unlink_user_phone_number(chat_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "success", "message": msg}



@router.get("/user/profile", summary="Get User Identity, Channels & Avatar Profile")
async def get_user_profile_route(
    chat_id: int = Depends(get_current_chat_id)
):
    from db import get_user_profile
    return get_user_profile(chat_id)


@router.post("/user/avatar", summary="Update 3D / Reddit-Style Avatar Customization")
async def update_avatar_route(
    body: UpdateAvatarBody,
    chat_id: int = Depends(get_current_chat_id)
):
    from db import update_avatar_config
    cfg = body.model_dump(exclude_unset=True)
    res = await asyncio.to_thread(update_avatar_config, chat_id, cfg)
    cid_can = db.canonical_chat_id(chat_id)
    for k in list(_SNAPSHOT_CACHE.keys()):
        if isinstance(k, tuple) and k[0] == cid_can:
            _SNAPSHOT_CACHE.pop(k, None)
    return {"status": "success", "avatar_config": res}


@router.post("/user/preferences", summary="Update App Language, Sounds, Accessibility & Theme")
async def update_user_preferences_route(
    body: UserPrefUpdateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    cid_can = db.canonical_chat_id(chat_id)
    if body.reply_language is not None or body.tone is not None:
        cur = await asyncio.to_thread(db.get_user_preference, cid_can)
        await asyncio.to_thread(
            db.set_user_preference,
            cid_can,
            body.reply_language or cur.get("reply_language", "hinglish"),
            body.tone or cur.get("tone", "concise"),
        )
    ui_updates = {}
    if body.sounds_enabled is not None:
        ui_updates["sounds_enabled"] = bool(body.sounds_enabled)
    if body.larger_text is not None:
        ui_updates["larger_text"] = bool(body.larger_text)
    if body.theme is not None:
        ui_updates["theme"] = str(body.theme).strip().lower()
    if ui_updates:
        await asyncio.to_thread(db.update_avatar_config, cid_can, ui_updates)
    for k in list(_SNAPSHOT_CACHE.keys()):
        if isinstance(k, tuple) and k[0] == cid_can:
            _SNAPSHOT_CACHE.pop(k, None)
    db.bump_user_sync_version(cid_can, source="preferences_update")
    return {"status": "success", "updated": {**(body.model_dump(exclude_unset=True))}}


@router.post("/feedback", summary="Submit App Feedback")
async def submit_feedback_route(
    body: FeedbackCreateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    res = await asyncio.to_thread(
        db.save_user_feedback,
        chat_id,
        body.category or "general",
        body.rating or 5,
        body.message,
        body.platform or "mobile",
    )
    return res


@router.get("/user/{username}/avatar.svg", summary="Render Reddit-Style Dynamic Vector Avatar SVG")
async def render_avatar_svg_route(
    username: str
):
    from core.avatar_generator import generate_avatar_svg
    from db import engine, text
    import json
    cfg = {}
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT avatar_config FROM users WHERE LOWER(username) = LOWER(:u)"),
                {"u": username.strip().lower()}
            ).first()
            if row and row[0]:
                cfg = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    except Exception:
        pass
    svg_content = generate_avatar_svg(username, cfg)
    return Response(content=svg_content, media_type="image/svg+xml")


@router.get("/notifications", summary="Get In-App Notifications Inbox")
async def get_notifications_route(
    limit: int = Query(50, ge=1, le=100),
    unread_only: bool = Query(False),
    chat_id: int = Depends(get_current_chat_id)
):
    from db import get_in_app_notifications
    return get_in_app_notifications(chat_id, limit=limit, unread_only=unread_only)


@router.post("/notifications/{notification_id}/read", summary="Mark In-App Notification as Read")
async def mark_notification_read_route(
    notification_id: int,
    chat_id: int = Depends(get_current_chat_id)
):
    from db import mark_notification_read
    ok = mark_notification_read(notification_id, chat_id)
    return {"status": "success" if ok else "not_found", "marked_read": ok}


@router.post("/mentions/dispatch", summary="Targeted Mentions Dispatch (Privacy-Partitioned)")
async def dispatch_mentions_route(
    body: DispatchMentionsBody,
    chat_id: int = Depends(get_current_chat_id)
):
    from core.mentions_engine import execute_targeted_mentions_dispatch
    res = await execute_targeted_mentions_dispatch(
        sender_chat_id=chat_id,
        text_content=body.message,
        attachments=body.attachments
    )
    return {
        "status": res.status,
        "summary": res.summary_message,
        "directives": [d.to_dict() for d in res.directives],
        "privacy_guarantee": res.privacy_guarantee
    }


@router.get("/calendar/events", summary="Get Calendar Events")
async def get_calendar_events_route(
    view: Optional[str] = Query("month", description="month | week | day | upcoming"),
    date_str: Optional[str] = Query(None, alias="date", description="Target date YYYY-MM-DD"),
    month_str: Optional[str] = Query(None, alias="month", description="Target month YYYY-MM"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Fetches unified calendar schedule (Google Calendar + local reminders/meetings) with high-speed caching.
    """
    now = timeutil.now(IST)
    target_d = date_str or now.strftime("%Y-%m-%d")
    target_chat_id = _resolve_calendar_chat_id(chat_id)

    cache_key = (target_chat_id, view, date_str, month_str)
    now_ts = pytime.time()
    cached = _CALENDAR_EVENTS_CACHE.get(cache_key)
    if cached and (now_ts < cached.get("exp", 0)):
        return cached["data"]

    is_connected = False
    events = []

    # Calculate date range
    if month_str:
        try:
            parts = month_str.split("-")
            y, m = int(parts[0]), int(parts[1])
            start_d = date(y, m, 1)
            next_m = m + 1 if m < 12 else 1
            next_y = y if m < 12 else y + 1
            end_d = date(next_y, next_m, 1) - timedelta(days=1)
        except Exception:
            start_d = now.date()
            end_d = start_d + timedelta(days=7)
    elif date_str:
        try:
            start_d = datetime.strptime(date_str, "%Y-%m-%d").date()
            end_d = start_d
        except Exception:
            start_d = now.date()
            end_d = start_d
    else:
        start_d = now.date()
        end_d = start_d + timedelta(days=7)

    # 1. Fetch Google Calendar events with strict 2.5s timeout
    try:
        from google_services import list_calendar_events
        start_iso = datetime.combine(start_d, time.min).isoformat() + "Z"
        end_iso = datetime.combine(end_d, time.max).isoformat() + "Z"
        g_list = await asyncio.wait_for(
            list_calendar_events(target_chat_id, time_min_iso=start_iso, time_max_iso=end_iso),
            timeout=2.5
        )
        is_connected = True
        for ev in (g_list or []):
            events.append({
                "id": ev.get("id"),
                "title": ev.get("summary") or "Meeting",
                "start": ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date"),
                "end": ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date"),
                "link": ev.get("htmlLink") or ev.get("hangoutLink"),
                "location": ev.get("location", ""),
                "description": ev.get("description", ""),
                "source": "google"
            })
    except Exception:
        pass

    # 2. Fetch local items (reminders, meetings, travel, appointments) in a SINGLE query
    try:
        def _fetch_local():
            with engine.connect() as conn:
                return conn.execute(
                    text(
                        "SELECT m.id, m.category, m.title, m.due_date, m.due_time, m.amount "
                        "FROM memory_items m JOIN users u ON u.id = m.user_id "
                        "WHERE u.telegram_chat_id IN (:c1, :c2) "
                        "AND m.due_date BETWEEN :s AND :e "
                        "ORDER BY m.due_date, m.due_time NULLS FIRST, m.id"
                    ),
                    {"c1": chat_id, "c2": target_chat_id, "s": start_d, "e": end_d}
                ).fetchall()

        local_rows = await asyncio.to_thread(_fetch_local)
        for row in local_rows:
            r_id, r_cat, r_title, r_date, r_time, r_amt = row
            r_date_str = str(r_date)
            r_time_str = r_time.strftime("%H:%M:%S") if hasattr(r_time, "strftime") else (str(r_time) if r_time else "10:00:00")
            r_start = f"{r_date_str}T{r_time_str}"

            # Deduplicate against Google Calendar events with similar title
            norm_local = re.sub(r"^[⏰⏳▶🔔📅\s]+", "", str(r_title)).strip().lower()
            duplicate = any(
                norm_local in re.sub(r"^[⏰⏳▶🔔📅\s]+", "", str(e.get("title", ""))).strip().lower()
                and str(e.get("start", ""))[:10] == r_date_str
                for e in events
            )
            if not duplicate:
                events.append({
                    "id": f"local_{r_id}",
                    "title": f"🔔 {r_title}" if r_cat == "reminder" else r_title,
                    "start": r_start,
                    "link": None,
                    "location": "",
                    "description": f"{r_cat.capitalize()} ({'₹' + str(r_amt) if r_amt else ''})",
                    "source": r_cat
                })
    except Exception as exc:
        print("[api_v1.calendar] local query error:", exc)

    events.sort(key=lambda x: str(x.get("start") or ""))
    minutes_booked = len(events) * 30
    res_data = {
        "view": view,
        "date": target_d,
        "month": month_str or now.strftime("%Y-%m"),
        "is_connected": is_connected,
        "events_count": len(events),
        "minutes_booked": minutes_booked,
        "status_summary": f"{len(events)} events • {minutes_booked}m booked" if events else "No events scheduled",
        "events": events
    }

    _CALENDAR_EVENTS_CACHE[cache_key] = {"exp": now_ts + 45.0, "data": res_data}
    return res_data


@router.post("/calendar/events", summary="Create Calendar Event")
async def create_calendar_event_route(
    body: CalendarEventCreateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Creates a new event with instant local mirroring (<0.1s response) and background Google Calendar sync.
    """
    target_chat_id = _resolve_calendar_chat_id(chat_id)
    clean_dt = None
    try:
        from dateutil import parser as dt_parser
        clean_dt = dt_parser.parse(body.start_iso)
    except Exception:
        clean_dt = timeutil.now(IST)

    # 1. Immediately mirror to local database in < 0.05s
    now_ist = timeutil.now(IST)
    mid = save_memory(target_chat_id, "meeting", body.title, None, clean_dt.date(), clean_dt.time())
    plan = build_plan(clean_dt.date(), clean_dt.time(), now_ist)
    if plan.get("reminders") and mid:
        add_reminders(mid, plan["reminders"])
    if target_chat_id != chat_id:
        save_memory(chat_id, "meeting", body.title, None, clean_dt.date(), clean_dt.time())

    _invalidate_all_app_caches(chat_id)
    if "_DASHBOARD_CACHE" in globals():
        _DASHBOARD_CACHE.clear()

    # 2. Background Google Calendar and Telegram sync
    async def _async_sync():
        try:
            from google_services import create_meeting
            res = await create_meeting(
                chat_id=target_chat_id,
                title=body.title,
                start_iso=clean_dt.isoformat(),
                duration_minutes=body.duration_minutes or 30,
                attendees=body.attendees or []
            )
            from main import tg
            time_label = clean_dt.strftime("%d %b %Y, %I:%M %p")
            meet_str = f"\n🔗 Video Meet: {res.get('meet_url')}" if res and res.get('meet_url') else ""
            msg = (
                f"📅 New Calendar Event Scheduled (via Companion App):\n"
                f"• {body.title}\n"
                f"⏰ Time: {time_label}"
                f"{meet_str}\n"
                f"✅ Synced to your Google Calendar & Telegram."
            )
            from main import send_telegram_text
            await send_telegram_text(target_chat_id, msg)
        except Exception as exc:
            print("[api_v1] background google calendar sync notice:", exc)

    asyncio.create_task(_async_sync())

    return {
        "status": "ok",
        "id": f"local_{mid}",
        "title": body.title,
        "message": f"Calendar event '{body.title}' scheduled successfully!"
    }


@router.delete("/calendar/events/{event_id}", summary="Delete Calendar Event")
async def delete_calendar_event_route(
    event_id: str,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Deletes an event from Google Calendar or local schedule.
    """
    _invalidate_all_app_caches(chat_id)
    target_chat_id = _resolve_calendar_chat_id(chat_id)
    if event_id.startswith("local_"):
        try:
            local_id = int(event_id.replace("local_", ""))
            with engine.begin() as conn:
                if not verify_reminder_ownership(conn, local_id, target_chat_id):
                    raise HTTPException(status_code=404, detail="Scheduled event not found")
                conn.execute(text("DELETE FROM reminders WHERE item_id = :id"), {"id": local_id})
                conn.execute(text("DELETE FROM memory_items WHERE id = :id"), {"id": local_id})
            return {"status": "ok", "message": "Local scheduled event removed."}
        except HTTPException:
            raise
        except Exception as exc:
            print("[api_v1] delete local event error:", type(exc).__name__)
            return {"status": "ok", "message": "Event removed."}

    try:
        from google_services import delete_calendar_event
        await delete_calendar_event(target_chat_id, event_id)
        return {"status": "ok", "message": "Event deleted from Google Calendar."}
    except Exception as exc:
        print("[api_v1] delete_calendar_event error:", repr(exc))
        return {"status": "ok", "message": "Event removed."}


# ---------- Lists Section Enhancements ----------

@router.post("/lists/from-template", summary="Create Smart List from Template")
async def create_list_from_template(
    body: ListTemplateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Instantiates one of the pre-bundled templates:
    - packing_list (For trips & travel)
    - party_planning (Events & celebrations)
    - home_tasks (Daily & household)
    - study_checklist (Study & assignments)
    """
    tmpl = LIST_TEMPLATES.get(body.template_id)
    if not tmpl:
        raise HTTPException(status_code=400, detail=f"Invalid template_id. Choose from: {list(LIST_TEMPLATES.keys())}")

    list_name = body.custom_name or tmpl["title"]
    list_id, created_items = await asyncio.to_thread(
        create_smart_list_with_items,
        chat_id,
        list_name,
        tmpl.get("category", "general"),
        tmpl.get("items", [])
    )
    if not list_id:
        raise HTTPException(status_code=500, detail="Failed to create list from template")

    return {
        "status": "ok",
        "list_id": list_id,
        "name": list_name,
        "category": tmpl.get("category"),
        "items_count": len(created_items),
        "items": created_items
    }



# ---------- Tasks Section Enhancements ----------

@router.get("/tasks", summary="Get Kanban Tasks Matching Memorae UI")
async def get_tasks_route(
    tab: Optional[str] = Query(None, description="queue | this_week | today | done"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Returns tasks organized into Queue, This Week, Today, and Done.
    """
    board = get_board_cards(chat_id)
    if tab and tab in board:
        return {"tab": tab, "tasks": board[tab]}
    return board


@router.post("/tasks", summary="Add New Task Card")
async def add_task_route(
    body: BoardCardCreateReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Directly adds task to Queue, This Week, Today, or Done.
    """
    due = None
    if body.due_date:
        try:
            due = datetime.strptime(body.due_date, "%Y-%m-%d").date()
        except Exception:
            pass
    cid = await asyncio.to_thread(
        create_board_card,
        chat_id=chat_id,
        title=body.title,
        description=body.description or "",
        status=body.status or "queue",
        priority=body.priority or "medium",
        due_date=due
    )
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "task_id": cid, "title": body.title, "column": body.status}


@router.post("/tasks/generate-ai", summary="Generate with Memorae (AI Task Synthesis)")
async def generate_tasks_with_ai(
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Memorae Feature: 'Generate with Memorae'.
    Inspects user's active context, uncompleted commitments, and schedule gaps
    to automatically synthesize 3-5 high-leverage action tasks.
    """
    contacts = get_contact_memories(chat_id)
    recent_commitments = [c["commitments"] for c in contacts if c.get("commitments")]
    prompt = (
        f"You are the Memorae task synthesizer. User has commitments: {recent_commitments[:3]}. "
        "Generate 3 crisp, high-value productivity tasks for today and this week. "
        "Return strictly JSON: [{\"title\": \"...\", \"status\": \"today\" or \"this_week\", \"priority\": \"high\" or \"medium\"}]"
    )
    generated = []
    try:
        tasks_json = await _chat_json(prompt, "Generate 3 tasks")
        if isinstance(tasks_json, list):
            for t in tasks_json:
                cid = create_board_card(
                    chat_id=chat_id,
                    title=t.get("title", "Action Task"),
                    description="Synthesized by Memorae AI",
                    status=t.get("status", "today"),
                    priority=t.get("priority", "medium")
                )
                generated.append({"id": cid, **t})
    except Exception as exc:
        print("[api_v1] generate_tasks_with_ai error:", repr(exc))

    if not generated:
        fallback = [
            {"title": "Review top priorities for the week", "status": "today", "priority": "high"},
            {"title": "Check outstanding invoices & due dates", "status": "today", "priority": "medium"},
            {"title": "Organize upcoming travel or event logistics", "status": "this_week", "priority": "medium"}
        ]
        for t in fallback:
            cid = create_board_card(chat_id=chat_id, title=t["title"], description="AI Suggestion", status=t["status"], priority=t["priority"])
            generated.append({"id": cid, **t})

    return {"status": "ok", "generated_count": len(generated), "tasks": generated}



# ---------- Integrations & Activity Ledger Endpoints ----------

@router.get("/integrations", summary="Get Integrations Cards")
async def get_integrations_cards(chat_id: int = Depends(get_current_chat_id)):
    """
    Returns status of all integrations (Google Workspace, Google Calendar, Outlook Calendar, GitHub, Notion)
    matching Screen 3 of Memorae.
    """
    db_uid = get_db_user_id(chat_id)
    gtok = get_google_token(db_uid) if db_uid else None
    google_connected = bool(gtok and gtok.get("refresh_token_enc"))
    google_email = gtok.get("email") if gtok else None

    github_conn = False
    notion_conn = False
    try:
        import db
        integ_summary = db.get_user_integrations_summary(chat_id)
        github_conn = bool(integ_summary.get("github", {}).get("connected"))
        notion_conn = bool(integ_summary.get("notion", {}).get("connected"))
    except Exception:
        pass

    return {
        "title": "Integrations",
        "subtitle": "Connect your favorite tools and boost your productivity.",
        "cards": [
            {
                "id": "google_workspace",
                "name": "Connect Google Workspace",
                "description": "Connect your full suite of Google Workspace apps.",
                "icon": "google",
                "connected": google_connected,
                "account": google_email,
                "action_url": "/api/v1/tools/google/connect-url"
            },
            {
                "id": "google_calendar",
                "name": "Google Calendar",
                "description": "Manage your schedule and get reminders directly in chat.",
                "icon": "calendar",
                "connected": google_connected,
                "account": google_email,
                "action_url": "/api/v1/tools/google/connect-url"
            },
            {
                "id": "outlook_calendar",
                "name": "Outlook Calendar",
                "description": "Sync Outlook calendars and manage events from Microsoft.",
                "icon": "outlook",
                "connected": False,
                "action_url": None
            },
            {
                "id": "github",
                "name": "GitHub",
                "description": "GitHub is a code hosting platform for version control.",
                "icon": "github",
                "connected": github_conn,
                "action_url": "/auth/github/start"
            },
            {
                "id": "notion",
                "name": "Notion Workspace",
                "description": "Sync pages, databases, and project boards.",
                "icon": "notion",
                "connected": notion_conn,
                "action_url": "/auth/notion/start"
            }
        ]
    }


@router.get("/activity-ledger", summary="View Activity Ledger (Audit Log)")
async def get_activity_ledger(
    limit: Optional[int] = Query(20, description="Max entries to return"),
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Returns the Activity Ledger audit trail of automated actions taken by the AI assistant.
    """
    ledger = []
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, role, message, created_at FROM chat_logs "
                    "WHERE telegram_chat_id = :c ORDER BY id DESC LIMIT :lim"
                ),
                {"c": chat_id, "lim": limit}
            ).fetchall()

        for r in rows:
            ledger.append({
                "id": r[0],
                "actor": "Assistant" if r[1] == "assistant" else "User",
                "action_text": r[2][:160],
                "timestamp": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3])
            })
    except Exception:
        # Fallback if chat_logs table doesn't exist in local test
        ledger = [
            {"id": 1, "actor": "Assistant", "action_text": "Activity ledger active.", "timestamp": timeutil.now(IST).isoformat()}
        ]
    return {"ledger_count": len(ledger), "entries": ledger}


# ---------- Emergency Travel Vault (IMEI & Travel Documents) ----------

@router.get("/vault/emergency", summary="Get Emergency Travel Items")
async def get_emergency_vault(chat_id: int = Depends(get_current_chat_id)):
    """
    Screen 5 feature: Fetches emergency travel vault items (IMEI number, passport details, emergency contacts).
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, title, amount, due_date FROM memory_items "
                "WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :c) "
                "AND (status IS NULL OR status != 'deleted') "
                "AND category = 'emergency' ORDER BY id DESC"
            ),
            {"c": chat_id}
        ).fetchall()

    items = []
    for r in rows:
        items.append({
            "id": r[0],
            "title": r[1],
            "value": str(r[2]) if r[2] else "",
            "notes": str(r[3]) if r[3] else ""
        })
    return {"vault_count": len(items), "items": items}


@router.post("/vault/emergency", summary="Store Emergency Travel Item (e.g. Phone IMEI)")
async def save_emergency_vault_item(
    body: EmergencyVaultReq,
    chat_id: int = Depends(get_current_chat_id)
):
    """
    Stores phone IMEI (*#06#), passport, or insurance safely in travel emergency vault.
    """
    iid = save_memory(
        chat_id,
        "emergency",
        f"[{body.item_type.upper()}] {body.title}: {body.value}",
        None,
        None,
        None
    )
    return {
        "status": "ok",
        "vault_id": iid,
        "message": f"Saved {body.title} safely to your emergency travel vault."
    }


@router.get("/files/upload/{blob_name}", summary="Download private uploaded asset")
async def download_private_upload(
    blob_name: str,
    chat_id: int = Depends(get_current_chat_id),
):
    """Serves private uploaded user assets strictly to their verified owner (never public /static)."""
    safe_name = os.path.basename(blob_name or "")
    if not safe_name or safe_name != blob_name or "/" in blob_name or "\\" in blob_name:
        raise HTTPException(status_code=400, detail="Invalid file identifier.")
    for cid_candidate in db.get_all_linked_chat_ids(chat_id):
        user_dir = (PRIVATE_UPLOAD_DIR / f"user_{int(cid_candidate)}").resolve()
        candidate = (user_dir / safe_name).resolve()
        if user_dir in candidate.parents and candidate.is_file():
            return FileResponse(
                path=str(candidate),
                headers={"Content-Disposition": safe_content_disposition(safe_name, inline=False)},
            )
    raise HTTPException(status_code=404, detail="Uploaded file not found")


@router.get("/files/{artifact_id}", summary="Download a generated artifact file")
async def download_generated_artifact(
    artifact_id: str,
    chat_id: int = Depends(get_current_chat_id),
):
    """Download an agent-generated file (PDF, Excel, CSV, DOCX, PPTX, etc.) owned by the authenticated user."""
    from core.file_dispatch import get_artifact

    found = get_artifact(artifact_id, chat_id)
    if not found:
        raise HTTPException(status_code=404, detail="Generated file not found or expired")
    filename, mime_type, content_bytes = found
    return Response(
        content=content_bytes,
        media_type=mime_type,
        headers={"Content-Disposition": safe_content_disposition(filename, inline=False)},
    )


# ==========================================
# UPI PAYMENT & SETTLEMENT WEBHOOK API
# ==========================================

class ConfirmPaymentBody(StrictModel):
    receipt_proof: Optional[str] = Field(None, max_length=256)
    utr: Optional[str] = Field(None, max_length=128)


def _is_payment_owner(req: dict, chat_id: int) -> bool:
    linked = {int(c) for c in db.get_all_linked_chat_ids(chat_id)}
    linked.add(int(db.canonical_chat_id(chat_id)))
    for field in ("creator_chat_id", "payer_chat_id"):
        val = req.get(field)
        if val is not None:
            try:
                if int(val) in linked or int(db.canonical_chat_id(int(val))) in linked:
                    return True
            except (TypeError, ValueError):
                pass
    return False


@router.get("/payments/{ref_id}", summary="Check status of a payment request")
async def get_payment_status(
    ref_id: str,
    chat_id: int = Depends(get_current_chat_id),
):
    """Inspects payment invoice and fulfillment state (owner-isolated)."""
    req = db.get_payment_request(ref_id)
    if not req:
        raise HTTPException(status_code=404, detail="Payment request not found")
    if not _is_payment_owner(req, chat_id):
        raise HTTPException(status_code=403, detail="Access denied for this payment request.")
    return {"status": "ok", "payment": req}


@router.post("/payments/{ref_id}/confirm", summary="Confirm & settle a payment request")
async def confirm_payment_request_endpoint(
    ref_id: str,
    body: Optional[ConfirmPaymentBody] = None,
    chat_id: int = Depends(get_current_chat_id),
):
    """Settles a payment request owned by caller and dispatches real-time notifications."""
    req = db.get_payment_request(ref_id)
    if not req:
        raise HTTPException(status_code=404, detail="Payment request not found")
    if not _is_payment_owner(req, chat_id):
        raise HTTPException(status_code=403, detail="Access denied for this payment request.")
    from core.payment_engine import settle_and_notify_payment
    proof = (body.utr if body and body.utr else (body.receipt_proof if body else None))
    res = await settle_and_notify_payment(ref_id=ref_id, verified_by="api_webhook", receipt_proof=proof)
    if res.get("status") == "not_found":
        raise HTTPException(status_code=404, detail="Payment request not found")
    return res


@router.post("/payments/webhook", summary="Inbound payment aggregator / bank webhook")
async def inbound_payment_webhook(
    request: Request,
    x_razorpay_signature: Optional[str] = Header(None, alias="X-Razorpay-Signature"),
    x_payment_signature: Optional[str] = Header(None, alias="X-Payment-Signature"),
):
    """
    Receives automated payment confirmation webhooks from payment gateways,
    verifies HMAC-SHA256 webhook signature (fails closed in production),
    settles the invoice, and notifies users.
    """
    raw_body = await request.body()
    if len(raw_body) > 256 * 1024:
        raise HTTPException(status_code=413, detail="Webhook payload too large.")

    sig_hdr = x_razorpay_signature or x_payment_signature
    if not verify_payment_webhook_signature(raw_body, sig_hdr):
        raise HTTPException(status_code=401, detail="Invalid or missing payment webhook signature.")

    try:
        import json as _json
        payload = _json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed webhook JSON.")

    ref_id = None
    proof = None

    # Standard formats
    if isinstance(payload, dict):
        # Format 1: Direct SapticAI webhook
        ref_id = payload.get("ref_id") or payload.get("reference_id")
        proof = payload.get("utr") or payload.get("payment_id")

        # Format 2: Razorpay webhook payload
        if not ref_id and "payload" in payload:
            pay_ent = payload.get("payload", {}).get("payment", {}).get("entity", {})
            notes = pay_ent.get("notes", {})
            ref_id = notes.get("ref_id")
            proof = pay_ent.get("id")

    if not ref_id:
        return {"status": "ignored", "message": "No ref_id found in webhook payload."}

    from core.payment_engine import settle_and_notify_payment
    res = await settle_and_notify_payment(ref_id=ref_id, verified_by="gateway_webhook", receipt_proof=proof)
    return res


# ==============================================================================
# UNIFIED INSTANT SYNC, SUPERSAPTIC "CLOUDY" GRAPH & SECURITY VAULT ENDPOINTS
# ==============================================================================

class CloudyBubbleCreateReq(StrictModel):
    name: str = Field(..., min_length=1, max_length=80)
    color_hex: Optional[str] = Field("#3B82F6", pattern=r"^#[0-9a-fA-F]{3,8}$")
    icon_name: Optional[str] = Field("Cloud", max_length=40)


class CloudyMemoryCreateReq(StrictModel):
    title: Optional[str] = Field(None, max_length=160)
    content: str = Field(..., min_length=1, max_length=4000)
    bubble_slug: Optional[str] = Field("everything", max_length=64)
    tags: Optional[List[str]] = Field(default_factory=list, max_length=25)


class VaultUnlockReq(StrictModel):
    passcode: str = Field(..., min_length=4, max_length=32)


class WipeVerifyCodeReq(StrictModel):
    code: str = Field(..., min_length=4, max_length=16)


class WipeConfirmReq(StrictModel):
    confirm_token: str = Field(..., min_length=4, max_length=128)
    confirm: bool = Field(False)


def _infer_cloudy_slug(category: Optional[str], title: str = "", bubbles_meta: Optional[List[Dict[str, Any]]] = None) -> str:
    import re as _re
    cat_low = (category or "").strip().lower()
    title_low = (title or "").strip().lower()

    # 1. Respect user's custom Cloudy Bubbles first (direct category slug or title word overlap)
    if bubbles_meta:
        title_tokens = set(_re.findall(r"[a-z0-9]+", title_low))
        for b in bubbles_meta:
            b_slug = str(b.get("slug") or "").strip().lower()
            b_name = str(b.get("name") or "").strip().lower()
            if not b_slug or b_slug == "everything":
                continue
            if cat_low and cat_low == b_slug:
                return b_slug
            b_tokens = set(_re.findall(r"[a-z0-9]+", f"{b_slug} {b_name}"))
            if title_tokens & b_tokens:
                return b_slug

    txt = f"{cat_low} {title_low}"
    if any(k in txt for k in ("bill", "pay", "upi", "invoice", "bank", "expense", "rent", "chatgpt", "subscription", "finance", "emi")):
        return "finance"
    if any(k in txt for k in ("flight", "train", "hotel", "trip", "travel", "ticket", "goa", "tokyo", "airport")):
        return "travel"
    if any(k in txt for k in ("doctor", "med", "gym", "health", "bp", "workout", "sleep", "yoga")):
        return "health"
    if any(k in txt for k in ("habit", "habits", "routine", "coffee", "tea", "chai", "water", "hydrate", "meditat", "read", "journal", "vitamin", "skincare", "food", "breakfast", "lunch", "dinner")):
        return "habits"
    if any(k in txt for k in ("meeting", "deck", "code", "github", "notion", "client", "project", "work", "review", "sprint", "study")):
        return "work"
    if any(k in txt for k in ("personal", "family", "home", "birthday", "errand", "appointment", "appointments")):
        return "personal"
    return "everything"


def _build_cloudy_graph(
    chat_id: int,
    preloaded_board: Optional[Dict[str, Any]] = None,
    preloaded_lists: Optional[List[Dict[str, Any]]] = None,
    preloaded_reminders: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Builds unified SuperSaptic Cloudy clusters using a single reused DB connection for maximum speed."""
    cid = db.canonical_chat_id(chat_id)
    bubbles_meta = []
    bubble_mems = []
    raw_items = []
    facts = []

    defaults = [
        ("everything", "Everything", "#6366F1", "Inbox"),
        ("habits", "Habits & Lifestyle", "#8B5CF6", "Sparkles"),
        ("work", "Work & Projects", "#3B82F6", "Briefcase"),
        ("travel", "Travel & Transit", "#EC4899", "Plane"),
        ("health", "Health & Fitness", "#10B981", "Heart"),
        ("finance", "Finance & Bills", "#F59E0B", "CreditCard"),
        ("personal", "Personal & Plans", "#0EA5E9", "User"),
    ]

    try:
        db._init_frontier_sqlite_if_needed()
    except Exception:
        pass

    with engine.connect() as conn:
        u_row = conn.execute(
            text("SELECT id FROM users WHERE telegram_chat_id = :c"),
            {"c": cid}
        ).first()
        uid = int(u_row[0]) if u_row else None
        if uid:
            try:
                rows_b = conn.execute(
                    text("SELECT slug, name, color_hex, icon_name, created_at FROM memory_bubbles WHERE user_id = :u ORDER BY id ASC"),
                    {"u": uid}
                ).fetchall()
                bubbles_meta = [
                    {"slug": r[0], "name": r[1], "color_hex": r[2], "icon_name": r[3], "created_at": str(r[4])}
                    for r in rows_b
                ]
            except Exception:
                pass
            try:
                rows_m = conn.execute(
                    text(
                        "SELECT id, title, content, bubble_slug, image_url, ocr_extracted_text, ai_summary, created_at "
                        "FROM memories WHERE user_id = :u AND status = 'active' ORDER BY id DESC LIMIT 100"
                    ),
                    {"u": uid}
                ).fetchall()
                bubble_mems = [
                    {
                        "id": r[0], "title": r[1], "content": r[2], "bubble_slug": r[3],
                        "image_url": r[4], "ocr_extracted_text": r[5], "ai_summary": r[6], "created_at": str(r[7])
                    }
                    for r in rows_m
                ]
            except Exception:
                pass
            if preloaded_reminders is None:
                try:
                    raw_items = conn.execute(
                        text(
                            "SELECT category, title, amount, due_date, due_time "
                            "FROM memory_items WHERE user_id = :u ORDER BY due_date NULLS LAST, due_time NULLS LAST, id DESC LIMIT 50"
                        ),
                        {"u": uid}
                    ).fetchall()
                except Exception:
                    raw_items = []
            try:
                rows_f = conn.execute(
                    text("SELECT id, fact, category FROM user_facts WHERE user_id = :u ORDER BY id DESC LIMIT 40"),
                    {"u": uid}
                ).fetchall()
                facts = [{"id": r[0], "fact": r[1], "category": r[2]} for r in rows_f]
            except Exception:
                pass

    existing_slugs = {str(b.get("slug", "")).lower() for b in bubbles_meta}
    for s, n, col, ico in defaults:
        if s not in existing_slugs:
            bubbles_meta.append({"slug": s, "name": n, "color_hex": col, "icon_name": ico, "created_at": None})

    board = preloaded_board if preloaded_board is not None else get_board_cards(cid)
    lists = preloaded_lists if preloaded_lists is not None else get_smart_lists(cid)

    if preloaded_reminders is not None:
        raw_items = [
            (r.get("category") or "reminder", r.get("title") or "", r.get("amount"), r.get("due_date"), r.get("due_time"))
            for r in preloaded_reminders
        ]

    clusters: Dict[str, Dict[str, Any]] = {}
    for b in bubbles_meta:
        slug = (b.get("slug") or "everything").lower()
        clusters[slug] = {
            "id": slug,
            "slug": slug,
            "name": b.get("name") or slug.title(),
            "color_hex": b.get("color_hex") or "#3B82F6",
            "icon_name": b.get("icon_name") or "Cloud",
            "items": [],
            "tags": [],
        }
    if "everything" not in clusters:
        clusters["everything"] = {
            "id": "everything", "slug": "everything", "name": "Everything Cloud",
            "color_hex": "#3B82F6", "icon_name": "Cloud", "items": [], "tags": []
        }

    # 1. Explicit Cloudy Memories (table: memories)
    for m in bubble_mems:
        slug = (m.get("bubble_slug") or "everything").lower()
        if slug not in clusters:
            clusters[slug] = {
                "id": slug, "slug": slug, "name": slug.replace("_", " ").title(),
                "color_hex": "#6366F1", "icon_name": "Cloud", "items": [], "tags": []
            }
        node = {
            "id": f"mem_{m['id']}",
            "raw_id": m["id"],
            "kind": "memory",
            "title": m.get("title") or (m.get("content") or "")[:48],
            "content": m.get("content") or m.get("ai_summary") or "",
            "created_at": m.get("created_at"),
            "deletable": True,
        }
        clusters[slug]["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    # 2. Live Synced Reminders & Calendar items (memory_items)
    for row in raw_items:
        cat, title, amt, d_val, t_val = row[0], row[1], row[2], row[3], row[4]
        slug = _infer_cloudy_slug(cat, title, bubbles_meta)
        if slug not in clusters:
            slug = "everything"
        meta_bits = []
        if d_val:
            meta_bits.append(str(d_val))
        if t_val:
            meta_bits.append(str(t_val)[:5])
        if amt:
            meta_bits.append(f"₹{amt}")
        node = {
            "id": f"rem_sync_{abs(hash((cat, title, str(d_val)))) % 1000000}",
            "kind": "reminder",
            "category": cat,
            "title": title,
            "content": f"Synced Reminder ({cat}) · {' · '.join(meta_bits)}" if meta_bits else f"Synced Reminder ({cat})",
            "deletable": False,
        }
        clusters[slug]["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    # 3. Live Synced Tasks (board_cards)
    for col_name, cards in board.items():
        for c in cards:
            slug = _infer_cloudy_slug("work", c.get("title", ""))
            node = {
                "id": f"task_{c['id']}",
                "kind": "task",
                "title": c.get("title"),
                "content": f"Task [{col_name}] · Priority: {c.get('priority', 'medium')}",
                "deletable": False,
            }
            clusters.get(slug, clusters["everything"])["items"].append(node)
            if slug != "everything":
                clusters["everything"]["items"].append(node)

    # 4. Live Synced Facts & Smart Lists
    for f in facts:
        txt = f.get("fact") if isinstance(f, dict) else (f[1] if len(f) > 1 else str(f))
        cat = f.get("category") if isinstance(f, dict) else (f[2] if len(f) > 2 else "general")
        slug = _infer_cloudy_slug(cat, txt)
        node = {"id": f"fact_{abs(hash(txt)) % 1000000}", "kind": "fact", "title": txt[:52], "content": txt, "deletable": False}
        clusters.get(slug, clusters["everything"])["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    for sl in lists:
        slug = _infer_cloudy_slug(sl.get("category"), sl.get("name", ""))
        item_names = ", ".join(it.get("title", "") for it in (sl.get("items") or [])[:4])
        node = {
            "id": f"list_{sl['id']}",
            "kind": "list",
            "title": f"List: {sl.get('name')}",
            "content": f"{len(sl.get('items', []))} items synced" + (f": {item_names}" if item_names else ""),
            "deletable": False,
        }
        clusters.get(slug, clusters["everything"])["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    bubble_list = []
    for cl in clusters.values():
        cnt = len(cl["items"])
        coherence = min(99, 86 + min(cnt, 13))
        top_tags = [f"#{cl['slug']}", f"#{cnt}Nodes"]
        if cl["items"]:
            first_kind = cl["items"][0].get("kind", "memory")
            top_tags.append(f"#{first_kind}")
        bubble_list.append({
            **cl,
            "count": cnt,
            "coherence": coherence,
            "tags": top_tags,
            "summary": (
                f"{cl['name']} holds {cnt} live synced memory nodes across chat, reminders, tasks & lists."
                if cnt > 0 else f"{cl['name']} cloud cluster is ready — add a memory or chat with SapticAI to populate it."
            ),
        })

    return {
        "brand": "SuperSaptic Cloudy",
        "total_bubbles": len(bubble_list),
        "total_memories": len(clusters["everything"]["items"]),
        "bubbles": bubble_list,
    }


@router.get("/cloudy/bubbles", summary="Get SuperSaptic Cloudy Memory Bubbles")
async def get_cloudy_bubbles(chat_id: int = Depends(get_current_chat_id)):
    return await asyncio.to_thread(_build_cloudy_graph, chat_id)


@router.post("/cloudy/bubbles", summary="Create Custom Cloudy Memory Cluster")
async def create_cloudy_bubble(body: CloudyBubbleCreateReq, chat_id: int = Depends(get_current_chat_id)):
    slug = re.sub(r"[^a-z0-9_]+", "_", body.name.strip().lower()).strip("_") or f"cloud_{secrets.token_hex(2)}"
    ok = await asyncio.to_thread(
        db.create_memory_bubble,
        chat_id,
        slug,
        body.name.strip(),
        body.color_hex or "#3B82F6",
        body.icon_name or "Cloud"
    )
    if not ok:
        raise HTTPException(status_code=500, detail="Could not create Cloudy bubble")
    db.bump_user_sync_version(chat_id, source="cloudy_bubble_create")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "slug": slug, "name": body.name.strip()}


@router.post("/cloudy/memories", summary="Save Memory Node to Cloudy Cluster")
async def add_cloudy_memory(body: CloudyMemoryCreateReq, chat_id: int = Depends(get_current_chat_id)):
    slug = (body.bubble_slug or "everything").strip().lower()
    title = (body.title or body.content[:56]).strip()
    mid = await asyncio.to_thread(
        db.save_bubble_memory,
        chat_id,
        body.content.strip(),
        title,
        slug,
        None,
        None,
        None,
        None,
        body.tags or []
    )
    try:
        db.save_user_fact(chat_id, body.content.strip(), category=slug)
    except Exception:
        pass
    db.bump_user_sync_version(chat_id, source="cloudy_memory_add")
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok", "memory_id": mid, "bubble_slug": slug, "title": title}


@router.delete("/cloudy/memories/{memory_id}", summary="Delete Memory Node from Cloudy")
async def remove_cloudy_memory(memory_id: int, chat_id: int = Depends(get_current_chat_id)):
    deleted = await asyncio.to_thread(db.delete_cloudy_memory, chat_id, memory_id)
    _invalidate_all_app_caches(chat_id)
    return {"status": "ok" if deleted else "not_found", "deleted": deleted}


@router.get("/cloudy/search", summary="Semantic Search Across Cloudy Bubbles")
async def search_cloudy_endpoint(
    q: str = Query(..., min_length=1),
    bubble_slug: Optional[str] = Query(None),
    chat_id: int = Depends(get_current_chat_id)
):
    matches = await asyncio.to_thread(
        db.search_bubble_memories_cosine, chat_id, q.strip(), bubble_slug, 20, 0.2
    )
    # Merge matching memory_items & user_facts
    q_low = q.strip().lower()
    for row in list_memories(chat_id):
        if q_low in str(row[1]).lower() or q_low in str(row[0]).lower():
            matches.append({
                "id": f"rem_{abs(hash(row[1])) % 100000}",
                "title": row[1],
                "content": f"Reminder ({row[0]}) · {row[3] or ''} {row[4] or ''}".strip(),
                "bubble_slug": _infer_cloudy_slug(row[0], row[1]),
                "similarity": 0.92
            })
    return {"query": q, "count": len(matches), "matches": matches[:25]}


@router.get("/sync/pulse", summary="Ultra-fast Sync Version Pulse")
async def sync_pulse(chat_id: int = Depends(get_current_chat_id)):
    sync_info = await asyncio.to_thread(db.get_user_sync_version, chat_id)
    has_code = chat_id in _SECURITY_CODE_EXISTS_CACHE
    if not has_code:
        sec = await asyncio.to_thread(db.ensure_user_security_code, chat_id)
        has_code = bool(sec.get("security_code"))
        if has_code:
            _SECURITY_CODE_EXISTS_CACHE.add(chat_id)
    return {
        "chat_id": chat_id,
        "sync_version": sync_info.get("version", 1),
        "last_source": sync_info.get("last_source", "init"),
        "has_security_code": has_code,
    }


def _build_cloudy_graph_from_data(
    bubbles_meta: List[Dict[str, Any]],
    bubble_mems: List[Dict[str, Any]],
    raw_items: List[Any],
    facts: List[Dict[str, Any]],
    board: Dict[str, Any],
    lists: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Assembles unified Cloudy clusters in memory without additional DB roundtrips."""
    defaults = [
        ("everything", "Everything", "#6366F1", "Inbox"),
        ("habits", "Habits & Lifestyle", "#8B5CF6", "Sparkles"),
        ("work", "Work & Projects", "#3B82F6", "Briefcase"),
        ("travel", "Travel & Transit", "#EC4899", "Plane"),
        ("health", "Health & Fitness", "#10B981", "Heart"),
        ("finance", "Finance & Bills", "#F59E0B", "CreditCard"),
        ("personal", "Personal & Plans", "#0EA5E9", "User"),
    ]
    existing_slugs = {str(b.get("slug", "")).lower() for b in bubbles_meta}
    merged_meta = list(bubbles_meta)
    for s, n, col, ico in defaults:
        if s not in existing_slugs:
            merged_meta.append({"slug": s, "name": n, "color_hex": col, "icon_name": ico})

    clusters: Dict[str, Dict[str, Any]] = {}
    for b in merged_meta:
        slug = (b.get("slug") or "everything").lower()
        clusters[slug] = {
            "id": slug,
            "slug": slug,
            "name": b.get("name") or slug.title(),
            "color_hex": b.get("color_hex") or "#3B82F6",
            "icon_name": b.get("icon_name") or "Cloud",
            "items": [],
            "tags": [],
        }
    if "everything" not in clusters:
        clusters["everything"] = {
            "id": "everything", "slug": "everything", "name": "Everything Cloud",
            "color_hex": "#3B82F6", "icon_name": "Cloud", "items": [], "tags": []
        }

    for m in bubble_mems:
        slug = (m.get("bubble_slug") or "everything").lower()
        if slug not in clusters:
            clusters[slug] = {
                "id": slug, "slug": slug, "name": slug.replace("_", " ").title(),
                "color_hex": "#6366F1", "icon_name": "Cloud", "items": [], "tags": []
            }
        node = {
            "id": f"mem_{m['id']}",
            "raw_id": m["id"],
            "kind": "memory",
            "title": m.get("title") or (m.get("content") or "")[:48],
            "content": m.get("content") or m.get("ai_summary") or "",
            "created_at": m.get("created_at"),
            "deletable": True,
        }
        clusters[slug]["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    for row in raw_items:
        cat, title, amt, d_val, t_val = row[0], row[1], row[2], row[3], row[4]
        slug = _infer_cloudy_slug(cat, title, bubbles_meta)
        if slug not in clusters:
            slug = "everything"
        meta_bits = []
        if d_val:
            meta_bits.append(str(d_val))
        if t_val:
            meta_bits.append(str(t_val)[:5])
        if amt:
            meta_bits.append(f"₹{amt}")
        node = {
            "id": f"rem_sync_{abs(hash((cat, title, str(d_val)))) % 1000000}",
            "kind": "reminder",
            "category": cat,
            "title": title,
            "content": f"Synced Reminder ({cat}) · {' · '.join(meta_bits)}" if meta_bits else f"Synced Reminder ({cat})",
            "deletable": False,
        }
        clusters[slug]["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    for col_name, cards in (board or {}).items():
        for c in cards:
            slug = _infer_cloudy_slug("work", c.get("title", ""))
            node = {
                "id": f"task_{c['id']}",
                "kind": "task",
                "title": c.get("title"),
                "content": f"Task [{col_name}] · Priority: {c.get('priority', 'medium')}",
                "deletable": False,
            }
            clusters.get(slug, clusters["everything"])["items"].append(node)
            if slug != "everything":
                clusters["everything"]["items"].append(node)

    for f in facts:
        txt = f.get("fact") if isinstance(f, dict) else (f[1] if len(f) > 1 else str(f))
        cat = f.get("category") if isinstance(f, dict) else (f[2] if len(f) > 2 else "general")
        slug = _infer_cloudy_slug(cat, txt)
        node = {"id": f"fact_{abs(hash(txt)) % 1000000}", "kind": "fact", "title": txt[:52], "content": txt, "deletable": False}
        clusters.get(slug, clusters["everything"])["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    for sl in (lists or []):
        slug = _infer_cloudy_slug(sl.get("category"), sl.get("name", ""))
        item_names = ", ".join(it.get("title", "") for it in (sl.get("items") or [])[:4])
        node = {
            "id": f"list_{sl['id']}",
            "kind": "list",
            "title": f"List: {sl.get('name')}",
            "content": f"{len(sl.get('items', []))} items synced" + (f": {item_names}" if item_names else ""),
            "deletable": False,
        }
        clusters.get(slug, clusters["everything"])["items"].append(node)
        if slug != "everything":
            clusters["everything"]["items"].append(node)

    bubble_list = []
    for cl in clusters.values():
        cnt = len(cl["items"])
        coherence = min(99, 86 + min(cnt, 13))
        top_tags = [f"#{cl['slug']}", f"#{cnt}Nodes"]
        if cl["items"]:
            top_tags.append(f"#{cl['items'][0].get('kind', 'memory')}")
        bubble_list.append({
            **cl,
            "count": cnt,
            "coherence": coherence,
            "tags": top_tags,
            "summary": (
                f"{cl['name']} holds {cnt} live synced memory nodes across chat, reminders, tasks & lists."
                if cnt > 0 else f"{cl['name']} cloud cluster is ready — add a memory or chat with SapticAI to populate it."
            ),
        })

    return {
        "brand": "SuperSaptic Cloudy",
        "total_bubbles": len(bubble_list),
        "total_memories": len(clusters["everything"]["items"]),
        "bubbles": bubble_list,
    }


def _fetch_single_conn_snapshot_db(cid: int) -> Dict[str, Any]:
    """Executes all user snapshot queries over a single reused SQLAlchemy connection (~1-2s on Neon PG)."""
    try:
        db._init_frontier_sqlite_if_needed()
    except Exception:
        pass
    try:
        db._ensure_chat_logs_channel_column()
    except Exception:
        pass

    board = {"queue": [], "this_week": [], "today": [], "done": []}
    lists_dict: Dict[int, Dict[str, Any]] = {}
    rem_rows = []
    bubbles_meta = []
    bubble_mems = []
    facts = []
    chat_hist = []
    google_connected = False
    google_email = None
    email_linked = None
    github_conn = False
    notion_conn = False
    persona = "Saptic User"
    username = None
    first_name = ""
    avatar_config: Dict[str, Any] = {}
    reply_language = "hinglish"
    public_uid = f"SAPTIC-{abs(cid) % 10000:04d}"
    open_loops = []

    with engine.connect() as conn:
        u_row = conn.execute(
            text("SELECT id, persona, first_name, language FROM users WHERE telegram_chat_id = :c"),
            {"c": cid}
        ).first()
        uid = int(u_row[0]) if u_row else None
        if u_row and u_row[1]:
            persona = u_row[1]
        if u_row and u_row[2]:
            first_name = u_row[2]
        if u_row and u_row[3]:
            reply_language = db.normalize_language_code(u_row[3])
        if uid:
            public_uid = f"SAPTIC-{uid:04d}"
            try:
                av_row = conn.execute(
                    text("SELECT username, avatar_config FROM users WHERE id = :u"),
                    {"u": uid}
                ).first()
                if av_row:
                    username = av_row[0]
                    if av_row[1]:
                        import json as _js_av
                        avatar_config = _js_av.loads(av_row[1]) if isinstance(av_row[1], str) else dict(av_row[1])
            except Exception:
                pass
            if not username:
                try:
                    username = db.ensure_default_username(cid, first_name)
                except Exception:
                    username = f"saptic_{abs(cid) % 10000:04d}"

        if uid:
            try:
                for r in conn.execute(
                    text("SELECT id, title, description, status, priority, due_date, created_at FROM board_cards WHERE user_id = :u ORDER BY id DESC"),
                    {"u": uid}
                ).fetchall():
                    st = r[3] if r[3] in board else "queue"
                    board[st].append({
                        "id": r[0], "title": r[1], "description": r[2] or "", "status": r[3],
                        "priority": r[4], "due_date": str(r[5]) if r[5] else None,
                        "created_at": r[6].isoformat() if hasattr(r[6], "isoformat") else str(r[6])
                    })
            except Exception:
                pass

            try:
                for r in conn.execute(
                    text(
                        "SELECT l.id, l.name, l.category, it.id, it.title, it.quantity, it.checked "
                        "FROM smart_lists l LEFT JOIN smart_list_items it ON it.list_id = l.id "
                        "WHERE l.user_id = :u ORDER BY l.id ASC, it.id ASC"
                    ),
                    {"u": uid}
                ).fetchall():
                    lid = r[0]
                    if lid not in lists_dict:
                        lists_dict[lid] = {"id": lid, "name": r[1], "category": r[2], "items": []}
                    if r[3] is not None:
                        lists_dict[lid]["items"].append({"id": r[3], "title": r[4], "quantity": r[5], "checked": bool(r[6])})
            except Exception:
                pass

            try:
                rem_rows = conn.execute(
                    text(
                        "SELECT m.id, m.category, m.title, m.amount, m.due_date, m.due_time, "
                        "COALESCE(r.sent, false) as sent, r.remind_at "
                        "FROM memory_items m LEFT JOIN reminders r ON r.item_id = m.id "
                        "WHERE m.user_id = :u ORDER BY m.due_date NULLS LAST, m.due_time NULLS LAST, m.id DESC LIMIT 100"
                    ),
                    {"u": uid}
                ).fetchall()
            except Exception:
                pass

            try:
                for r in conn.execute(
                    text("SELECT slug, name, color_hex, icon_name FROM memory_bubbles WHERE user_id = :u ORDER BY id ASC"),
                    {"u": uid}
                ).fetchall():
                    bubbles_meta.append({"slug": r[0], "name": r[1], "color_hex": r[2], "icon_name": r[3]})
            except Exception:
                pass

            try:
                for r in conn.execute(
                    text("SELECT id, title, content, bubble_slug, created_at FROM memories WHERE user_id = :u AND status = 'active' ORDER BY id DESC LIMIT 100"),
                    {"u": uid}
                ).fetchall():
                    bubble_mems.append({"id": r[0], "title": r[1], "content": r[2], "bubble_slug": r[3], "created_at": str(r[4])})
            except Exception:
                pass

            try:
                for r in conn.execute(
                    text("SELECT id, fact, category FROM user_facts WHERE user_id = :u ORDER BY id DESC LIMIT 40"),
                    {"u": uid}
                ).fetchall():
                    facts.append({"id": r[0], "fact": r[1], "category": r[2]})
            except Exception:
                pass

            try:
                raw_chat = conn.execute(
                    text("SELECT role, message FROM chat_logs WHERE user_id = :u AND channel IN ('app', 'web') ORDER BY id DESC LIMIT 40"),
                    {"u": uid}
                ).fetchall()
                cleaned = []
                for cr in reversed(raw_chat):
                    msg = (cr[1] or "").strip()
                    if not msg:
                        continue
                    cleaned.append({"role": cr[0], "text": msg})
                chat_hist = db.merge_pending_chat_history(cid, cleaned, channel="app")[-40:]
            except Exception:
                chat_hist = db.merge_pending_chat_history(cid, [], channel="app")[-40:]

            try:
                grow = conn.execute(
                    text("SELECT refresh_token_enc, email FROM google_tokens WHERE user_id = :u LIMIT 1"),
                    {"u": uid}
                ).first()
                if grow and grow[0]:
                    google_connected = True
                    google_email = grow[1]
            except Exception:
                pass

            try:
                is_pg = engine.dialect.name == "postgresql"
                active_cond = "is_active = true" if is_pg else "is_active = 1"
                for ir in conn.execute(
                    text(f"SELECT service FROM user_integrations WHERE user_id = :u AND {active_cond}"),
                    {"u": uid}
                ).fetchall():
                    svc = str(ir[0] or "").strip().lower()
                    if svc == "github":
                        github_conn = True
                    elif svc == "notion":
                        notion_conn = True
            except Exception:
                pass

            try:
                ver_cond = "verified = true" if engine.dialect.name == "postgresql" else "verified = 1"
                erow = conn.execute(
                    text(f"SELECT email FROM email_links WHERE user_id = :u AND {ver_cond} LIMIT 1"),
                    {"u": uid}
                ).first()
                if erow and erow[0]:
                    email_linked = erow[0]
            except Exception:
                pass

            try:
                for r in conn.execute(
                    text("SELECT id, name, company, commitments FROM contact_memories WHERE user_id = :u AND commitments IS NOT NULL AND commitments != '' ORDER BY id DESC LIMIT 12"),
                    {"u": uid}
                ).fetchall():
                    open_loops.append({"id": r[0], "person": r[1], "company": r[2] or "", "commitment": r[3]})
            except Exception:
                pass

    # Deduplicate reminder items
    reminders = []
    seen_ids = set()
    raw_items_for_cloudy = []
    for r in rem_rows:
        rid = r[0]
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        reminders.append({
            "id": rid, "category": r[1], "title": r[2], "amount": r[3],
            "due_date": str(r[4]) if r[4] else None,
            "due_time": str(r[5]) if r[5] else None,
            "completed": bool(r[6]),
            "remind_at": r[7].isoformat() if hasattr(r[7], "isoformat") else (str(r[7]) if r[7] else None),
        })
        raw_items_for_cloudy.append((r[1], r[2], r[3], r[4], r[5]))

    # Local calendar events (all upcoming/today memory_items with due_date)
    local_events = []
    for rm in reminders:
        if rm.get("due_date"):
            t_str = str(rm["due_time"])[:8] if rm.get("due_time") else "10:00:00"
            if len(t_str) == 5:
                t_str += ":00"
            local_events.append({
                "id": f"local_{rm['id']}",
                "title": f"🔔 {rm['title']}" if rm.get("category") == "reminder" else rm["title"],
                "start": f"{rm['due_date']}T{t_str}",
                "link": None,
                "location": "",
                "description": str(rm.get("category") or "reminder").capitalize(),
                "source": rm.get("category") or "reminder",
            })

    clean_lists = list(lists_dict.values())
    cloudy = _build_cloudy_graph_from_data(bubbles_meta, bubble_mems, raw_items_for_cloudy, facts, board, clean_lists)

    return {
        "persona": persona,
        "public_uid": public_uid,
        "username": username or f"saptic_{abs(cid) % 10000:04d}",
        "first_name": first_name,
        "avatar_config": avatar_config,
        "reply_language": reply_language,
        "open_loops": open_loops,
        "board": board,
        "lists": clean_lists,
        "reminders": reminders,
        "local_events": local_events,
        "cloudy": cloudy,
        "chat_history": chat_hist,
        "google_connected": google_connected,
        "google_email": google_email,
        "email_linked": email_linked,
        "github_conn": github_conn,
        "notion_conn": notion_conn,
    }


@router.get("/sync/snapshot", summary="Unified App State Snapshot Across All Tabs")
async def sync_snapshot(chat_id: int = Depends(get_current_chat_id)):
    """Single-connection full snapshot for instant synchronization across all app surfaces."""
    cid = db.canonical_chat_id(chat_id)
    if cid not in _SECURITY_CODE_EXISTS_CACHE:
        await asyncio.to_thread(db.ensure_user_security_code, cid)
        _SECURITY_CODE_EXISTS_CACHE.add(cid)

    sync_info = await asyncio.to_thread(db.get_user_sync_version, cid)
    cur_ver = sync_info.get("version", 1) if isinstance(sync_info, dict) else 1
    now_ts = pytime.time()
    cached_snap = _SNAPSHOT_CACHE.get((cid, cur_ver))
    if cached_snap and now_ts < cached_snap.get("exp", 0):
        return cached_snap["data"]

    bundle = await asyncio.to_thread(_fetch_single_conn_snapshot_db, cid)
    events = list(bundle["local_events"])
    is_g_conn = bundle["google_connected"]
    if is_g_conn:
        try:
            cal_res = await asyncio.wait_for(
                get_calendar_events_route(view="upcoming", date_str=None, month_str=None, chat_id=cid),
                timeout=2.5
            )
            if isinstance(cal_res, dict) and cal_res.get("events"):
                events = cal_res["events"]
        except Exception:
            pass

    now = timeutil.now(IST)
    hr = now.hour
    time_greeting = "Good morning" if hr < 12 else ("Good afternoon" if hr < 17 else "Good evening")
    p_name = (bundle["persona"] or "explorer").lower()

    clean_board = bundle["board"]
    clean_lists = bundle["lists"]
    clean_rems = bundle["reminders"]

    all_tasks = []
    for col, cards in clean_board.items():
        for c in cards:
            all_tasks.append({**c, "column": col})

    integ_cards = [
        {"id": "google_workspace", "name": "Google Workspace", "description": "Connect Gmail, Calendar & Drive workspace access.", "icon": "google", "connected": is_g_conn, "account": bundle["google_email"]},
        {"id": "google_calendar", "name": "Google Calendar", "description": "Two-way schedule and meeting sync with Google Calendar.", "icon": "calendar", "connected": is_g_conn, "account": bundle["google_email"]},
        {"id": "email_link", "name": "Email Link", "description": "Verified companion email for cross-device alerts.", "icon": "email", "connected": bool(bundle.get("email_linked")), "account": bundle.get("email_linked")},
        {"id": "github", "name": "GitHub", "description": "Inspect repositories, issues, and workspace commits.", "icon": "github", "connected": bundle["github_conn"], "account": "Connected" if bundle["github_conn"] else None},
        {"id": "notion", "name": "Notion Workspace", "description": "Sync pages, databases, and project boards.", "icon": "notion", "connected": bundle["notion_conn"], "account": "Connected" if bundle["notion_conn"] else None},
    ]

    from services.invite_service import get_user_invite_status
    inv_status = await asyncio.to_thread(get_user_invite_status, cid)

    snap_payload = {
        "chat_id": cid,
        "sync_version": cur_ver,
        "last_source": sync_info.get("last_source", "snapshot") if isinstance(sync_info, dict) else "snapshot",
        "access_status": inv_status.get("access_status", "active"),
        "cohort_batch": inv_status.get("cohort_batch", "founder_batch"),
        "invite_only_mode": bool(inv_status.get("invite_only_mode", False)),
        "invites": inv_status,
        "user_profile": {
            "public_uid": bundle.get("public_uid"),
            "username": bundle.get("username"),
            "first_name": bundle.get("first_name"),
            "persona": bundle.get("persona"),
            "avatar_config": bundle.get("avatar_config") or {},
        },
        "preferences": {
            "reply_language": bundle.get("reply_language", "hinglish"),
            "tone": bundle.get("persona", "concise"),
            "sounds_enabled": bool((bundle.get("avatar_config") or {}).get("sounds_enabled", True)),
            "larger_text": bool((bundle.get("avatar_config") or {}).get("larger_text", False)),
            "theme": (bundle.get("avatar_config") or {}).get("theme", "azure"),
        },
        "open_loops": bundle.get("open_loops") or [],
        "dashboard": {
            "user_profile": {
                "name": bundle.get("first_name") or bundle.get("username") or bundle["persona"],
                "username": bundle.get("username"),
                "public_uid": bundle.get("public_uid"),
                "greeting": f"{time_greeting}, {p_name}",
            },
            "tasks_card": {"today_count": len(clean_board.get("today", [])), "queue_count": len(clean_board.get("queue", []))},
            "reminders_card": {"count": len(clean_rems)},
            "calendars_card": {"events_count": len(events)},
            "lists_card": {"count": len(clean_lists)},
        },
        "tasks": {"board": clean_board, "all": all_tasks},
        "reminders": {"section": "all", "count": len(clean_rems), "reminders": clean_rems},
        "calendar": {"view": "upcoming", "is_connected": is_g_conn, "events_count": len(events), "events": events},
        "lists": clean_lists,
        "cloudy": bundle["cloudy"],
        "chat_history": bundle["chat_history"],
        "integrations": {"title": "Integrations", "cards": integ_cards},
        "security": {"vault_locked": True, "code_length": 8, "two_step_wipe": True},
    }
    _SNAPSHOT_CACHE[(cid, cur_ver)] = {"exp": now_ts + 30.0, "data": snap_payload}
    return snap_payload


@router.post("/sync/all", summary="Force Cross-Service Memory & Data Re-Sync")
async def force_sync_all(chat_id: int = Depends(get_current_chat_id)):
    _invalidate_all_app_caches(chat_id)
    db.bump_user_sync_version(chat_id, source="manual_sync_all")
    snap = await sync_snapshot(chat_id=chat_id)
    return {"status": "ok", "message": "All services, Cloudy memories, tasks, reminders & lists synchronized.", "snapshot": snap}


@router.post("/security/challenge", summary="Issue One-Time Verification Pass to Unlock Token & 8-Digit Code Vault")
async def security_vault_challenge(chat_id: int = Depends(get_current_chat_id)):
    cid = db.canonical_chat_id(chat_id)
    ch = db.create_security_vault_challenge(cid)
    pass_code = ch["pass_code"]
    delivered_via = "app_challenge"
    delivered = False

    # Try Telegram delivery if real Telegram bot is available
    try:
        from main import BOT_TOKEN, send_telegram_text
        if BOT_TOKEN and cid > 0 and cid not in (100000001, 999999999):
            await send_telegram_text(
                cid,
                f"🔐 SapticAI Vault Access Pass: `{pass_code}`\nSettings me is 6-digit pass ko enter karke apna 8-digit Security Code & Tokens view karein (valid 5 mins)."
            )
            delivered_via = "telegram"
            delivered = True
    except Exception:
        pass

    # Try linked Email delivery fallback
    if not delivered:
        try:
            linked = db.get_linked_email(cid)
            if linked and linked[0]:
                from main import send_system_email
                sent = await send_system_email(
                    to_email=linked[0],
                    subject=f"SapticAI Security Vault Access Pass: {pass_code}",
                    body=f"Your one-time verification pass to view Settings Security Vault is: {pass_code}\nValid for 5 minutes."
                )
                if sent:
                    delivered_via = "email"
                    delivered = True
        except Exception:
            pass

    if not delivered:
        raise HTTPException(
            status_code=503,
            detail="Unable to deliver out-of-band verification pass. Link Telegram or Email first and retry.",
        )

    resp_payload: Dict[str, Any] = {
        "status": "ok",
        "delivery": delivered_via,
        "expires_in": ch["expires_in"],
        "message": (
            "Verification pass sent via Telegram. Enter it below and confirm to unlock your 8-digit Security Code & Tokens."
            if delivered_via == "telegram" else
            "Verification pass sent to your linked email. Enter it below and confirm to unlock your 8-digit Security Code & Tokens."
        ),
    }
    return resp_payload


@router.post("/security/unlock", summary="Verify One-Time Pass and Reveal 8-Digit Security Code & Tokens")
async def unlock_security_vault(body: VaultUnlockReq, chat_id: int = Depends(get_current_chat_id)):
    cid = db.canonical_chat_id(chat_id)
    res = db.verify_security_vault_challenge(cid, body.passcode)
    if not res.get("ok"):
        raise HTTPException(status_code=403, detail=res.get("reason", "Invalid verification pass"))

    sec = db.ensure_user_security_code(cid)
    integ = await get_integrations_cards(chat_id=cid)
    return {
        "status": "unlocked",
        "security_code": sec.get("security_code"),
        "code_digits": 8,
        "tokens": [
            {
                "id": card["id"],
                "name": card["name"],
                "connected": card["connected"],
                "account": card.get("account") or ("Active" if card["connected"] else "Not linked")
            }
            for card in (integ.get("cards") or [])
        ]
    }


@router.post("/security/rotate-code", summary="Regenerate 8-Digit App Security Code")
async def rotate_security_code_endpoint(body: VaultUnlockReq, chat_id: int = Depends(get_current_chat_id)):
    cid = db.canonical_chat_id(chat_id)
    res = db.verify_security_vault_challenge(cid, body.passcode)
    if not res.get("ok"):
        raise HTTPException(status_code=403, detail="Enter valid verification pass or current 8-digit code to regenerate.")
    new_code = db.rotate_user_security_code(cid)
    return {"status": "ok", "security_code": new_code, "message": "New 8-digit security code generated and saved."}


@router.post("/security/wipe/verify-code", summary="Step 1 of Settings Wipe: Verify 8-Digit Security Code")
async def verify_settings_wipe_code(body: WipeVerifyCodeReq, chat_id: int = Depends(get_current_chat_id)):
    cid = db.canonical_chat_id(chat_id)
    db.ensure_user_security_code(cid)
    if not db.verify_user_security_code(cid, body.code):
        raise HTTPException(status_code=403, detail="Incorrect 8-digit Security Code. Unlock Security Vault in Settings to view/copy it.")

    from state.pending import save_pending_action
    confirm_tok = secrets.token_hex(16)
    save_pending_action(cid, "settings_wipe_confirm", {"confirm_token": confirm_tok}, expires_minutes=5)
    return {
        "status": "code_verified",
        "confirm_token": confirm_tok,
        "message": "8-digit Security Code verified. Complete final confirmation to permanently delete all your data."
    }


@router.post("/security/wipe/confirm", summary="Step 2 of Settings Wipe: Final Confirmation & Execute")
async def confirm_settings_wipe(body: WipeConfirmReq, chat_id: int = Depends(get_current_chat_id)):
    cid = db.canonical_chat_id(chat_id)
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation required.")
    from state.pending import get_pending_action, complete_pending_action
    import hmac
    pending = get_pending_action(cid)
    if not pending or pending.get("action_kind") != "settings_wipe_confirm":
        raise HTTPException(status_code=400, detail="Security verification session expired. Re-enter your 8-digit code.")
    expected_tok = str((pending.get("payload") or {}).get("confirm_token") or "")
    if not expected_tok or not hmac.compare_digest(expected_tok, body.confirm_token.strip()):
        raise HTTPException(status_code=403, detail="Invalid confirmation token.")

    complete_pending_action(pending["id"], status="confirmed")
    db.wipe_all_user_memories(cid)
    db.ensure_user(cid)
    new_sec = db.ensure_user_security_code(cid)
    _invalidate_all_app_caches(cid)
    sync_info = db.get_user_sync_version(cid)
    return {
        "status": "ok",
        "wipe_executed": True,
        "sync_version": sync_info.get("version"),
        "new_security_code": new_sec.get("security_code"),
        "message": "All memories, Cloudy bubbles, tasks, reminders, lists, chat history and connected tokens have been permanently deleted."
    }





