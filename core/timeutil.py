"""
core/timeutil.py - Centralized Temporal & Clock Authority for PeculiarAI.

Exposes ONE clock function (core.timeutil.now) used across the entire application.
Supports FrozenClock injection for deterministic testing and past/cutoff date rejection.
"""

from __future__ import annotations
import re
from datetime import datetime, date, time, timezone, timedelta
from typing import Optional, Union, Tuple, Dict, Any
from zoneinfo import ZoneInfo

# Standard Default Timezone for PeculiarAI (India Standard Time)
DEFAULT_TIMEZONE = ZoneInfo("Asia/Kolkata")
IST = DEFAULT_TIMEZONE

# Global Clock Anchor for FrozenClock test injection
_FROZEN_NOW: Optional[datetime] = None


def set_frozen_clock(dt: Optional[datetime]) -> None:
    """Set or clear the global frozen clock for testing."""
    global _FROZEN_NOW
    _FROZEN_NOW = dt


def get_frozen_clock() -> Optional[datetime]:
    """Retrieve the current frozen clock value if set."""
    return _FROZEN_NOW


def resolve_timezone(tz: Optional[Union[str, ZoneInfo, timezone]] = None) -> ZoneInfo:
    """Resolve a timezone string, ZoneInfo, or timezone to a valid ZoneInfo."""
    if tz is None:
        return DEFAULT_TIMEZONE
    if isinstance(tz, ZoneInfo):
        return tz
    if isinstance(tz, timezone):
        return ZoneInfo("UTC") if tz == timezone.utc else DEFAULT_TIMEZONE
    if isinstance(tz, str):
        try:
            return ZoneInfo(tz.strip())
        except Exception:
            return DEFAULT_TIMEZONE
    return DEFAULT_TIMEZONE


def now(tz: Optional[Union[str, ZoneInfo, timezone]] = None) -> datetime:
    """
    Return the current timezone-aware datetime.
    Respects FrozenClock when active.
    """
    target_tz = resolve_timezone(tz)
    if _FROZEN_NOW is not None:
        if _FROZEN_NOW.tzinfo is None:
            aware = _FROZEN_NOW.replace(tzinfo=target_tz)
        else:
            aware = _FROZEN_NOW.astimezone(target_tz)
        return aware
    return datetime.now(target_tz)


def today(tz: Optional[Union[str, ZoneInfo, timezone]] = None) -> date:
    """
    Return current date in the specified timezone.
    Respects FrozenClock when active.
    """
    return now(tz).date()


def utcnow() -> datetime:
    """Return current UTC datetime (timezone-aware)."""
    return now(timezone.utc)


def date_metadata(target_date: date, current_date: date) -> dict:
    """
    Format standard date metadata for READ tools so the model cannot mistake past/future dates.
    """
    diff = (target_date - current_date).days
    if diff == 0:
        rel = "today"
    elif diff == 1:
        rel = "tomorrow"
    elif diff == -1:
        rel = "yesterday"
    elif diff < -1:
        rel = f"{-diff} days ago"
    else:
        rel = f"in {diff} days"
    return {
        "date": target_date.isoformat(),
        "today": current_date.isoformat(),
        "is_today": (target_date == current_date),
        "relative": rel,
        "day_label": "today" if target_date == current_date else target_date.strftime("%A, %d %B %Y")
    }


def resolve_date(
    date_str: Optional[str],
    tz: Optional[Union[str, ZoneInfo, timezone]] = None,
    allow_past: bool = False
) -> Tuple[bool, Optional[date], Optional[str]]:
    """
    Strict date resolution:
    - If date_str is missing or empty -> defaults to today in user's timezone.
    - If date_str is provided: parses ISO YYYY-MM-DD (or DD-MM-YYYY).
    - If allow_past is False and date is before today -> rejects with structured error.
    - If allow_past is True (for READ tools) -> accepts any valid historical calendar date.
    
    Returns: (is_valid, resolved_date, error_message)
    """
    user_tz = resolve_timezone(tz)
    current_date = today(user_tz)

    if not date_str or not str(date_str).strip():
        return True, current_date, None

    clean_str = str(date_str).strip()
    low_str = clean_str.lower()

    # Relative expressions
    if low_str in ("today", "aaj"):
        parsed = current_date
    elif low_str in ("yesterday", "beeta kal", "kal (past)"):
        parsed = current_date - timedelta(days=1)
    elif low_str in ("tomorrow", "kal", "aane wala kal"):
        parsed = current_date + timedelta(days=1)
    elif low_str in ("last week", "past week", "pichla hafta", "pichle hafte"):
        parsed = current_date - timedelta(days=7)
    else:
        # Match YYYY-MM-DD
        match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", clean_str)
        if match:
            y_p, m_p, d_p = int(match.group(1)), int(match.group(2)), int(match.group(3))
            try:
                parsed = date(y_p, m_p, d_p)
            except ValueError:
                return False, None, f"Invalid calendar date '{clean_str}'."
        else:
            # Fallback check for DD-MM-YYYY or common numeric formats
            match_alt = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})", clean_str)
            if match_alt:
                d_p, m_p, y_p = int(match_alt.group(1)), int(match_alt.group(2)), int(match_alt.group(3))
                try:
                    parsed = date(y_p, m_p, d_p)
                except ValueError:
                    return False, None, f"Invalid date '{clean_str}'"
            else:
                # Natural date parsing fallback via dateutil (e.g. '10 Oct', 'October 10', '15 Nov 2026')
                try:
                    import dateutil.parser
                    dt_default = datetime(current_date.year, current_date.month, current_date.day)
                    parsed_dt = dateutil.parser.parse(clean_str, default=dt_default)
                    parsed = parsed_dt.date()
                except Exception:
                    return False, None, f"Invalid date format '{clean_str}'. Expected YYYY-MM-DD."

    # Check if date is in the past for WRITE operations
    if not allow_past and parsed < current_date:
        return (
            False,
            None,
            f"Date '{clean_str}' is in the past. Today is {current_date.isoformat()} ({user_tz.key}). "
            f"Please provide an upcoming date or confirm if you mean today {current_date.isoformat()}."
        )

    return True, parsed, None


