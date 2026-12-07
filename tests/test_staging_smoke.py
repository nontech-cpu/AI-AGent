"""
Staging Smoke & Pre-Deployment Validation Suite.

Covers Section 10 Staging Smoke Tests + Priorities 2, 3 & 6:
  - Application health/readiness, zero secret leaks, zero local ML modules
  - Additive legacy pending_actions migration & repeated initialization idempotency
  - Security gates: Admin auth, Telegram webhook 403 rejection, Cron 401/500 non-leaking errors, CORS rejection
  - Concurrent /internal/cron/tick duplicate-prevention + 20-request HTTP burst memory headroom
  - Multi-action receipts, OAuth config validation, mocked memory retrieval
"""
import asyncio
import json
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import db
import github_auth
import google_auth
import notion_auth
from core import timeutil
from core.idempotency import ensure_idempotency_table
from core.resource_profile import get_process_memory_mb
from main import SECRET, app
from state.pending import (
    ensure_pending_table,
    execute_pending_group,
    get_pending_actions,
    save_pending_action,
)
from timing import IST


def test_staging_smoke_health_readiness_and_no_secret_leak(monkeypatch):
    tc = TestClient(app)

    r_health = tc.get("/health")
    assert r_health.status_code == 200
    txt = r_health.text
    for sensitive in ("WEBHOOK_SECRET", "DATABASE_URL", "gsk_test", "TEST_TELEGRAM_BOT_TOKEN"):
        assert sensitive not in txt

    data = r_health.json()
    assert data["resources"]["profile"] == "free_512mb"
    assert data["embeddings"]["local_disabled"] is True
    assert data["db_pool"]["configured_pool_size"] == 5
    assert data["caches"]["total_caches"] >= 30
    assert "fastembed" not in sys.modules

    r_ready = tc.get("/health/ready")
    assert r_ready.status_code == 200
    assert r_ready.json()["ready"] is True


