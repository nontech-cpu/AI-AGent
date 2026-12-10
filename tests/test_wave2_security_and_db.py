import hashlib
import hmac
import inspect
import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import db
import main
from admin.audit_log import ensure_admin_audit_table, record_admin_audit
from admin.auth import get_admin_signing_secret
from core.idempotency import claim_execution_slot
from db_migrations.phase5_security_indexes import ensure_phase5_security_and_indexes
from security.rate_limiter import PersistentRateLimiter, get_trusted_client_ip
from security.two_factor import (
    compute_totp_code,
    consume_recovery_backup_code,
    decrypt_totp_secret,
    verify_totp_code,
)
from security.webhook_guard import (
    claim_webhook_event,
    clear_webhook_replay_cache,
    validate_webhook_timestamp_strict,
    verify_otp_webhook_secret,
    verify_whatsapp_signature,
)


client = TestClient(main.app)


@pytest.fixture(autouse=True)
def _clean_wave2_state():
    clear_webhook_replay_cache()
    try:
        with db.engine.begin() as conn:
            conn.execute(text("DELETE FROM admin_accounts"))
            conn.execute(text("DELETE FROM admin_audit_logs"))
            conn.execute(text("DELETE FROM rate_limit_buckets"))
    except Exception:
        pass
    yield
    clear_webhook_replay_cache()


# ---------------------------------------------------------------------------
# 1. Webhook Signatures, Timestamp Freshness & Replay Idempotency
# ---------------------------------------------------------------------------

def test_telegram_webhook_secret_checked_before_rate_limit(monkeypatch):
    """Attacker flooding invalid secrets must get 403 and must NOT exhaust valid webhook bucket."""
    webhook_limiter = main.webhook_limiter

    webhook_limiter.reset()
    fake_headers = {"X-Forwarded-For": "203.0.113.55"}
    for idx in range(15):
        res = client.post(
            "/telegram/webhook",
            json={"update_id": 7000 + idx, "message": {"chat": {"id": 1}, "text": "x"}},
            headers={**fake_headers, "x-telegram-bot-api-secret-token": "bad_secret"},
        )
        assert res.status_code == 403

    # Legitimate request with same IP should still pass immediately (bucket not drained)
    valid_res = client.post(
        "/telegram/webhook",
        json={"update_id": 7999, "message": {"chat": {"id": 111}, "text": ""}},
        headers={**fake_headers, "x-telegram-bot-api-secret-token": main.SECRET},
    )
    assert valid_res.status_code == 200
    webhook_limiter.reset()


def test_telegram_webhook_persistent_replay_survives_memory_wipe():
    """Even after clearing volatile SEEN_UPDATES (simulated restart), DB dedupe drops replays."""
    payload = {
        "update_id": 884422,
        "message": {"chat": {"id": 99112233}, "date": int(time.time()), "text": "ping"},
    }
    headers = {"x-telegram-bot-api-secret-token": main.SECRET}
    with patch("main.handle_user_text", new_callable=AsyncMock) as mock_handle:
        r1 = client.post("/telegram/webhook", json=payload, headers=headers)
        assert r1.status_code == 200
        assert mock_handle.call_count == 1

        # Simulate Render restart wiping in-memory deque & L1 cache
        main.SEEN_UPDATES.clear()
        from security.webhook_guard import _REPLAY_L1_CACHE
        _REPLAY_L1_CACHE.clear()

        r2 = client.post("/telegram/webhook", json=payload, headers=headers)
        assert r2.status_code == 200
        assert mock_handle.call_count == 1


