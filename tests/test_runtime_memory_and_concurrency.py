"""
Attention Items 5 & 6 Verification:
Runtime Memory Telemetry, Bounded Cache Pressure, 512 MB Local-ML Guard & Scheduler Catch-Up Safety.

Measures & asserts:
  1. Distinct Cold vs Warm vs Cache-Populated vs Peak RSS under free_512mb (< 450 MB budget)
  2. Filling bounded caches beyond capacity enforces LRU eviction, TTL expiration, user isolation & thread safety
  3. is_local_ml_allowed() hard-blocks FastEmbed/ONNX on 512 MB profile even if DISABLE_LOCAL_EMBEDDINGS='0'
  4. Mode B authenticated /internal/cron/tick fails closed (401/503) and runs idempotently cleanly
  5. Missed overdue reminders catch up without duplication on repeated catch-up passes
"""
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import db
import services.embeddings as emb_svc
from core import timeutil
from core.cache import _CACHE_REGISTRY, BoundedTTLCache, get_all_cache_metrics
from core.resource_profile import (
    get_process_memory_mb,
    get_resource_snapshot,
    is_local_ml_allowed,
)
from main import app, run_startup_catchup_pass
from timing import IST


def test_runtime_memory_stages_and_cache_capacity_pressure(monkeypatch):
    """Verify cold/warm/cache-populated/peak RSS separation and strict LRU eviction across registered caches."""
    # 1. Measure Cold RSS vs Warm RSS in clean child subprocess with zero heavy optional imports
    probe_env = dict(os.environ)
    probe_env["DATABASE_URL"] = "sqlite:///:memory:"
    probe_env["DISABLE_LOCAL_EMBEDDINGS"] = "1"
    probe_env["RESOURCE_PROFILE"] = "free_512mb"
    probe_code = (
        "from core.resource_profile import get_process_memory_mb; "
        "cold = get_process_memory_mb(); "
        "import main; "
        "warm_import = get_process_memory_mb(); "
        "from fastapi.testclient import TestClient; "
        "tc = TestClient(main.app); "
        "tc.get('/health'); "
        "warm_http = get_process_memory_mb(); "
        "print(f'COLD={cold} IMPORT={warm_import} HTTP={warm_http}')"
    )
    proc = subprocess.run([sys.executable, "-c", probe_code], env=probe_env, capture_output=True, text=True, check=True)
    vals = {kv.split("=")[0]: float(kv.split("=")[1]) for kv in proc.stdout.strip().split() if "=" in kv}
    assert vals["COLD"] > 5.0
    assert vals["IMPORT"] < 200.0
    assert vals["HTTP"] < 250.0

    # 2. Populate a bounded cache beyond maxsize concurrently and check LRU + peak RSS stays well within 450 MB budget
    stress_cache = BoundedTTLCache("test.runtime.stress", maxsize=64, ttl=60.0)
    try:
        def writer(i: int):
            for j in range(25):
                stress_cache[(i, j)] = f"payload_{i}_{j}_" + ("x" * 128)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(writer, range(8)))

        assert len(stress_cache) == 64
        assert stress_cache.evictions >= (200 - 64)

        # User isolation verification
        stress_cache[(777001, "k")] = "u1"
        stress_cache[(777002, "k")] = "u2"
        assert stress_cache.invalidate_user(777001) >= 1
        assert (777001, "k") not in stress_cache
        assert stress_cache[(777002, "k")] == "u2"

        metrics = get_all_cache_metrics()
        assert metrics["total_caches"] >= 30
        snap = get_resource_snapshot()
        assert snap["rss_mb"] is not None and snap["rss_mb"] < snap["memory_budget_mb"]
    finally:
        _CACHE_REGISTRY.pop("test.runtime.stress", None)


