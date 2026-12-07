"""
Strict production security regression tests:
- Blocks IDOR & unverified chat_id access when ALLOW_UNVERIFIED_CHAT_ID=false
- Verifies signed sapp_... user session tokens & rejects cross-account chat_id mismatches (403)
- Locks /debug/* routes from unauthenticated public access (404), allows valid Admin Bearer token
- Disables Swagger /docs & /openapi.json by default
- Enforces brute-force rate limit (429) on Admin login
- Enforces ENABLE_ADMIN_PANEL=false lockdown & strict response headers
"""
import pytest
from sqlalchemy import text
from fastapi.testclient import TestClient

from main import app
import db
from core.security import issue_user_token

client = TestClient(app)
USER_A = 881122334
USER_B = 881122335


@pytest.fixture(autouse=True)
def setup_strict_env(monkeypatch):
    monkeypatch.setenv("ALLOW_UNVERIFIED_CHAT_ID", "false")
    monkeypatch.setenv("ENABLE_DEBUG_ROUTES", "false")
    monkeypatch.setenv("ENABLE_ADMIN_PANEL", "true")
    monkeypatch.delenv("ADMIN_ALLOWED_IPS", raising=False)
    monkeypatch.delenv("ADMIN_ID", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    from api.v1.admin import _ensure_admin_tables
    _ensure_admin_tables()
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM admin_accounts"))
        conn.execute(text("DELETE FROM admin_audit_logs"))
    db.ensure_user(USER_A)
    db.ensure_user(USER_B)
    yield


def test_idor_blocked_in_production_mode():
    # Raw query chat_id, header X-Chat-Id, and numeric Bearer token must be rejected
    assert client.get(f"/api/v1/sync/snapshot?chat_id={USER_A}").status_code == 401
    assert client.get("/api/v1/sync/snapshot", headers={"X-Chat-Id": str(USER_A)}).status_code == 401
    assert client.get("/api/v1/sync/snapshot", headers={"Authorization": f"Bearer {USER_A}"}).status_code == 401
    assert client.post("/api/v1/auth/session", json={"chat_id": USER_A}).status_code == 401

    # Tampered token rejected
    assert client.get(
        "/api/v1/sync/snapshot",
        headers={"Authorization": "Bearer sapp_tampered.invalid"},
    ).status_code == 401

    # Valid signed token works ONLY for own account; mismatching ?chat_id returns 403
    tok_a = issue_user_token(USER_A)
    ok = client.get(f"/api/v1/sync/snapshot?chat_id={USER_A}", headers={"Authorization": f"Bearer {tok_a}"})
    assert ok.status_code == 200

    cross_query = client.get(f"/api/v1/sync/snapshot?chat_id={USER_B}", headers={"Authorization": f"Bearer {tok_a}"})
    assert cross_query.status_code == 403

    cross_hdr = client.get("/api/v1/sync/snapshot", headers={"Authorization": f"Bearer {tok_a}", "X-Chat-Id": str(USER_B)})
    assert cross_hdr.status_code == 403

    # Demo sandbox mode creates isolated token ONLY for 100000001
    demo_sess = client.post("/api/v1/auth/session", json={"demo": True})
    assert demo_sess.status_code == 200
    demo_data = demo_sess.json()
    assert demo_data["chat_id"] == 100000001
    assert demo_data["token"].startswith("sapp_")
    # Demo token cannot read USER_A
    assert client.get(
        f"/api/v1/sync/snapshot?chat_id={USER_A}",
        headers={"Authorization": f"Bearer {demo_data['token']}"},
    ).status_code == 403


def test_debug_routes_locked_and_docs_disabled():
    # Public access to debug routes & openapi docs must return 404
    assert client.get("/debug/ping").status_code == 404
    assert client.get("/debug/db-latency").status_code == 404
    assert client.get("/debug/groq_ping").status_code == 404
    assert client.get("/debug/test_turn").status_code == 404
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    # Security headers present on normal responses
    root_res = client.get("/")
    assert root_res.headers.get("permissions-policy")
    assert root_res.headers.get("x-content-type-options") == "nosniff"
    assert root_res.headers.get("x-frame-options") == "SAMEORIGIN"

    # Explicitly configured production origin is allowed
    cors_res = client.options(
        "/api/v1/auth/session",
        headers={
            "Origin": "https://sapticai.shapebytes.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization,Content-Type,X-Chat-Id",
        },
    )
    assert cors_res.status_code == 200
    assert cors_res.headers.get("access-control-allow-origin") == "https://sapticai.shapebytes.com"

    # Untrusted third-party hosting subdomains and deprecated ngrok tunnels MUST be rejected
    for blocked_origin in (
        "https://evil-attacker.github.io",
        "https://evil-attacker.netlify.app",
        "https://evil-attacker.onrender.com",
        "https://tightly-barbell-creamed.ngrok-free.dev",
    ):
        denied_res = client.options(
            "/api/v1/auth/session",
            headers={
                "Origin": blocked_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization,Content-Type",
            },
        )
        assert denied_res.headers.get("access-control-allow-origin") != blocked_origin


def test_admin_login_bruteforce_rate_limit_and_disable_toggle(monkeypatch):
    setup = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "sec_root", "display_name": "Sec Root", "password": "VeryStrongPassword!99"},
    )
    assert setup.status_code == 200
    admin_tok = setup.json()["token"]

    # Admin can access /debug/ping and gets Cache-Control: no-store on admin endpoints
    dbg = client.get("/debug/ping", headers={"Authorization": f"Bearer {admin_tok}"})
    assert dbg.status_code == 200
    ov = client.get("/api/v1/admin/overview", headers={"Authorization": f"Bearer {admin_tok}"})
    assert ov.status_code == 200
    assert ov.headers.get("cache-control") == "no-store"

    # 5 failed logins hit rate limit on the 6th attempt -> 429
    for _ in range(5):
        r = client.post("/api/v1/admin/auth/login", json={"admin_id": "sec_root", "password": "WrongPassword!"})
        assert r.status_code == 401
    r_blocked = client.post("/api/v1/admin/auth/login", json={"admin_id": "sec_root", "password": "VeryStrongPassword!99"})
    assert r_blocked.status_code == 429

    # ENABLE_ADMIN_PANEL=false makes /admin & /api/v1/admin/* return 404
    monkeypatch.setenv("ENABLE_ADMIN_PANEL", "false")
    assert client.get("/admin").status_code == 404
    assert client.get("/api/v1/admin/auth/status").status_code == 404


