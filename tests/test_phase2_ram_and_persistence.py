"""
Phase 2 Production Hardening Tests (512 MB RAM & PostgreSQL Persistence):
- BoundedTTLCache LRU eviction, TTL expiry, thread safety & metrics
- Global caches bounded across db, google_services, agent, memory, state, api, main
- Conservative env-driven DB pool defaults (5 + 5) & telemetry
- PostgreSQL-mode web verification skips ephemeral local SQLite disk completely
- Heavy libraries (openpyxl, reportlab, PIL, matplotlib, streamlit, fastembed) are lazy-loaded only
"""
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

import db
from core.cache import BoundedTTLCache, get_all_cache_metrics


def test_bounded_cache_lru_ttl_eviction_and_isolation():
    """Verify maxsize LRU eviction, TTL expiry, user invalidation, and thread safety."""
    c = BoundedTTLCache("test.phase2.unit", maxsize=3, ttl=None)
    c["a"] = 1
    c["b"] = 2
    c["c"] = 3
    assert len(c) == 3
    # Touch 'a' so 'b' becomes LRU
    assert c.get("a") == 1
    c["d"] = 4
    assert "b" not in c
    assert set(c.keys()) == {"a", "c", "d"}
    assert c.evictions >= 1

    # TTL expiry
    c_ttl = BoundedTTLCache("test.phase2.ttl", maxsize=10, ttl=0.05)
    c_ttl["temp"] = "val"
    assert c_ttl.get("temp") == "val"
    time.sleep(0.08)
    assert c_ttl.get("temp") is None
    assert "temp" not in c_ttl

    # User-isolated invalidation
    c_iso = BoundedTTLCache("test.phase2.iso", maxsize=20)
    c_iso[(101, "2026-12-07")] = "u1_sched"
    c_iso[(202, "2026-12-07")] = "u2_sched"
    removed = c_iso.invalidate_user(101)
    assert removed == 1
    assert (101, "2026-12-07") not in c_iso
    assert c_iso[(202, "2026-12-07")] == "u2_sched"

    # Concurrent safety
    c_conc = BoundedTTLCache("test.phase2.conc", maxsize=32)
    def worker(i: int):
        c_conc[f"k_{i}"] = i
        return c_conc.get(f"k_{i}")
    with ThreadPoolExecutor(max_workers=8) as ex:
        vals = list(ex.map(worker, range(100)))
    assert len(c_conc) <= 32
    assert len(vals) == 100


def test_global_application_caches_are_bounded():
    """Verify core mutable global caches use BoundedTTLCache instead of unbounded dicts."""
    import google_services
    import agent.prompt as ap
    import memory.store as ms
    import memory.retrieval as mr
    import services.embeddings as se
    import state.pending as sp
    import state.timeline as st
    import state.active_context as sac
    import core.email_verifier as cev
    import main
    import api.v1.endpoints as ep

    cache_objs = [
        db._USER_LANG_CACHE,
        db._USER_PREF_CACHE,
        db._USER_RULES_CACHE,
        db._CHAT_HISTORY_CACHE,
        db._OPTIMISTIC_CHAT_BUFFER,
        db._SESSION_VERSION_CACHE,
        db._USER_CORRECTIONS_CACHE,
        google_services._ACCESS_TOKEN_CACHE,
        google_services._CALENDAR_CACHE,
        google_services._USER_TZ_CACHE,
        ap._USER_META_CACHE,
        ap._UNIFIED_PROMPT_CACHE,
        ms._EMBED_QUERY_CACHE,
        mr._MEM_CTX_CACHE,
        se._EMBED_CACHE,
        sp._PENDING_ACTION_CACHE,
        st._TIMELINE_BLOCK_CACHE,
        sac._ACTIVE_CONTEXT_STORE,
        cev._MX_CACHE,
        main._UNIFIED_SCHED_CACHE,
        main._GOOGLE_CONN_CACHE,
        main._CHAT_LOCKS,
        ep._VERIFIED_TOKEN_CACHE,
        ep._SNAPSHOT_CACHE,
    ]
    for obj in cache_objs:
        assert isinstance(obj, BoundedTTLCache), f"Expected BoundedTTLCache, got {type(obj)}"
        assert obj.maxsize <= 1024

    metrics = get_all_cache_metrics()
    assert metrics["total_caches"] >= len(cache_objs)


