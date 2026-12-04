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
    eng2 = invite_service.record_user_engagement(CID, user_text="Move client sync to 4pm", actions_saved=1)
    assert eng2["newly_unlocked_invites"] == 5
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
    assert sum(1 for ok, _, _ in (r1, r2) if ok) == 1, f"Unexpected race results: r1={r1}, r2={r2}"
    assert sum(1 for ok, _, _ in (r1, r2) if not ok) == 1, f"Unexpected race results: r1={r1}, r2={r2}"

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


@pytest.mark.asyncio
async def test_ai_manage_invites_tool_dynamic_base_url_and_telegram_commands(monkeypatch):
    import main as main_mod
    from agent.tools import execute_tool

    OWNER = 930000401
    FRIEND = 930000402
    db.ensure_user(OWNER)
    db.give_consent(OWNER)
    invite_service.admin_user_invite_action(OWNER, "approve_batch", batch_name="Batch 1")
    invite_service.admin_user_invite_action(OWNER, "grant_bonus_invites", bonus_invites=2)

    db.ensure_user(FRIEND)
    db.give_consent(FRIEND)

    # Dynamic share URL override (zero hardcoding)
    invite_service.update_invite_system_config(app_base_url="https://custom.saptic.ai/app")

    # Natural-language AI tool: generating/getting link MUST NOT drop invites_remaining until someone redeems!
    t_gen = await execute_tool(OWNER, "manage_invites", {"action": "get_link"})
    assert t_gen["status"] == "success"
    code1 = t_gen["code"]
    assert t_gen["share_url"] == f"https://custom.saptic.ai/app?invite={code1}"
    assert t_gen["invites_remaining"] == 2
    assert t_gen["redeemed_referrals"] == 0
    assert t_gen["active_links_count"] == 1

    # Asking again with get_link returns the SAME active link instead of minting duplicates
    t_again = await execute_tool(OWNER, "manage_invites", {"action": "get_link"})
    assert t_again["code"] == code1
    assert t_again["reused_existing_link"] is True
    assert t_again["invites_remaining"] == 2

    # Capture Telegram bot replies
    sent = []
    async def fake_say(cid, msg):
        sent.append((cid, msg))
    monkeypatch.setattr(main_mod, "say", fake_say)

    # Owner types /invite on Telegram -> displays existing share link & streak
    await main_mod.handle_user_text(OWNER, "/invite")
    assert any(code1 in m and "https://custom.saptic.ai/app?invite=" in m for cid, m in sent if cid == OWNER)

    # Friend is waitlisted on Telegram and cannot chat until redeeming
    sent.clear()
    await main_mod.handle_user_text(FRIEND, "hello there")
    assert any("Waitlist" in m and "/redeem" in m for cid, m in sent if cid == FRIEND)

    # Friend redeems via Telegram /redeem -> ONLY NOW does remaining quota drop from 2 to 1!
    sent.clear()
    await main_mod.handle_user_text(FRIEND, f"/redeem {code1}")
    assert any("Welcome to SapticAI" in m for cid, m in sent if cid == FRIEND)
    assert invite_service.is_user_batch_active(FRIEND)[0] is True
    t_after_redeem = await execute_tool(OWNER, "manage_invites", {"action": "status"})
    assert t_after_redeem["invites_remaining"] == 1
    assert t_after_redeem["redeemed_referrals"] == 1

    # Owner generates a fresh link and revokes it -> remaining still 1, link slot restored
    t_gen2 = await execute_tool(OWNER, "manage_invites", {"action": "generate"})
    code2 = t_gen2["code"]
    assert code2 != code1
    assert t_gen2["invites_remaining"] == 1
    sent.clear()
    await main_mod.handle_user_text(OWNER, f"/revoke {code2}")
    assert any("revoked" in m.lower() for cid, m in sent if cid == OWNER)
    t_stat = await execute_tool(OWNER, "manage_invites", {"action": "status"})
    assert t_stat["invites_remaining"] == 1
    assert t_stat["links_can_generate"] == 1


