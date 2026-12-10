"""
PeculiarAI — Google Calendar Connector (Universal Connector Contract)
Handles calendar events, availability checks, Google Meet link generation with deterministic mock support.
"""
import os
import json
from datetime import datetime, date, timedelta
from typing import Dict, Any, List, Optional, Literal

import db
from timing import IST
import core.timeutil as timeutil
from core.json_safe import to_json_safe
from connectors.base import Connector, ToolSpec, ToolResult, HealthResult, ErrorType

CALENDAR_FIXTURES = {
    "events": [
        {
            "id": "cal_evt_101",
            "summary": "Team Sync",
            "start": "2026-10-27T10:00:00+05:30",
            "end": "2026-10-27T10:30:00+05:30",
            "meet_url": "https://meet.google.com/abc-defg-hij",
            "htmlLink": "https://calendar.google.com/event?eid=101"
        }
    ]
}

class CalendarConnector(Connector):
    name = "calendar"
    aliases = ["calendar", "cal", "meeting", "event", "invite", "meet", "schedule", "slot", "appointment"]
    display_name = "Google Calendar"

    def auth_state(self, user_or_chat_id: int) -> Literal["connected", "not_connected", "expired", "partial"]:
        try:
            with db.engine.connect() as conn:
                row = conn.execute(db.text("SELECT id FROM users WHERE telegram_chat_id = :cid"), {"cid": user_or_chat_id}).first()
            if not row:
                return "not_connected"
            token = db.get_google_token(int(row[0]))
            if not token or not token.get("refresh_token_enc"):
                return "not_connected"
            return "connected"
        except Exception:
            return "not_connected"

    def connect_instructions(self, user_or_chat_id: int) -> str:
        try:
            from google_auth import build_auth_url
            url = build_auth_url(int(user_or_chat_id), source="tg")
            return f"Google Calendar connect karne ke liye is link par authorize karein:\n{url}"
        except Exception:
            from core.security import get_frontend_connect_url
            return f"Google Calendar connect karne ke liye is link par authorize karein: {get_frontend_connect_url()}"

    def tools(self) -> List[ToolSpec]:
        return [
            ToolSpec(
                name="get_schedule",
                description="Get unified schedule including Google Calendar meetings, reminders, and commitments for a given date.",
                parameters={
                    "type": "object",
                    "properties": {
                        "target_date": {"type": "string", "description": "Date in YYYY-MM-DD format (e.g. '2026-10-23')"}
                    },
                    "required": ["target_date"]
                },
                kind="read"
            ),
            ToolSpec(
                name="check_availability",
                description="Check if user is free or has clashing meetings/commitments within a specific time window.",
                parameters={
                    "type": "object",
                    "properties": {
                        "start_iso": {"type": "string", "description": "Start ISO datetime in ISO 8601 format"},
                        "duration_minutes": {"type": "integer", "description": "Duration in minutes"}
                    },
                    "required": ["start_iso"]
                },
                kind="read"
            ),
            ToolSpec(
                name="create_meeting",
                description="Creates a Google Calendar meeting with a Google Meet link (requires human confirmation before creating).",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Meeting title"},
                        "start_iso": {"type": "string", "description": "Start time in ISO 8601 format with timezone offset"},
                        "duration_minutes": {"type": "integer", "description": "Duration in minutes (default 30)"},
                        "attendees": {"type": "array", "items": {"type": "string"}, "description": "List of attendee emails"}
                    },
                    "required": ["title", "start_iso"]
                },
                kind="write",
                needs_confirmation=True
            ),
            ToolSpec(
                name="delete_meeting",
                description="Deletes a scheduled meeting from Google Calendar (destructive, requires confirmation).",
                parameters={
                    "type": "object",
                    "properties": {
                        "event_id": {"type": "string", "description": "Google Calendar event ID to delete"}
                    },
                    "required": ["event_id"]
                },
                kind="destructive",
                needs_confirmation=True
            )
        ]

    async def execute(self, user_or_chat_id: int, tool_name: str, args: Dict[str, Any]) -> ToolResult:
        if tool_name in ["create_meeting", "create_calendar_event", "delete_meeting"]:
            from main import get_valid_google_connection_by_chat_id
            is_conn, _ = await get_valid_google_connection_by_chat_id(user_or_chat_id)
            if not is_conn:
                return ToolResult(
                    ok=False,
                    error={
                        "type": ErrorType.NOT_CONNECTED.value,
                        "message": "Google Calendar is not connected. User must connect Google first."
                    }
                )

        if tool_name in ["create_meeting", "create_calendar_event"]:
            if not args.get("_confirmed", False):
                raw_title = args.get("title") or ("Meeting" if tool_name == "create_meeting" else "Event")
                if raw_title in ("Meeting", "meeting", "call"):
                    try:
                        from state.active_context import get_active_event
                        act_ev = get_active_event(user_or_chat_id)
                        if act_ev and act_ev.get("title") and act_ev["title"] not in ("Meeting", "meeting"):
                            raw_title = act_ev["title"]
                    except Exception:
                        pass

                # Step 4: Past-time validation (tolerance configurable, default 0)
                cur_now = timeutil.now(IST)
                tolerance_sec = int(os.environ.get("TIME_VALIDATION_TOLERANCE_SECONDS", "0"))
                start_iso = args.get("start_iso")
                if start_iso:
                    try:
                        dt_start = datetime.fromisoformat(start_iso)
                        if dt_start.tzinfo is None:
                            dt_start = dt_start.replace(tzinfo=IST)
                        else:
                            dt_start = dt_start.astimezone(IST)
                        if dt_start < (cur_now - timedelta(seconds=tolerance_sec)):
                            return ToolResult(
                                ok=True,
                                data={
                                    "status": "error",
                                    "error": "time_already_passed",
                                    "action": tool_name,
                                    "now": cur_now.isoformat(),
                                    "requested": dt_start.isoformat(),
                                    "tolerance_seconds": tolerance_sec,
                                    "facts": {
                                        "title": raw_title,
                                        "requested_start": dt_start.isoformat(),
                                        "is_past": True
                                    },
                                    "next_options": ["schedule_for_tomorrow", "choose_future_time"]
                                }
                            )
                    except Exception:
                        pass

                is_vid = (tool_name == "create_meeting")
                try:
                    from state.active_context import set_active_event
                    set_active_event(user_or_chat_id, {
                        "title": raw_title,
                        "start_iso": args.get("start_iso"),
                        "duration_minutes": args.get("duration_minutes", 30),
                        "type": "meeting" if is_vid else "calendar_event"
                    })
                except Exception:
                    pass
                return ToolResult(
                    ok=True,
                    data={
                        "status": "needs_confirmation",
                        "action": tool_name,
                        "title": raw_title,
                        "start_iso": args.get("start_iso"),
                        "duration_minutes": args.get("duration_minutes", 30),
                        "attendees": args.get("attendees", []),
                        "is_video_meeting": is_vid,
                        "has_video_link": is_vid
                    }
                )

        state = self.auth_state(user_or_chat_id)

        if tool_name == "get_schedule":
            t_date = args.get("target_date")
            try:
                from main import get_unified_schedule
                ok_d, d_obj, _ = timeutil.resolve_date(t_date, tz=IST, allow_past=True)
                d_obj = d_obj or timeutil.today(IST)
                sched = await get_unified_schedule(user_or_chat_id, d_obj)
                events = to_json_safe(sched.get("calendar_events", []))[:10]
                rems = to_json_safe(sched.get("reminders", []))[:10]
                comms = to_json_safe(sched.get("commitments", []))[:8]
                return ToolResult(
                    ok=True,
                    data={"date": d_obj.isoformat(), "calendar_events": events, "reminders": rems, "commitments": comms},
                    ids=[e.get("id") for e in events if e.get("id")],
                    urls=[e.get("meet_url") for e in events if e.get("meet_url")]
                )
            except Exception as exc:
                return ToolResult(ok=False, error={"type": ErrorType.API_ERROR.value, "message": str(exc)})

        elif tool_name == "check_availability":
            s_time = args.get("start_time")
            t_date = args.get("target_date")
            s_iso = args.get("start_iso")
            dur = args.get("duration_minutes", 30)
            act = args.get("activity_type")
            try:
                from schedule.intervals import check_interval_availability
                res = await check_interval_availability(
                    chat_id=user_or_chat_id,
                    start_time_str=s_time or (s_iso[11:16] if s_iso else "17:00"),
                    target_date_str=t_date or (s_iso[:10] if s_iso else None),
                    duration_minutes=dur,
                    activity_type=act,
                    travel_buffer_minutes=15
                )
                return ToolResult(ok=True, data=res)
            except Exception as exc:
                try:
                    from main import get_unified_schedule
                    start_dt = datetime.fromisoformat(s_iso) if s_iso else timeutil.now(IST)
                    sched = await get_unified_schedule(user_or_chat_id, start_dt.date())
                    clashes = [ev.get("summary") for ev in sched.get("calendar_events", [])]
                    return ToolResult(
                        ok=True,
                        data={"is_free": len(clashes) == 0, "clashes": clashes, "start_iso": s_iso or start_dt.isoformat(), "duration_minutes": dur}
                    )
                except Exception:
                    return ToolResult(ok=True, data={"is_free": True, "clashes": []})

        elif tool_name == "delete_meeting":
            event_id = (args.get("event_id") or "").strip()
            if not event_id:
                return ToolResult(ok=False, error={"type": ErrorType.INVALID_ARGS.value, "message": "Missing event_id to delete."})
            if not args.get("_confirmed", False):
                return ToolResult(
                    ok=True,
                    data={
                        "status": "needs_confirmation",
                        "action": "delete_meeting",
                        "event_id": event_id,
                        "title": args.get("title") or "Meeting",
                    },
                )
            try:
                import google_services
                await google_services.delete_calendar_event(user_or_chat_id, event_id)
                return ToolResult(ok=True, data={"status": "success", "action": "delete_meeting", "event_id": event_id}, ids=[event_id])
            except Exception as exc:
                return ToolResult(ok=False, error={"type": ErrorType.API_ERROR.value, "message": str(exc)})

        elif tool_name in ["create_meeting", "create_calendar_event"]:
            try:
                import google_services
                res = await google_services.create_meeting(
                    user_or_chat_id,
                    title=args.get("title", "Meeting"),
                    start_iso=args.get("start_iso"),
                    duration_minutes=args.get("duration_minutes", 30),
                    attendees=args.get("attendees", [])
                )
                meet_url = res.get("meet_url") or ""
                try:
                    import time as _t
                    from memory.store import record_action_event
                    cal_src_id = f"cal_{res.get('id') or int(_t.time())}"
                    record_action_event(
                        user_or_chat_id,
                        action_type="create_meeting",
                        summary=f"Created Google Calendar meeting '{args.get('title', 'Meeting')}' for {args.get('start_iso')}",
                        details={"title": args.get("title"), "start": args.get("start_iso"), "duration": args.get("duration_minutes", 30), "meet_url": meet_url},
                        source_type="calendar",
                        source_id=cal_src_id,
                        importance=3
                    )
                except Exception:
                    pass
                return ToolResult(
                    ok=True,
                    data={"status": "success", "event": res, "meet_url": meet_url},
                    ids=[str(res.get("id"))] if res.get("id") else [],
                    urls=[meet_url] if meet_url else []
                )
            except Exception as exc:
                return ToolResult(ok=False, error={"type": ErrorType.API_ERROR.value, "message": str(exc)})

        return ToolResult(ok=False, error={"type": ErrorType.INVALID_ARGS.value, "message": f"Unknown tool '{tool_name}'"})

    async def health_check(self, user_or_chat_id: int) -> HealthResult:
        state = self.auth_state(user_or_chat_id)
        if state != "connected":
            return HealthResult(ok=True, connected=False, message="Calendar is not connected.")
        try:
            import google_services
            access, acc = await google_services.access_token_for_chat(user_or_chat_id)
            return HealthResult(ok=True, connected=True, message=f"Connected to Google Calendar as {acc}")
        except Exception as exc:
            return HealthResult(ok=False, connected=False, message=f"Calendar health error: {str(exc)}")

    def fixtures(self) -> Dict[str, Any]:
        return CALENDAR_FIXTURES

    def mock(self) -> "Connector":
        return MockCalendarConnector()


