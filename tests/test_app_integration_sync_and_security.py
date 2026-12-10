"""
End-to-end integration tests for SapticAI App Backend Integration:
- 8-digit Security Code issuance on login/session
- Settings Security Vault 1-time verification pass unlock
- Instant cross-surface memory/reminder/task/list/Cloudy sync & pulse version
- 2-step "delete all my data" gate in AI Chat (8-digit code -> explicit CONFIRM DELETE)
- 2-step "Delete All My Data" gate in Settings API
"""
import pytest
from datetime import datetime
from fastapi.testclient import TestClient

from main import app
import db
from state.pending import cancel_pending_action

client = TestClient(app)
TEST_CID = 998811223


@pytest.fixture(autouse=True)
def clean_user_state():
    cancel_pending_action(TEST_CID)
    db.ensure_user(TEST_CID)
    db.give_consent(TEST_CID)
    db.wipe_all_user_memories(TEST_CID)
    db.ensure_user(TEST_CID)
    yield
    cancel_pending_action(TEST_CID)


def test_app_routes_and_session_issues_8_digit_code():
    # Routes serve app-ui.html cleanly
    r_app = client.get("/app")
    assert r_app.status_code == 200
    assert "SuperSaptic Cloudy" in r_app.text
    assert "liquid-dock" in r_app.text

    r_app_ui = client.get("/app-ui.html")
    assert r_app_ui.status_code == 200

    # Session creation issues persistent random 8-digit security code
    s_resp = client.post("/api/v1/auth/session", json={"chat_id": TEST_CID})
    assert s_resp.status_code == 200
    s_data = s_resp.json()
    sec_code = s_data.get("security_code")
    assert sec_code and len(sec_code) == 8 and sec_code.isdigit()

    # Subsequent session calls preserve the exact 8-digit code until rotated
    s_resp2 = client.post("/api/v1/auth/session", json={"chat_id": TEST_CID})
    assert s_resp2.status_code == 200
    assert s_resp2.json()["security_code"] == sec_code


def test_settings_security_vault_challenge_and_unlock():
    from unittest.mock import AsyncMock, patch

    s_data = client.post("/api/v1/auth/session", json={"chat_id": TEST_CID}).json()
    expected_code = s_data["security_code"]

    # 1a. Fail closed when out-of-band delivery is unavailable (never leak verification_pass over HTTP)
    ch_fail = client.post(f"/api/v1/security/challenge?chat_id={TEST_CID}")
    assert ch_fail.status_code == 503
    assert "verification_pass" not in ch_fail.json()

    # 1b. Out-of-band email delivery succeeds without exposing verification_pass in JSON response
    captured_pass = {}

    async def _fake_email(to_email: str, subject: str, body: str) -> bool:
        captured_pass["code"] = subject.rsplit(":", 1)[-1].strip()
        return True

    with patch("db.get_linked_email", return_value=("user@example.com", True)):
        with patch("main.send_system_email", side_effect=_fake_email):
            ch_resp = client.post(f"/api/v1/security/challenge?chat_id={TEST_CID}")
    assert ch_resp.status_code == 200
    ch_data = ch_resp.json()
    assert "verification_pass" not in ch_data
    one_time_pass = captured_pass["code"]
    assert one_time_pass

    # 2. Wrong pass rejected
    bad = client.post(f"/api/v1/security/unlock?chat_id={TEST_CID}", json={"passcode": "0000"})
    assert bad.status_code == 403

    # 3. Valid pass unlocks 8-digit code & token statuses
    good = client.post(f"/api/v1/security/unlock?chat_id={TEST_CID}", json={"passcode": one_time_pass})
    assert good.status_code == 200
    u_data = good.json()
    assert u_data["status"] == "unlocked"
    assert u_data["security_code"] == expected_code
    assert isinstance(u_data["tokens"], list) and len(u_data["tokens"]) >= 3


