"""
Comprehensive Verification Suite for SapticAI's 7 Token Optimization & Observability Pillars:
1. Static/Dynamic Prompt Split + Cross-Provider Prompt Caching (Gemini, OpenAI, Anthropic, Groq)
2. Slim Semantic JIT Tool Routing (18 lean core tools + targeted domain activation)
3. Provider-Agnostic Nano/Fast Tier Routing & Cost/Savings Accounting (zero hardcoding)
4. Tool Output Compaction preserving URLs/facts without raw HTML/log bloat
5. Adaptive Output Token Budget + Pure-Ack Tool Stripping (concise replies preserved)
6. Zero-Waste Grounding Verifier Skip on clean short tool confirmations (preserving hallucination & language guards)
7. Per-Component Token Breakdown Persistence & /admin Observability Telemetry
"""
import json
from unittest.mock import AsyncMock, patch
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import db
import llm.provider as llm_provider
from core.token_budget import (
    TurnTokenTracker,
    compact_tool_result_for_llm,
    estimate_cost_and_savings,
    estimate_tokens,
    extract_cached_tokens,
    resolve_model_pricing,
    set_active_token_tracker,
    reset_active_token_tracker,
)
from agent.prompt import STATIC_SYSTEM_CORE, build_prompt_pair, get_jit_domain_rules
from agent.tools import CORE_TOOL_NAMES, route_tools
from agent.verifier import verify_and_ground_reply
from agent.loop import run_agent_turn
from connectors.trace import log_turn_trace
from main import app


@pytest.mark.asyncio
async def test_static_prefix_byte_identical_across_users_and_cache_eligible():
    """Pillar 1: STATIC_SYSTEM_CORE must remain byte-identical and >= 1,024 tokens for prompt caching."""
    c1, c2 = 881001, 881002
    db.ensure_user(c1)
    db.ensure_user(c2)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE users SET first_name = 'Aarav', language = 'english' WHERE telegram_chat_id = :c"), {"c": c1})
        conn.execute(text("UPDATE users SET first_name = 'Priya', language = 'hinglish' WHERE telegram_chat_id = :c"), {"c": c2})

    s1, d1 = await build_prompt_pair(c1, "hello", activated_tool_names=set(CORE_TOOL_NAMES))
    s2, d2 = await build_prompt_pair(c2, "send @Rahul on slack to check PR", activated_tool_names=set(CORE_TOOL_NAMES) | {"send_targeted_mention_message", "generate_payment_qr"})

    assert s1 == s2 == STATIC_SYSTEM_CORE
    assert estimate_tokens(STATIC_SYSTEM_CORE) >= 1024
    assert "Aarav" in d1 and "Priya" in d2
    assert "ACTIVE DOMAIN RULES:" not in d1
    assert "Mentions & Phone Rule" in d2 and "Payments & Debt Rule" in d2
    assert get_jit_domain_rules(set(CORE_TOOL_NAMES)) == ""


def test_slim_core_tools_and_semantic_domain_activation():
    """Pillar 2: Core tools stay <= 20; specialized domains activate ONLY when requested."""
    assert len(CORE_TOOL_NAMES) <= 20
    baseline_tools = route_tools("kal 5 baje gym ka reminder laga do")
    baseline_names = {t["function"]["name"] for t in baseline_tools}
    assert len(baseline_names) <= 20
    assert "manage_invites" not in baseline_names
    assert "track_travel_booking" not in baseline_names
    assert "generate_payment_qr" not in baseline_names

    # Mentions + phone trigger
    mention_names = {t["function"]["name"] for t in route_tools("tell @amit +919876543210 to review this")}
    assert "send_targeted_mention_message" in mention_names
    assert "link_user_phone_number" in mention_names

    # Invite trigger: must NOT pull UPI QR or Mentions or Integrations
    invite_names = {t["function"]["name"] for t in route_tools("give me my invite link")}
    assert "manage_invites" in invite_names
    assert "generate_payment_qr" not in invite_names
    assert "send_targeted_mention_message" not in invite_names

    # Meeting w/ 'document verification': must NOT pull Drive or PDF bloat
    meet_names = {t["function"]["name"] for t in route_tools("Schedule a meeting for me with Devender at 5 PM today regarding document verification.")}
    assert "schedule_event" in meet_names
    assert "upload_to_drive" not in meet_names
    assert "generate_pdf" not in meet_names

    # Email w/ 'report' & 'timeline': must NOT pull Mentions, Timezone, or PDF
    email_names = {t["function"]["name"] for t in route_tools("Send an email to Devender about the quarterly report and project timeline")}
    assert "send_email" in email_names and "search_user_emails" in email_names
    assert "send_targeted_mention_message" not in email_names
    assert "set_user_timezone" not in email_names

    # PDF gen: must NOT pull UPI QR ('generate')
    pdf_names = {t["function"]["name"] for t in route_tools("generate a PDF summary of my AI project")}
    assert "generate_pdf" in pdf_names
    assert "generate_payment_qr" not in pdf_names

    # Multi-item brain dump
    bd_names = {t["function"]["name"] for t in route_tools("kal car service 10 baje, call Rohit at 12, and pay 1500 electricity bill")}
    assert "process_brain_dump" in bd_names

    # Travel + Expense + Drive triggers
    assert "track_travel_booking" in {t["function"]["name"] for t in route_tools("track my PNR Indigo 6E-204 flight")}
    assert "log_expense" in {t["function"]["name"] for t in route_tools("log expense 450 rs dinner kharcha")}
    assert "upload_to_drive" in {t["function"]["name"] for t in route_tools("upload pdf to my Google Drive folder")}


