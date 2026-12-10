import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest

from agent.tool_metadata import suggest_registered_tools, validate_tool_call_parameters
from agent.tools import TOOL_DEFINITIONS, narrow_tools_for_turn, select_tools_for_pass0
from agent.verifier import deterministic_verify, verify_and_ground_reply
from agent.loop import format_companion_tool_receipts
from connectors.guardrails import check_fake_success_guard, is_inquiry_or_read_query


def test_dynamic_suggest_registered_tools_zero_hardcoding():
    """Verify morphological & action-family scoring resolves common hallucinated tool names."""
    s_contact = suggest_registered_tools("add_contact")
    assert s_contact and s_contact[0]["name"] == "save_contact"

    s_rem = suggest_registered_tools("store_reminder")
    assert s_rem and s_rem[0]["name"] in ("create_reminder", "add_reminder")

    s_weather = suggest_registered_tools("fetch_weather")
    assert s_weather and s_weather[0]["name"] == "get_weather"

    ok, err = validate_tool_call_parameters("add_contact", {"name": "Iconic Salon", "phone": "7976670796"})
    assert ok is False
    assert err["error"] == "unlisted_tool_blocked"
    assert any(item["name"] == "save_contact" for item in (err.get("suggested_tools") or []))


def test_compound_lookup_and_save_preserves_write_tools_and_guardrails():
    """Compound read+write queries must keep save_contact and not trigger read-only guardrail bypass."""
    query = "can u tell me the icnoic saloonn contact no and save it on my contact list by name"
    assert is_inquiry_or_read_query(query) is False
    assert is_inquiry_or_read_query("tell me iconic salon phone number?") is True
    assert is_inquiry_or_read_query("what are my reminders") is True

    base_subset = [t for t in TOOL_DEFINITIONS if t["function"]["name"] in ("search_web", "find_nearby_places", "get_contact")]
    narrowed = narrow_tools_for_turn(base_subset, query)
    narrowed_names = {t["function"]["name"] for t in narrowed}
    assert "search_web" in narrowed_names or "find_nearby_places" in narrowed_names

    fb_tools = select_tools_for_pass0(include_fallback=True)
    fb_names = {t["function"]["name"] for t in fb_tools}
    assert {"search_web", "find_nearby_places", "save_contact", "get_contact"}.issubset(fb_names)


def test_partial_read_success_with_fake_save_claim_intercepted_without_internal_leak():
    """Verified lookup facts survive while unexecuted 'successfully saved' claim and TOOL_METADATA leak are stripped."""
    user_query = "can u tell me the icnoic saloonn contact no and save it on my contact list by name"
    tool_results = [
        {
            "status": "success",
            "tool_name": "find_nearby_places",
            "places": [{"name": "Iconic Salon", "phone": "7976670796", "address": "9th D Road, Sardarpura, Jodhpur"}],
        },
        {
            "status": "error",
            "error": "unlisted_tool_blocked",
            "action": "add_contact",
            "tool_name": "add_contact",
            "message": "Tool 'add_contact' is not registered in TOOL_METADATA and cannot execute.",
        },
    ]
    hallucinated_draft = (
        "The contact number for Iconic Salon (located at 9th D Road, Sardarpura, Jodhpur) is **7976670796**.\n\n"
        "I have successfully saved **Iconic Salon Jodhpur** with this phone number to your contact list!"
    )

    ok_det, revised_det, viols_det = deterministic_verify(
        hallucinated_draft,
        tool_results,
        user_query=user_query,
        user_lang="english",
        explicit_lang_lock=True,
    )
    assert ok_det is False
    assert viols_det
    assert "7976670796" in revised_det
    assert "successfully saved" not in revised_det.lower()

    is_fake_ok, _ = check_fake_success_guard(hallucinated_draft, tool_results, user_query=user_query)
    assert is_fake_ok is False

    receipts = format_companion_tool_receipts([tool_results[1]])
    assert "TOOL_METADATA" not in receipts
    assert "unlisted_tool_blocked" not in receipts
    assert "add_contact" not in receipts


@pytest.mark.asyncio
async def test_verify_and_ground_reply_keeps_grounded_lookup_when_fake_save_fails():
    """verify_and_ground_reply rejects unexecuted save claim and keeps verified contact phone."""
    user_query = "can u tell me the icnoic saloonn contact no and save it on my contact list by name"
    tool_results = [
        {"status": "success", "tool_name": "find_nearby_places", "message": "Iconic Salon: 7976670796"},
        {"status": "error", "error": "unlisted_tool_blocked", "action": "add_contact", "tool_name": "add_contact", "message": "Tool 'add_contact' is not registered in TOOL_METADATA and cannot execute."},
    ]
    draft = (
        "The contact number for Iconic Salon is 7976670796.\n\n"
        "I have successfully saved Iconic Salon with this phone number to your contact list!"
    )
    ok, revised, viols = await verify_and_ground_reply(
        draft_reply=draft,
        tool_results=tool_results,
        user_query=user_query,
        allow_llm=False,
        user_lang="english",
        explicit_lang_lock=True,
    )
    assert ok is False
    assert "7976670796" in revised
    assert "successfully saved" not in revised.lower()
    assert viols


