"""
SapticAI Golden Production Safety Regression Suite
Fast single-command pre-deploy safety check covering critical real-world journeys:
1. PDF/document summarization containing 'routes', 'minimum', 'places', 'cancel', 'hi'
2. No fake greeting hijack on document LLM outages
3. Place search with spelling typos under tight Groq budgets + long-history verifier
4. Route queries blocked from hallucinating turn-by-turn roads with dynamic Google Maps link
5. Read-only reminder status inquiries never mutate state
"""
import json
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.asyncio
async def test_golden_pdf_summary_with_tricky_keywords_never_hijacked_to_gps_or_venue():
    from agent.tools import route_tools
    from agent.verifier import verify_and_ground_reply
    from connectors.guardrails import extract_user_intent_text
    import llm.provider as llm_provider

    pdf_prompt = (
        "User uploaded document 'SapticAI_Production_Server_Requirements.pdf'.\n"
        "[Attachment Available: filename='SapticAI_Production_Server_Requirements.pdf', path='/tmp/x.pdf', file_id='f1']\n\n"
        "--- Extracted Document Content (first 5000 chars) ---\n"
        "Registered Surface: 181 FastAPI routes, 80 agent tools, Serper Places, GitHub, Notion.\n"
        "Beta free_512mb sleeps after 15 min idle. Minimum Launch: 2 GB RAM, Admin 15 min.\n"
        "Recommended Future-Proof: 4 GB RAM. Cancel anytime.\n"
        "--- End Document Content ---\n\n"
        "User instruction: summarize me the pdf in easy lanaguge"
    )

    assert extract_user_intent_text(pdf_prompt) == "summarize me the pdf in easy lanaguge"

    routed_names = {t["function"]["name"] for t in route_tools(pdf_prompt)}
    assert "list_github_repos" not in routed_names
    assert "create_notion_page" not in routed_names
    assert "find_nearby_places" not in routed_names

    summary_draft = (
        "Here is a simple summary of your server specification PDF:\n"
        "1. Minimum Launch: 2 GB RAM (starter_2gb) for always-on hosting without 15 min sleep.\n"
        "2. Future-Proof: 4 GB RAM covers 181 FastAPI routes, Admin monitoring, and heavy exports.\n"
        "3. Search & Storage: Use Serper Places, Tavily, Neon PostgreSQL, and Cloudflare R2."
    )
    audit_ok = json.dumps({
        "claims_action_done": False,
        "which_action": None,
        "claims_external_fact": False,
        "claims_route_or_travel_time": False,
        "claims_unavailable_capability": False,
        "sourced_by_tool": True,
        "reason": "Summarizes uploaded PDF document",
    })
    with patch("llm.provider.chat", new=AsyncMock(return_value=llm_provider.LLMResponse(text=audit_ok, tool_calls=[]))):
        ok, reply, viols = await verify_and_ground_reply(
            draft_reply=summary_draft,
            tool_results=[],
            user_query=pdf_prompt,
            user_lang="english",
            explicit_lang_lock=True,
        )

    assert ok is True and viols == []
    assert "Minimum Launch" in reply
    assert "live GPS navigation" not in reply


@pytest.mark.asyncio
async def test_golden_pdf_outage_never_triggers_greeting_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    from agent.loop import run_agent_turn
    import db
    import llm.provider as llm_provider

    chat_id = 77889901
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")
    db.set_user_language(chat_id, "english")

    pdf_prompt = (
        "User uploaded document 'Spec.pdf'.\n"
        "[Attachment Available: filename='Spec.pdf', path='/tmp/s.pdf', file_id='f2']\n\n"
        "--- Extracted Document Content (first 5000 chars) ---\n"
        "High-availability architecture and support guide.\n"
        "--- End Document Content ---\n\n"
        "User instruction: summarize this pdf in simple hinglish"
    )

    async def fail_all_llms(**kwargs):
        raise llm_provider.LLMError("All providers unavailable", status_code=503)

    with patch("llm.provider.chat", side_effect=fail_all_llms):
        res = await run_agent_turn(chat_id, pdf_prompt, channel="telegram")

    assert "Hey! How can I help you today?" not in res["reply"]
    assert "Hey bhai" not in res["reply"]
    assert "server traffic" in res["reply"].lower()


@pytest.mark.asyncio
async def test_golden_route_and_typos_and_status_safety():
    from agent.tools import narrow_tools_for_turn, route_tools, select_semantic_tools_for_budget
    from agent.verifier import _build_google_maps_directions_url, verify_and_ground_reply
    import llm.provider as llm_provider

    # 1. Typo restaurant discovery survives tight Groq budgets
    for q in ("best south indian resturant in jodhpur", "best south indian restont in jodhpur"):
        narrowed = narrow_tools_for_turn(route_tools(q), q)
        kept = {
            t["function"]["name"]
            for t in select_semantic_tools_for_budget([{"role": "user", "content": q}], narrowed, max_tools=8)
        }
        assert ("find_nearby_places" in kept) or ("search_web" in kept)

    # 2. Route directions always build dynamic prefilled Google Maps URL and block fabricated ETAs
    maps_link = _build_google_maps_directions_url("from Sardarpura C Road to Ratanada")
    assert "origin=Sardarpura+C+Road" in maps_link and "destination=Ratanada" in maps_link

    audit_route = json.dumps({
        "claims_action_done": False,
        "which_action": None,
        "claims_external_fact": True,
        "claims_route_or_travel_time": True,
        "claims_unavailable_capability": False,
        "sourced_by_tool": False,
        "reason": "Fabricated ETA",
    })
    with patch("llm.provider.chat", new=AsyncMock(side_effect=[
        llm_provider.LLMResponse(text=audit_route, tool_calls=[]),
        llm_provider.LLMResponse(text="Check https://www.google.com/maps/dir/?api=1 for live directions.", tool_calls=[]),
    ])):
        ok, rev, _ = await verify_and_ground_reply(
            draft_reply="Go via Circuit House Road in 10 mins.",
            tool_results=[],
            user_query="from Sardarpura C Road to Ratanada",
            user_lang="english",
            explicit_lang_lock=True,
        )
    assert ok is False and "origin=Sardarpura+C+Road" in rev

    # 3. Reminder status inquiry strips write schemas
    q_rem = "have u set my reminder for today at 5pm?"
    rem_names = {t["function"]["name"] for t in narrow_tools_for_turn(route_tools(q_rem), q_rem)}
    assert {"list_reminders", "get_schedule"} <= rem_names
    assert "create_reminder" not in rem_names