def test_cross_provider_cache_extraction_pricing_and_nano_tiers(monkeypatch):
    """Pillar 3 & 4: Uniform cache accounting, dynamic env pricing overrides, and nano routing across providers."""
    assert extract_cached_tokens({"prompt_tokens_details": {"cached_tokens": 1200}}, "OpenAI") == 1200
    assert extract_cached_tokens({"cachedContentTokenCount": 950}, "Gemini") == 950
    assert extract_cached_tokens({"cache_read_input_tokens": 1400}, "Anthropic") == 1400

    monkeypatch.setenv("MODEL_PRICING_OVERRIDES_JSON", json.dumps({"custom-nano": [0.20, 0.02, 0.80]}))
    assert resolve_model_pricing("custom-nano", "OpenAI") == (0.20, 0.02, 0.80)
    cost, savings = estimate_cost_and_savings("OpenAI", "custom-nano", prompt_tokens=2000, completion_tokens=500, cached_tokens=1000)
    # 1000 uncached * 0.20/1M + 1000 cached * 0.02/1M + 500 out * 0.80/1M = 0.0002 + 0.00002 + 0.0004 = 0.00062
    assert cost == pytest.approx(0.00062, abs=1e-6)
    assert savings == pytest.approx(0.00018, abs=1e-6)

    # Nano model candidate check across configured providers
    g_cands = llm_provider.select_models_for_tier(llm_provider.GeminiProvider(api_key="x"), "nano")
    o_cands = llm_provider.select_models_for_tier(llm_provider.OpenAIProvider(api_key="x"), "nano")
    a_cands = llm_provider.select_models_for_tier(llm_provider.AnthropicProvider(api_key="x"), "nano")
    q_cands = llm_provider.select_models_for_tier(llm_provider.GroqProvider(api_key="x"), "nano")
    assert any("lite" in m for m in g_cands)
    assert any("nano" in m or "mini" in m for m in o_cands)
    assert any("haiku" in m for m in a_cands)
    assert any("8b" in m or "20b" in m for m in q_cands)


@pytest.mark.asyncio
async def test_anthropic_provider_attaches_ephemeral_cache_control():
    """Verify AnthropicProvider automatically marks STATIC_SYSTEM_CORE with cache_control ephemeral."""
    captured = {}

    class DummyResp:
        status_code = 200
        def json(self):
            return {
                "content": [{"type": "text", "text": "Confirmed."}],
                "usage": {"input_tokens": 1500, "output_tokens": 12, "cache_read_input_tokens": 1200},
            }

    class DummyClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            captured["payload"] = json
            return DummyResp()

    prov = llm_provider.AnthropicProvider(api_key="test-ant-key")
    sys_msg = STATIC_SYSTEM_CORE + "\n\nRUNTIME SESSION & CONTEXT:\nUser: Test | Today: 2026-12-05"
    resp = await prov.chat(
        messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": "hi"}],
        client=DummyClient(),
        max_tokens=120,
    )
    sys_blocks = captured["payload"]["system"]
    assert len(sys_blocks) == 2
    assert sys_blocks[0].get("cache_control") == {"type": "ephemeral"}
    assert "cache_control" not in sys_blocks[1]
    assert resp.usage["cached_tokens"] == 1200


def test_tool_output_compaction_caps_bloat_while_keeping_urls():
    """Pillar 5: Bulky raw_content/html payloads are trimmed cleanly without losing structured fields."""
    raw = {
        "status": "success",
        "title": "AI Summit",
        "url": "https://example.com/summit",
        "raw_content": "X" * 6000,
        "results": [{"title": f"Item {i}"} for i in range(25)],
    }
    compacted = compact_tool_result_for_llm(raw, max_chars=2200)
    assert len(compacted) <= 2200
    assert "https://example.com/summit" in compacted
    assert "Item 0" in compacted