@pytest.mark.asyncio
async def test_loop_self_corrects_unlisted_tool_without_dropping_tools():
    """
    Simulate an LLM that:
    1) Calls find_nearby_places (succeeds with 7976670796),
    2) Calls unlisted add_contact (blocked with suggested_tools=['save_contact']),
    3) Self-corrects on next iteration to save_contact using dynamically injected schema,
    4) Responds cleanly with zero raw TOOL_METADATA error receipts.
    """
    from agent.loop import run_agent_turn

    llm_calls = []
    responses = [
        SimpleNamespace(
            model="test-model",
            provider="test-provider",
            fallback_used=False,
            fallback_reason=None,
            text="",
            tool_calls=[
                {"id": "call_1", "function": {"name": "find_nearby_places", "arguments": json.dumps({"query": "Iconic Salon Jodhpur"})}},
            ],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        ),
        SimpleNamespace(
            model="test-model",
            provider="test-provider",
            fallback_used=False,
            fallback_reason=None,
            text="",
            tool_calls=[
                {"id": "call_2", "function": {"name": "add_contact", "arguments": json.dumps({"name": "Iconic Salon Jodhpur", "phone": "7976670796"})}},
            ],
            usage={"prompt_tokens": 120, "completion_tokens": 25, "total_tokens": 145},
        ),
        SimpleNamespace(
            model="test-model",
            provider="test-provider",
            fallback_used=False,
            fallback_reason=None,
            text="",
            tool_calls=[
                {"id": "call_3", "function": {"name": "save_contact", "arguments": json.dumps({"name": "Iconic Salon Jodhpur", "phone": "7976670796"})}},
            ],
            usage={"prompt_tokens": 140, "completion_tokens": 25, "total_tokens": 165},
        ),
        SimpleNamespace(
            model="test-model",
            provider="test-provider",
            fallback_used=False,
            fallback_reason=None,
            text="Iconic Salon's number is 7976670796, and I have saved Iconic Salon Jodhpur to your contacts.",
            tool_calls=[],
            usage={"prompt_tokens": 150, "completion_tokens": 25, "total_tokens": 175},
        ),
    ]

    async def fake_llm_chat(messages, tools=None, **kwargs):
        idx = len(llm_calls)
        llm_calls.append({"tool_names": [t["function"]["name"] for t in (tools or [])], "idx": idx})
        return responses[min(idx, len(responses) - 1)]

    async def fake_execute_tool(chat_id, fn_name, args_dict, user_context=None):
        if fn_name == "find_nearby_places":
            return {"status": "success", "places": [{"name": "Iconic Salon Jodhpur", "phone": "7976670796"}]}
        if fn_name == "save_contact":
            return {"status": "success", "name": args_dict.get("name"), "phone": args_dict.get("phone")}
        return {"status": "error", "message": f"Unexpected {fn_name}"}

    with patch("agent.router.classify_turn_pass0", new=AsyncMock(return_value={
        "intent": "action",
        "domains": ["places"],
        "needs_memory": False,
        "doc_relevant": False,
        "fallback": False,
        "pass0_status": "ok",
    })), \
         patch("llm.provider.chat", side_effect=fake_llm_chat), \
         patch("agent.loop.execute_tool", side_effect=fake_execute_tool), \
         patch("agent.loop.verify_and_ground_reply", new=AsyncMock(return_value=(True, "Iconic Salon's number is 7976670796, and I have saved Iconic Salon Jodhpur to your contacts.", []))):
        res = await run_agent_turn(
            chat_id=999901,
            user_text="can u tell me the icnoic saloonn contact no and save it on my contact list by name",
            channel="telegram",
        )
    out = res.get("reply", "") if isinstance(res, dict) else str(res)

    assert len(llm_calls) == 4
    # On iteration 2 (after find_nearby_places), tools MUST still be present due to followup write intent
    assert llm_calls[1]["tool_names"]
    # On iteration 3 (after unlisted add_contact), save_contact MUST be dynamically injected into tools
    assert "save_contact" in llm_calls[2]["tool_names"]
    assert "TOOL_METADATA" not in out
    assert "❌" not in out
    assert "7976670796" in out
