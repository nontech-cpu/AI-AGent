"""
Isolated PostgreSQL Concurrency, Transactional Locking & Recovery Verification Suite.

Targets ONLY an isolated PostgreSQL database provided via TEST_DATABASE_URL.
NEVER executes against the production Neon database (`PROD_DB_FINGERPRINT` guard).

Covers:
  A. Concurrent idempotency claims (atomic single winner + replay)
  B. Concurrent pending action claims (atomic pending -> executing single execution)
  C. Multi-action group independence (1 fails cleanly without corrupting sibling)
  D. unknown_outcome crash/interruption protection (no blind duplicate retries)
  E. Transaction rollback consistency + FOR UPDATE OF r SKIP LOCKED disjoint worker claims
"""
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, text

import db
from core import timeutil
from core.idempotency import (
    _IDEMPOTENCY_CACHE,
    claim_execution_slot,
    ensure_idempotency_table,
    mark_idempotency_unknown,
    record_idempotency,
)
from state.pending import (
    _PENDING_ACTION_CACHE,
    ensure_pending_table,
    execute_pending_action,
    execute_pending_group,
    get_pending_actions,
    save_pending_action,
)
from timing import IST


PROD_DB_FINGERPRINT = os.getenv("PROD_DB_FINGERPRINT", "ep-steep-dawn-b4f6w0un")


def _get_isolated_pg_url() -> str:
    raw = os.getenv("TEST_DATABASE_URL", "").strip()
    if not raw:
        return ""
    if PROD_DB_FINGERPRINT and PROD_DB_FINGERPRINT in raw:
        raise RuntimeError(
            "FATAL: TEST_DATABASE_URL points to production Neon DB! Refusing to run destructive/integration tests."
        )
    prod_url = os.getenv("DATABASE_URL", "").strip()
    if prod_url and raw == prod_url:
        raise RuntimeError("FATAL: TEST_DATABASE_URL must never match DATABASE_URL.")
    if raw.startswith("postgres://"):
        raw = raw.replace("postgres://", "postgresql://", 1)
    if not raw.startswith("postgresql://"):
        return ""
    parsed = urlparse(raw)
    if PROD_DB_FINGERPRINT and PROD_DB_FINGERPRINT in (parsed.hostname or ""):
        raise RuntimeError("FATAL: Parsed PostgreSQL host matches PROD_DB_FINGERPRINT!")
    return raw


def _safe_target_descriptor(url: str) -> str:
    """Return host/database metadata strictly without exposing username/password credentials."""
    parsed = urlparse(url)
    db_name = (parsed.path or "").lstrip("/") or "(default)"
    return f"host={parsed.hostname or 'unknown'} port={parsed.port or 5432} db={db_name}"


_ISOLATED_PG_URL = _get_isolated_pg_url()

pytestmark = pytest.mark.skipif(
    not _ISOLATED_PG_URL,
    reason="TEST_DATABASE_URL (isolated non-production PostgreSQL) not configured; live Postgres concurrency tests skipped safely.",
)