def test_strict_one_to_one_phone_telegram_isolation(monkeypatch):
    """
    Ensure two different phone numbers can NEVER share or leak the same Telegram account,
    chat history, reminders, or memories.
    """
    from unittest.mock import AsyncMock, patch
    from datetime import datetime
    import main

    monkeypatch.setenv("ALLOW_UNVERIFIED_CHAT_ID", "false")
    monkeypatch.setenv("TELEGRAM_OTP_BOT_TOKEN", "123456:TEST_OTP")
    monkeypatch.setenv("TELEGRAM_OTP_BOT_USERNAME", "TestVerifyBot")

    CHAT_A = 911000111
    CHAT_B = 911000222
    PHONE_A = "+919800011111"
    PHONE_B = "+919800022222"
    db.ensure_user(CHAT_A)
    db.ensure_user(CHAT_B)
    db.give_consent(CHAT_A)
    db.give_consent(CHAT_B)
    db.save_memory(CHAT_A, "reminder", "User A Secret Reminder", amount=0.0, due_date=datetime.now().date(), due_time="18:00:00")

    sent_msgs = []
    async def fake_send_otp(cid, msg, reply_markup=None):
        sent_msgs.append((int(cid), msg, reply_markup))

    with patch("main._send_otp_bot_message", new=fake_send_otp):
        # 1. Start OTP for PHONE_A
        r_start = client.post("/web/verification/start", json={"phone": PHONE_A})
        assert r_start.status_code == 200
        tok_a = r_start.json()["verification_id"]
        otp_a = db.get_web_verification_row(tok_a)["otp_delivery"]

        # Telegram user opens link -> bot asks for native request_contact check
        r_wh = client.post("/telegram/otp-webhook", json={"message": {"chat": {"id": CHAT_A}, "text": f"/start verify_{tok_a}"}})
        assert r_wh.status_code == 200
        assert sent_msgs[-1][2] and sent_msgs[-1][2]["keyboard"][0][0]["request_contact"] is True

        # Mismatched contact (PHONE_B shared for PHONE_A request) -> blocked, no OTP
        r_bad_c = client.post("/telegram/otp-webhook", json={
            "message": {"chat": {"id": CHAT_A}, "contact": {"user_id": CHAT_A, "phone_number": PHONE_B}}
        })
        assert r_bad_c.status_code == 200
        assert "mismatch" in sent_msgs[-1][1].lower()
        assert str(db.get_web_verification_row(tok_a)["otp_delivery"]).startswith("BLOCKED:")

        # 2. Fresh OTP for PHONE_A + matching contact -> delivers OTP & binds PHONE_A <-> CHAT_A
        tok_a2 = client.post("/web/verification/start", json={"phone": PHONE_A}).json()["verification_id"]
        otp_a2 = db.get_web_verification_row(tok_a2)["otp_delivery"]
        client.post("/telegram/otp-webhook", json={"message": {"chat": {"id": CHAT_A}, "text": f"/start verify_{tok_a2}"}})
        client.post("/telegram/otp-webhook", json={
            "message": {"chat": {"id": CHAT_A}, "contact": {"user_id": CHAT_A, "phone_number": PHONE_A}}
        })
        assert otp_a2 in sent_msgs[-1][1]

        ver_a = client.post("/web/verification/verify", json={"verification_id": tok_a2, "otp": otp_a2})
        assert ver_a.status_code == 200
        sess_a = client.post("/api/v1/auth/session", json={"verification_id": tok_a2}).json()
        assert sess_a["chat_id"] == CHAT_A

        # 3. Same Telegram CHAT_A attempts login for PHONE_B -> must be BLOCKED (no leak!)
        tok_leak = client.post("/web/verification/start", json={"phone": PHONE_B}).json()["verification_id"]
        client.post("/telegram/otp-webhook", json={"message": {"chat": {"id": CHAT_A}, "text": f"/start verify_{tok_leak}"}})
        assert "mismatch" in sent_msgs[-1][1].lower()
        assert str(db.get_web_verification_row(tok_leak)["otp_delivery"]).startswith("BLOCKED:")

        # 4. Separate Telegram CHAT_B verifies with PHONE_B -> gets completely isolated empty workspace
        tok_b = client.post("/web/verification/start", json={"phone": PHONE_B}).json()["verification_id"]
        otp_b = db.get_web_verification_row(tok_b)["otp_delivery"]
        client.post("/telegram/otp-webhook", json={"message": {"chat": {"id": CHAT_B}, "text": f"/start verify_{tok_b}"}})
        client.post("/telegram/otp-webhook", json={
            "message": {"chat": {"id": CHAT_B}, "contact": {"user_id": CHAT_B, "phone_number": PHONE_B}}
        })
        assert otp_b in sent_msgs[-1][1]
        assert client.post("/web/verification/verify", json={"verification_id": tok_b, "otp": otp_b}).status_code == 200

        sess_b = client.post("/api/v1/auth/session", json={"verification_id": tok_b}).json()
        assert sess_b["chat_id"] == CHAT_B
        snap_b = client.get("/api/v1/sync/snapshot", headers={"Authorization": f"Bearer {sess_b['token']}"}).json()
        assert all("User A Secret Reminder" not in (r.get("title") or "") for r in snap_b["reminders"]["reminders"])

        # 5. Live /web/verification/status reports blocked reason on mismatch
        st_blk = client.get(f"/web/verification/status?verification_id={tok_leak}").json()
        assert st_blk["status"] == "blocked"
        assert "linked to" in st_blk["message"].lower()

        # 6. Cross-device instant logout revokes ALL existing sapp_ tokens immediately
        tok_a_device2 = client.post("/api/v1/auth/session", json={"verification_id": tok_a2}).json()["token"]
        assert client.get("/api/v1/sync/pulse", headers={"Authorization": f"Bearer {tok_a_device2}"}).status_code == 200
        assert client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {sess_a['token']}"}).status_code == 200
        assert client.get("/api/v1/sync/pulse", headers={"Authorization": f"Bearer {tok_a_device2}"}).status_code == 401
        assert client.get("/api/v1/sync/snapshot", headers={"Authorization": f"Bearer {sess_a['token']}"}).status_code == 401

        # 7. Unlink phone allows authenticated user to intentionally switch Telegram account
        tok_b_fresh = client.post("/api/v1/auth/session", json={"verification_id": tok_b}).json()["token"]
        assert client.post("/api/v1/user/unlink-phone", headers={"Authorization": f"Bearer {tok_b_fresh}"}).status_code == 200
        assert db.get_user_phone_by_chat_id(CHAT_B) is None

