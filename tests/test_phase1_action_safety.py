"""
Phase 1 Production Hardening Tests:
- Multi-action confirmation groups (no single-slot overwrite)
- Selective single-action confirmation & duplicate/expired rejection
- Durable DB-backed idempotency across restarts, concurrent claims, and external timeouts (unknown_outcome)
- Contact provenance & fabricated-recipient blocking
- Deterministic multi-action receipts (never hide failed actions behind sibling success)
- Tool metadata 100% parity & fail-closed unlisted tool blocking
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

import db
import core.timeutil as timeutil
from timing import IST
from agent.tools import TOOL_DEFINITIONS, TOOL_GROUPS, execute_tool
from agent.tool_metadata import (
    TOOL_METADATA,
    TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
    get_tool_metadata,
    validate_tool_call_parameters,
)
from agent.loop import format_companion_tool_receipts, run_agent_turn
from core.idempotency import (
    _IDEMPOTENCY_CACHE,
    claim_execution_slot,
    clear_idempotency_cache,
    record_idempotency,
)
from state.pending import (
    cancel_pending_action,
    ensure_pending_table,
    execute_pending_action,
    execute_pending_group,
    get_pending_action,
    get_pending_actions,
    save_pending_action,
)


TEST_CHAT_ID = 998877661


@pytest.fixture(autouse=True)
def setup_phase1_db():
    db.ensure_user(TEST_CHAT_ID)
    db.give_consent(TEST_CHAT_ID)
    db.set_user_language(TEST_CHAT_ID, "english")
    ensure_pending_table()
    clear_idempotency_cache()
    cancel_pending_action(TEST_CHAT_ID)
    yield
    clear_idempotency_cache()
    cancel_pending_action(TEST_CHAT_ID)


def test_tool_metadata_parity_and_fail_closed_unlisted():
    """All 80 tools in TOOL_DEFINITIONS must exist in TOOL_METADATA; unlisted tools fail closed."""
    def_names = {t["function"]["name"] for t in TOOL_DEFINITIONS}
    assert len(TOOL_DEFINITIONS) == 80
    assert len(TOOL_GROUPS) == 24
    missing = def_names - set(TOOL_METADATA.keys())
    assert not missing, f"Missing from TOOL_METADATA: {missing}"

    unlisted = get_tool_metadata("non_existent_hallucinated_tool")
    assert unlisted["risk"] == TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE
    assert unlisted.get("unlisted") is True

    ok, err = validate_tool_call_parameters("non_existent_hallucinated_tool", {"foo": "bar"})
    assert ok is False
    assert err["error"] == "unlisted_tool_blocked"


@pytest.mark.asyncio
async def test_multi_action_group_coexistence_and_selective_confirm():
    """Two pending actions in one group coexist; confirming one leaves the other safely pending."""
    grp = "grp_test_multi_01"
    id_meet = save_pending_action(
        TEST_CHAT_ID,
        "create_meeting",
        {
            "kind": "create_meeting",
            "title": "Meeting with Devender",
            "start_iso": (timeutil.now(IST) + timedelta(days=1)).isoformat(),
            "duration_minutes": 30,
            "attendees": ["devender@example.com"],
        },
        group_id=grp,
        slot_index=0,
    )
    id_mail = save_pending_action(
        TEST_CHAT_ID,
        "send_email",
        {
            "kind": "send_email",
            "to": "devender@example.com",
            "subject": "Agenda",
            "body": "See you tomorrow.",
        },
        group_id=grp,
        slot_index=1,
    )
    assert id_meet != id_mail

    active = get_pending_actions(TEST_CHAT_ID)
    assert len(active) == 2
    assert [a["action_kind"] for a in active] == ["create_meeting", "send_email"]

    with patch("google_services.create_meeting", new_callable=AsyncMock, return_value={"id": "ev_1", "hangoutLink": "https://meet.google.com/aaa-bbbb-ccc"}) as mock_meet, \
         patch("google_services.send_email", new_callable=AsyncMock, return_value="msg_1") as mock_email:
        ok, reply, remaining = await execute_pending_group(TEST_CHAT_ID, active, user_text="confirm meeting")
        assert ok is True
        assert mock_meet.call_count == 1
        assert mock_email.call_count == 0
        assert len(remaining) == 1
        assert remaining[0]["action_kind"] == "send_email"
        assert "Still awaiting confirmation" in reply

        # Remaining email can be confirmed separately
        still_pending = get_pending_actions(TEST_CHAT_ID)
        assert len(still_pending) == 1
        ok2, reply2, remaining2 = await execute_pending_group(TEST_CHAT_ID, still_pending, user_text="yes")
        assert ok2 is True
        assert mock_email.call_count == 1
        assert remaining2 == []
        assert get_pending_actions(TEST_CHAT_ID) == []


@pytest.mark.asyncio
async def test_duplicate_and_expired_confirmations_rejected():
    """Duplicate confirmation never executes twice; expired confirmation never executes."""
    # 1. Duplicate confirmation on same action dict
    aid = save_pending_action(
        TEST_CHAT_ID,
        "send_email",
        {"kind": "send_email", "to": "alice@gmail.com", "subject": "Hi", "body": "Hello"},
    )
    act = get_pending_action(TEST_CHAT_ID)
    assert act is not None and act["id"] == aid

    with patch("google_services.send_email", new_callable=AsyncMock, return_value="m1") as mock_send:
        ok1, _ = await execute_pending_action(TEST_CHAT_ID, act)
        ok2, msg2 = await execute_pending_action(TEST_CHAT_ID, act)
        assert ok1 is True
        assert ok2 is False
        assert "already been confirmed" in msg2.lower()
        assert mock_send.call_count == 1

    # 2. Expired confirmation
    save_pending_action(
        TEST_CHAT_ID,
        "send_email",
        {"kind": "send_email", "to": "bob@gmail.com", "subject": "Late", "body": "Test"},
        expires_minutes=-5,
    )
    assert get_pending_action(TEST_CHAT_ID) is None
    with patch("google_services.send_email", new_callable=AsyncMock, return_value="m2") as mock_send2:
        expired_dict = {
            "id": None,
            "chat_id": TEST_CHAT_ID,
            "action_kind": "send_email",
            "payload": {"to": "bob@gmail.com", "subject": "Late", "body": "Test"},
            "expires_at": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
        }
        ok_exp, msg_exp = await execute_pending_action(TEST_CHAT_ID, expired_dict)
        assert ok_exp is False
        assert "expired" in msg_exp.lower()
        assert mock_send2.call_count == 0


@pytest.mark.asyncio
async def test_durable_idempotency_across_restart_concurrent_and_timeout():
    """DB idempotency survives memory cache clear, blocks concurrent duplicate, and prevents blind retry after timeout."""
    future_date = (timeutil.today(IST) + timedelta(days=3)).isoformat()
    args = {"title": "Durable Idempotency Check", "due_date": future_date, "due_time": "14:00"}

    res1 = await execute_tool(TEST_CHAT_ID, "create_reminder", args)
    assert res1["status"] == "success"

    # Simulate process restart: wipe in-memory cache ONLY
    _IDEMPOTENCY_CACHE.clear()

    res2 = await execute_tool(TEST_CHAT_ID, "create_reminder", args)
    assert res2["status"] == "success"
    assert res2.get("idempotent_replay") is True

    # Concurrent slot claim test
    clear_idempotency_cache()
    ext_args = {"to": "peer@gmail.com", "subject": "Sync", "body": "Body"}
    st1, _, key1 = claim_execution_slot(TEST_CHAT_ID, "send_email", ext_args)
    st2, outcome2, _ = claim_execution_slot(TEST_CHAT_ID, "send_email", ext_args)
    assert st1 == "acquired"
    assert st2 == "in_flight"
    assert outcome2["error"] == "duplicate_concurrent_execution"
    record_idempotency(TEST_CHAT_ID, "send_email", ext_args, {"status": "error"}, explicit_key=key1)

    # Timeout during external confirmation write -> marked unknown_outcome -> second try blocked
    save_pending_action(
        TEST_CHAT_ID,
        "send_email",
        {"kind": "send_email", "to": "timeout@gmail.com", "subject": "T", "body": "B"},
        idempotency_key="idem_timeout_fixed_key",
    )
    pending = get_pending_action(TEST_CHAT_ID)
    with patch("google_services.send_email", new_callable=AsyncMock, side_effect=TimeoutError("upstream timed out")):
        ok_t, msg_t = await execute_pending_action(TEST_CHAT_ID, pending)
        assert ok_t is False
        assert "uncertain" in msg_t.lower()

    # Second attempt even with a new pending row sharing the idempotency key must refuse blind resend
    save_pending_action(
        TEST_CHAT_ID,
        "send_email",
        {"kind": "send_email", "to": "timeout@gmail.com", "subject": "T", "body": "B"},
        idempotency_key="idem_timeout_fixed_key",
    )
    pending2 = get_pending_action(TEST_CHAT_ID)
    with patch("google_services.send_email", new_callable=AsyncMock, return_value="should_not_send") as mock_retry:
        ok_r, msg_r = await execute_pending_action(TEST_CHAT_ID, pending2)
        assert ok_r is False
        assert "uncertain" in msg_r.lower()
        assert mock_retry.call_count == 0


@pytest.mark.asyncio
async def test_contact_provenance_rejects_fabricated_recipient_and_allows_db_contact():
    """LLM-fabricated email not in prompt or DB contacts is rejected; saved contact email passes with provenance."""
    ctx_ungrounded = {
        "user_text": "Send an email to Phantom Person saying hello",
        "verified_emails": [],
        "recent_user_texts": [],
        "enforce_recipient_provenance": True,
    }
    with patch("main.get_valid_google_connection_by_chat_id", new_callable=AsyncMock, return_value=(True, "me@gmail.com")), \
         patch("google_services.send_email", new_callable=AsyncMock, return_value="m_prov"):
        res_bad = await execute_tool(
            TEST_CHAT_ID,
            "send_email",
            {"to": "phantom.invented@gmail.com", "subject": "Hello", "body": "Hi"},
            user_context=ctx_ungrounded,
        )
        assert res_bad["status"] == "needs_info"
        assert res_bad["error"] == "unverified_recipient_email"

        # Save real contact with email
        await execute_tool(
            TEST_CHAT_ID,
            "save_contact",
            {"name": "Devender Verified", "email": "devender.verified@gmail.com", "request_quote": "save contact"},
        )
        contact_res = await execute_tool(TEST_CHAT_ID, "get_contact", {"name_or_alias": "Devender Verified"})
        assert contact_res["found"] is True
        assert contact_res["provenance"]["has_email"] is True

        ctx_grounded = {
            "user_text": "Send an email to Devender Verified saying hello",
            "verified_emails": [contact_res["email"]],
            "recent_user_texts": [],
            "enforce_recipient_provenance": True,
        }
        res_ok = await execute_tool(
            TEST_CHAT_ID,
            "send_email",
            {"to": "devender.verified@gmail.com", "subject": "Hello", "body": "Hi"},
            user_context=ctx_grounded,
        )
        assert res_ok["status"] == "needs_confirmation"
        assert res_ok["recipient_provenance"]["devender.verified@gmail.com"]["source"] in ("contacts_db", "turn_tool_lookup")


def test_deterministic_multi_action_receipts_surface_failures_and_contact_gaps():
    """Partial failures and missing contact emails are explicitly formatted without extra LLM calls."""
    receipt = format_companion_tool_receipts([
        {"action": "create_reminder", "tool_name": "create_reminder", "status": "error", "error": "time_already_passed"},
        {"action": "get_contact", "tool_name": "get_contact", "found": True, "name": "Devender", "email": ""},
        {"action": "send_email", "tool_name": "send_email", "status": "needs_info", "error": "unverified_recipient_email", "unverified_recipients": ["devender@fake.com"]},
    ])
    assert "Requested time has already passed" in receipt
    assert "no email address is stored" in receipt
    assert "could not be verified" in receipt


@pytest.mark.asyncio
async def test_three_simultaneous_actions_in_agent_turn():
    """End-to-end turn: past reminder (error) + meeting (confirm #1) + email (confirm #2) produces truthful multi-action prompt & queue."""
    await execute_tool(
        TEST_CHAT_ID,
        "save_contact",
        {"name": "Ananya", "email": "ananya.real@gmail.com", "request_quote": "save"},
    )
    future_iso = (timeutil.now(IST) + timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
    past_date = (timeutil.today(IST) - timedelta(days=1)).isoformat()

    tool_batch_resp = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc_rem",
                        "type": "function",
                        "function": {
                            "name": "create_reminder",
                            "arguments": json.dumps({"title": "Past Gym", "due_date": past_date, "due_time": "09:00", "request_quote": "set reminder"}),
                        },
                    },
                    {
                        "id": "tc_meet",
                        "type": "function",
                        "function": {
                            "name": "create_meeting",
                            "arguments": json.dumps({"title": "Sync with Ananya", "start_iso": future_iso, "attendees": ["ananya.real@gmail.com"]}),
                        },
                    },
                    {
                        "id": "tc_mail",
                        "type": "function",
                        "function": {
                            "name": "send_email",
                            "arguments": json.dumps({"to": "ananya.real@gmail.com", "subject": "Meeting Invite", "body": "Joining tomorrow."}),
                        },
                    },
                ],
            }
        }],
        "usage": {"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250},
    }

    async def fake_post(*args, **kwargs):
        class R:
            status_code = 200
            def json(self):
                return tool_batch_resp
        return R()

    with patch("httpx.AsyncClient.post", side_effect=fake_post), \
         patch("main.get_valid_google_connection_by_chat_id", new_callable=AsyncMock, return_value=(True, "me@gmail.com")), \
         patch("google_services.send_email", new_callable=AsyncMock, return_value="m_multi"), \
         patch("main.detect_meeting_conflicts", new_callable=AsyncMock, return_value=([], [])):
        turn = await run_agent_turn(
            TEST_CHAT_ID,
            "Set reminder for yesterday 9am, schedule meeting with Ananya at 3pm and email ananya.real@gmail.com",
        )

    reply_low = turn["reply"].lower()
    assert "in the past" in reply_low or "already passed" in reply_low
    assert "Pending Action #1" in turn["reply"]
    assert "Pending Action #2" in turn["reply"]
    queued = get_pending_actions(TEST_CHAT_ID)
    assert len(queued) == 2
    assert [q["action_kind"] for q in queued] == ["create_meeting", "send_email"]