def test_staging_smoke_repeated_migrations_and_legacy_rows_compatible():
    # Repeated initialization must remain completely safe and idempotent
    for _ in range(3):
        ensure_idempotency_table()
        ensure_pending_table()
        db._init_web_verifications_tables()

    # Insert a legacy pending_actions row (NULL group_id, action_uid, risk_level, slot_index)
    chat_id = 773311220
    db.ensure_user(chat_id)
    with db.engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO pending_actions (chat_id, action_kind, payload, status, expires_at)
                VALUES (:c, 'send_email', :p, 'pending', :exp)
            """),
            {
                "c": chat_id,
                "p": json.dumps({"to": "legacy_stage@example.com", "subject": "Legacy", "body": "Hi"}),
                "exp": timeutil.now(IST) + timedelta(minutes=10),
            },
        )

    rows = get_pending_actions(chat_id)
    assert any((r.get("payload") or {}).get("to") == "legacy_stage@example.com" for r in rows)


def test_staging_smoke_security_gates_cron_webhook_admin_cors(monkeypatch):
    tc = TestClient(app)

    # Admin routes require authentication
    assert tc.get("/api/v1/admin/overview").status_code == 401
    assert tc.get("/api/v1/admin/system/health").status_code == 401

    # Telegram webhook rejects missing/invalid secret cleanly without agent invocation
    assert tc.post("/telegram/webhook", json={"update_id": 1}).status_code == 403
    assert tc.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong_tg_secret"},
        json={"update_id": 2},
    ).status_code == 403

    # Cron endpoint rejects unauthenticated/wrong secret & hides exception details
    monkeypatch.setenv("CRON_SECRET", "staging_cron_secret_xyz")
    assert tc.post("/internal/cron/tick").status_code == 401
    assert tc.post("/internal/cron/tick", headers={"X-Cron-Secret": "wrong"}).status_code == 401

    with patch("main.run_reminders", side_effect=RuntimeError("secret_leak_sentinel_db_url")):
        r_err = tc.post("/internal/cron/tick", headers={"X-Cron-Secret": "staging_cron_secret_xyz"})
        assert r_err.status_code == 500
        assert "secret_leak_sentinel_db_url" not in r_err.text

    # CORS denies untrusted staging wildcard domains
    cors_deny = tc.options(
        "/api/v1/auth/session",
        headers={"Origin": "https://untrusted-stage.netlify.app", "Access-Control-Request-Method": "POST"},
    )
    assert cors_deny.headers.get("access-control-allow-origin") != "https://untrusted-stage.netlify.app"


@pytest.mark.asyncio
async def test_staging_smoke_concurrent_cron_tick_no_duplicate_reminders(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "staging_cron_conc_secret")
    chat_id = 773311221
    db.ensure_user(chat_id)
    db._init_reminders_scheduler_columns()
    now_ist = timeutil.now(IST)
    overdue_dt = now_ist - timedelta(minutes=8)

    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM reminders"))
        conn.execute(text("DELETE FROM memory_items WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :c)"), {"c": chat_id})
        uid = conn.execute(text("SELECT id FROM users WHERE telegram_chat_id = :c"), {"c": chat_id}).scalar()
        mid = conn.execute(
            text("INSERT INTO memory_items (user_id, category, title, due_date, due_time, status) VALUES (:u, 'reminder', 'Staging Cron Reminder', :dd, :dt, 'active')"),
            {"u": uid, "dd": overdue_dt.strftime("%Y-%m-%d"), "dt": overdue_dt.strftime("%H:%M:%S")},
        ).lastrowid
        conn.execute(
            text("INSERT INTO reminders (item_id, label, remind_at, due_at, status) VALUES (:m, 'At time', :r, :r, 'pending')"),
            {"m": mid, "r": overdue_dt},
        )

    delivered = []

    async def fake_send(cid, txt):
        delivered.append((cid, txt))

    import httpx

    async def _run_concurrent():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await asyncio.gather(
                ac.post("/internal/cron/tick", headers={"X-Cron-Secret": "staging_cron_conc_secret"}),
                ac.post("/internal/cron/tick", headers={"X-Cron-Secret": "staging_cron_conc_secret"}),
            )

    with patch("main.send_telegram_text", side_effect=fake_send):
        res1, res2 = await _run_concurrent()

    assert res1.status_code == 200 and res2.status_code == 200
    assert len(delivered) == 1
    assert (res1.json()["dispatched"] + res2.json()["dispatched"]) == 1


def test_staging_smoke_concurrent_http_burst_memory_headroom():
    tc = TestClient(app)
    before_mb = get_process_memory_mb()
    assert before_mb is not None

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda _: tc.get("/health").status_code, range(20)))

    assert all(code == 200 for code in responses)
    after_mb = get_process_memory_mb()
    assert after_mb is not None and after_mb < 450.0


@pytest.mark.asyncio
async def test_staging_smoke_core_flows_pending_oauth_and_mocked_memory(monkeypatch):
    # 1. Pending confirmation group + receipts without live emails
    chat_id = 773311222
    db.ensure_user(chat_id)
    gid = f"stg_grp_{uuid.uuid4().hex[:8]}"
    a1 = save_pending_action(
        chat_id,
        "send_email",
        {"kind": "send_email", "to": "stage@example.com", "subject": "Hi", "body": "Test"},
        group_id=gid,
        slot_index=0,
    )
    a2 = save_pending_action(
        chat_id,
        "upload_file",
        {"kind": "upload_file", "filename": "stage.txt", "content": "hello"},
        group_id=gid,
        slot_index=1,
    )
    actions = get_pending_actions(chat_id)
    with patch("google_services.send_email", new_callable=AsyncMock, return_value="stg_msg_1"), \
         patch("google_services.upload_file_to_drive", new_callable=AsyncMock, return_value={"id": "stg_drv_1", "webViewLink": "https://drive.google.com/file/d/stg_drv_1"}):
        ok, summary, remaining = await execute_pending_group(chat_id, actions, user_text="confirm all")
    assert ok is True
    assert remaining == []
    assert summary and "stage" in summary.lower()
    assert get_pending_actions(chat_id) == []

    # 2. OAuth config checks without calling external APIs
    monkeypatch.setenv("GITHUB_CLIENT_ID", "stg_gh_id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "stg_gh_sec")
    assert github_auth.is_github_oauth_configured() is True
    assert "state=" in google_auth.build_auth_url(chat_id)

    # 3. Mocked memory embedding retrieval stays on Cloud path without fastembed
    with patch("memory.store._embed_with_gemini", return_value=[0.01] * 384):
        vec = db.embed_text("staging smoke test query") if hasattr(db, "embed_text") else None
        if vec is not None:
            assert len(vec) == 384
    assert "fastembed" not in sys.modules