def resolve_time(
    time_str: Optional[str],
    default_time: Optional[time] = None
) -> Tuple[bool, Optional[time], Optional[str]]:
    """
    Resolve time string in HH:MM or HH:MM:SS (24-hour or 12-hour with AM/PM).
    Returns: (is_valid, resolved_time, error_message)
    """
    if not time_str or not str(time_str).strip():
        if default_time is not None:
            return True, default_time, None
        return False, None, "Time parameter is missing or empty."

    clean_str = str(time_str).strip().upper()

    # 12-hour format: e.g. 5:30 PM, 05:30PM, 5 PM
    m12 = re.match(r"^(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(AM|PM)$", clean_str)
    if m12:
        hr = int(m12.group(1))
        mn = int(m12.group(2) or 0)
        sec = int(m12.group(3) or 0)
        meridiem = m12.group(4)
        if hr == 12:
            hr = 0 if meridiem == "AM" else 12
        elif meridiem == "PM":
            hr += 12
        if 0 <= hr <= 23 and 0 <= mn <= 59 and 0 <= sec <= 59:
            return True, time(hr, mn, sec), None
        return False, None, f"Invalid 12-hour time '{clean_str}'"

    # 24-hour format: e.g. 17:00, 17:00:00, 09:15
    m24 = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", clean_str)
    if m24:
        hr = int(m24.group(1))
        mn = int(m24.group(2))
        sec = int(m24.group(3) or 0)
        if 0 <= hr <= 23 and 0 <= mn <= 59 and 0 <= sec <= 59:
            return True, time(hr, mn, sec), None
        return False, None, f"Invalid 24-hour time '{clean_str}'"

    return False, None, f"Unrecognized time format '{clean_str}'. Expected HH:MM or HH:MM AM/PM."


def resolve_datetime(
    date_str: Optional[str],
    time_str: Optional[str],
    tz: Optional[Union[str, ZoneInfo, timezone]] = None,
    allow_past: bool = False,
    default_time: Optional[time] = None
) -> Tuple[bool, Optional[datetime], Optional[str]]:
    """
    Resolve both date and time into a timezone-aware datetime.
    Returns: (is_valid, resolved_datetime, error_message)
    """
    user_tz = resolve_timezone(tz)
    ok_d, resolved_d, err_d = resolve_date(date_str, tz=user_tz, allow_past=allow_past)
    if not ok_d:
        return False, None, err_d

    ok_t, resolved_t, err_t = resolve_time(time_str, default_time=default_time)
    if not ok_t:
        return False, None, err_t

    assert resolved_d is not None and resolved_t is not None
    combined = datetime.combine(resolved_d, resolved_t, tzinfo=user_tz)

    # Check if combined datetime is in past
    if not allow_past:
        cur_now = now(user_tz)
        if combined < cur_now - timedelta(minutes=2):  # 2-minute grace for turn processing
            return (
                False,
                None,
                f"Datetime '{combined.isoformat()}' is in the past. Current time is {cur_now.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}). "
                f"Please provide an upcoming time."
            )

    return True, combined, None


