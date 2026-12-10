import json
import pytest

from agent.tool_output_compactor import (
    clean_email_text,
    clean_webpage_text,
    compact_tool_output,
    prune_dead_metadata,
)
from agent.tools import TOOL_DEFINITIONS, _compact_tool_schemas
from core.resource_profile import get_process_memory_mb, get_resource_profile, release_memory
from core.token_budget import estimate_tokens
from memory.retrieval import deduplicate_memory_against_history


def test_dead_metadata_base64_and_empty_stripping():
    raw = {
        "status": "success",
        "etag": "\"abc123\"",
        "kind": "calendar#event",
        "photos": [{"photo_reference": "xyz", "html_attributions": ["attr"]}],
        "viewport": {"northeast": {"lat": 26.2}},
        "plus_code": {"compound_code": "77XX"},
        "avatar_url": "https://cdn.example.com/a.png",
        "empty_str": "",
        "empty_list": [],
        "empty_dict": {},
        "null_val": None,
        "count_zero": 0,
        "flag_false": False,
        "img_inline": "data:image/png;base64," + ("A" * 120),
        "raw_blob": "B" * 300,
    }
    pruned = prune_dead_metadata(raw)
    for dead in ("etag", "kind", "photos", "viewport", "plus_code", "avatar_url", "empty_str", "empty_list", "empty_dict", "null_val"):
        assert dead not in pruned
    assert pruned["count_zero"] == 0
    assert pruned["flag_false"] is False
    assert "[base64-media omitted]" in pruned["img_inline"]
    assert pruned["raw_blob"] == "[base64 omitted]"


def test_email_and_webpage_noise_stripping_and_projections(monkeypatch):
    monkeypatch.setenv("RENDER_MEMORY_MB", "512")

    raw_html_email = (
        '<style>.hdr{color:red}</style>'
        '<img src="https://track.example.com/open.gif" width="1" height="1" />'
        '<div>Hi team,<br>Meeting moved to <b>4 PM</b>.</div>'
        '\n--\nSent from my iPhone\nOn Mon, Alice wrote:\n> Old quote here'
    )
    cleaned_em = clean_email_text(raw_html_email)
    assert "Meeting moved to 4 PM" in cleaned_em
    assert "color:red" not in cleaned_em
    assert "Sent from my iPhone" not in cleaned_em
    assert "Old quote here" not in cleaned_em

    raw_html_page = (
        "<html><head><script>bad()</script></head>"
        "<body><nav>Home | About | Login</nav>"
        "<main><h1>Jodhpur Tourism</h1><p>Mehrangarh Fort opens at 9 AM.</p></main>"
        "<div>We use cookies to improve your experience. Accept all cookies.</div>"
        "<footer>Copyright 2026</footer></body></html>"
    )
    cleaned_pg = clean_webpage_text(raw_html_page)
    assert "Mehrangarh Fort opens at 9 AM." in cleaned_pg
    assert "Login" not in cleaned_pg
    assert "Copyright 2026" not in cleaned_pg
    assert "Accept all cookies" not in cleaned_pg

    # Places projection & list cap on 512MB
    places_payload = {
        "status": "success",
        "results": [
            {
                "name": f"Salon {i}",
                "rating": 4.6,
                "ratingCount": 120 + i,
                "address": f"{i} Sardarpura, Jodhpur",
                "open_now": True,
                "price": "$$",
                "url": f"https://maps.google.com/?cid={i}",
                "photos": [{"photo_reference": "dropme"}],
                "plus_code": {"global_code": "dropme"},
            }
            for i in range(9)
        ],
    }
    comp_places = json.loads(compact_tool_output(places_payload, tool_name="find_nearby_places"))
    assert len(comp_places["results"]) <= 5
    first_p = comp_places["results"][0]
    assert set(first_p.keys()) >= {"name", "rating", "reviews", "address", "open_now", "price", "url"}
    assert "photos" not in first_p and "plus_code" not in first_p

    # Calendar projection: attendees emails only, conferenceData stripped
    cal_payload = {
        "status": "success",
        "events": [
            {
                "id": "ev_1",
                "summary": "Design Sync",
                "start": {"dateTime": "2026-12-10T16:00:00+05:30"},
                "end": {"dateTime": "2026-12-10T16:30:00+05:30"},
                "location": "Google Meet",
                "attendees": [{"email": "dev@example.com", "responseStatus": "accepted", "displayName": "Dev"}],
                "meet_url": "https://meet.google.com/abc-defg-hij",
                "conferenceData": {"entryPoints": [{"uri": "https://meet.google.com/abc-defg-hij"}]},
                "etag": "\"drop-etag\"",
            }
        ],
    }
    comp_cal = json.loads(compact_tool_output(cal_payload, tool_name="list_calendar_events"))
    ev0 = comp_cal["events"][0]
    assert ev0["title"] == "Design Sync"
    assert ev0["attendees"] == ["dev@example.com"]
    assert ev0["meet_link"] == "https://meet.google.com/abc-defg-hij"
    assert "conferenceData" not in ev0 and "etag" not in ev0


