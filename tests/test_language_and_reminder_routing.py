"""
Root-level verification tests for:
1. Language mirroring & leak prevention (pure English turns never get Hinglish replies)
2. Semantic reminder categorization & custom Cloudy Bubble matching
"""
import asyncio
from datetime import datetime
from unittest.mock import patch
from fastapi.testclient import TestClient

from main import app
import db
from lang import detect_text_language
from agent.verifier import _resolve_effective_user_lang, _has_hinglish_leak_in_english
from agent.tools import execute_tool

client = TestClient(app)


def test_language_detection_and_verifier_leak_guard():
    # Common English words ('to', 'the', 'or', 'me') must NEVER misclassify English as Hinglish
    assert detect_text_language("Remind me to drink coffee at 5pm") == "English"
    assert detect_text_language("Check the calendar for today or tomorrow") == "English"
    assert detect_text_language("Thanks") == "English"

    # Real Hinglish turns still detect cleanly
    assert detect_text_language("Bhai aaj shaam 5 baje coffee yaad dilana") == "Hinglish"

    # Verifier must judge target language from user_query, NEVER from a Hinglish-leaking draft_reply
    eff = _resolve_effective_user_lang(
        user_lang="english",
        user_query="Remind me to drink coffee at 5pm",
        draft_reply="Done bhai, coffee reminder set kar diya hai!",
        explicit_lang_lock=False,
    )
    assert eff == "english"
    assert _has_hinglish_leak_in_english("Done bhai, coffee reminder set kar diya hai!") is True
    assert _has_hinglish_leak_in_english("Done! I've set your coffee reminder for 5:00 PM.") is False


def test_reminder_semantic_category_and_custom_bubble_routing():
    cid_habits = 912000111
    cid_custom = 912000222
    db.ensure_user(cid_habits)
    db.ensure_user(cid_custom)
    db.give_consent(cid_habits)
    db.give_consent(cid_custom)

    future_date = datetime.now().strftime("%Y-%m-%d")

    async def _run():
        # Mock _chat_json returning None so deterministic fallback & LLM-free classification both get tested
        with patch("llm._chat_json", side_effect=RuntimeError("offline")):
            # 1. Coffee reminder with generic/default 'appointments' must auto-route to 'habits'
            res_hab = await execute_tool(
                cid_habits,
                "create_reminder",
                {
                    "title": "Drink afternoon coffee",
                    "due_date": future_date,
                    "due_time": "23:55",
                    "category": "appointments",
                    "request_quote": "Remind me to drink coffee at 11:55 pm",
                },
            )
            assert res_hab["status"] == "success"
            assert res_hab["category"] == "habits"

            # 2. If user created a custom 'coffee_rituals' Cloudy Bubble, reminder matches that bubble!
            db.create_memory_bubble(cid_custom, "coffee_rituals", "Coffee Rituals", "#92400E", "Coffee")
            res_cust = await execute_tool(
                cid_custom,
                "create_reminder",
                {
                    "title": "Evening espresso coffee",
                    "due_date": future_date,
                    "due_time": "23:55",
                    "category": "appointments",
                    "request_quote": "Remind me for evening espresso coffee",
                },
            )
            assert res_cust["status"] == "success"
            assert res_cust["category"] == "coffee_rituals"
            assert res_cust["matched_bubble"] == "coffee_rituals"

    asyncio.run(_run())

    # Verify Cloudy snapshot groups both cleanly
    snap_hab = client.get(f"/api/v1/sync/snapshot?chat_id={cid_habits}").json()
    habits_bubble = next((b for b in snap_hab["cloudy"]["bubbles"] if b["slug"] == "habits"), None)
    assert habits_bubble is not None
    assert any("coffee" in (it.get("title") or "").lower() for it in habits_bubble["items"])

    snap_cust = client.get(f"/api/v1/sync/snapshot?chat_id={cid_custom}").json()
    coffee_bubble = next((b for b in snap_cust["cloudy"]["bubbles"] if b["slug"] == "coffee_rituals"), None)
    assert coffee_bubble is not None
    assert any("espresso" in (it.get("title") or "").lower() for it in coffee_bubble["items"])


def test_pending_conflict_reminder_confirmation_respects_english():
    from datetime import timedelta as _td
    from state.pending import execute_pending_action
    cid = 910000333
    db.ensure_user(cid)
    db.set_user_language(cid, "english")
    future_date = (datetime.now() + _td(days=2)).strftime("%Y-%m-%d")

    async def _run():
        with patch("llm._chat_json", side_effect=RuntimeError("offline")):
            ok, msg = await execute_pending_action(
                cid,
                {
                    "kind": "create_reminder",
                    "payload": {
                        "title": "Drink coffee",
                        "due_date": future_date,
                        "due_time": "16:50",
                    },
                },
            )
            assert ok is True
            assert "kar diya" not in msg.lower()
            assert "has been set" in msg.lower() or "scheduled" in msg.lower() or "reminder" in msg.lower()

    asyncio.run(_run())