def detect_contradictory_time_cues(
    user_text: Optional[str],
    explicit_time: Optional[time] = None,
) -> Optional[Dict[str, Any]]:
    """
    Detect contradictory time cues (e.g. '5pm ... morning', '9am tonight', '10pm subah')
    so write/scheduling tools clarify AM vs PM instead of guessing silently.
    Returns structured conflict metadata when contradictory, else None.
    """
    txt = (user_text or "").strip()
    if not txt:
        return None
    low = txt.lower()

    # Collect explicit time mentions with optional am/pm
    time_matches = list(re.finditer(r'\b(1[0-2]|0?[1-9]|2[0-3]|1[3-9])(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)?\b', low))
    meridiem_times = [m for m in time_matches if m.group(3)]
    has_am_tok = any(m.group(3).replace(".", "").lower() == "am" for m in meridiem_times)
    has_pm_tok = any(m.group(3).replace(".", "").lower() == "pm" for m in meridiem_times)

    has_morning = bool(re.search(r'\b(?:morning|subah|subha|savere|svere)\b', low))
    has_evening_night = bool(re.search(r'\b(?:tonight|evening|shaam|sham|raat|night|mid\s*night)\b', low))
    has_afternoon = bool(re.search(r'\b(?:afternoon|dopahar|noon)\b', low))

    # Do not flag legitimate multi-event inputs combining morning + evening with multiple times
    distinct_hours = {int(m.group(1)) % 12 for m in meridiem_times}
    if len(meridiem_times) >= 2 and len(distinct_hours) >= 2 and not (has_am_tok and has_pm_tok and len(meridiem_times) == 1):
        # Multiple distinct times (e.g. "7am morning gym and 6pm evening call") -> valid multi-event turn
        if (has_am_tok and has_morning) and (has_pm_tok and (has_evening_night or has_afternoon)):
            return None

    # Extract representative hour/min for a clear clarification prompt
    rep_hr = None
    rep_mn = 0
    if meridiem_times:
        rep_hr = int(meridiem_times[0].group(1))
        rep_mn = int(meridiem_times[0].group(2) or 0)
    elif explicit_time is not None:
        rep_hr = explicit_time.hour
        rep_mn = explicit_time.minute
    if rep_hr is not None:
        h12 = rep_hr % 12 or 12
        am_lbl = f"{h12}:{rep_mn:02d} AM"
        pm_lbl = f"{h12}:{rep_mn:02d} PM"
    else:
        am_lbl, pm_lbl = "AM (morning)", "PM (evening)"

    # Case 1: Both AM and PM meridiem markers on single time / same-hour contradiction
    if has_am_tok and has_pm_tok and len(distinct_hours) <= 1:
        return {
            "reason": "contradictory_time_cues",
            "conflict": "am_vs_pm",
            "clarification_question": (
                f"You mentioned conflicting AM and PM times — did you mean {am_lbl} or {pm_lbl}? "
                "Please confirm AM or PM first so I schedule it accurately."
            ),
        }

    # Case 2: PM cue vs morning cue (e.g. "5pm tomorrow in morning")
    pm_by_explicit = explicit_time is not None and 12 <= explicit_time.hour <= 23
    if (has_pm_tok or (pm_by_explicit and not has_am_tok)) and has_morning and not (has_evening_night or has_afternoon):
        return {
            "reason": "contradictory_time_cues",
            "conflict": "pm_vs_morning",
            "clarification_question": (
                f"There's a time conflict in your request — did you mean {am_lbl} (morning) or {pm_lbl} (evening)? "
                "Please confirm AM or PM before I save it."
            ),
        }

    # Case 3: AM cue vs evening/night/tonight cue (e.g. "9am tonight")
    am_by_explicit = explicit_time is not None and 0 <= explicit_time.hour < 12
    if (has_am_tok or (am_by_explicit and not has_pm_tok)) and has_evening_night and not has_morning:
        return {
            "reason": "contradictory_time_cues",
            "conflict": "am_vs_evening_night",
            "clarification_question": (
                f"There's a time conflict in your request — did you mean {am_lbl} (morning) or {pm_lbl} (evening/night)? "
                "Please confirm AM or PM before I save it."
            ),
        }

    return None


def check_time_contradiction_for_tool(
    tool_name: str,
    user_context: Optional[Dict[str, Any]],
    explicit_time: Optional[time] = None,
) -> Optional[Dict[str, Any]]:
    """Build standardized needs_info payload when contradictory AM/PM cues appear."""
    user_text = ""
    if isinstance(user_context, dict):
        user_text = str(user_context.get("user_text") or "")
    conflict = detect_contradictory_time_cues(user_text, explicit_time=explicit_time)
    if not conflict:
        return None
    return {
        "action": tool_name,
        "tool_name": tool_name,
        "status": "needs_info",
        "clarification_required": True,
        "error": conflict["reason"],
        "conflict": conflict["conflict"],
        "missing_fields": ["time_clarification"],
        "message": conflict["clarification_question"],
        "facts": {"conflict": conflict["conflict"], "clarification_question": conflict["clarification_question"]},
        "next_options": ["confirm_am", "confirm_pm"],
    }

