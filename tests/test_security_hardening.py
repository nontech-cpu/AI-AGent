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

    # GitHub Pages CORS preflight works
    cors_res = client.options(
        "/api/v1/auth/session",
        headers={
            "Origin": "https://saptic-demo.github.io",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization,Content-Type,X-Chat-Id",
        },
    )
    assert cors_res.status_code == 200
    assert cors_res.headers.get("access-control-allow-origin") == "https://saptic-demo.github.io"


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
