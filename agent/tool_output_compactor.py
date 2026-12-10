"""
SapticAI Universal Post-Execution Tool-Output Compactor & Pruner
-----------------------------------------------------------------
Applied uniformly to EVERY tool output before Pass 2 LLM synthesis:
1. Recursively strips dead API metadata, empty containers, and base64 blobs.
2. Cleans email HTML/tracking pixels/signature chains & webpage navigation/cookie boilerplate.
3. Projects heavy connectors (places, emails, calendar, web) to minimal high-signal fields.
4. Enforces hardware-scaled result & character limits via ResourceProfile (512MB -> 2GB -> 4GB+).
5. Serializes into minified JSON (`separators=(",",":")`) with smart head+tail summarization.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Dict, List, Optional

_DEAD_API_KEYS = frozenset({
    "etag",
    "kind",
    "photo_reference",
    "photos",
    "viewport",
    "plus_code",
    "scope",
    "icon",
    "icon_mask_base_uri",
    "html_attributions",
    "periods",
    "raw",
    "headers",
    "debug",
    "trace",
    "avatar_url",
    "icon_url",
    "conference_data",
    "conferenceData",
    "html_content",
    "snippet_html",
    "node_id",
    "gravatar_id",
    "followers_url",
    "following_url",
    "gists_url",
    "starred_url",
    "subscriptions_url",
    "organizations_url",
    "events_url",
    "received_events_url",
    "blobs_url",
    "trees_url",
    "git_commits_url",
    "commits_url",
    "statuses_url",
})

_LIST_KEYS = (
    "results",
    "items",
    "events",
    "calendar_events",
    "reminders",
    "emails",
    "places",
    "movies",
    "repos",
    "repositories",
    "pages",
    "files",
    "issues",
    "contacts",
    "commitments",
    "records",
)

_DATA_URI_RE = re.compile(r"data:[^;\s]+;base64,[A-Za-z0-9+/=_-]{40,}", re.IGNORECASE)
_LONG_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=_-]{240,}$")
_TRACKING_PIXEL_RE = re.compile(
    r"<img\b[^>]*(?:width\s*=\s*[\"']?[01][\"']?|height\s*=\s*[\"']?[01][\"']?|track|pixel|open\.)[^>]*>",
    re.IGNORECASE,
)
_EMAIL_SIG_SPLIT_RE = re.compile(
    r"(?:\n--\s*\n|\r?\n_{3,}\r?\n|\r?\nSent from my (?:iPhone|iPad|Android|Galaxy|Mobile)\b|"
    r"\r?\nOn .{5,120}\bwrote:\s*|\r?\n-{4,}\s*(?:Original Message|Forwarded message)\s*-{4,})",
    re.IGNORECASE,
)
_COOKIE_BANNER_RE = re.compile(
    r"(?:We use cookies|Accept all cookies|Reject non-essential|Cookie Policy|Manage Consent|Privacy Preference Center)[^.\n]*[.\n]?",
    re.IGNORECASE,
)


def clean_email_text(text: Optional[str]) -> str:
    """Strip HTML/CSS/scripts, tracking pixels, and forwarded/signature tails from email text."""
    if not text:
        return ""
    s = str(text)
    # Preserve nonce wrappers around already-wrapped untrusted text while cleaning inside
    nonce_m = re.match(r"^(<untrusted_content[^>]*>)(.*)(</untrusted_content[^>]*>)$", s.strip(), re.DOTALL)
    prefix, body, suffix = (nonce_m.group(1), nonce_m.group(2), nonce_m.group(3)) if nonce_m else ("", s, "")

    body = _TRACKING_PIXEL_RE.sub(" ", body)
    body = re.sub(r"(?is)<(style|script|head|svg|noscript).*?</\1>", " ", body)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = html.unescape(body)
    body = _EMAIL_SIG_SPLIT_RE.split(body, maxsplit=1)[0]
    body = re.sub(r"\s+", " ", body).strip()
    return f"{prefix}{body}{suffix}" if prefix else body


def clean_webpage_text(raw_html_or_text: Optional[str], is_html: bool = True) -> str:
    """Strip navbars, headers, footers, scripts, cookie banners, and collapse duplicate whitespace."""
    if not raw_html_or_text:
        return ""
    s = str(raw_html_or_text)
    if is_html or ("<" in s and ">" in s):
        s = re.sub(
            r"(?is)<(script|style|noscript|svg|nav|footer|header|aside|form)[^>]*>.*?</\1>",
            " ",
            s,
        )
        s = _TRACKING_PIXEL_RE.sub(" ", s)
        s = re.sub(r"<[^>]+>", " ", s)
        s = html.unescape(s)
    s = _COOKIE_BANNER_RE.sub(" ", s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def smart_head_tail(text: str, max_chars: int) -> str:
    """Keep 70% head + 25% tail when text exceeds max_chars so both intro and conclusions survive."""
    if len(text) <= max_chars:
        return text
    if max_chars <= 80:
        return text[: max(1, max_chars - 3)] + "..."
    sep = "\n...[truncated]...\n"
    avail = max_chars - len(sep)
    head_len = int(avail * 0.72)
    tail_len = max(0, avail - head_len)
    if tail_len < 30:
        return text[: max_chars - 3] + "..."
    return f"{text[:head_len].rstrip()}{sep}{text[-tail_len:].lstrip()}"


def _is_empty_container(val: Any) -> bool:
    if val is None or val == "":
        return True
    if isinstance(val, (list, dict, tuple, set)) and len(val) == 0:
        return True
    return False


def prune_dead_metadata(obj: Any, _depth: int = 0) -> Any:
    """Recursively remove dead API keys, base64 blobs, and empty strings/containers (keeps bool/0)."""
    if _depth > 8:
        return obj
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            k_str = str(k)
            if k_str in _DEAD_API_KEYS:
                continue
            cleaned_v = prune_dead_metadata(v, _depth + 1)
            if _is_empty_container(cleaned_v):
                continue
            out[k_str] = cleaned_v
        return out
    if isinstance(obj, list):
        out_list: List[Any] = []
        for item in obj:
            cleaned_i = prune_dead_metadata(item, _depth + 1)
            if _is_empty_container(cleaned_i):
                continue
            out_list.append(cleaned_i)
        return out_list
    if isinstance(obj, str):
        if _DATA_URI_RE.search(obj):
            return _DATA_URI_RE.sub("[base64-media omitted]", obj)
        s_strip = obj.strip()
        if len(s_strip) >= 240 and " " not in s_strip and _LONG_BASE64_RE.match(s_strip):
            return "[base64 omitted]"
        return obj
    return obj


def _project_places_item(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    out: Dict[str, Any] = {}
    name = item.get("name") or item.get("title")
    if name:
        out["name"] = str(name)[:110]
    if item.get("rating") is not None:
        out["rating"] = item["rating"]
    reviews = item.get("reviews") if item.get("reviews") is not None else item.get("ratingCount")
    if reviews is not None:
        out["reviews"] = reviews
    if item.get("address"):
        out["address"] = str(item["address"])[:140]
    if item.get("phone") or item.get("phoneNumber"):
        out["phone"] = item.get("phone") or item.get("phoneNumber")
    if item.get("open_now") is not None:
        out["open_now"] = item["open_now"]
    if item.get("price") or item.get("priceLevel"):
        out["price"] = item.get("price") or item.get("priceLevel")
    if item.get("url"):
        out["url"] = item["url"]
    if item.get("snippet") and not out.get("address"):
        out["snippet"] = str(item["snippet"])[:180]
    return out or item


def _project_calendar_event(ev: Any) -> Any:
    if not isinstance(ev, dict):
        return ev
    out: Dict[str, Any] = {}
    if ev.get("id"):
        out["id"] = ev["id"]
    title = ev.get("title") or ev.get("summary")
    if title:
        out["title"] = str(title)[:120]
    for k in ("start", "end", "location"):
        if ev.get(k):
            out[k] = ev[k]
    atts = ev.get("attendees")
    if isinstance(atts, list) and atts:
        emails = []
        for a in atts:
            if isinstance(a, dict) and a.get("email"):
                emails.append(a["email"])
            elif isinstance(a, str) and a.strip():
                emails.append(a.strip())
        if emails:
            out["attendees"] = emails[:10]
    meet = ev.get("meet_link") or ev.get("meet_url")
    if meet:
        out["meet_link"] = meet
    return out or ev


def _project_email_item(em: Any) -> Any:
    if not isinstance(em, dict):
        return em
    out = dict(em)
    for bkey in ("body", "body_snippet", "snippet"):
        if isinstance(out.get(bkey), str):
            out[bkey] = clean_email_text(out[bkey])[:260]
    return out


def _project_tool_payload(trimmed: Dict[str, Any], t_low: str, max_items: int, is_free_tier: bool) -> Dict[str, Any]:
    out = dict(trimmed)

    # Cap every list uniformly by hardware tier (keep web search at 3 on 512MB free tier)
    for lk in _LIST_KEYS:
        if isinstance(out.get(lk), list):
            cap = min(max_items, 3) if (is_free_tier and lk == "results" and t_low in ("search_web", "web_search")) else max_items
            sliced = out[lk][:cap]
            if t_low == "find_nearby_places" or lk == "places":
                sliced = [_project_places_item(x) for x in sliced]
            elif lk in ("emails",) or t_low in ("search_user_emails", "read_email"):
                sliced = [_project_email_item(x) for x in sliced]
            elif lk in ("events", "calendar_events") or t_low in ("list_calendar_events", "get_schedule"):
                sliced = [_project_calendar_event(x) for x in sliced]
            elif t_low in ("search_web", "web_search") and lk == "results":
                sliced = [
                    {
                        **{k: v for k, v in r.items() if k != "snippet"},
                        **({"snippet": str(r.get("snippet") or "")[:220]} if "snippet" in r else {}),
                    } if isinstance(r, dict) else r
                    for r in sliced
                ]
            out[lk] = sliced

    if t_low in ("read_webpage", "fetch_url", "browse_and_extract_content"):
        for wk in ("content", "content_snippet", "raw_content", "message"):
            if isinstance(out.get(wk), str) and len(out[wk]) > 600:
                out[wk] = clean_webpage_text(out[wk], is_html=False)

    return out


def compact_tool_output(
    res: Any,
    max_chars: Optional[int] = None,
    tool_name: str = "",
) -> str:
    """
    Universal post-execution tool compactor wired into agent/loop.py & token_budget.
    Automatically scales max_items and max_chars from ResourceProfile unless overridden.
    """
    from core.resource_profile import get_resource_profile

    prof = get_resource_profile()
    effective_limit = int(max_chars) if max_chars is not None else int(prof.tool_max_chars)
    t_low = (tool_name or "").strip().lower()

    # Strict category ceilings preserved on constrained 512 MB tier (or when caller uses small default)
    if prof.is_free_tier or effective_limit <= 2200:
        if t_low in ("search_web", "web_search", "find_nearby_places"):
            effective_limit = min(effective_limit, 1200)
        elif t_low in ("search_user_emails", "get_schedule", "list_reminders"):
            effective_limit = min(effective_limit, 1500)

    if not isinstance(res, dict):
        return smart_head_tail(str(res or ""), effective_limit)

    pruned = prune_dead_metadata(res)
    if not isinstance(pruned, dict):
        return smart_head_tail(str(pruned or ""), effective_limit)

    projected = _project_tool_payload(
        pruned,
        t_low=t_low,
        max_items=int(prof.tool_max_items),
        is_free_tier=bool(prof.is_free_tier),
    )

    try:
        raw_s = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        raw_s = str(projected)

    if len(raw_s) <= effective_limit:
        return raw_s

    # Trim bloated string fields cleanly using head+tail summary while keeping structured keys & URLs
    big_field_cap = max(240, min(700, effective_limit // 3))
    for big_k in (
        "raw_content", "html", "body", "body_snippet", "content",
        "content_snippet", "snippet", "ocr_text", "transcript", "message", "summary", "dossier",
    ):
        if isinstance(projected.get(big_k), str) and len(projected[big_k]) > big_field_cap:
            projected[big_k] = smart_head_tail(projected[big_k], big_field_cap)

    try:
        out_s = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        out_s = str(projected)

    if len(out_s) <= effective_limit:
        return out_s

    # Final proportional list squeeze if serialized JSON still exceeds ceiling
    for lk in _LIST_KEYS:
        if isinstance(projected.get(lk), list) and len(projected[lk]) > 3:
            projected[lk] = projected[lk][:3]
    try:
        out_s = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        out_s = str(projected)

    return out_s if len(out_s) <= effective_limit else smart_head_tail(out_s, effective_limit)
