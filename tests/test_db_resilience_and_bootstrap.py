"""Regression tests for fresh Postgres auto-bootstrap, daemon quota conservation, and DB outage handling."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

import db
from llm.provider import DatabaseUnavailableError


def test_is_db_outage_error_and_cooldown_lifecycle():
    try:
        db.clear_db_outage()
        assert db.is_db_in_cooldown() is False

        quota_exc = OperationalError(
            "SELECT 1",
            {},
            RuntimeError("ERROR:  Your account or project has exceeded the quota. Upgrade your plan to increase limits."),
        )
        assert db.is_db_outage_error(quota_exc) is True
        assert db.is_db_outage_error(ValueError("normal validation error")) is False

        db.record_db_outage(quota_exc, cooldown_seconds=10.0)
        assert db.is_db_in_cooldown() is True

        db.clear_db_outage()
        assert db.is_db_in_cooldown() is False
    finally:
        db.clear_db_outage()


def test_init_postgres_schema_adapts_without_pgvector_or_trgm():
    from db_migrations.init_postgres_schema import init_postgres_schema, _INIT_PG_APPLIED_ENGINES

    executed_sql = []

    class _MockConn:
        def execute(self, stmt, *args, **kwargs):
            s = str(stmt)
            if "CREATE EXTENSION IF NOT EXISTS vector" in s or "CREATE EXTENSION IF NOT EXISTS pg_trgm" in s:
                raise RuntimeError("extension not installed on host")
            executed_sql.append(s)
            return MagicMock()

    class _MockEng:
        @contextmanager
        def begin(self):
            yield _MockConn()

    eng = _MockEng()
    _INIT_PG_APPLIED_ENGINES.discard((id(eng), "public"))
    applied = init_postgres_schema(eng)
    assert len(applied) > 10
    assert any("embedding TEXT" in sql for sql in executed_sql)
    assert not any("embedding vector(384)" in sql for sql in executed_sql)
    assert not any("USING hnsw" in sql for sql in executed_sql)
    assert not any("gin_trgm_ops" in sql for sql in executed_sql)


def test_phase4_frontier_schema_runs_cleanly_on_fresh_sqlite():
    from db_migrations.phase4_frontier_memorae import ensure_phase4_frontier_schema, _PHASE4_APPLIED_ENGINES

    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_chat_id INTEGER UNIQUE)"))
        conn.execute(text("CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, content TEXT)"))
    _PHASE4_APPLIED_ENGINES.discard(id(eng))
    ensure_phase4_frontier_schema(eng)

    with eng.connect() as conn:
        tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
    assert "memory_bubbles" in tables
    assert "user_mcp_servers" in tables


def test_invite_service_raises_database_unavailable_on_quota_error():
    from services import invite_service

    quota_exc = OperationalError(
        "SELECT 1",
        {},
        RuntimeError("connection failed: ERROR: Your account or project has exceeded the quota."),
    )
    try:
        db.clear_db_outage()
        with patch.object(db.engine, "connect", side_effect=quota_exc):
            with pytest.raises(DatabaseUnavailableError):
                invite_service._resolve_uid_and_access(123456789)
        assert db.is_db_in_cooldown() is True
    finally:
        db.clear_db_outage()


def test_safe_handle_user_text_reports_db_outage_instead_of_schedule_retry():
    import main

    sent = []

    async def _fake_say(cid, msg):
        sent.append((cid, msg))

    try:
        db.clear_db_outage()
        with (
            patch.object(main, "handle_user_text", new=AsyncMock(side_effect=DatabaseUnavailableError("db down"))),
            patch.object(main, "say", side_effect=_fake_say),
        ):
            asyncio.run(main._safe_handle_user_text(123456, "hello"))
        assert len(sent) == 1
        assert "database" in sent[0][1].lower()
        assert "schedule ya update" not in sent[0][1].lower()
    finally:
        db.clear_db_outage()


def test_heartbeat_keep_alive_disabled_by_default_and_briefing_respects_cooldown(monkeypatch):
    import heartbeat
    import morning_briefing
    from datetime import datetime
    from timing import IST

    monkeypatch.delenv("ENABLE_SELF_KEEP_ALIVE", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.onrender.com")
    heartbeat._LAST_KEEP_ALIVE_TS = 0.0

    with patch("heartbeat.httpx.AsyncClient") as mock_client:
        asyncio.run(heartbeat._ping_keep_alive(datetime(2026, 12, 23, 10, 0, tzinfo=IST)))
        mock_client.assert_not_called()

    try:
        db.record_db_outage(RuntimeError("exceeded the quota"), cooldown_seconds=20.0)
        with patch.object(db, "get_all_active_telegram_users") as mock_users:
            asyncio.run(morning_briefing.morning_briefing_job())
            mock_users.assert_not_called()
    finally:
        db.clear_db_outage()


def test_reminder_mutation_seq_wakes_sleep_early():
    import main

    before = db.get_reminder_mutation_seq()

    async def _run():
        sleeper = asyncio.create_task(main._sleep_until_reminder_or_mutation(120, before))
        await asyncio.sleep(0.05)
        db.invalidate_reminder_poll_cache()
        await asyncio.wait_for(asyncio.gather(sleeper), timeout=16.0)

    # Mock asyncio.sleep in main so the test finishes in milliseconds rather than waiting 15s
    orig_sleep = asyncio.sleep

    async def _fast_sleep(_sec):
        await orig_sleep(0.01)

    with patch.object(main.asyncio, "sleep", side_effect=_fast_sleep):
        asyncio.run(_run())
    assert db.get_reminder_mutation_seq() == before + 1
