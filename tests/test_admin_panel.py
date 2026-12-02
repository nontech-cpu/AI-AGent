"""
End-to-end tests for the SapticAI Admin Operations Console & Control Plane (/admin, /api/v1/admin/*).
"""
import pytest
from sqlalchemy import text
from fastapi.testclient import TestClient

from main import app
import db

client = TestClient(app)
SAMPLE_CID = 777112233


@pytest.fixture(autouse=True)
def reset_admin_state(monkeypatch):
    monkeypatch.delenv("ADMIN_ID", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("ENABLE_ADMIN_PANEL", "true")
    monkeypatch.delenv("ADMIN_ALLOWED_IPS", raising=False)
    from api.v1.admin import _ensure_admin_tables
    _ensure_admin_tables()
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM admin_accounts"))
        conn.execute(text("DELETE FROM admin_audit_logs"))
    db.ensure_user(SAMPLE_CID)
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET first_name = 'Tester', username = 'tester_one' WHERE telegram_chat_id = :c"),
            {"c": SAMPLE_CID},
        )
    yield
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM admin_accounts"))
        conn.execute(text("DELETE FROM admin_audit_logs"))


def test_admin_html_routes_served():
    r1 = client.get("/admin")
    assert r1.status_code == 200
    assert "SapticAI Admin Console" in r1.text

    r2 = client.get("/admin.html")
    assert r2.status_code == 200
    assert "/api/v1/admin" in r2.text


def test_admin_setup_login_password_rotation_and_controls():
    # 1. Protected endpoints reject missing auth
    assert client.get("/api/v1/admin/overview").status_code == 401

    # 2. Initial status reports uninitialized
    st = client.get("/api/v1/admin/auth/status")
    assert st.status_code == 200
    assert st.json()["initialized"] is False

    # 3. Setup creates first admin and issues Bearer token
    setup = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "ops_root", "display_name": "Ops Root", "password": "StrongPassword!123"},
    )
    assert setup.status_code == 200
    setup_data = setup.json()
    assert setup_data["token"].startswith("sadm_")
    assert setup_data["admin"]["username"] == "ops_root"

    # 4. Second setup attempt must be blocked (403)
    setup_dup = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "attacker", "display_name": "Evil", "password": "StrongPassword!123"},
    )
    assert setup_dup.status_code == 403

    # 5. Wrong password fails, right password succeeds
    bad_login = client.post(
        "/api/v1/admin/auth/login",
        json={"admin_id": "ops_root", "password": "WrongPassword!"},
    )
    assert bad_login.status_code == 401

    good_login = client.post(
        "/api/v1/admin/auth/login",
        json={"admin_id": "ops_root", "password": "StrongPassword!123"},
    )
    assert good_login.status_code == 200
    token = good_login.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 6. /auth/me & /overview
    assert client.get("/api/v1/admin/auth/me", headers=headers).status_code == 200
    ov = client.get("/api/v1/admin/overview", headers=headers)
    assert ov.status_code == 200
    ov_json = ov.json()
    assert "metrics" in ov_json and ov_json["metrics"]["total_users"] >= 1
    assert "llm" in ov_json and "providers" in ov_json["llm"]

    # 7. Users list & detail
    u_list = client.get("/api/v1/admin/users?q=tester", headers=headers)
    assert u_list.status_code == 200
    assert any(u["chat_id"] == SAMPLE_CID for u in u_list.json()["users"])

    u_det = client.get(f"/api/v1/admin/users/{SAMPLE_CID}", headers=headers)
    assert u_det.status_code == 200
    assert u_det.json()["profile"]["chat_id"] == SAMPLE_CID

    # 8. User admin actions + explicit wipe confirm guard
    assert client.post(
        f"/api/v1/admin/users/{SAMPLE_CID}/action",
        headers=headers,
        json={"action": "grant_consent"},
    ).status_code == 200
    assert client.post(
        f"/api/v1/admin/users/{SAMPLE_CID}/action",
        headers=headers,
        json={"action": "rotate_security_code"},
    ).status_code == 200
    assert client.post(
        f"/api/v1/admin/users/{SAMPLE_CID}/action",
        headers=headers,
        json={"action": "clear_cache"},
    ).status_code == 200
    wipe_no_confirm = client.post(
        f"/api/v1/admin/users/{SAMPLE_CID}/action",
        headers=headers,
        json={"action": "wipe_user_data", "confirm": False},
    )
    assert wipe_no_confirm.status_code == 400
    wipe_ok = client.post(
        f"/api/v1/admin/users/{SAMPLE_CID}/action",
        headers=headers,
        json={"action": "wipe_user_data", "confirm": True},
    )
    assert wipe_ok.status_code == 200

    # 9. Traces, feedback (after submitting 1), audit log, cooldowns & caches
    db.ensure_user(SAMPLE_CID)
    fb_submit = client.post(
        f"/api/v1/feedback?chat_id={SAMPLE_CID}",
        json={"category": "feature", "rating": 5, "message": "Great admin panel!", "platform": "web"},
    )
    assert fb_submit.status_code == 200
    fb_res = client.get("/api/v1/admin/feedback", headers=headers)
    assert fb_res.status_code == 200
    assert fb_res.json()["count"] >= 1

    assert client.get("/api/v1/admin/traces", headers=headers).status_code == 200
    assert client.post("/api/v1/admin/system/clear-cooldowns", headers=headers).status_code == 200
    assert client.post("/api/v1/admin/system/clear-caches", headers=headers).status_code == 200

    audit = client.get("/api/v1/admin/audit", headers=headers)
    assert audit.status_code == 200
    assert audit.json()["count"] >= 4

    # 10. Password rotation verified
    rot = client.post(
        "/api/v1/admin/auth/change-password",
        headers=headers,
        json={"current_password": "StrongPassword!123", "new_password": "RotatedPassword!456"},
    )
    assert rot.status_code == 200
    assert client.post(
        "/api/v1/admin/auth/login",
        json={"admin_id": "ops_root", "password": "StrongPassword!123"},
    ).status_code == 401
    assert client.post(
        "/api/v1/admin/auth/login",
        json={"admin_id": "ops_root", "password": "RotatedPassword!456"},
    ).status_code == 200