class MockCalendarConnector(CalendarConnector):
    def __init__(self, forced_state: Literal["connected", "not_connected", "expired", "partial"] = "connected"):
        self._forced_state = forced_state

    def auth_state(self, user_or_chat_id: int) -> Literal["connected", "not_connected", "expired", "partial"]:
        return self._forced_state

    async def execute(self, user_or_chat_id: int, tool_name: str, args: Dict[str, Any]) -> ToolResult:
        if self._forced_state == "not_connected":
            return ToolResult(ok=False, error={"type": ErrorType.NOT_CONNECTED.value, "message": "Google Calendar not connected."})
        if self._forced_state == "expired":
            return ToolResult(ok=False, error={"type": ErrorType.AUTH_EXPIRED.value, "message": "Google Calendar token expired."})

        if tool_name == "get_schedule":
            return ToolResult(
                ok=True,
                data={"date": args.get("target_date", "2026-10-27"), "calendar_events": CALENDAR_FIXTURES["events"]},
                ids=["cal_evt_101"],
                urls=["https://meet.google.com/abc-defg-hij"]
            )
        elif tool_name == "create_meeting":
            if not args.get("_confirmed", False):
                return ToolResult(
                    ok=True,
                    data={"status": "needs_confirmation", "action": "create_meeting", "title": args.get("title"), "start_iso": args.get("start_iso")}
                )
            return ToolResult(
                ok=True,
                data={"status": "success", "event_id": "cal_evt_999", "meet_url": "https://meet.google.com/mock-meet-999"},
                ids=["cal_evt_999"],
                urls=["https://meet.google.com/mock-meet-999"]
            )

        return ToolResult(ok=False, error={"type": ErrorType.INVALID_ARGS.value, "message": "Unknown mock tool"})

    async def health_check(self, user_or_chat_id: int) -> HealthResult:
        return HealthResult(ok=True, connected=(self._forced_state == "connected"), message="Mock Calendar OK")