@pytest.mark.asyncio
async def test_verifier_zero_waste_skip_vs_safety_enforcement():
    """Pillar 6: Clean short tool confirmation skips extra LLM verifier call; ungrounded/Hinglish leak is STILL caught."""
    trk = TurnTokenTracker()
    tok = set_active_token_tracker(trk)
    try:
        async def _mock_verifier_chat(messages=None, **kwargs):
            sys_m = (messages[0]["content"] if messages else "").lower()
            if "translate/rewrite" in sys_m or "revising a draft" in sys_m:
                return llm_provider.LLMResponse(text="Done! Your reminder is set for 5:00 PM.", provider="Gemini", model="gemini-2.5-flash-lite")
            return llm_provider.LLMResponse(
                text=json.dumps({"claims_action_done": True, "which_action": "schedule", "has_ungrounded_claims": False, "ungrounded_reason": ""}),
                provider="Gemini",
                model="gemini-2.5-flash-lite",
            )

        with patch("llm.provider.chat", side_effect=_mock_verifier_chat) as mock_llm:
            ok, reply, viols = await verify_and_ground_reply(
                draft_reply="Done! Reminder set for 5:00 PM.",
                tool_results=[{"action": "create_reminder", "status": "success", "title": "Gym", "due_time": "17:00"}],
                user_query="set gym reminder 5pm",
                allow_llm=True,
                user_lang="english",
                explicit_lang_lock=True,
            )
            assert ok is True
            assert viols == []
            assert trk.verifier_skipped is True
            assert mock_llm.call_count == 0

            # Hinglish leak in locked English MUST still be caught & fixed without blindly skipping!
            ok2, reply2, viols2 = await verify_and_ground_reply(
                draft_reply="Done bhai! Aapka reminder set kar diya hai 5 baje ke liye.",
                tool_results=[{"action": "create_reminder", "status": "success", "title": "Gym", "due_time": "17:00"}],
                user_query="set gym reminder 5pm",
                allow_llm=True,
                user_lang="english",
                explicit_lang_lock=True,
            )
            assert ok2 is False or "bhai" not in reply2.lower()
            assert any("hinglish" in v.lower() for v in viols2)

            # Fake Meet link hallucination MUST still be intercepted!
            ok3, _, viols3 = await verify_and_ground_reply(
                draft_reply="Meeting scheduled: https://meet.google.com/abc-defg-hij",
                tool_results=[],
                user_query="schedule a google meet tomorrow",
                allow_llm=True,
                user_lang="english",
                explicit_lang_lock=False,
            )
            assert ok3 is False
            assert len(viols3) >= 1
    finally:
        reset_active_token_tracker(tok)