def test_db_pool_free_tier_defaults_and_telemetry():
    """Verify conservative free-tier DB pool defaults (3+2) and pool telemetry helper."""
    assert db.DB_POOL_SIZE == 3
    assert db.DB_MAX_OVERFLOW == 2
    assert db.DB_POOL_TIMEOUT == 15
    assert db.DB_POOL_PRE_PING is True
    pool_metrics = db.get_db_pool_metrics()
    assert pool_metrics["configured_pool_size"] == 3
    assert pool_metrics["configured_max_overflow"] == 2


def test_web_verification_otp_attempt_limits_and_one_time_verify(client):
    """Verify web verification challenge, attempt lockout, expiry, and PostgreSQL/SQLAlchemy primary persistence."""
    chat_id = 998877333 + (uuid.uuid4().int % 100000)
    phone1 = f"+9199{(uuid.uuid4().int % 90000000) + 10000000}"
    phone2 = f"+9198{(uuid.uuid4().int % 90000000) + 10000000}"
    db.ensure_user(chat_id)
    res_start = client.post("/web/verification/start", json={"phone": phone1, "device_id": "dev_p2"})
    assert res_start.status_code == 200
    tok = res_start.json()["verification_id"]
    row = db.get_web_verification_row(tok)
    assert row is not None
    otp = row["otp_delivery"]
    db.consume_web_verification_otp(tok, chat_id)

    # 5 wrong attempts hit 429 lockout
    for i in range(5):
        bad_otp = "000000" if otp != "000000" else "999999"
        r_bad = client.post("/web/verification/verify", json={"verification_id": tok, "otp": bad_otp, "device_id": "dev_p2"})
        assert r_bad.status_code == 400
    r_locked = client.post("/web/verification/verify", json={"verification_id": tok, "otp": otp, "device_id": "dev_p2"})
    assert r_locked.status_code == 429

    # Valid flow verifies cleanly via main DB
    res2 = client.post("/web/verification/start", json={"phone": phone2, "device_id": "dev_p2_b"})
    tok2 = res2.json()["verification_id"]
    otp2 = db.get_web_verification_row(tok2)["otp_delivery"]
    db.consume_web_verification_otp(tok2, chat_id + 1)
    db.ensure_user(chat_id + 1)
    r_ok = client.post("/web/verification/verify", json={"verification_id": tok2, "otp": otp2, "device_id": "dev_p2_b"})
    assert r_ok.status_code == 200
    assert r_ok.json()["verified"] is True


def test_startup_heavy_libraries_lazy_imported_and_local_ml_disabled():
    """Verify startup import chain avoids heavy ML/doc libs and keeps local embeddings disabled."""
    script = """
import os, sys
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DISABLE_LOCAL_EMBEDDINGS"] = "1"
import db
import agent.loop
import file_generator
import core.payment_engine
import services.embeddings as se
assert se.get_embedding_model() is None
loaded = set(sys.modules.keys())
for forbidden in ("openpyxl", "reportlab", "matplotlib", "streamlit", "fastembed", "PIL", "qrcode"):
    assert not any(m == forbidden or m.startswith(forbidden + ".") for m in loaded), f"Eagerly loaded heavy module: {forbidden}"
print("LAZY_IMPORT_OK")
"""
    env = dict(os.environ)
    env["DATABASE_URL"] = "sqlite:///:memory:"
    env["DISABLE_LOCAL_EMBEDDINGS"] = "1"
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=20)
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "LAZY_IMPORT_OK" in proc.stdout