def test_webhook_timestamp_strict_and_otp_secret(monkeypatch):
    now_ts = int(time.time())
    # Missing timestamp is rejected when require_timestamp=True (production rule)
    assert validate_webhook_timestamp_strict({"update_id": 1, "message": {"text": "hi"}}, require_timestamp=True) is False
    # Stale (>300s) and far-future (>30s) timestamps rejected
    assert validate_webhook_timestamp_strict({"message": {"date": now_ts - 450}}, require_timestamp=True) is False
    assert validate_webhook_timestamp_strict({"message": {"date": now_ts + 120}}, require_timestamp=True) is False
    assert validate_webhook_timestamp_strict({"message": {"date": now_ts - 5}}, require_timestamp=True) is True

    # OTP webhook secret verification when configured
    monkeypatch.setenv("TELEGRAM_OTP_WEBHOOK_SECRET", "otp-secret-xyz")
    monkeypatch.setenv("TELEGRAM_OTP_BOT_TOKEN", "123:ABC")
    assert verify_otp_webhook_secret("otp-secret-xyz") is True
    assert verify_otp_webhook_secret("wrong") is False

    bad = client.post("/telegram/otp-webhook", json={"update_id": 12}, headers={"x-telegram-bot-api-secret-token": "wrong"})
    assert bad.status_code == 403
    ok = client.post("/telegram/otp-webhook", json={"update_id": 12, "message": {"chat": {"id": 9}}}, headers={"x-telegram-bot-api-secret-token": "otp-secret-xyz"})
    assert ok.status_code == 200


def test_whatsapp_webhook_hmac_signature_and_dedupe(monkeypatch):
    secret = "wa_super_secret_key"
    monkeypatch.setenv("WHATSAPP_APP_SECRET", secret)
    body_obj = {
        "entry": [{"changes": [{"value": {"messages": [{"id": "wamid.HBgLMQ1"}]}}]}]
    }
    raw = json.dumps(body_obj).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

    assert verify_whatsapp_signature(raw, sig) is True
    assert verify_whatsapp_signature(raw, "sha256=deadbeef") is False

    r_bad = client.post("/whatsapp/webhook", content=raw, headers={"x-hub-signature-256": "sha256=bad"})
    assert r_bad.status_code == 403

    r1 = client.post("/whatsapp/webhook", content=raw, headers={"x-hub-signature-256": sig})
    assert r1.status_code == 200
    assert r1.json().get("deduped") is None

    r2 = client.post("/whatsapp/webhook", content=raw, headers={"x-hub-signature-256": sig})
    assert r2.status_code == 200
    assert r2.json().get("deduped") is True


def test_oauth_jti_single_use_and_external_write_fail_closed():
    import google_auth
    import github_auth
    import notion_auth

    # Google single-use jti
    g_state = google_auth.create_state(1001)
    assert google_auth.verify_state(g_state) == 1001
    with pytest.raises(ValueError):
        google_auth.verify_state(g_state)

    # GitHub single-use jti
    gh_state = github_auth.create_state(1002)
    assert github_auth.verify_state_payload(gh_state, consume=True)["user_id"] == 1002
    with pytest.raises(ValueError):
        github_auth.verify_state_payload(gh_state, consume=True)

    # Notion single-use jti
    no_state = notion_auth.create_state(1003)
    assert notion_auth.verify_state_payload(no_state, consume=True)["user_id"] == 1003
    with pytest.raises(ValueError):
        notion_auth.verify_state_payload(no_state, consume=True)

    # EXTERNAL_WRITE_TOOLS fails closed ("unknown_outcome") when DB lock claim fails
    with patch("db.engine.begin", side_effect=RuntimeError("db unreachable")):
        outcome, payload, _k = claim_execution_slot(
            chat_id=1234,
            tool_name="send_email",
            arguments={"to": "a@example.com", "subject": "hi"},
        )
        assert outcome == "unknown_outcome"
        assert isinstance(payload, dict)
        assert payload.get("status") == "unknown_outcome"
        assert payload.get("error") == "idempotency_store_unavailable"


# ---------------------------------------------------------------------------
# 2. Trusted X-Forwarded-For & Persistent Rate Limiting
# ---------------------------------------------------------------------------