@pytest.fixture
def isolated_pg_engine(monkeypatch):
    """Bind db.engine and idempotency/pending engine checks to an isolated TEST_DATABASE_URL."""
    pg_engine = create_engine(_ISOLATED_PG_URL, pool_size=6, max_overflow=4, pool_pre_ping=True)
    monkeypatch.setattr(db, "engine", pg_engine)
    monkeypatch.setattr(db, "_REMINDERS_COLS_INITIALIZED", False)
    monkeypatch.setattr(db, "_WEB_VERIF_SYNCED_ENGINE_ID", None)
    monkeypatch.setattr("core.idempotency._TABLE_SYNCED_ENGINE_ID", None)
    monkeypatch.setattr("state.pending._PENDING_SYNCED_ENGINE_ID", None)
    _IDEMPOTENCY_CACHE.clear()
    _PENDING_ACTION_CACHE.clear()

    ensure_idempotency_table()
    ensure_pending_table()
    with pg_engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                telegram_chat_id BIGINT UNIQUE NOT NULL,
                first_name TEXT,
                username TEXT,
                consented_at TIMESTAMPTZ,
                state TEXT,
                state_data TEXT,
                persona TEXT,
                language TEXT DEFAULT 'english',
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS memory_items (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                category TEXT,
                title TEXT,
                amount TEXT,
                due_date TEXT,
                due_time TEXT,
                recurrence TEXT,
                status TEXT DEFAULT 'active',
                google_calendar_event_id TEXT,
                created_at TIMESTAMPTZ DEFAULT now()
            )
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS reminders (
                id SERIAL PRIMARY KEY,
                item_id BIGINT NOT NULL,
                label TEXT,
                remind_at TIMESTAMPTZ,
                due_at TIMESTAMPTZ,
                sent BOOLEAN NOT NULL DEFAULT false,
                sent_at TIMESTAMPTZ,
                status TEXT DEFAULT 'pending',
                claimed_by TEXT,
                claimed_at TIMESTAMPTZ,
                attempt_count INTEGER DEFAULT 0
            )
        """))
        # Clean only test-owned records in case a persistent isolated test DB is reused
        conn.execute(
            text("""
                DELETE FROM reminders WHERE item_id IN (
                    SELECT id FROM memory_items WHERE user_id IN (
                        SELECT id FROM users WHERE telegram_chat_id BETWEEN 910000100 AND 910000199
                    )
                )
            """)
        )
        conn.execute(
            text("""
                DELETE FROM memory_items WHERE user_id IN (
                    SELECT id FROM users WHERE telegram_chat_id BETWEEN 910000100 AND 910000199
                )
            """)
        )
        conn.execute(text("DELETE FROM pending_actions WHERE chat_id BETWEEN 910000100 AND 910000199"))
        conn.execute(text("DELETE FROM pending_action_groups WHERE chat_id BETWEEN 910000100 AND 910000199"))
        conn.execute(text("DELETE FROM action_idempotency_keys WHERE chat_id BETWEEN 910000100 AND 910000199"))
    yield pg_engine
    pg_engine.dispose()


def test_pg_A_concurrent_idempotency_claims_single_winner(isolated_pg_engine):
    chat_id = 910000101
    key = f"pg_idem_{uuid.uuid4().hex}"
    args = {"to": "alice@example.com", "subject": "Race", "body": "Body"}
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait(timeout=5)
        return claim_execution_slot(chat_id, "send_email", args, explicit_key=key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker)
        f2 = pool.submit(worker)
        r1 = f1.result(timeout=10)
        r2 = f2.result(timeout=10)

    states = sorted([r1[0], r2[0]])
    assert states == ["acquired", "in_flight"], f"Expected 1 winner + 1 in_flight, got {states}"

    record_idempotency(chat_id, "send_email", args, {"status": "success", "id": "msg_1"}, explicit_key=key)
    st3, res3, _ = claim_execution_slot(chat_id, "send_email", args, explicit_key=key)
    assert st3 == "replay"
    assert res3 and res3.get("idempotent_replay") is True


def test_pg_B_concurrent_pending_action_execution_atomic_claim(isolated_pg_engine):
    import asyncio

    chat_id = 910000102
    db.ensure_user(chat_id)
    aid = save_pending_action(
        chat_id,
        "send_email",
        {"kind": "send_email", "to": "bob@example.com", "subject": "PG Lock", "body": "Only once"},
    )
    act = {"id": aid, "chat_id": chat_id, "action_kind": "send_email", "payload": {"to": "bob@example.com", "subject": "PG Lock", "body": "Only once"}}

    send_calls = 0
    calls_lock = threading.Lock()
    barrier = threading.Barrier(2)

    async def fake_send(*args, **kwargs):
        nonlocal send_calls
        with calls_lock:
            send_calls += 1
        await asyncio.sleep(0.05)
        return "pg_msg_once"

    def run_worker():
        barrier.wait(timeout=5)
        return asyncio.run(execute_pending_action(chat_id, dict(act)))

    with patch("google_services.send_email", side_effect=fake_send):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_worker)
            f2 = pool.submit(run_worker)
            ok1, _ = f1.result(timeout=45)
            ok2, _ = f2.result(timeout=45)

    assert sorted([ok1, ok2]) == [False, True]
    assert send_calls == 1


@pytest.mark.asyncio
async def test_pg_C_multi_action_group_independence(isolated_pg_engine):
    chat_id = 910000103
    db.ensure_user(chat_id)
    gid = f"pg_grp_{uuid.uuid4().hex[:8]}"

    a1 = save_pending_action(
        chat_id,
        "send_email",
        {"kind": "send_email", "to": "bob@example.com", "subject": "Fail", "body": "Test"},
        group_id=gid,
        slot_index=0,
    )
    a2 = save_pending_action(
        chat_id,
        "upload_file",
        {"kind": "upload_file", "filename": "notes.txt", "content": "ok"},
        group_id=gid,
        slot_index=1,
    )

    actions = get_pending_actions(chat_id)
    with patch("google_services.send_email", side_effect=ConnectionError("smtp transient drop")), \
         patch("google_services.upload_file_to_drive", new_callable=AsyncMock, return_value={"id": "drv_pg_1", "webViewLink": "https://drive.google.com/file/d/drv_pg_1"}):
        any_ok, summary, remaining = await execute_pending_group(chat_id, actions, user_text="confirm all")

    assert any_ok is True
    assert remaining == []
    assert "smtp transient drop" in summary.lower() or "error" in summary.lower() or "could not" in summary.lower()
    with isolated_pg_engine.connect() as conn:
        st_rows = dict(conn.execute(text("SELECT id, status FROM pending_actions WHERE id IN (:a, :b)"), {"a": a1, "b": a2}).fetchall())
    assert st_rows[a2] == "confirmed"
    assert st_rows[a1] in ("failed", "unknown_outcome")


def test_pg_D_unknown_outcome_blocks_blind_retry(isolated_pg_engine):
    chat_id = 910000104
    key = f"pg_unk_{uuid.uuid4().hex}"
    args = {"to": "carol@example.com", "subject": "Uncertain", "body": "Check"}

    st1, _, _ = claim_execution_slot(chat_id, "send_email", args, explicit_key=key)
    assert st1 == "acquired"
    mark_idempotency_unknown(chat_id, "send_email", args, reason="worker_timeout", explicit_key=key)

    _IDEMPOTENCY_CACHE.clear()
    st2, res2, _ = claim_execution_slot(chat_id, "send_email", args, explicit_key=key)
    assert st2 == "unknown_outcome"
    assert res2 and res2.get("status") == "unknown_outcome"


def test_pg_E_transaction_rollback_and_skip_locked_workers(isolated_pg_engine):
    chat_id = 910000105
    db.ensure_user(chat_id)
    aid = save_pending_action(
        chat_id,
        "send_email",
        {"kind": "send_email", "to": "dave@example.com", "subject": "Rollback", "body": "Safe"},
    )

    # Transaction rollback preserves original status='pending'
    with pytest.raises(RuntimeError, match="forced_mid_tx_error"):
        with isolated_pg_engine.begin() as conn:
            conn.execute(text("UPDATE pending_actions SET status = 'executing' WHERE id = :id"), {"id": aid})
            raise RuntimeError("forced_mid_tx_error")

    with isolated_pg_engine.connect() as conn:
        cur_status = conn.execute(text("SELECT status FROM pending_actions WHERE id = :id"), {"id": aid}).scalar()
    assert cur_status == "pending"

    # FOR UPDATE OF r SKIP LOCKED disjoint claim test
    now_ist = timeutil.now(IST)
    due_past = now_ist - timedelta(minutes=2)
    with isolated_pg_engine.begin() as conn:
        uid = conn.execute(text("SELECT id FROM users WHERE telegram_chat_id = :c"), {"c": chat_id}).scalar()
        conn.execute(
            text("DELETE FROM reminders WHERE item_id IN (SELECT id FROM memory_items WHERE user_id = :u)"),
            {"u": uid},
        )
        for idx in (1, 2):
            mid = conn.execute(
                text("INSERT INTO memory_items (user_id, category, title, status) VALUES (:u, 'reminder', :t, 'active') RETURNING id"),
                {"u": uid, "t": f"PG SkipLock {idx}"},
            ).scalar()
            conn.execute(
                text("INSERT INTO reminders (item_id, label, remind_at, due_at, status) VALUES (:m, 'At time', :d, :d, 'pending')"),
                {"m": mid, "d": due_past},
            )

    barrier = threading.Barrier(2)

    def claim_worker(wid: str):
        barrier.wait(timeout=5)
        return db.claim_pending_reminders(worker_id=wid, now=now_ist, limit=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(claim_worker, "pg_w1")
        f2 = pool.submit(claim_worker, "pg_w2")
        rows1 = f1.result(timeout=30)
        rows2 = f2.result(timeout=30)

    ids1 = {r[0] for r in rows1}
    ids2 = {r[0] for r in rows2}
    assert len(ids1) == 1 and len(ids2) == 1
    assert ids1.isdisjoint(ids2), f"SKIP LOCKED failed: overlapping claimed IDs {ids1 & ids2}"


def test_pg_F_repeated_migrations_and_legacy_row_compatibility(isolated_pg_engine):
    # Repeated initialization must be idempotent without errors or data loss
    ensure_idempotency_table()
    ensure_pending_table()
    db._init_web_verifications_tables()

    # Legacy pending_actions row (NULL group_id, action_uid, risk_level, slot_index) stays readable
    chat_id = 910000106
    db.ensure_user(chat_id)
    with isolated_pg_engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO pending_actions (chat_id, action_kind, payload, status, expires_at)
                VALUES (:c, 'send_email', '{"to":"legacy@example.com"}'::jsonb, 'pending', now() + interval '10 minutes')
            """),
            {"c": chat_id},
        )
    rows = get_pending_actions(chat_id)
    assert len(rows) >= 1
    assert any((r.get("payload") or {}).get("to") == "legacy@example.com" for r in rows)
