"""
Comprehensive regression & verification suite for the 6-pillar SapticAI refactor:
1. Global token/history sliding window & attachment leak prevention
2. Zero-tool doc summarization, clean list_reminders routing, and smart verifier skip
3. Contradictory time clarification guard ('5pm tomorrow in morning', '9am tonight')
4. Global tool payload truncation (search_web <= 1200 chars, email/cal <= 1500 chars)
5. Hardware-adaptive scaling (512 MB vs 2 GB vs 4 GB) & RSS < 350 MB
"""
import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from core import timeutil
from core.cache import BoundedTTLCache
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
async def test_contradictory_time_triggers_clarification_instead_of_writing(monkeypatch):
    """'5pm tomorrow in morning' & '9am tonight' trigger clarification without saving a reminder."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    import db
    from agent.tools import execute_tool

    chat_id = 9191001
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")

    before_items = db.items_for_date(chat_id, timeutil.today(timeutil.IST))

    res = await execute_tool(
        chat_id,
        "create_reminder",
        {"title": "Doctor Appointment", "due_date": "tomorrow", "due_time": "17:00"},
        user_context={"user_text": "remind me for doctor appointment 5pm tomorrow in morning"},
    )
    assert res["status"] == "needs_info"
    assert res["clarification_required"] is True
    assert res["error"] == "contradictory_time_cues"
    assert "AM" in res["message"] and "PM" in res["message"]

    res2 = await execute_tool(
        chat_id,
        "create_reminder",
        {"title": "Call Raj", "due_date": "today", "due_time": "09:00"},
        user_context={"user_text": "remind me to call Raj at 9am tonight"},
    )
    assert res2["status"] == "needs_info"
    assert res2["error"] == "contradictory_time_cues"

    # Non-contradictory multi-event turn stays allowed
    assert timeutil.detect_contradictory_time_cues("morning 7am gym and evening 6pm call") is None

    # Confirm zero reminders created
    tmrw = timeutil.today(timeutil.IST)
    after_today = db.items_for_date(chat_id, tmrw)
    assert len(after_today) == len(before_items)


@pytest.mark.asyncio
async def test_verifier_skip_routing_and_token_budget(monkeypatch):
    """
    Confirm:
    - create_reminder & list_reminders skip LLM verifier and keep turn < 7,500 tokens
    - list_reminders does not pull get_contact
    - PDF summarization loads 0 tools and skips LLM verifier
    - last_document / attachment metadata does not leak into unrelated follow-ups
    """
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    import db
    import llm.provider as llm_provider
    from agent.loop import run_agent_turn
    from agent.tools import narrow_tools_for_turn, route_tools
    from agent.verifier import verify_and_ground_reply
    from state.active_context import format_active_context, set_active_document

    chat_id = 9191002
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")

    # 1. Pure PDF upload summarization -> 0 tools + skips LLM verifier
    doc_prompt = (
        "User uploaded document 'Report.pdf'.\n"
        "[Attachment Available: filename='Report.pdf', path='/tmp/r.pdf', file_id='doc1']\n\n"
        "--- Extracted Document Content (first 5000 chars) ---\n"
        "Server launch summary: use 2 GB starter plan and 4 GB future plan.\n"
        "--- End Document Content ---\n\n"
        "User instruction: summarize this pdf in simple points"
    )
    narrow_doc = narrow_tools_for_turn(route_tools(doc_prompt), doc_prompt)
    assert narrow_doc == []

    # Set active document, then check unrelated query has ZERO leaked document excerpt
    set_active_document(chat_id, {"filename": "Report.pdf", "content": "SECRET_DOC_CHUNK_12345" * 100})
    unrelated_ctx = format_active_context(chat_id, user_text="list my reminders")
    assert "SECRET_DOC_CHUNK_12345" not in unrelated_ctx
    assert "Report.pdf" not in unrelated_ctx
    rel_ctx = format_active_context(chat_id, user_text="explain that pdf summary again")
    assert "Report.pdf" in rel_ctx

    # 2. list_reminders excludes get_contact
    rem_tools = narrow_tools_for_turn(route_tools("list my reminders"), "list my reminders")
    rem_names = {t["function"]["name"] for t in rem_tools}
    assert "list_reminders" in rem_names
    assert "get_contact" not in rem_names

    # 3. Verifier skips clean read-only (list_reminders), clean low-risk write (create_reminder), & pure doc summary
    trk = TurnTokenTracker()
    tok = set_active_token_tracker(trk)
    try:
        with patch("agent.verifier.audit_claims_with_llm", side_effect=AssertionError("Must skip verifier!")) as m_aud:
            ok1, _, _ = await verify_and_ground_reply(
                draft_reply="You have 1 reminder today: Take medicine at 9:00 PM.",
                tool_results=[{"tool_name": "list_reminders", "status": "success", "count": 1, "reminders": [{"title": "Take medicine"}]}],
                user_query="list my reminders",
                user_lang="english",
            )
            assert ok1 and m_aud.call_count == 0 and trk.verifier_skipped is True

            trk.verifier_skipped = False
            ok2, _, _ = await verify_and_ground_reply(
                draft_reply="Reminder set for Medicine tomorrow at 9:00 AM.",
                tool_results=[{"tool_name": "create_reminder", "status": "success", "title": "Medicine"}],
                user_query="remind me for medicine tomorrow at 9am",
                user_lang="english",
            )
            assert ok2 and m_aud.call_count == 0 and trk.verifier_skipped is True

            trk.verifier_skipped = False
            ok3, _, _ = await verify_and_ground_reply(
                draft_reply="Summary: Use starter_2gb for launch and standard_4gb for growth.",
                tool_results=[],
                user_query=doc_prompt,
                user_lang="english",
                tools_active=False,
            )
            assert ok3 and m_aud.call_count == 0 and trk.verifier_skipped is True
    finally:
        reset_active_token_tracker(tok)

    # 4. End-to-end turn token budget (< 7,500 tokens) & verifier skip on create_reminder
    scripted = [
        llm_provider.LLMResponse(
            text="",
            tool_calls=[{"id": "c1", "type": "function", "function": {"name": "create_reminder", "arguments": json.dumps({"title": "Drink Water", "due_date": "tomorrow", "due_time": "10:00"})}}],
            usage={"prompt_tokens": 1800, "completion_tokens": 35, "total_tokens": 1835, "cached_tokens": 900},
            provider="Gemini",
            model="gemini-3.5-flash",
        ),
        llm_provider.LLMResponse(
            text="Reminder set for Drink Water tomorrow at 10:00 AM.",
            tool_calls=[],
            usage={"prompt_tokens": 1950, "completion_tokens": 18, "total_tokens": 1968, "cached_tokens": 1200},
            provider="Gemini",
            model="gemini-3.5-flash",
        ),
    ]
    with patch("llm.provider.chat", side_effect=scripted), \
         patch("agent.verifier.audit_claims_with_llm", side_effect=AssertionError("Must skip verifier on create_reminder!")):
        out = await run_agent_turn(chat_id, "remind me to drink water tomorrow at 10am")
    assert out["token_breakdown"]["verifier_skipped"] is True
    assert out["token_breakdown"]["total_tokens"] < 7500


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
    """Verify auto-detection across 512 MB / 2 GB / 4 GB and RSS < 350 MB."""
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
    assert c_free.ttl <= 300.0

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