def test_hardware_scaling_compactor_and_memory_windows(monkeypatch):
    for k in ("RESOURCE_PROFILE", "RENDER_MEMORY_MB", "TOOL_MAX_ITEMS", "TOOL_MAX_CHARS", "MEMORY_RECALL_LIMIT", "CHAT_HISTORY_TURNS"):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setenv("RENDER_MEMORY_MB", "512")
    p512 = get_resource_profile()
    assert (p512.tool_max_items, p512.tool_max_chars, p512.memory_recall_limit, p512.chat_history_turns) == (5, 2200, 4, 6)

    big_list = {"status": "success", "items": [{"id": i, "title": f"Item {i} " + ("X" * 160)} for i in range(20)]}
    c512 = compact_tool_output(big_list, tool_name="list_notion_pages")
    assert len(c512) <= 2200

    monkeypatch.setenv("RENDER_MEMORY_MB", "2048")
    p2g = get_resource_profile()
    assert (p2g.tool_max_items, p2g.tool_max_chars, p2g.memory_recall_limit, p2g.chat_history_turns) == (10, 4500, 8, 12)
    c2g = json.loads(compact_tool_output(big_list, tool_name="list_notion_pages"))
    assert len(c2g["items"]) == 10

    monkeypatch.setenv("RENDER_MEMORY_MB", "4096")
    p4g = get_resource_profile()
    assert (p4g.tool_max_items, p4g.tool_max_chars, p4g.memory_recall_limit, p4g.chat_history_turns) == (15, 8000, 12, 20)
    c4g = json.loads(compact_tool_output(big_list, tool_name="list_notion_pages"))
    assert len(c4g["items"]) == 15

    release_memory()
    rss = get_process_memory_mb()
    assert rss is not None and rss < 350.0


def test_tool_schema_slimming_and_memory_history_dedupe():
    raw_tokens = estimate_tokens(TOOL_DEFINITIONS)
    slimmed = _compact_tool_schemas(TOOL_DEFINITIONS)
    slim_tokens = estimate_tokens(slimmed)
    assert slim_tokens < raw_tokens
    for t in slimmed:
        fn = t["function"]
        assert len(fn["description"]) <= 80
        props = (fn.get("parameters") or {}).get("properties") or {}
        req = set((fn.get("parameters") or {}).get("required") or [])
        if "evidence" not in req:
            assert "evidence" not in props

    mem_block = (
        "<memory>\n"
        "[Relevant Past Notes & Memories]:\n"
        "• [2026-12-09, fact] User prefers morning workouts at 6 AM in Jodhpur\n"
        "• [2026-12-08, fact] User's laptop password hint is BlueSky42\n"
        "</memory>"
    )
    history = [{"role": "user", "content": "Remember I prefer morning workouts at 6 AM in Jodhpur"}]
    deduped = deduplicate_memory_against_history(mem_block, history)
    assert "morning workouts" not in deduped
    assert "BlueSky42" in deduped