@pytest.mark.asyncio
async def test_veteran_historical_chat_and_task_backfill_unlocks_and_auto_issues_link():
    """
    Existing users who chatted meaningfully across prior days and created tasks BEFORE
    this feature launched must automatically receive credit and unlock invite links immediately!
    """
    from agent.tools import execute_tool

    VETERAN = 930000501
    db.ensure_user(VETERAN)
    invite_service.admin_user_invite_action(VETERAN, "approve_batch", batch_name="founder_batch")
    uid, _, _ = invite_service._resolve_uid_and_access(VETERAN)
    now_ist = timeutil.now(IST)
    day_a = (now_ist - timedelta(days=5)).replace(hour=11, minute=0)
    day_b = (now_ist - timedelta(days=2)).replace(hour=14, minute=0)

    # Seed realistic historical chats (plus spam that must be ignored) + saved reminders across 2 non-consecutive days
    with db.engine.begin() as conn:
        for msg_txt, ts_dt in (
            ("hi", day_a),
            ("ok", day_a),
            ("Set a meeting with Rahul tomorrow at 11am", day_a),
            ("Add milk and coffee to shopping list", day_a),
            ("Schedule dentist appointment at 5pm", day_b),
            ("Remind me to pay electricity bill before Friday", day_b),
        ):
            conn.execute(
                text("INSERT INTO chat_logs (user_id, role, message, channel, created_at) VALUES (:u, 'user', :m, 'telegram', :dt)"),
                {"u": uid, "m": msg_txt, "dt": ts_dt},
            )
        for ttl, ts_dt in (("Meeting with Rahul", day_a), ("Dentist appointment", day_b)):
            conn.execute(
                text("INSERT INTO memory_items (user_id, category, title, status, created_at) VALUES (:u, 'work', :t, 'active', :dt)"),
                {"u": uid, "t": ttl, "dt": ts_dt},
            )

    # Checking status or asking AI tool for an invite link immediately backfills history and unlocks 5 invites!
    st = invite_service.get_user_invite_status(VETERAN)
    assert st["active_qualified_days"] == 2
    assert st["total_actions_saved"] == 2
    assert st["engagement_score"] >= 14
    assert st["unlocked_invites"] == 5
    assert st["invites_remaining"] == 5

    # Natural ask -> immediate ready share link; subsequent auto-issue reuses active link or mints cleanly
    gen_res = await execute_tool(VETERAN, "manage_invites", {"action": "generate"})
    assert gen_res["status"] == "success"
    assert gen_res["code"].startswith("SAPTIC-")
    assert ("?start=invite_" in gen_res["share_url"] or "?invite=" in gen_res["share_url"])

    auto_res = invite_service.maybe_auto_issue_invite_on_unlock(VETERAN)
    assert auto_res is not None
    assert auto_res["code"] == gen_res["code"]


@pytest.mark.asyncio
async def test_telegram_bot_deeplink_start_invite_deducts_only_on_join(monkeypatch):
    import main as main_mod
    from agent.tools import execute_tool

    OWNER = 930000601
    NEW_TG_USER = 930000602  # Brand-new Telegram user (not consented yet)
    db.ensure_user(OWNER)
    invite_service.admin_user_invite_action(OWNER, "approve_batch", batch_name="Batch 1")
    invite_service.admin_user_invite_action(OWNER, "grant_bonus_invites", bonus_invites=3)
    invite_service.update_invite_system_config(app_base_url="https://t.me/PeculiarAIBOT")

    gen = await execute_tool(OWNER, "manage_invites", {"action": "get_link"})
    code = gen["code"]
    assert gen["share_url"] == f"https://t.me/PeculiarAIBOT?start=invite_{code}"
    assert gen["invites_remaining"] == 3  # Still 3 before friend joins

    sent = []
    async def fake_say(cid, msg):
        sent.append((cid, msg))
    monkeypatch.setattr(main_mod, "say", fake_say)

    # New user taps the Telegram link -> Telegram sends `/start invite_SAPTIC-...` before consent
    await main_mod.handle_user_text(NEW_TG_USER, f"/start invite_{code}")
    assert invite_service.is_user_batch_active(NEW_TG_USER)[0] is True
    assert any("Welcome to" in m for cid, m in sent if cid == NEW_TG_USER)

    # ONLY AFTER new Telegram friend joined does owner's remaining quota drop 3 -> 2
    st_owner = invite_service.get_user_invite_status(OWNER)
    assert st_owner["redeemed_referrals"] == 1
    assert st_owner["invites_remaining"] == 2