def test_trusted_proxy_ip_ignores_spoofed_leftmost_xff(monkeypatch):
    class _Client:
        host = "10.0.0.2"

    class _Req:
        def __init__(self, headers):
            self.headers = headers
            self.client = _Client()

    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    req = _Req({"X-Forwarded-For": "1.2.3.4, 198.51.100.77"})
    assert get_trusted_client_ip(req) == "198.51.100.77"

    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "2")
    req2 = _Req({"X-Forwarded-For": "1.2.3.4, 203.0.113.88, 10.20.0.5"})
    assert get_trusted_client_ip(req2) == "203.0.113.88"


def test_persistent_rate_limiter_survives_l1_clear_and_returns_429(monkeypatch):
    from fastapi import HTTPException

    lim = PersistentRateLimiter(max_requests=3, window_seconds=60, namespace="test_persist")
    lim.reset()
    for _ in range(3):
        lim.check_request(None, key_override="ip:198.51.100.99")

    # Wipe L1 memory cache; bucket count MUST remain in DB and block the 4th hit!
    lim._l1.clear()
    with pytest.raises(HTTPException) as exc_info:
        lim.check_request(None, key_override="ip:198.51.100.99")
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers.get("Retry-After")
    lim.reset()

    # Also test route middleware returns real 429 + Retry-After when ENABLE_ROUTE_RATE_LIMITS=1
    from security.rate_limiter import tts_limiter
    tts_limiter.reset()
    monkeypatch.setenv("ENABLE_ROUTE_RATE_LIMITS", "1")
    for _ in range(tts_limiter.max_requests):
        # We only check limit invocation by exhausting limiter directly for deterministic speed
        tts_limiter.check_request(None, key_override="tts:ip:198.51.100.200")
    res_429 = client.post(
        "/api/assistant/tts",
        json={"text": "hello"},
        headers={"X-Forwarded-For": "198.51.100.200"},
    )
    assert res_429.status_code == 429
    assert "retry-after" in {k.lower(): v for k, v in res_429.headers.items()}
    tts_limiter.reset()


# ---------------------------------------------------------------------------
# 3. Admin Bootstrap Token, Cookie+CSRF, Session Revocation, TOTP 2FA & Audit
# ---------------------------------------------------------------------------

