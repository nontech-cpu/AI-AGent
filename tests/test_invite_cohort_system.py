"""
Comprehensive tests for SapticAI Selective Batch Waitlist, Engagement Streak & Atomic Invite System:
- Anti-spam streak qualification ('hi'/'ok' spam does not grant invites)
- Progressive streak & engagement tiers (2d -> 5, 4d -> 10, 7d + high score -> 20)
- Monotonic unlocked invites (streak rewards persist even after a break)
- Atomic Compare-And-Swap redemption preventing simultaneous double-booking race conditions
- Self-invite rejection, revocation slot recovery, and Waitlist 403 batch gate
- Admin dynamic rule updates (zero hardcoding), batch approval, bonus invites & freeze
"""
import concurrent.futures
from datetime import datetime, timedelta
import pytest
from sqlalchemy import text
from fastapi.testclient import TestClient

from main import app
import db
from timing import IST
import core.timeutil as timeutil
from core.security import issue_user_token
from services import invite_service

client = TestClient(app)


@pytest.fixture(autouse=True)
def clean_invite_tables(monkeypatch):
    monkeypatch.setenv("ALLOW_UNVERIFIED_CHAT_ID", "false")
    monkeypatch.setenv("INVITE_ONLY_MODE", "true")
    monkeypatch.delenv("ADMIN_ID", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    invite_service._ensure_invite_tables()
    from api.v1.admin import _ensure_admin_tables
    _ensure_admin_tables()

    with db.engine.begin() as conn:
        for tbl in ("invite_codes", "user_engagement_stats", "invite_tier_rules", "invite_system_config", "admin_accounts", "admin_audit_logs"):
            conn.execute(text(f"DELETE FROM {tbl}"))
        conn.execute(text("DELETE FROM users WHERE telegram_chat_id BETWEEN 930000000 AND 930000999"))
    invite_service._INVITE_TABLES_READY = False
    invite_service._ensure_invite_tables()
    yield


def test_anti_spam_streak_and_progressive_tier_unlocks(monkeypatch):
    CID = 930000101
    db.ensure_user(CID)
    # Approve founder/early batch user
    invite_service.admin_user_invite_action(CID, "approve_batch", batch_name="Batch 1")

    base_now = datetime(2026, 12, 1, 14, 0, tzinfo=IST)

    # Day 1: Pure spam ('hi', 'ok', 'lol') -> zero streak progress!
    monkeypatch.setattr(timeutil, "now", lambda tz=IST: base_now)
    for spam in ("hi", "ok", "lol", "k"):
        invite_service.record_user_engagement(CID, user_text=spam, actions_saved=0)
    st0 = invite_service.get_user_invite_status(CID)
    assert st0["streak_days"] == 0
    assert st0["unlocked_invites"] == 0

    # Day 1: Real meaningful engagement (2 real turns) -> Streak = 1
    invite_service.record_user_engagement(CID, user_text="Set a reminder to drink coffee at 5pm", actions_saved=1)
    invite_service.record_user_engagement(CID, user_text="Also add milk and bread to groceries list", actions_saved=1)
    st1 = invite_service.get_user_invite_status(CID)
    assert st1["streak_days"] == 1
    assert st1["unlocked_invites"] == 0

    # Day 2 (2 days continuous) -> unlocks 5 invites!
    monkeypatch.setattr(timeutil, "now", lambda tz=IST: base_now + timedelta(days=1))
    invite_service.record_user_engagement(CID, user_text="Summarize my tasks for today please", actions_saved=0)
    invite_service.record_user_engagement(CID, user_text="Move client sync to 4pm", actions_saved=1)
    st2 = invite_service.get_user_invite_status(CID)
    assert st2["streak_days"] == 2
    assert st2["unlocked_invites"] == 5

    # Days 3 & 4 (4 days continuous) -> unlocks 10 invites!
    for d in (2, 3):
        monkeypatch.setattr(timeutil, "now", lambda tz=IST: base_now + timedelta(days=d))
        invite_service.record_user_engagement(CID, user_text="Check my upcoming reminders", actions_saved=0)
        invite_service.record_user_engagement(CID, user_text="Save flight note for Mumbai trip", actions_saved=1)
    st4 = invite_service.get_user_invite_status(CID)
    assert st4["streak_days"] == 4
    assert st4["unlocked_invites"] == 10

    # Days 5, 6, 7 (7 days continuous + high engagement score >= 25) -> unlocks 20 invites!
    for d in (4, 5, 6):
        monkeypatch.setattr(timeutil, "now", lambda tz=IST: base_now + timedelta(days=d))
        invite_service.record_user_engagement(CID, user_text="Plan my deep work blocks today", actions_saved=1)
        invite_service.record_user_engagement(CID, user_text="Update weekly project summary", actions_saved=1)
    st7 = invite_service.get_user_invite_status(CID)
    assert st7["streak_days"] == 7
    assert st7["engagement_score"] >= 25
    assert st7["unlocked_invites"] == 20

    # Break on Day 9: streak resets to 1, but already-earned 20 invites remain intact!
    monkeypatch.setattr(timeutil, "now", lambda tz=IST: base_now + timedelta(days=9))
    invite_service.record_user_engagement(CID, user_text="Hey Saptic, back after weekend break", actions_saved=1)
    st_after_break = invite_service.get_user_invite_status(CID)
    assert st_after_break["streak_days"] == 1
    assert st_after_break["unlocked_invites"] == 20


def test_atomic_race_condition_redemption_revoke_and_waitlist_gate():
    OWNER = 930000201
    USER_1 = 930000202
    USER_2 = 930000203

    # Owner approved & granted 2 manual invites; USER_1 and USER_2 start waitlisted under INVITE_ONLY_MODE=true
    db.ensure_user(OWNER)
    invite_service.admin_user_invite_action(OWNER, "approve_batch", batch_name="Batch 1")
    invite_service.admin_user_invite_action(OWNER, "grant_bonus_invites", bonus_invites=2)

    db.ensure_user(USER_1)
    db.ensure_user(USER_2)
    tok_owner = issue_user_token(OWNER)
    tok_u1 = issue_user_token(USER_1)
    tok_u2 = issue_user_token(USER_2)

    # Waitlisted user cannot run AI chat until invite redeemed -> 403
    blocked_chat = client.post(
        "/api/v1/chat/message",
        headers={"Authorization": f"Bearer {tok_u1}"},
        json={"message": "hello"},
    )
    assert blocked_chat.status_code == 403

    # Owner generates 2 single-use invite codes
    c1 = client.post("/api/v1/invites/generate", headers={"Authorization": f"Bearer {tok_owner}"})
    assert c1.status_code == 200
    code1 = c1.json()["code"]

    c2 = client.post("/api/v1/invites/generate", headers={"Authorization": f"Bearer {tok_owner}"})
    assert c2.status_code == 200
    code2 = c2.json()["code"]

    # 3rd generation exceeds quota (2/2) -> 400
    c3_fail = client.post("/api/v1/invites/generate", headers={"Authorization": f"Bearer {tok_owner}"})
    assert c3_fail.status_code == 400

    # Owner cannot self-redeem own invite
    self_red = client.post(
        "/api/v1/invites/redeem",
        headers={"Authorization": f"Bearer {tok_owner}"},
        json={"code": code1},
    )
    assert self_red.status_code == 400

    # Concurrent double-redemption race check on code1: ONLY ONE of USER_1 / USER_2 may succeed!
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(invite_service.redeem_invite_code, USER_1, code1)
        f2 = pool.submit(invite_service.redeem_invite_code, USER_2, code1)
        r1 = f1.result()
        r2 = f2.result()
    assert sum(1 for ok, _, _ in (r1, r2) if ok) == 1
    assert sum(1 for ok, _, _ in (r1, r2) if not ok) == 1

    # Owner revokes code2 -> restores quota slot to generate a fresh code3
    assert client.post(
        "/api/v1/invites/revoke",
        headers={"Authorization": f"Bearer {tok_owner}"},
        json={"code": code2},
    ).status_code == 200
    c3_ok = client.post("/api/v1/invites/generate", headers={"Authorization": f"Bearer {tok_owner}"})
    assert c3_ok.status_code == 200


def test_admin_dynamic_rules_waitlist_approval_and_freeze():
    WAIT_CID = 930000301
    db.ensure_user(WAIT_CID)
    tok_wait = issue_user_token(WAIT_CID)

    setup = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "cohort_admin", "display_name": "Cohort Admin", "password": "StrongAdminPassword!1"},
    )
    assert setup.status_code == 200
    adm_hdr = {"Authorization": f"Bearer {setup.json()['token']}"}

    # Admin updates dynamic rules (zero hardcoding): e.g. 3 days -> 7 invites
    cfg_upd = client.post(
        "/api/v1/admin/invites/config",
        headers=adm_hdr,
        json={
            "invite_only_mode": True,
            "default_batch_name": "Batch 2",
            "min_daily_turns_for_streak": 2,
            "rules": [
                {"tier_name": "Custom 3-Day", "min_streak_days": 3, "min_engagement_score": 0, "grant_invites": 7, "is_active": True}
            ],
        },
    )
    assert cfg_upd.status_code == 200
    assert cfg_upd.json()["config"]["rules"][0]["grant_invites"] == 7

    # Admin approves waitlisted user -> access_status becomes active
    ov1 = client.get("/api/v1/admin/invites/overview", headers=adm_hdr).json()
    assert any(u["chat_id"] == WAIT_CID for u in ov1["waitlist"])

    app_res = client.post(
        "/api/v1/admin/invites/user-action",
        headers=adm_hdr,
        json={"chat_id": WAIT_CID, "action": "approve_batch", "batch_name": "Batch 2"},
    )
    assert app_res.status_code == 200
    assert invite_service.is_user_batch_active(WAIT_CID)[0] is True

    # Grant +3 bonus invites, then Freeze -> generate blocked while frozen
    client.post(
        "/api/v1/admin/invites/user-action",
        headers=adm_hdr,
        json={"chat_id": WAIT_CID, "action": "grant_bonus_invites", "bonus_invites": 3},
    )
    client.post(
        "/api/v1/admin/invites/user-action",
        headers=adm_hdr,
        json={"chat_id": WAIT_CID, "action": "freeze_invites"},
    )
    gen_frozen = client.post("/api/v1/invites/generate", headers={"Authorization": f"Bearer {tok_wait}"})
    assert gen_frozen.status_code == 400
    assert "paused" in gen_frozen.json()["detail"].lower() or "frozen" in gen_frozen.json()["detail"].lower()