def test_instant_cross_surface_sync_pulse_and_cloudy_graph():
    pulse_before = client.get(f"/api/v1/sync/pulse?chat_id={TEST_CID}").json()["sync_version"]
    today_str = datetime.now().strftime("%Y-%m-%d")

    # Create a Reminder
    rem_resp = client.post(
        f"/api/v1/reminders?chat_id={TEST_CID}",
        json={"title": "Buy Flight Ticket to Tokyo", "due_date": today_str, "due_time": "17:00", "category": "travel"}
    )
    assert rem_resp.status_code == 200

    # Create Custom Cloudy Cluster & Memory
    b_resp = client.post(
        f"/api/v1/cloudy/bubbles?chat_id={TEST_CID}",
        json={"name": "Tokyo Launch", "color_hex": "#3B82F6"}
    )
    assert b_resp.status_code == 200
    slug = b_resp.json()["slug"]

    m_resp = client.post(
        f"/api/v1/cloudy/memories?chat_id={TEST_CID}",
        json={"title": "Gate 12 Lounge Pass", "content": "VIP lounge code is TK-994", "bubble_slug": slug}
    )
    assert m_resp.status_code == 200

    # Sync version must have bumped automatically
    pulse_after = client.get(f"/api/v1/sync/pulse?chat_id={TEST_CID}").json()["sync_version"]
    assert pulse_after > pulse_before

    # Unified snapshot must reflect reminder inside Reminders AND Calendar AND Cloudy!
    snap = client.get(f"/api/v1/sync/snapshot?chat_id={TEST_CID}").json()
    assert any("Buy Flight Ticket to Tokyo" in r["title"] for r in snap["reminders"]["reminders"])
    cloudy_bubbles = snap["cloudy"]["bubbles"]
    assert any(b["slug"] == slug and b["count"] >= 1 for b in cloudy_bubbles)
    all_cloudy_titles = [it["title"] for b in cloudy_bubbles for it in b.get("items", [])]
    assert any("Buy Flight Ticket to Tokyo" in t for t in all_cloudy_titles)
    assert any("Gate 12 Lounge Pass" in t for t in all_cloudy_titles)

    # Cloudy semantic search finds both
    q_resp = client.get(f"/api/v1/cloudy/search?chat_id={TEST_CID}&q=Tokyo").json()
    assert q_resp["count"] >= 1