def test_admin_bootstrap_password_cookie_csrf_2fa_and_immutable_audit(monkeypatch):
    # Ensure admin.html has no localStorage session tokens
    with open("admin.html", "r", encoding="utf-8") as fh:
        html = fh.read()
    assert "localStorage" not in html
    assert "X-CSRF-Token" in html

    # Prod must fail closed if ADMIN_JWT_SECRET missing
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("ADMIN_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        get_admin_signing_secret()
    monkeypatch.setenv("ENVIRONMENT", "development")

    # Disable env auto-seeding so first-time setup flow runs on empty admin_accounts
    monkeypatch.delenv("ADMIN_ID", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    from api.v1.admin import _ensure_admin_tables
    _ensure_admin_tables()
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM admin_accounts"))

    # Bootstrap token gate
    monkeypatch.setenv("ADMIN_BOOTSTRAP_TOKEN", "boot-secret-999")
    bad_boot = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "wave2_admin", "password": "VeryStrongPassword!2026", "bootstrap_token": "wrong"},
    )
    assert bad_boot.status_code == 403

    # Password < 12 chars rejected by StrictModel schema
    short_pw = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "wave2_admin", "password": "Short!1", "bootstrap_token": "boot-secret-999"},
    )
    assert short_pw.status_code == 422

    # Valid setup issues HttpOnly cookie + CSRF cookie
    good_boot = client.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "wave2_admin", "password": "VeryStrongPassword!2026", "bootstrap_token": "boot-secret-999"},
    )
    assert good_boot.status_code == 200, good_boot.text
    assert "saptic_admin_session" in good_boot.cookies
    csrf_tok = good_boot.cookies.get("saptic_admin_csrf")
    assert csrf_tok

    # Cookie-based mutation MUST enforce X-CSRF-Token
    no_csrf = client.post("/api/v1/admin/auth/2fa/setup")
    assert no_csrf.status_code == 403

    setup_2fa = client.post(
        "/api/v1/admin/auth/2fa/setup",
        headers={"X-CSRF-Token": csrf_tok},
    )
    assert setup_2fa.status_code == 200
    totp_data = setup_2fa.json()
    secret_b32 = totp_data["secret"]
    backup_codes = totp_data["backup_codes"]
    assert len(backup_codes) == 8

    # Confirm encrypted secret is stored in DB, NOT plaintext
    with db.engine.connect() as conn:
        enc_val = conn.execute(text("SELECT totp_secret_enc FROM admin_accounts WHERE username = 'wave2_admin'")).scalar()
    assert enc_val and secret_b32 not in enc_val
    assert decrypt_totp_secret(enc_val) == secret_b32

    # Enable 2FA using real RFC 6238 code
    live_code = compute_totp_code(secret_b32)
    assert verify_totp_code(secret_b32, live_code) is True
    en_res = client.post(
        "/api/v1/admin/auth/2fa/enable",
        json={"code": live_code},
        headers={"X-CSRF-Token": csrf_tok},
    )
    assert en_res.status_code == 200
    assert en_res.json()["totp_enabled"] is True

    # Logout increments session_version -> old Bearer token immediately returns 401
    old_bearer = good_boot.json()["token"]
    new_csrf = client.cookies.get("saptic_admin_csrf") or en_res.json()["csrf_token"]
    out_res = client.post("/api/v1/admin/auth/logout", headers={"X-CSRF-Token": new_csrf})
    assert out_res.status_code == 200
    assert client.get("/api/v1/admin/auth/me", headers={"Authorization": f"Bearer {old_bearer}"}).status_code == 401

    # Login now returns 2FA challenge instead of full session!
    login_chal = client.post(
        "/api/v1/admin/auth/login",
        json={"admin_id": "wave2_admin", "password": "VeryStrongPassword!2026"},
    )
    assert login_chal.status_code == 200
    chal_body = login_chal.json()
    assert chal_body["requires_2fa"] is True
    chal_tok = chal_body["challenge_token"]

    # Complete login using single-use backup code
    verify_res = client.post(
        "/api/v1/admin/auth/2fa/verify",
        json={"challenge_token": chal_tok, "code": backup_codes[0]},
    )
    assert verify_res.status_code == 200
    admin_tok = verify_res.json()["token"]

    # Same backup code cannot be reused!
    reused_ok, _ = consume_recovery_backup_code(
        backup_codes[0],
        db.engine.connect().execute(text("SELECT backup_codes_hash FROM admin_accounts WHERE username = 'wave2_admin'")).scalar(),
    )
    assert reused_ok is False

    # PII read audit logging + 2FA step-up on wipe_user_data + audit trigger DDL verification
    cid = 77665544
    db.ensure_user(cid)
    u_det = client.get(f"/api/v1/admin/users/{cid}", headers={"Authorization": f"Bearer {admin_tok}"})
    assert u_det.status_code == 200

    # Sensitive wipe_user_data must require 2FA step-up code when totp_enabled=True
    wipe_no_2fa = client.post(
        f"/api/v1/admin/users/{cid}/action",
        json={"action": "wipe_user_data", "confirm": True},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert wipe_no_2fa.status_code == 403
    wipe_ok = client.post(
        f"/api/v1/admin/users/{cid}/action",
        json={"action": "wipe_user_data", "confirm": True, "totp_code": compute_totp_code(secret_b32)},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert wipe_ok.status_code == 200

    # DB brute-force account lockout triggers 429 even from a different IP once locked_until is set
    from core.security import admin_login_limiter
    admin_login_limiter.reset()
    for _ in range(5):
        client.post("/api/v1/admin/auth/login", json={"admin_id": "wave2_admin", "password": "WrongPassword99!"})
    locked_res = client.post(
        "/api/v1/admin/auth/login",
        json={"admin_id": "wave2_admin", "password": "VeryStrongPassword!2026"},
        headers={"X-Forwarded-For": "198.51.100.123"},
    )
    assert locked_res.status_code == 429
    admin_login_limiter.reset()

    with db.engine.connect() as conn:
        actions = [r[0] for r in conn.execute(text("SELECT action FROM admin_audit_logs")).fetchall()]
    assert "admin_view_user_detail" in actions
    assert "user_action:wipe_user_data" in actions

    src = inspect.getsource(ensure_admin_audit_table)
    assert "BEFORE UPDATE OR DELETE ON admin_audit_logs" in src
    assert "prevent_admin_audit_mutation" in src


# ---------------------------------------------------------------------------
# 4. Schema Indexes, N+1 Elimination, Heartbeat Bulk Queries & Retrieval Pool Cap
# ---------------------------------------------------------------------------

def test_phase5_indexes_n_plus_1_and_retrieval_pool_cap(monkeypatch):
    # Reset cache set to ensure ensure_phase5_security_and_indexes runs idempotently cleanly
    from db_migrations import phase5_security_indexes as p5
    p5._PHASE5_APPLIED_ENGINES.discard(id(db.engine))
    ensure_phase5_security_and_indexes(db.engine)

    with db.engine.connect() as conn:
        idx_names = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='index'")
            ).fetchall()
        }
    expected = {
        "idx_reminders_item_id",
        "idx_memory_items_user_status_created",
        "idx_user_facts_user_status",
        "idx_turn_traces_chat_id_desc",
        "idx_user_subscriptions_user_status",
        "idx_pending_followups_user_status_due",
    }
    assert expected.issubset(idx_names)

    # N+1 fix verification: open_loops inside /api/v1/sync/snapshot issues <= 1 contact_memories query even with 12 reminders
    cid = 55443322
    db.ensure_user(cid)
    due_ts = datetime.now(timezone.utc) + timedelta(hours=2)
    for idx in range(12):
        mid = db.save_memory(cid, "reminder", f"Call Person {idx}", None, due_ts.date(), due_ts.time())
        db.add_reminders(mid, [(due_ts, f"Call Person {idx}")])

    import services.frontier_router as fr
    monkeypatch.setattr(fr, "resolve_chat_id", lambda request, chat_id=None: cid)

    cm_query_count = 0
    orig_connect = db.engine.connect

    class _CountingConn:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def execute(self, stmt, *args, **kwargs):
            nonlocal cm_query_count
            sql_s = str(stmt).lower()
            if "from contact_memories" in sql_s:
                cm_query_count += 1
            return self._inner.execute(stmt, *args, **kwargs)

        def __getattr__(self, item):
            return getattr(self._inner, item)

    monkeypatch.setattr(db.engine, "connect", lambda: _CountingConn(orig_connect()))
    snap = client.get(f"/api/v1/sync/snapshot?chat_id={cid}")
    assert snap.status_code == 200
    assert cm_query_count <= 1

    # Memory retrieval pool cap under 512 MB Render + heartbeat bulk watchdogs
    monkeypatch.setenv("RENDER_MEMORY_MB", "512")
    from core.resource_profile import get_resource_profile
    prof = get_resource_profile()
    assert prof.db_pool_size <= 3
    import memory.retrieval as mr
    src_mr = inspect.getsource(mr.assemble_memory_context)
    assert "get_resource_profile" in src_mr
    import heartbeat as hb
    assert "JOIN users" in inspect.getsource(hb._bulk_expiring_subscriptions_by_chat)
    assert "JOIN users" in inspect.getsource(hb._bulk_upcoming_birthdays_by_chat)
    assert "JOIN users" in inspect.getsource(hb._bulk_due_followups_by_chat)
    assert isinstance(hb._bulk_expiring_subscriptions_by_chat(), dict)
    assert isinstance(hb._bulk_upcoming_birthdays_by_chat(), dict)
    assert isinstance(hb._bulk_due_followups_by_chat(), dict)
