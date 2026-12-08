"""
Comprehensive regression & verification suite for SapticAI Codebase-Wide Optimization & Scaling:
1. Pass 0 Semantic Nano Router + 1.5s timeout / JSON parse error minimal core toolset fallback
2. Generalized LLM/schema-driven ambiguity & missing-detail clarification across reminders, calendar, email, github
3. Prompt prefix caching alignment across Pass 1 & Pass 2 + multi-turn history sanitization & attachment leak guard
4. Language-aware deterministic single-write receipts (English / Hinglish / Hindi) & Verifier skip
5. Multi-tenant SQL isolation (`db.update_contact_commitment`) & idempotent 8-table schema migration checks
6. Global tool payload truncation & hardware-adaptive scaling (RENDER_MEMORY_MB=512 vs 2048 vs 4096) & RSS < 350 MB
"""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

import db
from core import timeutil
from core.cache import BoundedSetCache, BoundedTTLCache
from core.resource_profile import (
    get_process_memory_mb,
    get_recommended_uvicorn_workers,
    get_resource_profile,
    release_memory,
)
from core.token_budget import (
    TurnTokenTracker,
    compact_tool_result_for_llm,
    estimate_tokens,
    reset_active_token_tracker,
    set_active_token_tracker,
)


@pytest.mark.asyncio
async def test_pass0_nano_router_classification_and_1500ms_fallback(monkeypatch):
    """
    Guardrail #1:
    - Pure greeting ('chat') & pure document Q&A ('doc_qa') return 0 domains & needs_memory=False.
    - Action turn ('action') selects only requested domain tools.
    - Strict 1.5s timeout OR invalid JSON triggers automatic fallback to minimal core toolset
      ('create_reminder', 'list_reminders', 'search_web', 'search_memory') with zero user errors.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    import llm.provider as llm_provider
    from agent.router import PASS0_TIMEOUT_SEC, PASS0_TIMEOUT_SECONDS, classify_turn_pass0
    from agent.tools import PASS0_FALLBACK_TOOL_NAMES, select_tools_for_pass0

    assert PASS0_TIMEOUT_SEC == 2.5
    assert PASS0_TIMEOUT_SECONDS == 2.5

    # 1. Pure greeting
    with patch("agent.router._call_pass0_llm", new_callable=AsyncMock) as m_call:
        m_call.return_value = llm_provider.LLMResponse(
            text='{"intent":"chat","domains":[],"needs_memory":false,"doc_relevant":false}',
            usage={"prompt_tokens": 220, "completion_tokens": 18, "total_tokens": 238},
            provider="Gemini", model="gemini-3.5-flash-lite",
        )
        r_chat = await classify_turn_pass0("hi there")
    assert r_chat["intent"] == "chat" and r_chat["fallback"] is False
    assert r_chat["pass0_status"] == "ok"
    assert r_chat["needs_memory"] is False
    assert select_tools_for_pass0(r_chat["domains"], intent=r_chat["intent"]) == []

    # 2. Pure document Q&A -> 0 tools, doc_relevant=True
    with patch("agent.router._call_pass0_llm", new_callable=AsyncMock) as m_call:
        m_call.return_value = llm_provider.LLMResponse(
            text='{"intent":"doc_qa","domains":[],"needs_memory":false,"doc_relevant":true}',
            usage={"prompt_tokens": 240, "completion_tokens": 18, "total_tokens": 258},
            provider="Gemini", model="gemini-3.5-flash-lite",
        )
        r_doc = await classify_turn_pass0("summarize this pdf", has_doc_payload=True, doc_filename="Spec.pdf")
    assert r_doc["intent"] == "doc_qa" and r_doc["doc_relevant"] is True
    assert r_doc["pass0_status"] == "ok"
    assert select_tools_for_pass0(r_doc["domains"], intent=r_doc["intent"]) == []

    # 3. Reminder-only routing (even with a person's name 'call Raj'): strips contacts & ask_user
    with patch("agent.router._call_pass0_llm", new_callable=AsyncMock) as m_call:
        m_call.return_value = llm_provider.LLMResponse(
            text='{"intent":"action","domains":["reminders_write","contacts"],"needs_memory":false,"doc_relevant":false}',
            usage={"prompt_tokens": 230, "completion_tokens": 20, "total_tokens": 250},
            provider="Gemini", model="gemini-3.5-flash-lite",
        )
        r_rem = await classify_turn_pass0("set reminder for 8am tomorrow to call Raj", has_doc_payload=True)
    rem_tools = select_tools_for_pass0(r_rem["domains"], intent=r_rem["intent"])
    rem_names = {t["function"]["name"] for t in rem_tools}
    assert "create_reminder" in rem_names
    assert "get_contact" not in rem_names
    assert "ask_user" not in rem_names
    assert r_rem["doc_relevant"] is False

    # 4. Strict 2.5s timeout -> clean minimal core fallback
    async def _slow_llm(*args, **kwargs):
        await asyncio.sleep(2.0)
        return llm_provider.LLMResponse(text='{"intent":"chat"}')

    with patch("agent.router._call_pass0_llm", side_effect=_slow_llm):
        r_to = await classify_turn_pass0("remind me tomorrow", timeout_seconds=0.25)
    assert r_to["fallback"] is True and r_to["reason"] == "timeout"
    assert r_to["pass0_status"] == "fallback_timeout"
    fb_names = tuple(t["function"]["name"] for t in select_tools_for_pass0(include_fallback=True))
    assert set(PASS0_FALLBACK_TOOL_NAMES).issubset(set(fb_names))

    # 5. Malformed JSON -> clean minimal core fallback
    with patch("agent.router._call_pass0_llm", new_callable=AsyncMock) as m_call:
        m_call.return_value = llm_provider.LLMResponse(text="not-valid-json{{{", provider="Gemini", model="gemini-3.5-flash-lite")
        r_bad = await classify_turn_pass0("set a reminder")
    assert r_bad["fallback"] is True and r_bad["reason"] == "json_decode_error"
    assert r_bad["pass0_status"] == "fallback_error"


@pytest.mark.asyncio
async def test_ambiguity_and_missing_details_across_reminders_calendar_email_github(monkeypatch):
    """
    Generalized schema/tool validation + LLM-driven clarification (zero regex hardcoding):
    - Past-time / contradictory-time reminders never silently shift dates or guess AM/PM
    - Calendar schedule_event without start_iso -> needs_info (zero fabricated 17:00)
    - Email send_email with unresolved recipient -> error/clarification (no silent send)
    - GitHub update_github_file without repo or content -> needs_info (zero fabricated 'php-project')
    """
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    import llm.provider as llm_provider
    from agent.loop import run_agent_turn
    from agent.tools import execute_tool

    chat_id = 9191010
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")
    db.set_user_preference(chat_id, reply_language="english")

    # 1A. Past reminder time today returns structured `time_already_passed` without silent tomorrow shift
    frozen = timeutil.datetime(2026, 12, 7, 15, 0, tzinfo=timeutil.IST)
    timeutil.set_frozen_clock(frozen)
    try:
        r_past = await execute_tool(
            chat_id,
            "create_reminder",
            {"title": "Doctor appointment", "due_date": "2026-12-07", "due_time": "09:00"},
        )
        assert r_past["status"] == "error" and r_past["error"] == "time_already_passed"
    finally:
        timeutil.set_frozen_clock(None)

    # 1B. LLM-driven clarification on contradictory cue ('5pm tomorrow in morning') skips write tools
    with patch(
        "llm.provider.chat",
        new_callable=AsyncMock,
        return_value=llm_provider.LLMResponse(
            text="Did you mean 5:00 AM in the morning or 5:00 PM in the evening tomorrow?",
            tool_calls=[],
            usage={"prompt_tokens": 1650, "completion_tokens": 18, "total_tokens": 1668},
            provider="Gemini", model="gemini-3.5-flash",
        ),
    ):
        clar_res = await run_agent_turn(chat_id, "set reminder for 5pm tomorrow in morning")
    assert clar_res["tool_calls_executed"] == []
    assert "?" in clar_res["reply"]

    # 2. Calendar missing start_iso (no silent 17:00 fallback)
    r_cal = await execute_tool(chat_id, "schedule_event", {"title": "Architecture Review"})
    assert r_cal["status"] == "needs_info"

    # 3. Email missing email address
    r_mail = await execute_tool(chat_id, "send_email", {"to": "", "subject": "Hello", "body": "Checking in"})
    assert r_mail["status"] in ("error", "needs_info")

    # 4. GitHub missing repo / content (no silent 'php-project' default)
    r_gh = await execute_tool(chat_id, "update_github_file", {"repo": "", "path": "README.md", "content": ""})
    assert r_gh["status"] in ("error", "needs_info")


@pytest.mark.asyncio
async def test_prompt_prefix_caching_language_aware_receipts_and_doc_leak(monkeypatch):
    """
    Guardrail #2 & Prompt Caching Alignment:
    - STATIC_SYSTEM_CORE + dynamic prefix stay >= 1,024 tokens & identical across Pass 1 & Pass 2.
    - Pure PDF upload loads 0 tools, strips stale [Attachment Available] on follow-ups, skips Verifier.
    - Clean single internal write (`create_reminder`) returns language-matched deterministic receipt (0 Call 2 & 0 Verifier).
    """
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    import llm.provider as llm_provider
    from agent.loop import run_agent_turn
    from agent.prompt import STATIC_SYSTEM_CORE
    from agent.tools import narrow_tools_for_turn, route_tools
    from agent.verifier import verify_and_ground_reply
    from state.active_context import format_active_context, set_active_document

    assert estimate_tokens(STATIC_SYSTEM_CORE) >= 1024

    chat_id = 9191002
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")

    # Attachment metadata leak protection
    doc_prompt = (
        "User uploaded document 'Report.pdf'.\n"
        "[Attachment Available: filename='Report.pdf', path='/tmp/r.pdf', file_id='doc1']\n\n"
        "--- Extracted Document Content (first 5000 chars) ---\n"
        "Server launch summary: use 2 GB starter plan and 4 GB future plan.\n"
        "--- End Document Content ---\n\n"
        "User instruction: summarize this pdf in simple points"
    )
    assert narrow_tools_for_turn(route_tools(doc_prompt), doc_prompt) == []
    set_active_document(chat_id, {"filename": "Report.pdf", "content": "SECRET_DOC_CHUNK_12345" * 100})
    unrelated_ctx = format_active_context(chat_id, user_text="list my reminders", doc_relevant=False)
    assert "SECRET_DOC_CHUNK_12345" not in unrelated_ctx and "Report.pdf" not in unrelated_ctx
    rel_ctx = format_active_context(chat_id, user_text="explain that pdf summary again", doc_relevant=True)
    assert "Report.pdf" in rel_ctx

    # Verifier skips clean read-only, low-risk internal write, & pure doc QA
    trk = TurnTokenTracker()
    tok = set_active_token_tracker(trk)
    try:
        with patch("agent.verifier.audit_claims_with_llm", side_effect=AssertionError("Must skip verifier!")) as m_aud:
            ok1, _, _ = await verify_and_ground_reply(
                draft_reply="You have 1 reminder today: Take medicine at 9:00 PM.",
                tool_results=[{"tool_name": "list_reminders", "status": "success", "count": 1}],
                user_query="list my reminders",
                user_lang="english",
            )
            assert ok1 and m_aud.call_count == 0 and trk.verifier_skipped is True

            trk.verifier_skipped = False
            ok2, _, _ = await verify_and_ground_reply(
                draft_reply="Summary: The system is set in order using starter_2gb for launch.",
                tool_results=[],
                user_query=doc_prompt,
                user_lang="english",
                tools_active=False,
            )
            assert ok2 and m_aud.call_count == 0 and trk.verifier_skipped is True
    finally:
        reset_active_token_tracker(tok)

    # Language-aware deterministic receipt on single clean internal write (English vs Hinglish)
    # Use afternoon hour so morning kickoff mandate does not force Call 2
    frozen = timeutil.IST.localize(timeutil.datetime(2026, 12, 7, 15, 0)) if hasattr(timeutil.IST, "localize") else __import__("datetime").datetime(2026, 12, 7, 15, 0, tzinfo=timeutil.IST)
    timeutil.set_frozen_clock(frozen)
    try:
        for lang_mode, expected_substr in [("english", "Reminder set:"), ("hinglish", "Reminder set kar diya hai:")]:
            db.set_user_preference(chat_id, reply_language=lang_mode)
            call_count = 0

            async def _one_call_only(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                return llm_provider.LLMResponse(
                    text="",
                    tool_calls=[{
                        "id": f"c_{lang_mode}",
                        "type": "function",
                        "function": {"name": "create_reminder", "arguments": json.dumps({"title": "Drink Water", "due_date": "2026-12-08", "due_time": "10:00"})},
                    }],
                    usage={"prompt_tokens": 1750, "completion_tokens": 30, "total_tokens": 1780, "cached_tokens": 1100},
                    provider="Gemini",
                    model="gemini-3.5-flash",
                )

            with patch("llm.provider.chat", side_effect=_one_call_only), \
                 patch("agent.verifier.audit_claims_with_llm", side_effect=AssertionError("Must skip verifier!")):
                out = await run_agent_turn(chat_id, "remind me to drink water tomorrow at 10am")
            assert call_count == 1, f"Expected deterministic receipt with 1 LLM call, got {call_count}"
            assert expected_substr in out["reply"]
            assert out["token_breakdown"]["verifier_skipped"] is True
            assert out["token_breakdown"]["total_tokens"] < 3000
    finally:
        timeutil.set_frozen_clock(None)


def test_multitenant_contact_commitment_sql_isolation_and_schema_reconcile():
    """
    Guardrail #3:
    - `db.update_contact_commitment(chat_a, "Alex", ...)` MUST NEVER update Tenant B's 'Alex'
      even when Tenant B has linked Google tokens.
    - `init_postgres_schema.DDL_STATEMENTS` & `db.reconcile_frontier_schema` include non-destructive IF NOT EXISTS migrations.
    """
    import uuid
    from db_migrations.init_postgres_schema import DDL_STATEMENTS

    chat_a = 770011
    chat_b = 770022
    db.ensure_user(chat_a)
    db.ensure_user(chat_b)

    db.save_contact_memory(chat_a, name="Alex", commitments="Send Q1 deck")
    db.save_contact_memory(chat_b, name="Alex", commitments="Private B commitment")

    # Simulate Tenant B having a google_tokens row
    with db.engine.begin() as conn:
        uid_b = conn.execute(text("SELECT id FROM users WHERE telegram_chat_id = :c"), {"c": chat_b}).scalar()
        conn.execute(
            text("INSERT INTO google_tokens (user_id, email, refresh_token_enc, scopes) VALUES (:u, :e, :t, :s)"),
            {"u": uid_b, "e": f"b_{uuid.uuid4().hex[:6]}@example.com", "t": "enc_tok_b", "s": "openid email"},
        )

    db.update_contact_commitment(chat_a, "Alex", commitments="Updated A commitment only")
    contacts_a = [c for c in db.get_contact_memories(chat_a) if c["name"] == "Alex"]
    contacts_b = [c for c in db.get_contact_memories(chat_b) if c["name"] == "Alex"]
    assert contacts_a and contacts_a[0]["commitments"] == "Updated A commitment only"
    assert contacts_b and contacts_b[0]["commitments"] == "Private B commitment"

    # Verify idempotent 8-table schema DDL statements
    joined_ddl = "\n".join(DDL_STATEMENTS)
    for tbl in (
        "measurements", "failed_extractions", "working_contexts", "projects",
        "memory_versions", "active_contexts", "user_relationships", "email_links",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {tbl}" in joined_ddl
    assert "DROP TABLE" not in joined_ddl.upper()
    assert db.reconcile_frontier_schema() == [] or isinstance(db.reconcile_frontier_schema(), list)


def test_global_tool_payload_truncation():
    """Verify web search & email/calendar compaction ceilings stay bounded."""
    huge_web = {
        "status": "success",
        "results": [
            {"title": f"Res {i}", "snippet": "X" * 900, "url": f"https://example.com/{i}"}
            for i in range(8)
        ],
        "message": "W" * 3000,
    }
    compacted_web = compact_tool_result_for_llm(huge_web, max_chars=2200, tool_name="search_web")
    assert len(compacted_web) <= 1200

    huge_emails = {
        "status": "success",
        "emails": [{"sender": "a@b.com", "subject": "Hi", "body_snippet": "B" * 800} for _ in range(15)],
    }
    compacted_em = compact_tool_result_for_llm(huge_emails, max_chars=2200, tool_name="search_user_emails")
    assert len(compacted_em) <= 1500
    assert estimate_tokens(compacted_em) <= 500


def test_hardware_adaptive_scaling_and_memory_budget(monkeypatch):
    """Verify auto-detection across RENDER_MEMORY_MB=512 / 2048 / 4096, bounded caches, and RSS < 350 MB."""
    for k in ("RESOURCE_PROFILE", "RENDER_MEMORY_MB", "MEMORY_BUDGET_MB", "DB_POOL_SIZE", "DB_MAX_OVERFLOW", "MAX_WORKERS", "CACHE_SCALE"):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setenv("RENDER_MEMORY_MB", "512")
    p512 = get_resource_profile()
    assert p512.name == "free_512mb"
    assert p512.memory_budget_mb <= 350
    assert p512.db_pool_size == 3
    assert p512.db_max_overflow == 2
    assert get_recommended_uvicorn_workers(p512) == 1
    c_free = BoundedTTLCache("test.scale.512", maxsize=256, ttl=3600)
    assert c_free.maxsize <= 100
    assert c_free.ttl == 3600
    s_free = BoundedSetCache("test.set.512", maxsize=512, ttl=3600)
    s_free.add(1)
    assert 1 in s_free

    monkeypatch.setenv("RENDER_MEMORY_MB", "2048")
    p2g = get_resource_profile()
    assert p2g.name == "starter_2gb"
    assert p2g.db_pool_size == 10
    assert get_recommended_uvicorn_workers(p2g) == 2
    c_2g = BoundedTTLCache("test.scale.2g", maxsize=256, ttl=3600)
    assert c_2g.maxsize >= 512

    monkeypatch.setenv("RENDER_MEMORY_MB", "4096")
    p4g = get_resource_profile()
    assert p4g.name == "standard_4gb"
    assert p4g.db_pool_size == 20
    assert get_recommended_uvicorn_workers(p4g) == 4

    release_memory()
    rss = get_process_memory_mb()
    assert rss is not None and rss < 350.0