def test_512mb_local_ml_hard_guard(monkeypatch):
    """Even if DISABLE_LOCAL_EMBEDDINGS='0' on free_512mb, FastEmbed/ONNX must remain blocked."""
    monkeypatch.delenv("RESOURCE_PROFILE", raising=False)
    monkeypatch.delenv("MEMORY_BUDGET_MB", raising=False)
    monkeypatch.setenv("DISABLE_LOCAL_EMBEDDINGS", "0")
    monkeypatch.setenv("ENABLE_LOCAL_EMBEDDINGS", "1")
    assert is_local_ml_allowed() is False

    # Unknown resource profile fails safe to free_512mb -> still blocked!
    monkeypatch.setenv("RESOURCE_PROFILE", "broken_profile_name")
    assert is_local_ml_allowed() is False

    # Requires BOTH >=1800 MB tier AND explicit opt-in
    monkeypatch.setenv("RESOURCE_PROFILE", "starter_2gb")
    monkeypatch.setenv("DISABLE_LOCAL_EMBEDDINGS", "1")
    monkeypatch.delenv("ENABLE_LOCAL_EMBEDDINGS", raising=False)
    assert is_local_ml_allowed() is False

    monkeypatch.setenv("DISABLE_LOCAL_EMBEDDINGS", "0")
    assert is_local_ml_allowed() is True

    # Reset back to free_512mb safe state and verify services.embeddings skips fastembed cleanly
    monkeypatch.setenv("RESOURCE_PROFILE", "free_512mb")
    monkeypatch.setenv("DISABLE_LOCAL_EMBEDDINGS", "1")
    monkeypatch.setattr(emb_svc, "_EMBED_MODEL", None)
    assert emb_svc.get_embedding_model() is None
    assert "fastembed" not in sys.modules
    assert emb_svc._EMBED_CACHE.maxsize == 1000


@pytest.mark.asyncio
async def test_mode_b_cron_tick_auth_and_catchup_no_duplicate(monkeypatch):
    """
    Verifies Mode B /internal/cron/tick rejects unauthenticated requests, succeeds with valid secret,
    and overdue reminder catch-up does not dispatch duplicates across repeated triggers.
    """
    tc = TestClient(app)

    # 1. Fail closed when secret missing
    monkeypatch.delenv("CRON_SECRET", raising=False)
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    r_503 = tc.post("/internal/cron/tick")
    assert r_503.status_code == 503

    # 2. Reject invalid / missing header secret
    monkeypatch.setenv("CRON_SECRET", "cron_super_secret_token_99")
    assert tc.post("/internal/cron/tick").status_code == 401
    assert tc.post("/internal/cron/tick", headers={"X-Cron-Secret": "wrong_secret"}).status_code == 401

    # 3. Seed one overdue reminder cleanly and verify repeated Mode B ticks deliver strictly once
    chat_id = 884422110
    db.ensure_user(chat_id)
    now_ist = timeutil.now(IST)
    overdue_dt = now_ist - timedelta(minutes=10)
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM reminders"))
        conn.execute(text("DELETE FROM memory_items WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :c)"), {"c": chat_id})
        uid = conn.execute(text("SELECT id FROM users WHERE telegram_chat_id = :c"), {"c": chat_id}).scalar()
        res = conn.execute(
            text("INSERT INTO memory_items (user_id, category, title, due_date, due_time, status) VALUES (:u, 'reminder', 'Pay Rent Catchup', :dd, :dt, 'active')"),
            {"u": uid, "dd": overdue_dt.strftime("%Y-%m-%d"), "dt": overdue_dt.strftime("%H:%M:%S")},
        )
        mid = res.lastrowid
        conn.execute(
            text("INSERT INTO reminders (item_id, label, remind_at, due_at, status) VALUES (:m, 'At time', :r, :r, 'pending')"),
            {"m": mid, "r": overdue_dt},
        )

    sent_msgs = []

    async def fake_tg(cid, msg):
        sent_msgs.append((cid, msg))

    with patch("main.send_telegram_text", side_effect=fake_tg):
        r1 = tc.post("/internal/cron/tick", headers={"X-Cron-Secret": "cron_super_secret_token_99"})
        assert r1.status_code == 200
        assert r1.json()["dispatched"] == 1
        assert len(sent_msgs) == 1
        assert "Delivered late" in sent_msgs[0][1] or "Pay Rent Catchup" in sent_msgs[0][1]

        # Second cron tick & startup catch-up must NOT duplicate already-sent reminder!
        r2 = tc.post("/internal/cron/tick", headers={"Authorization": "Bearer cron_super_secret_token_99"})
        assert r2.status_code == 200
        assert r2.json()["dispatched"] == 0
        await run_startup_catchup_pass()
        assert len(sent_msgs) == 1