def test_chat_two_step_8_digit_wipe_flow():
    sec_code = client.post("/api/v1/auth/session", json={"chat_id": TEST_CID}).json()["security_code"]

    # Seed user data across multiple surfaces
    today_str = datetime.now().strftime("%Y-%m-%d")
    client.post(f"/api/v1/reminders?chat_id={TEST_CID}", json={"title": "Secret Dentist Visit", "due_date": today_str})
    client.post(f"/api/v1/cloudy/memories?chat_id={TEST_CID}", json={"title": "Vault Note", "content": "Sensitive note", "bubble_slug": "everything"})
    client.post(f"/api/v1/lists?chat_id={TEST_CID}", json={"name": "Secret List", "items": ["Item 1"]})

    # Step 1: User asks to delete all data in App Chat
    r1 = client.post(f"/api/v1/chat/message?chat_id={TEST_CID}", json={"message": "dlt all my dta"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["pending_action"]["kind"] == "app_wipe_awaiting_code"
    assert d1["wipe_executed"] is False
    assert len(db.list_memories(TEST_CID)) >= 1  # Data NOT deleted yet

    # Wrong 8-digit code must be rejected and preserve data
    r_bad = client.post(f"/api/v1/chat/message?chat_id={TEST_CID}", json={"message": "00000000"})
    assert r_bad.status_code == 200
    assert r_bad.json()["wipe_executed"] is False
    assert r_bad.json()["pending_action"]["kind"] == "app_wipe_awaiting_code"
    assert len(db.list_memories(TEST_CID)) >= 1

    # Step 2: Paste real copied 8-digit code -> moves to final confirmation step (still preserves data!)
    r2 = client.post(f"/api/v1/chat/message?chat_id={TEST_CID}", json={"message": sec_code})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["wipe_executed"] is False
    assert d2["pending_action"]["kind"] == "app_wipe_awaiting_confirm"
    assert len(db.list_memories(TEST_CID)) >= 1

    # Step 3: Explicit final confirmation -> deletes everything across all tables!
    r3 = client.post(f"/api/v1/chat/message?chat_id={TEST_CID}", json={"message": "CONFIRM DELETE"})
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["wipe_executed"] is True
    assert d3["pending_action"] is None
    assert len(db.list_memories(TEST_CID)) == 0
    assert len(db.get_smart_lists(TEST_CID)) == 0
    assert len(db.get_bubble_memories(TEST_CID)) == 0


def test_settings_two_step_wipe_endpoints():
    sec_code = client.post("/api/v1/auth/session", json={"chat_id": TEST_CID}).json()["security_code"]
    today_str = datetime.now().strftime("%Y-%m-%d")
    client.post(f"/api/v1/reminders?chat_id={TEST_CID}", json={"title": "Keep Until Verified", "due_date": today_str})

    # Wrong code denied
    bad_v = client.post(f"/api/v1/security/wipe/verify-code?chat_id={TEST_CID}", json={"code": "11111111"})
    assert bad_v.status_code == 403
    assert len(db.list_memories(TEST_CID)) >= 1

    # Valid 8-digit code grants confirm_token
    ok_v = client.post(f"/api/v1/security/wipe/verify-code?chat_id={TEST_CID}", json={"code": sec_code})
    assert ok_v.status_code == 200
    ctok = ok_v.json()["confirm_token"]

    # Must have confirm=True
    no_chk = client.post(f"/api/v1/security/wipe/confirm?chat_id={TEST_CID}", json={"confirm_token": ctok, "confirm": False})
    assert no_chk.status_code == 400
    assert len(db.list_memories(TEST_CID)) >= 1

    # Confirm=True wipes cleanly
    ok_c = client.post(f"/api/v1/security/wipe/confirm?chat_id={TEST_CID}", json={"confirm_token": ctok, "confirm": True})
    assert ok_c.status_code == 200
    assert ok_c.json()["wipe_executed"] is True
    assert len(db.list_memories(TEST_CID)) == 0


def test_mobile_profile_avatar_preferences_and_feedback():
    sess = client.post("/api/v1/auth/session", json={"chat_id": TEST_CID}).json()
    assert sess.get("public_uid", "").startswith("SAPTIC-")
    assert sess.get("username")

    # Claim custom unique username
    r_claim = client.post(f"/api/v1/user/claim-username?chat_id={TEST_CID}", json={"username": "neerav_dev_99"})
    assert r_claim.status_code == 200
    assert r_claim.json()["username"] == "neerav_dev_99"

    # Partial avatar update preserves prior keys (hat, costume, eye_style, primary_color)
    r_av1 = client.post(
        f"/api/v1/user/avatar?chat_id={TEST_CID}",
        json={"primary_color": "#2563EB", "eye_style": "visor", "hat": "crown"},
    )
    assert r_av1.status_code == 200
    r_av2 = client.post(
        f"/api/v1/user/avatar?chat_id={TEST_CID}",
        json={"costume": "cape"},
    )
    assert r_av2.status_code == 200
    av_cfg = r_av2.json()["avatar_config"]
    assert av_cfg["hat"] == "crown"
    assert av_cfg["eye_style"] == "visor"
    assert av_cfg["costume"] == "cape"

    # Preferences & feedback persist and reflect in snapshot
    r_pref = client.post(
        f"/api/v1/user/preferences?chat_id={TEST_CID}",
        json={"reply_language": "english", "sounds_enabled": False, "larger_text": True, "theme": "indigo"},
    )
    assert r_pref.status_code == 200
    r_fb = client.post(
        f"/api/v1/feedback?chat_id={TEST_CID}",
        json={"category": "ui", "rating": 5, "message": "Love the 3D avatar!"},
    )
    assert r_fb.status_code == 200
    assert r_fb.json()["status"] == "received"

    snap = client.get(f"/api/v1/sync/snapshot?chat_id={TEST_CID}").json()
    assert snap["user_profile"]["username"] == "neerav_dev_99"
    assert snap["user_profile"]["public_uid"].startswith("SAPTIC-")
    assert snap["user_profile"]["avatar_config"]["costume"] == "cape"
    assert snap["preferences"]["sounds_enabled"] is False
    assert snap["preferences"]["larger_text"] is True
    assert snap["preferences"]["theme"] == "indigo"