@pytest.mark.asyncio
async def test_loop_adaptive_max_tokens_pure_ack_and_trace_telemetry(monkeypatch):
    """Pillar 5 + 7: Pure ack strips tools + caps max_tokens=180; detailed ask allows 1024; trace & /admin expose breakdown."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    chat_id = 881099
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")
    from state.pending import cancel_pending_action
    cancel_pending_action(chat_id)

    seen_calls = []

    async def fake_chat(messages=None, tools=None, max_tokens=None, stage=None, **kwargs):
        seen_calls.append({"tools": tools, "max_tokens": max_tokens, "stage": stage, "sys": messages[0]["content"]})
        return llm_provider.LLMResponse(
            text="You're welcome!",
            tool_calls=[],
            usage={"prompt_tokens": 1600, "completion_tokens": 6, "total_tokens": 1606, "cached_tokens": 1300},
            provider="Gemini",
            model="gemini-3.5-flash",
        )

    with patch("llm.provider.chat", side_effect=fake_chat):
        res_ack = await run_agent_turn(chat_id, "hi", channel="web")

    assert seen_calls[0]["tools"] is None
    assert seen_calls[0]["max_tokens"] == 180
    tb = res_ack["token_breakdown"]
    assert tb["system_static_tokens"] >= 1024
    assert tb["tool_schema_tokens"] == 0
    assert tb["cached_tokens"] == 1300
    assert tb["cache_hit_pct"] > 50.0

    # Verify task benchmark & health classifier
    from core.token_budget import evaluate_turn_token_health
    bm_ok = evaluate_turn_token_health("hi", [], prompt_tokens=1950, completion_tokens=11, total_tokens=1961, token_breakdown={"tool_schema_tokens": 0, "verifier_skipped": True})
    assert bm_ok["task_type"] == "greeting_ack"
    assert bm_ok["health"] == "optimal"
    bm_heavy = evaluate_turn_token_health("hi", [], prompt_tokens=5213, completion_tokens=11, total_tokens=5224, token_breakdown={"tool_schema_tokens": 3135})
    assert bm_heavy["health"] == "over_budget"
    assert "3,135" in bm_heavy["diagnosis"]

    # Detailed query retains tools and allows full 1024 max_tokens
    seen_calls.clear()
    with patch("llm.provider.chat", side_effect=fake_chat):
        await run_agent_turn(chat_id, "list all my reminders in detail please", channel="web")
    assert seen_calls[0]["tools"] is not None and len(seen_calls[0]["tools"]) <= 28
    assert seen_calls[0]["max_tokens"] == 1024

    # 'how are you' strips tools cleanly just like 'hi'
    seen_calls.clear()
    with patch("llm.provider.chat", side_effect=fake_chat):
        res_hru = await run_agent_turn(chat_id, "how are you", channel="web")
    assert seen_calls[0]["tools"] is None and seen_calls[0]["max_tokens"] == 180
    assert res_hru["token_breakdown"]["tool_schema_tokens"] == 0

    # Multi-step meeting turn: get_contact -> schedule_event -> Call 3 MUST drop tools (is_terminal_synthesis)
    multi_calls = []

    async def fake_meeting_chat(messages=None, tools=None, stage=None, **kwargs):
        if stage not in ("main", "synthesis"):
            return llm_provider.LLMResponse(
                text="{}",
                tool_calls=[],
                usage={"prompt_tokens": 50, "completion_tokens": 2, "total_tokens": 52},
                provider="Gemini", model="gemini-3.5-flash-lite",
            )
        idx = len(multi_calls)
        multi_calls.append({"tools": tools, "stage": stage})
        if idx == 0:
            return llm_provider.LLMResponse(
                text="",
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "get_contact", "arguments": "{\"name_or_alias\":\"Devender\"}"}}],
                usage={"prompt_tokens": 3500, "completion_tokens": 20, "total_tokens": 3520},
                provider="Gemini", model="gemini-3.5-flash-lite",
            )
        if idx == 1:
            return llm_provider.LLMResponse(
                text="",
                tool_calls=[{"id": "c2", "type": "function", "function": {"name": "schedule_event", "arguments": "{\"title\":\"Document Verification\",\"start_iso\":\"2026-12-06T17:00:00+05:30\"}"}}],
                usage={"prompt_tokens": 3700, "completion_tokens": 25, "total_tokens": 3725},
                provider="Gemini", model="gemini-3.5-flash-lite",
            )
        return llm_provider.LLMResponse(
            text="Meeting scheduled with Devender at 5:00 PM.",
            tool_calls=[],
            usage={"prompt_tokens": 1800, "completion_tokens": 12, "total_tokens": 1812, "cached_tokens": 1346},
            provider="Gemini", model="gemini-3.5-flash-lite",
        )

    with patch("llm.provider.chat", side_effect=fake_meeting_chat), \
         patch("agent.loop.execute_tool", new_callable=AsyncMock, side_effect=[
             {"status": "success", "tool_name": "get_contact", "contacts": [{"name": "Devender", "email": "dev@example.com"}]},
             {"status": "success", "tool_name": "schedule_event", "title": "Document Verification", "start_iso": "2026-12-06T17:00:00+05:30"},
         ]):
        await run_agent_turn(chat_id, "Schedule a meeting for me with Devender at 5 PM today regarding document verification.", channel="web")

    assert len(multi_calls) == 3
    assert multi_calls[0]["tools"] is not None
    assert multi_calls[1]["tools"] is not None
    assert multi_calls[2]["tools"] is None and multi_calls[2]["stage"] == "synthesis"

    # Persist trace directly and inspect via /api/v1/admin/overview + /traces
    tid = log_turn_trace(
        chat_id=chat_id,
        message="hi",
        tools_called=[],
        tool_results=[],
        guard_results={"is_grounded": True, "violations": []},
        latency_ms=110,
        tokens=1606,
        reply_path="tool_calling_v2",
        provider="Gemini",
        model="gemini-3.5-flash",
        llm_calls=1,
        prompt_tokens=1600,
        completion_tokens=6,
        cached_tokens=1300,
        token_breakdown=tb,
        assistant_reply="Hey! How can I help today?",
    )
    assert tid.startswith("tr_")

    from api.v1.admin import _ensure_admin_tables, _issue_admin_token, _hash_password
    monkeypatch.setenv("ENABLE_ADMIN_PANEL", "true")
    monkeypatch.delenv("ADMIN_ALLOWED_IPS", raising=False)
    _ensure_admin_tables()
    with db.engine.begin() as conn:
        row = conn.execute(db.text("SELECT id, username, COALESCE(session_version, 1) FROM admin_accounts WHERE username = 'token_admin'")).fetchone()
        if not row:
            conn.execute(
                db.text("INSERT INTO admin_accounts (username, display_name, password_hash, role, is_active, session_version) VALUES ('token_admin', 'Token Admin', :ph, 'superadmin', 1, 1)"),
                {"ph": _hash_password("StrongTestPass!123")},
            )
            row = conn.execute(db.text("SELECT id, username, COALESCE(session_version, 1) FROM admin_accounts WHERE username = 'token_admin'")).fetchone()
    client = TestClient(app)
    token = _issue_admin_token(int(row[0]), str(row[1]), session_version=int(row[2]))
    headers = {"Authorization": f"Bearer {token}"}

    r_ov = client.get("/api/v1/admin/overview", headers=headers)
    assert r_ov.status_code == 200
    ov_data = r_ov.json()
    tt = ov_data["token_telemetry"]
    assert tt["total_cached_tokens"] >= 1300
    assert tt["stage_totals"]["system_static_tokens"] >= 1024
    assert tt["cache_savings_usd"] > 0
    assert len(tt["benchmarks"]) >= 5
    assert len(tt["recent_prompt_audits"]) >= 1
    assert "ideal_range_label" in tt["recent_prompt_audits"][0]
    assert tt["recent_prompt_audits"][0]["assistant_reply"] == "Hey! How can I help today?"

    r_tr = client.get("/api/v1/admin/traces?limit=10", headers=headers)
    assert r_tr.status_code == 200
    matching = [x for x in r_tr.json()["traces"] if x["trace_id"] == tid]
    assert len(matching) == 1
    assert matching[0]["cached_tokens"] == 1300
    assert matching[0]["token_breakdown"]["system_static_tokens"] >= 1024
    assert matching[0]["benchmark"]["task_type"] == "greeting_ack"
    assert matching[0]["assistant_reply"] == "Hey! How can I help today?"


def test_domain_narrowing_prunes_unrelated_schemas_safely():
    """Domain narrowing keeps tiny single-domain toolsets for utility turns while preserving compound & core guarantees."""
    from agent.tools import route_tools, narrow_tools_for_turn

    # Weather turn narrows strictly down to get_weather + essentials (<= 4 tools)
    w_routed = route_tools("johdpur weather kya h")
    w_narrow = narrow_tools_for_turn(w_routed, "johdpur weather kya h")
    w_names = {t["function"]["name"] for t in w_narrow}
    assert "get_weather" in w_names
    assert len(w_names) <= 4
    assert "execute_python_code" not in w_names
    assert "create_meeting" not in w_names

    # Connect Google narrows strictly down to integration tools + essentials (<= 5 tools)
    g_routed = route_tools("connct google")
    g_narrow = narrow_tools_for_turn(g_routed, "connct google")
    g_names = {t["function"]["name"] for t in g_narrow}
    assert "connect_integration" in g_names
    assert len(g_names) <= 5
    assert "execute_python_code" not in g_names

    # Pure email turn keeps email + contact tools without python/calendar bloat
    e_routed = route_tools("check my unread emails")
    e_narrow = narrow_tools_for_turn(e_routed, "check my unread emails")
    e_names = {t["function"]["name"] for t in e_narrow}
    assert {"search_user_emails", "send_email", "get_contact"} <= e_names
    assert "execute_python_code" not in e_names

    # Compound multi-domain turn keeps full safety net
    c_routed = route_tools("check weather in Delhi and remind me to carry umbrella at 6pm")
    c_narrow = narrow_tools_for_turn(c_routed, "check weather in Delhi and remind me to carry umbrella at 6pm")
    c_names = {t["function"]["name"] for t in c_narrow}
    assert "get_weather" in c_names and "create_reminder" in c_names


@pytest.mark.asyncio
async def test_deterministic_structured_verifier_skip_and_hallucination_guards():
    """Weather/OAuth deterministic verifier skips LLM when numbers & URLs match verbatim, but catches hallucinations."""
    from agent.verifier import verify_and_ground_reply
    from core.token_budget import TurnTokenTracker, set_active_token_tracker, reset_active_token_tracker

    trk = TurnTokenTracker()
    tok = set_active_token_tracker(trk)
    try:
        # 1. Exact weather numbers -> verifier skipped cleanly with zero LLM call
        weather_tr = [{"tool_name": "get_weather", "status": "success", "city": "Jodhpur", "temp_c": 26.5, "min_c": 14.5, "max_c": 27.5, "wind_kmh": 6.3}]
        with patch("agent.verifier.audit_claims_with_llm", side_effect=AssertionError("Should skip LLM verifier!")) as m_audit:
            ok, rep, viols = await verify_and_ground_reply(
                draft_reply="Jodhpur temperature is 26.5°C (Min: 14.5°C, Max: 27.5°C) with 6.3 km/h wind.",
                tool_results=weather_tr,
                user_query="johdpur weather kya h",
                user_lang="english",
            )
            assert ok and m_audit.call_count == 0
            assert trk.verifier_skipped is True

        # 2. Hallucinated weather temp (39.0°C vs 26.5°C) MUST NOT skip and MUST invoke LLM audit
        with patch("agent.verifier.audit_claims_with_llm", new_callable=AsyncMock, return_value={
            "claims_action_done": False, "which_action": None, "claims_external_fact": True,
            "claims_route_or_travel_time": False, "claims_unavailable_capability": False,
            "sourced_by_tool": False, "reason": "Temperature mismatch",
        }) as m_audit2, patch("agent.verifier.rewrite_reply_with_grounding", new_callable=AsyncMock, return_value="Jodhpur is 26.5°C."):
            ok2, _, viols2 = await verify_and_ground_reply(
                draft_reply="Jodhpur temperature right now is 39.0°C.",
                tool_results=weather_tr,
                user_query="johdpur weather kya h",
                user_lang="english",
            )
            assert m_audit2.call_count == 1
            assert not ok2

        # 3. Connect integration URL mismatch MUST trigger LLM verifier, whereas verbatim URL skips cleanly
        oauth_tr = [{"tool_name": "connect_integration", "status": "success", "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?state=real123"}]
        with patch("agent.verifier.audit_claims_with_llm", side_effect=AssertionError("Should skip on exact URL!")) as m_audit3:
            ok3, _, _ = await verify_and_ground_reply(
                draft_reply="Click here to connect: https://accounts.google.com/o/oauth2/v2/auth?state=real123",
                tool_results=oauth_tr,
                user_query="connct google",
                user_lang="english",
            )
            assert ok3 and m_audit3.call_count == 0

        with patch("agent.verifier.audit_claims_with_llm", new_callable=AsyncMock, return_value={
            "claims_action_done": False, "which_action": None, "claims_external_fact": True,
            "sourced_by_tool": False, "reason": "Fake URL",
        }) as m_audit4, patch("agent.verifier.rewrite_reply_with_grounding", new_callable=AsyncMock, return_value="Click here: https://accounts.google.com/o/oauth2/v2/auth?state=real123"):
            ok4, rep4, _ = await verify_and_ground_reply(
                draft_reply="Click here: https://evil-phish.example.com/auth",
                tool_results=oauth_tr,
                user_query="connct google",
                user_lang="english",
            )
            assert not ok4
            assert "evil-phish" not in rep4
            assert m_audit4.call_count <= 1
    finally:
        reset_active_token_tracker(tok)


@pytest.mark.asyncio
async def test_lean_synthesis_and_direct_oauth_return_slash_tokens(monkeypatch):
    """Weather uses Lean Synthesis on Call 2 (~140 tok sys) & OAuth Connect returns directly after Call 1."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    chat_id = 881122
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")

    # A) Weather query: Call 1 = full cached core + narrow tools (<=4); Call 2 = lean sys (<< 800 chars) & skipped verifier
    w_calls = []

    async def fake_weather_chat(messages=None, tools=None, stage=None, **kwargs):
        if stage not in ("main", "synthesis"):
            return llm_provider.LLMResponse(
                text="{}", tool_calls=[], usage={"prompt_tokens": 20, "completion_tokens": 2, "total_tokens": 22},
                provider="Gemini", model="gemini-3.5-flash-lite",
            )
        w_calls.append({"tools": tools, "stage": stage, "sys": messages[0]["content"], "msg_count": len(messages)})
        if len(w_calls) == 1:
            return llm_provider.LLMResponse(
                text="",
                tool_calls=[{"id": "w1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Jodhpur\"}"}}],
                usage={"prompt_tokens": 2200, "completion_tokens": 18, "total_tokens": 2218, "cached_tokens": 1346},
                provider="Gemini", model="gemini-3.5-flash",
            )
        return llm_provider.LLMResponse(
            text="Jodhpur weather right now is 26.5°C with a clear sky.",
            tool_calls=[],
            usage={"prompt_tokens": 420, "completion_tokens": 15, "total_tokens": 435},
            provider="Gemini", model="gemini-3.5-flash-lite",
        )

    with patch("llm.provider.chat", side_effect=fake_weather_chat), \
         patch("agent.loop.execute_tool", new_callable=AsyncMock, return_value={
             "tool_name": "get_weather", "status": "success", "city": "Jodhpur", "temp_c": 26.5, "condition": "Clear sky"
         }):
        res_w = await run_agent_turn(chat_id, "johdpur weather kya h", channel="web")

    assert len(w_calls) == 2
    assert len(w_calls[0]["tools"]) <= 4
    assert w_calls[1]["tools"] is None and w_calls[1]["stage"] == "synthesis"
    # Prompt-Caching Alignment: preserve immutable prefix across Call 1 and Call 2
    assert w_calls[1]["sys"] == w_calls[0]["sys"]
    assert res_w["token_breakdown"]["verifier_skipped"] is True

    # B) Connect Google: Direct Deterministic OAuth URL return -> strictly 1 LLM call!
    g_calls = []

    async def fake_connect_chat(messages=None, tools=None, stage=None, **kwargs):
        if stage not in ("main", "synthesis"):
            return llm_provider.LLMResponse(
                text="{}", tool_calls=[], usage={"prompt_tokens": 20, "completion_tokens": 2, "total_tokens": 22},
                provider="Gemini", model="gemini-3.5-flash-lite",
            )
        g_calls.append({"tools": tools, "stage": stage})
        return llm_provider.LLMResponse(
            text="",
            tool_calls=[{"id": "g1", "type": "function", "function": {"name": "connect_integration", "arguments": "{\"service\":\"google\"}"}}],
            usage={"prompt_tokens": 2400, "completion_tokens": 18, "total_tokens": 2418, "cached_tokens": 1346},
            provider="Gemini", model="gemini-3.5-flash",
        )

    with patch("llm.provider.chat", side_effect=fake_connect_chat), \
         patch("agent.loop.execute_tool", new_callable=AsyncMock, return_value={
             "tool_name": "connect_integration", "status": "success", "service": "google",
             "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?client_id=test",
             "message": "Google account connect karne ke liye link open karein: https://accounts.google.com/o/oauth2/v2/auth?client_id=test",
         }):
        res_g = await run_agent_turn(chat_id, "connct google", channel="web")

    assert len(g_calls) == 1
    assert "https://accounts.google.com/o/oauth2/v2/auth?client_id=test" in res_g["reply"]
    assert res_g["token_breakdown"]["verifier_skipped"] is True


@pytest.mark.asyncio
async def test_multitask_parallel_sequential_and_confirmation_preserves_all_results(monkeypatch):
    """Multitasking must allow multiple domains, sequential tool calls, and keep companion read results alongside needs_confirmation."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    from agent.tools import route_tools, narrow_tools_for_turn, detect_multitask_profile

    # 1. Domain narrowing preserves all requested domains even in short multi-task prompts (< 6 words)
    mt_q = "jodhpur weather + aaj ki meetings"
    prof = detect_multitask_profile(mt_q)
    assert prof["is_multitask"] is True and prof["expected_tasks"] >= 2
    narrowed = narrow_tools_for_turn(route_tools(mt_q), mt_q)
    n_names = {t["function"]["name"] for t in narrowed}
    assert {"get_weather", "get_schedule"} <= n_names
    assert "execute_python_code" not in n_names

    # 2. Sequential multitask: Iteration 0 runs get_weather -> Iteration 1 STILL receives tools -> runs get_schedule -> Iteration 2 synthesizes BOTH!
    chat_id = 881155
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")
    db.set_user_language(chat_id, "english")

    seq_calls = []

    async def fake_seq_chat(messages=None, tools=None, stage=None, **kwargs):
        if stage not in ("main", "synthesis"):
            return llm_provider.LLMResponse(text="{}", usage={"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}, provider="Gemini", model="gemini-3.5-flash-lite")
        idx = len(seq_calls)
        seq_calls.append({"tools": tools, "stage": stage, "sys": messages[0]["content"]})
        if idx == 0:
            return llm_provider.LLMResponse(
                text="",
                tool_calls=[{"id": "t1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"Jodhpur"}'}}],
                usage={"prompt_tokens": 2300, "completion_tokens": 18, "total_tokens": 2318}, provider="Gemini", model="gemini-3.5-flash",
            )
        if idx == 1:
            assert tools is not None and len(tools) >= 2
            return llm_provider.LLMResponse(
                text="",
                tool_calls=[{"id": "t2", "type": "function", "function": {"name": "get_schedule", "arguments": '{"period":"today"}'}}],
                usage={"prompt_tokens": 2400, "completion_tokens": 18, "total_tokens": 2418}, provider="Gemini", model="gemini-3.5-flash",
            )
        return llm_provider.LLMResponse(
            text="Jodhpur weather is 26.5°C with a clear sky. You have 1 meeting today: Sync at 5 PM.",
            tool_calls=[],
            usage={"prompt_tokens": 350, "completion_tokens": 20, "total_tokens": 370}, provider="Gemini", model="gemini-3.5-flash-lite",
        )

    with patch("llm.provider.chat", side_effect=fake_seq_chat), \
         patch("agent.loop.execute_tool", new_callable=AsyncMock, side_effect=[
             {"tool_name": "get_weather", "status": "success", "city": "Jodhpur", "temp_c": 26.5},
             {"tool_name": "get_schedule", "status": "success", "events": [{"title": "Sync", "time": "5 PM"}]},
         ]):
        res_seq = await run_agent_turn(chat_id, "Check Jodhpur weather and my schedule today", channel="web")

    assert len(seq_calls) == 3
    assert seq_calls[1]["tools"] is not None
    assert seq_calls[2]["tools"] is None and seq_calls[2]["stage"] == "synthesis"
    assert "26.5" in res_seq["reply"] and "Sync" in res_seq["reply"]
    assert res_seq["tool_calls_executed"] == ["get_weather", "get_schedule"]

    # 3. Parallel batch with needs_confirmation (create_meeting + get_weather) must execute BOTH & show weather + confirmation
    par_calls = []

    async def fake_par_chat(messages=None, tools=None, stage=None, **kwargs):
        if stage not in ("main", "synthesis"):
            return llm_provider.LLMResponse(text="{}", usage={"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}, provider="Gemini", model="gemini-3.5-flash-lite")
        par_calls.append({"stage": stage})
        if len(par_calls) == 1:
            return llm_provider.LLMResponse(
                text="",
                tool_calls=[
                    {"id": "p1", "type": "function", "function": {"name": "create_meeting", "arguments": '{"title":"Sync","start_iso":"2026-12-06T17:00:00+05:30"}'}},
                    {"id": "p2", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"Jodhpur"}'}},
                ],
                usage={"prompt_tokens": 2400, "completion_tokens": 35, "total_tokens": 2435}, provider="Gemini", model="gemini-3.5-flash",
            )
        return llm_provider.LLMResponse(
            text="Jodhpur weather is currently 26.5°C and clear.",
            tool_calls=[],
            usage={"prompt_tokens": 250, "completion_tokens": 12, "total_tokens": 262}, provider="Gemini", model="gemini-3.5-flash-lite",
        )

    with patch("llm.provider.chat", side_effect=fake_par_chat), \
         patch("agent.loop.execute_tool", new_callable=AsyncMock, side_effect=[
             {"tool_name": "create_meeting", "action": "create_meeting", "status": "needs_confirmation", "title": "Sync", "start_iso": "2026-12-06T17:00:00+05:30"},
             {"tool_name": "get_weather", "status": "success", "city": "Jodhpur", "temp_c": 26.5},
         ]):
        res_par = await run_agent_turn(chat_id, "Create a Sync meeting tomorrow 5pm and check Jodhpur weather", channel="web")

    assert res_par["tool_calls_executed"] == ["create_meeting", "get_weather"]
    assert "26.5" in res_par["reply"]
    assert "confirm" in res_par["reply"].lower()


@pytest.mark.asyncio
async def test_english_language_lock_blocks_hardcoded_hinglish_in_tools():
    """When English is selected, integration tools must return pure English with zero hardcoded Hinglish leaks."""
    from agent.tools import execute_tool
    chat_id = 881166
    db.ensure_user(chat_id)
    db.set_user_language(chat_id, "english")

    with patch("main.get_valid_google_connection_by_chat_id", new_callable=AsyncMock, return_value=(True, "user@example.com")):
        res_conn = await execute_tool(chat_id, "connect_integration", {"service": "google", "value": "connect"})
    assert "already connected" in res_conn["message"].lower()
    assert "pehle se" not in res_conn["message"].lower()
    assert "zaroorat" not in res_conn["message"].lower()

    res_st = await execute_tool(chat_id, "check_integrations_status", {})
    assert "your connected accounts" in res_st["message"].lower()
    assert "aapke" not in res_st["message"].lower()

    res_dis = await execute_tool(chat_id, "disconnect_integration", {"service": "google"})
    assert "disconnected successfully" in res_dis["message"].lower()
    assert "kar diya" not in res_dis["message"].lower()


@pytest.mark.asyncio
async def test_greeting_fast_tier_outage_resilience_and_empty_failover(monkeypatch):
    """Pure greetings use tier='fast', survive total LLM outages cleanly, and empty responses trigger failover."""
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    monkeypatch.setenv("GROQ_API_KEY", "dummy-groq")
    chat_id = 881177
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    db.set_state(chat_id, "active")
    db.set_user_language(chat_id, "english")

    seen_tiers = []

    async def always_fail_chat(tier=None, **kwargs):
        seen_tiers.append(tier)
        raise llm_provider.RateLimitedError("quota exceeded", provider="Gemini")

    with patch("llm.provider.chat", side_effect=always_fail_chat):
        res_hi = await run_agent_turn(chat_id, "hi", channel="web")

    assert seen_tiers[0] == "fast"
    assert "server traffic" not in res_hi["reply"].lower()
    assert "help you" in res_hi["reply"].lower()

    # Empty text response from Provider 1 must fail over to Provider 2 automatically
    from unittest.mock import MagicMock
    p1 = MagicMock(spec=llm_provider.GeminiProvider)
    p1.name = "Gemini"
    p1.is_configured.return_value = True
    p1.get_models.return_value = ["gemini-3.5-flash-lite"]
    p1.chat = AsyncMock(return_value=llm_provider.LLMResponse(text="", tool_calls=[], provider="Gemini", model="gemini-3.5-flash-lite"))

    p2 = MagicMock(spec=llm_provider.GroqProvider)
    p2.name = "Groq"
    p2.is_configured.return_value = True
    p2.get_models.return_value = ["openai/gpt-oss-120b"]
    p2.chat = AsyncMock(return_value=llm_provider.LLMResponse(text="Hello from fallback!", tool_calls=[], provider="Groq", model="openai/gpt-oss-120b"))

    with patch("llm.provider.get_available_providers", return_value=[p1, p2]):
        res_fo = await llm_provider.chat([{"role": "user", "content": "hi"}], max_retries_per_provider=0)
    assert res_fo.text == "Hello from fallback!"
    assert res_fo.fallback_used is True


def test_reminder_status_inquiry_strips_contact_and_write_schemas():
    """'have u the set reminder for me for today at 5pm?' narrows strictly to read tools (no get_contact/create_reminder bloat)."""
    from agent.tools import route_tools, narrow_tools_for_turn
    from core.token_budget import estimate_tokens

    q = "have u the set reminder for me for today at 5pm?"
    narrowed = narrow_tools_for_turn(route_tools(q), q)
    names = {t["function"]["name"] for t in narrowed}
    assert {"list_reminders", "get_schedule"} <= names
    assert "get_contact" not in names
    assert "create_reminder" not in names
    assert estimate_tokens(narrowed) <= 750

    # Behavioral feedback on email ("dont let me know about the same mail again") retains learn_user_correction
    q_corr = "dont let me know about the smae mail again"
    n_corr = narrow_tools_for_turn(route_tools(q_corr), q_corr)
    assert "learn_user_correction" in {t["function"]["name"] for t in n_corr}
