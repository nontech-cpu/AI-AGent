"""
SapticAI Zero-Unsupported-Claims Grounding Verifier (Phase 5)
Guarantees that NO unverified or hallucinated claim reaches the user.
Replaces brittle keyword-based rules with a structured LLM claim-checker
{claims_action_done, which_action, claims_external_fact, sourced_by_tool}
while retaining deterministic checks for tool-result facts (status==success, IDs, URLs).
"""
import os
import re
import json
import logging
from urllib.parse import quote_plus
from typing import Dict, Any, List, Tuple, Optional

from connectors.guardrails import (
    extract_user_intent_text,
    is_cancellation_or_decline,
    is_inquiry_or_read_query,
)
from core.json_safe import safe_json_dumps

logger = logging.getLogger("peculiar_verifier")

MEET_URL_PATTERN = re.compile(r'https?://meet\.google\.com/[a-z0-9-]+', re.IGNORECASE)
EMAIL_PATTERN = re.compile(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+')

READ_ONLY_TOOL_NAMES = {
    "list_contacts", "get_contact", "list_reminders", "get_schedule",
    "search_memory", "get_measurements", "get_memory_health_radar",
    "check_integrations_status", "find_nearby_places", "search_web",
    "web_search", "fetch_url", "read_webpage", "get_current_time",
    "calculate", "search_user_emails", "list_github_repos",
    "get_github_file", "list_github_issues", "list_notion_pages",
    "get_notion_page_content", "get_weather", "convert_currency",
    "get_market_price", "get_movie_showtimes", "check_availability",
    "get_meet_link", "get_commitments", "execute_python_code"
}

CLAIM_CHECKER_SYSTEM_PROMPT = """Grounding & Truth Claim-Checker for SapticAI. Audit Draft Reply strictly against Evidence (Tool Results, Memory, User Query).

Output ONLY valid JSON (no markdown/backticks) with EXACT keys:
- "claims_action_done": bool. True ONLY if Draft states/implies a stateful/external action was completed/created/updated/deleted/wiped/sent this turn.
  Exceptions (return false): user declined/cancelled & reply acknowledges it; reply answers a past status/inquiry ("is my meeting cancelled?", "kya delete ho gaya?"); tool returned error/conflict/needs_info & reply explains/asks; reply asks confirmation or refuses.
- "which_action": str|null. Canonical tool name if claimed (e.g. "create_reminder", "delete_reminder", "update_reminder", "send_email", "create_meeting", "save_note_or_fact", "manage_list", "request_master_privacy_wipe", "clear_chat_history"), else null.
- "claims_external_fact": bool. True if Draft asserts specific live real-world facts (local businesses/malls, routes/highways/distances, orders/receipts, prices, weather, availability). False for general knowledge, translations, greetings, or casual chat.
- "claims_route_or_travel_time": bool. True if Draft asserts physical travel routes, roads/highways/bypasses, or travel durations.
- "claims_unavailable_capability": bool. True if Draft offers/claims unsupported actions (booking movie/flight/train/bus tickets, making purchases/orders, phone calls).
- "sourced_by_tool": bool. True ONLY if ALL claimed external facts, routes, or actions appear in actual Evidence (Tool Results or Memory Context). "(Source: ...)" strings inside Draft are NOT evidence.
- "reason": str. Concise 1-sentence reason.

SaaS Rule: `execute_python_code` cannot modify external SaaS (Notion/GitHub/Gmail/Calendar/Reminders), though generated document files (`files_sent`) ARE verified by it. If Draft claims an external SaaS/reminder mutation without the dedicated tool succeeding in Evidence, set claims_action_done=true, sourced_by_tool=false."""

REGIONAL_LABEL_REPLACEMENTS = {
    # Tamil
    "பெயர்": "Name",
    "பங்கு": "Role",
    "தொலைபேசி": "Phone",
    "மின்னஞ்சல்": "Email",
    "வாக்குறுதி": "Commitment",
    "தேதி": "Date",
    "நேரம்": "Time",
    "குறிப்பு": "Notes",
    # Telugu
    "పేరు": "Name",
    "పాత్ర": "Role",
    "ఫోన్": "Phone",
    "ఇమెయిల్": "Email",
    "నిబద్ధత": "Commitment",
    # Kannada
    "ಹೆಸರು": "Name",
    "ಪಾತ್ರ": "Role",
    "ದೂರವಾಣಿ": "Phone",
    "ಇಮೇಲ್": "Email",
    # Malayalam
    "പേര്": "Name",
    "പങ്ക്": "Role",
    "ഫോൺ": "Phone",
    "ഇമെയിൽ": "Email",
}


def extract_evidence_text(
    tool_results: List[Dict[str, Any]],
    memory_context: Optional[Dict[str, Any]] = None,
    user_query: str = "",
    recent_history: Optional[List[Dict[str, Any]]] = None
) -> str:
    """Combines all tool outputs, memory context, recent conversation turns, and user inputs into an audit string.
    Places primary Tool Results first so downstream verifier/rewrite character budgets never truncate live tool evidence behind history."""
    parts = []
    if tool_results:
        parts.append("Tool Results Evidence:")
        for idx, tr in enumerate(tool_results, 1):
            parts.append(f"Tool {idx}: {safe_json_dumps(tr, ensure_ascii=False)}")

    if user_query:
        parts.append(f"User Query & Details:\n{user_query}")

    if memory_context and memory_context.get("formatted_block"):
        parts.append(f"Memory Evidence:\n{memory_context['formatted_block']}")

    if recent_history:
        hist_lines = []
        for t in recent_history[-4:]:
            r = t.get("role", "turn")
            txt = str(t.get("text") or "").strip()
            if txt:
                hist_lines.append(f"{r}: {txt[:240]}")
        if hist_lines:
            parts.append("Recent Conversation History:\n" + "\n".join(hist_lines))

    return "\n\n".join(parts)


def sanitize_regional_scripts(reply: str) -> str:
    """Replaces non-Latin regional language field headers with English labels."""
    if re.search(r"[\u0B80-\u0D7F\u0980-\u0AFF]", reply):
        cleaned = reply
        for k, v in REGIONAL_LABEL_REPLACEMENTS.items():
            cleaned = cleaned.replace(k, v)
        cleaned = re.sub(r"[\u0B80-\u0D7F\u0980-\u0AFF]+", "", cleaned)
        return cleaned
    return reply


def _resolve_effective_user_lang(
    user_lang: str,
    user_query: str = "",
    draft_reply: str = "",
    explicit_lang_lock: bool = False
) -> str:
    """
    Resolves effective reply language strictly from explicit lock OR user_query script/language.
    NEVER lets Hinglish drift in draft_reply override a pure English user_query.
    """
    clean_lang = (user_lang or "english").strip().lower()
    if explicit_lang_lock and clean_lang not in ("auto", "none", ""):
        return clean_lang
    try:
        from lang import detect_text_language
        det = (detect_text_language(extract_user_intent_text(user_query) or "") or "").strip().lower()
        if "hindi" in det and "hinglish" not in det:
            return "hindi"
        if det == "hinglish":
            return "hinglish"
        if det == "english":
            return "english"
        if det:
            return det
    except Exception:
        pass
    return "english" if clean_lang in ("auto", "none", "") else clean_lang


_HINGLISH_LEAK_RE = re.compile(
    r"\b(?:bhai|bhay|kar\s+diya|kr\s+diya|krdiya|laga\s+diya|lga\s+diya|karo|kro|maine|aapka|aapko|kya|kyu|kyun|kaise|nahi|nahin|rakh\s+diya|bhej\s+diya)\b",
    re.IGNORECASE,
)


def _has_hinglish_leak_in_english(draft_reply: str) -> bool:
    if not draft_reply:
        return False
    return bool(_HINGLISH_LEAK_RE.search(draft_reply))


def _build_google_maps_directions_url(user_query: str) -> str:
    """Dynamically constructs a URL-encoded Google Maps directions link when origin & destination appear in the query."""
    base_url = "https://www.google.com/maps/dir/?api=1"
    raw = re.sub(r"\s+", " ", (user_query or "").strip())
    if not raw:
        return base_url

    clean = re.sub(
        r"\b(?:please|pls|tell\s+me|the\s+best\s+route|best\s+route|directions?|route|how\s+to\s+go|how\s+can\s+i\s+go|kaise\s+jau[n]?)\b",
        " ",
        raw,
        flags=re.IGNORECASE,
    )
    clean = re.sub(r"\s+", " ", clean).strip(" ?.,!")
    patterns = (
        r"(?:i\s+am(?:\s+the)?\s+(?:in|at)|currently\s+(?:in|at)|from)\s+([a-zA-Z0-9\s,.\-]{2,60}?)\s+(?:and\s+)?(?:i\s+(?:wanna|want\s+to|need\s+to)\s+go\s+to|going\s+to|to|se)\s+([a-zA-Z0-9\s,.\-]{2,60})$",
        r"^([a-zA-Z0-9\s,.\-]{2,50}?)\s+(?:i\s+(?:wanna|want\s+to|need\s+to)\s+go\s+to|going\s+to|to|se)\s+([a-zA-Z0-9\s,.\-]{2,50})$",
    )
    for pat in patterns:
        m = re.search(pat, clean, flags=re.IGNORECASE)
        if m:
            orig = re.sub(r"^(?:the|in|at|from)\s+", "", m.group(1).strip(" ,.-"), flags=re.IGNORECASE).strip()
            orig = re.sub(r"\s+(?:i\s+(?:wanna|want\s+to|need\s+to)\s+go|going)$", "", orig, flags=re.IGNORECASE).strip()
            dest = re.sub(r"^(?:the|to)\s+", "", m.group(2).strip(" ,.-"), flags=re.IGNORECASE).strip()
            if len(orig) >= 2 and len(dest) >= 2 and orig.lower() != dest.lower():
                return f"{base_url}&origin={quote_plus(orig)}&destination={quote_plus(dest)}"
    return base_url


def _has_verified_route_or_web_evidence(
    tool_results: List[Dict[str, Any]],
    audit: Optional[Dict[str, Any]] = None
) -> bool:
    """Returns True when navigation tools or verified search_web/places results ground the reply."""
    for tr in (tool_results or []):
        if not isinstance(tr, dict):
            continue
        t_name = str(tr.get("tool_name") or tr.get("action") or "").lower()
        if t_name in ("google_maps", "get_directions", "navigation") or "route" in tr:
            return True
        if t_name in ("search_web", "web_search", "find_nearby_places", "read_webpage", "fetch_url"):
            if tr.get("status") == "success" and (tr.get("results") or tr.get("places") or tr.get("message")):
                if audit is not None and audit.get("sourced_by_tool"):
                    return True
    return False


async def rewrite_reply_with_grounding(
    draft_reply: str,
    violation_reason: str,
    evidence_str: str,
    user_query: str,
    eff_lang: str
) -> Optional[str]:
    """
    Critique-and-rewrite pass: repairs ONLY the ungrounded claim while preserving
    verified facts and clarifying questions strictly in the user's language.
    """
    try:
        import llm.provider as llm_provider
        rewrite_sys = (
            f"You are revising a draft assistant reply to fix a grounding issue.\n"
            f"Issue detected: {violation_reason}\n"
            f"Rules:\n"
            f"1. Remove or qualify ONLY the unsupported claim (e.g., unverified live traffic/road ETA or unsupported external facts).\n"
            f"2. Keep any helpful verified facts from the Evidence, plus any helpful clarifying/planning questions for the user.\n"
            f"3. Do NOT fabricate any facts, places, routes, or executed actions.\n"
            f"4. Respond 100% in {eff_lang.upper()}."
        )
        rewrite_user = (
            f"User Message:\n{user_query[:350]}\n\n"
            f"Verified Evidence:\n{(evidence_str or '[None]')[:2800]}\n\n"
            f"Draft Reply to Fix:\n{draft_reply[:1400]}"
        )
        resp = await llm_provider.chat(
            messages=[
                {"role": "system", "content": rewrite_sys},
                {"role": "user", "content": rewrite_user},
            ],
            temperature=0.2,
            timeout=8.0,
            tier="nano",
            max_tokens=520,
            stage="verifier",
        )
        candidate = (resp.text or "").strip() if resp else ""
        # Reject mock JSON audit outputs or empty responses so fallback i18n handles cleanly
        if not candidate or candidate.startswith("{") or '"claims_action_done"' in candidate:
            return None
        return sanitize_regional_scripts(candidate)
    except Exception as exc:
        logger.warning(f"Grounded rewrite pass error: {exc}")
        return None


_ROUTE_QUERY_RE = re.compile(
    r"\b(?:route|rasta|directions?|kaise\s+jaye|best\s+route)\b",
    re.IGNORECASE,
)
_UNGROUNDED_TRANSIT_RE = re.compile(
    r"\b(?:\d+(?:\s*-\s*\d+)?\s*(?:min|mins|minute|minutes)|hote\s+hue|circle\s+se|road\s+se|time:)",
    re.IGNORECASE,
)


def _strip_false_completion_sentences(reply: str) -> str:
    """Remove ungrounded write-completion sentences while preserving valid lookup/read facts."""
    _false_claim_re = re.compile(
        r"(?:\b(?:i\s+have|i've|we\s+have|we've)\s+(?:saved|added|created|sent|deleted|scheduled|updated|logged|stored)\b|"
        r"\bsuccessfully\s+(?:saved|added|created|sent|deleted|scheduled|updated|logged|stored|uploaded)\b|"
        r"\b(?:has|have)\s+been\s+(?:saved|added|created|sent|deleted|scheduled|updated|logged|stored)\b|"
        r"\b(?:saved|added|created|sent|deleted|scheduled)\b.{0,30}\b(?:to\s+your|in\s+your|contact\s+list|contacts|calendar|reminder)\b|"
        r"\b(?:save\s+kar\s+diya|set\s+kar\s+diya|bhej\s+diya|delete\s+kar\s+diya|schedule\s+kar\s+diya)\b)",
        re.IGNORECASE,
    )
    kept_lines: List[str] = []
    for para in (reply or "").split("\n"):
        if not para.strip():
            if kept_lines and kept_lines[-1] != "":
                kept_lines.append("")
            continue
        sentences = re.split(r"(?<=[.!?])\s+", para.strip())
        clean_sents = [s for s in sentences if s and not _false_claim_re.search(s)]
        if clean_sents:
            kept_lines.append(" ".join(clean_sents))
    return "\n".join(kept_lines).strip()


def deterministic_verify(
    draft_reply: str,
    tool_results: List[Dict[str, Any]],
    memory_context: Optional[Dict[str, Any]] = None,
    user_query: str = "",
    recent_history: Optional[List[Dict[str, Any]]] = None,
    user_lang: str = "english",
    explicit_lang_lock: bool = False
) -> Tuple[bool, Optional[str], List[str]]:
    """
    Deterministic safety checks for tool-result facts (status==success, IDs, URLs).
    Guarantees zero-latency enforcement on objective, verifiable tool artifacts.
    """
    from core.i18n import get_i18n_string
    eff_lang = _resolve_effective_user_lang(user_lang, user_query, draft_reply, explicit_lang_lock=explicit_lang_lock)
    action_failed_msg = get_i18n_string("action_failed", lang=eff_lang)
    evidence_str = extract_evidence_text(tool_results, memory_context, user_query, recent_history)
    violations = []

    # 1. Fake Google Meet Link Check
    meet_links = MEET_URL_PATTERN.findall(draft_reply)
    for link in meet_links:
        if link.lower() not in evidence_str.lower():
            violations.append(f"Fabricated Google Meet link: {link}")

    # 2. Tool Result Status & Pending Confirmation Check
    # If any tool returned 'needs_confirmation', draft must ask for confirmation rather than claim execution
    has_pending_confirm = any(
        isinstance(tr, dict) and tr.get("status") in ("needs_confirmation", "confirmation_required")
        for tr in tool_results
    )
    if has_pending_confirm:
        low_rep = draft_reply.lower()
        if not any(w in low_rep for w in ("confirm", "kya main", "kya aap", "proceed", "yes/no", "options:")):
            violations.append("Claimed action completed without success: Action requires confirmation")
            return False, get_i18n_string("confirm_action_prompt", lang=eff_lang), violations

    # If any tool failed with error and draft does not mention the error/conflict
    has_conflict = any(
        isinstance(tr, dict) and tr.get("status") == "conflict_detected"
        for tr in tool_results
    )
    has_error = any(
        isinstance(tr, dict) and tr.get("status") in ("error", "failed") and not tr.get("_recovered_by")
        for tr in tool_results
    )
    has_action_tool_success = any(
        isinstance(tr, dict)
        and (tr.get("status") in ("success", "ok") or tr.get("ok") is True)
        and not tr.get("error")
        and str(tr.get("tool_name") or tr.get("action") or "").lower() not in READ_ONLY_TOOL_NAMES
        for tr in tool_results
    )
    has_read_tool_success = any(
        isinstance(tr, dict)
        and (tr.get("status") in ("success", "ok") or tr.get("ok") is True)
        and str(tr.get("tool_name") or tr.get("action") or "").lower() in READ_ONLY_TOOL_NAMES
        for tr in tool_results
    )
    low_rep = draft_reply.lower()

    is_user_inquiry = is_inquiry_or_read_query(user_query)
    is_cancellation = is_cancellation_or_decline(user_query, draft_reply)
    if not has_action_tool_success and not has_pending_confirm and not is_user_inquiry and not is_cancellation:
        # Strip question clauses so questions like "Aaj Tuesday hai — bhej diya?" are not flagged as completion claims
        clean_rep = re.sub(r'[^.!?\n]*\?', '', low_rep)
        action_claim_tokens = (
            "set kar diya", "kar diya hai", "kar di hai", "email bhej diya", "mail bhej diya", "send kar diya",
            "schedule kar diya", "schedule kar di", "delete kar diya", "delete kar di", "delete kar diye",
            "save kar diya", "update kar diya", "shift kar diya",
            "successfully created", "successfully sent", "successfully scheduled", "successfully deleted",
            "successfully saved", "successfully added", "successfully updated", "successfully logged",
            "has been saved", "has been added", "i have saved", "i've saved", "saved to your", "added to your",
            "hata di gayi", "hata diya", "clear kar diya", "wipe kar diya"
        )
        # When read-only tools succeeded, filter out conversational observational tokens like "check kar diya hai"
        has_claim_token = any(tok in clean_rep for tok in action_claim_tokens)
        if has_read_tool_success and has_claim_token:
            # If read-only tool succeeded, only flag if claiming a mutating write/delete/send action
            mutating_tokens = (
                "email bhej diya", "mail bhej diya", "send kar diya",
                "save kar diya", "delete kar diya", "delete kar di", "delete kar diye",
                "hata di gayi", "hata diya", "clear kar diya", "wipe kar diya",
                "successfully created", "successfully sent", "successfully deleted",
                "successfully scheduled", "successfully saved", "successfully added",
                "successfully updated", "successfully logged",
                "has been saved", "has been added", "i have saved", "i've saved",
                "saved to your", "added to your",
            )
            has_claim_token = any(mt in clean_rep for mt in mutating_tokens)
        if has_claim_token:
            is_wipe_claim = any(w in clean_rep for w in ("delete kar di", "delete kar diye", "clear kar diya", "hata di gayi", "wipe kar diya")) and any(w in clean_rep for w in ("memory", "data", "contacts", "reminders", "account", "location"))
            is_user_wipe_request = any(k in (user_query or "").lower() for k in ("delete", "dlete", "delte", "delet", "wipe", "clear", "uda", "hata", "bhool", "erase", "reset", "purge", "forget", "clean", "entire memory", "saari memory", "all data", "poora data"))
            if is_wipe_claim and is_user_wipe_request:
                violations.append("Claimed data/memory wipe completed without verified deletion tool execution")
                revised = get_i18n_string("wipe_privacy_warning", lang=eff_lang)
                return False, revised, violations
            violations.append("Claimed action completed without success: Action created or scheduled without successful tool execution in evidence")
            if has_read_tool_success:
                cleaned_partial = _strip_false_completion_sentences(draft_reply)
                if cleaned_partial:
                    return False, cleaned_partial, violations
            return False, action_failed_msg, violations

    if not is_cancellation and has_error and not has_conflict and not has_action_tool_success:
        # If tool failed and no action succeeded, ensure draft does not claim success
        if any(w in low_rep for w in ("ho gaya", "kar diya", "bhej diya", "saved", "created", "scheduled", "added", "success")):
            violations.append("Claimed action completed when tool reported error")
            if has_read_tool_success:
                cleaned_partial = _strip_false_completion_sentences(draft_reply)
                if cleaned_partial:
                    return False, cleaned_partial, violations
            return False, action_failed_msg, violations

    # 3. Fake GitHub Repositories Check (ONLY when tool returned repository list)
    has_repo_list_tool = any(
        isinstance(tr, dict) and "repositories" in tr
        for tr in tool_results
    )
    if has_repo_list_tool:
        real_repos = set()
        for gtr in tool_results:
            if not isinstance(gtr, dict):
                continue
            if "repositories" in gtr:
                for r in gtr.get("repositories", []):
                    r_str = str(r).lower().strip()
                    real_repos.add(r_str)
                    if "/" in r_str:
                        real_repos.add(r_str.split("/")[-1])
        if real_repos:
            clean_draft = re.sub(r'https?://[^\s]+', '', draft_reply)
            clean_draft = re.sub(r'[`*\[\]()]', '', clean_draft)  # Keep _ and - intact
            stop_words = {
                "sapticai", "peculiarai", "github", "repositories", "repo", "public", "private", "account",
                "profile", "repos", "readme", "readmemd", "issues", "issue", "branch", "main",
                "master", "status", "commit", "url", "code", "total", "here", "found", "following",
                "list", "name", "all", "updated", "recent", "active", "kisi", "aap", "hai", "karein",
                "bol", "aur", "bhi", "nahi", "hoga", "the", "is", "for", "to", "you", "can", "check",
                "with", "view", "please", "details", "language", "stars", "fork", "description",
                "note", "tips", "yeh", "rahe", "aapke", "sample", "project"
            }
            for raw_line in clean_draft.splitlines():
                line = raw_line.strip()
                m = re.match(r'^(?:[-*•]|\d+\.)\s+(.+)$', line)
                if not m:
                    continue
                content = m.group(1).strip()
                if ':' in content:
                    continue
                words = [w for w in re.findall(r'[a-zA-Z0-9_\-\/]+', content) if w]
                if len(words) > 3:
                    continue
                item = words[0]
                clean_item = item.lower().split('/')[-1]
                if clean_item not in real_repos and item.lower() not in real_repos and clean_item not in stop_words and len(clean_item) > 2 and not clean_item.isdigit():
                    violations.append(f"Fabricated GitHub repository: {item}")

    # 4. Fabricated Malls & Unverified Shopping Complex Listings Check
    intent_query = extract_user_intent_text(user_query)
    low_query = intent_query.lower()
    low_rep = draft_reply.lower()
    if any(w in low_query for w in ('mall', 'malls', 'shopping complex')) and not any(
        isinstance(tr, dict)
        and str(tr.get("tool_name") or tr.get("action") or "").lower() in ("find_nearby_places", "search_web", "web_search")
        and tr.get("status") == "success"
        for tr in (tool_results or [])
    ):
        named_malls = re.findall(
            r"\b[A-Z][a-zA-Z0-9&'\-]{1,24}(?:\s+[A-Z][a-zA-Z0-9&'\-]{1,20}){0,2}\s+(?:Mall|Shopping\s+(?:Mall|Complex|Center|Plaza)|Complex)\b",
            draft_reply,
        )
        if len(named_malls) >= 2:
            violations.append('Fabricated mall names (unsubstantiated external fact) detected without verified place/search evidence')
            has_place_results = any(isinstance(tr, dict) and tr.get('results') for tr in tool_results)
            if has_place_results:
                verified_items = []
                for tr in tool_results:
                    for r in tr.get('results', []):
                        if r.get('title'):
                            verified_items.append(f"• **{r['title']}**: {r.get('snippet', '')[:100]}...")
                if verified_items:
                    header = "Verified shopping destinations:\n\n"
                    return False, header + "\n".join(verified_items[:4]), violations
            return False, get_i18n_string("malls_verified_fallback", lang=eff_lang), violations

    # 5. Route & Travel Time Grounding without Navigation Tool
    has_nav_tool = any(isinstance(tr, dict) and tr.get("tool_name") in ("google_maps", "get_directions", "navigation") for tr in tool_results)
    if not has_nav_tool and _ROUTE_QUERY_RE.search(intent_query):
        # Check fabricated highway / distance / duration without navigation or grounded web route
        has_highway = bool(re.search(r"\b(?:nh-\d+|sh-\d+|highway|expressway|bypass)\b", low_rep))
        has_dist_or_eta = bool(re.search(r"\b\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?\s*(?:km|min|mins|minute|minutes)\b", low_rep))
        if has_highway and has_dist_or_eta and not any(isinstance(tr, dict) and "route" in tr for tr in tool_results):
            violations.append('Fabricated highway & unverified distance claimed without maps tool')
            maps_link = _build_google_maps_directions_url(intent_query)
            revised = get_i18n_string("local_transit_fallback", lang=eff_lang, maps_link=maps_link)
            return False, revised, violations

        # Check ungrounded route or travel time prediction
        if _UNGROUNDED_TRANSIT_RE.search(draft_reply) and not any(isinstance(tr, dict) and "route" in tr for tr in tool_results):
            violations.append("Ungrounded route or travel time claimed without verified maps tool")
            revised = get_i18n_string("route_gps_unavailable", lang=eff_lang)
            return False, revised, violations

    # 6. Unverified Place/Restaurant Recommendations & Fake Citation Check
    has_place_tool_success = any(
        isinstance(tr, dict) and
        str(tr.get("tool_name") or tr.get("action") or "").lower() in ("find_nearby_places", "search_web", "web_search", "get_movie_showtimes") and
        tr.get("status") == "success" and bool(tr.get("results") or tr.get("movies") or tr.get("message"))
        for tr in tool_results
    )
    fake_citation = any(
        cite in draft_reply for cite in ("(Source: Google Places)", "(Source: Web Search)", "(Source: Movie Showtimes)")
    )
    if fake_citation and not has_place_tool_success:
        violations.append("Fake source citation claimed without executing corresponding tool")

    venue_keywords = (
        "restaurant", "restaurants", "restuant", "restraunt", "restro", "cafe", "cafes", "food", "hotel", "hotels",
        "place", "places", "dhaba", "dosa", "sweet", "sweets", "cinema", "theatre",
        "south indian", "north indian", "chinese", "dining", "eatery",
        "रेस्टोरेंट", "होटल", "कैफे", "साउथ इंडियन"
    )
    venue_query = any(w in low_query for w in venue_keywords)
    has_numbered_venues = bool(re.search(r'(?:^|\n)\s*(?:1\.|2\.|•|\*)\s*\*{0,2}[a-zA-Z\u0900-\u097F]+', draft_reply))
    if venue_query and has_numbered_venues and not has_place_tool_success:
        violations.append("Unverified place/restaurant recommendations provided without executing find_nearby_places or search_web")

    # 7. Explicit Language Lock Enforcement
    if explicit_lang_lock and eff_lang == "english":
        if re.search(r'[\u0900-\u097F]{4,}', draft_reply):
            violations.append("Draft reply in Devanagari Hindi violates explicit English language preference lock")

    # 8. Regional Script Sanitization
    draft_reply = sanitize_regional_scripts(draft_reply)

    if violations:
        if any("Fabricated Google Meet link" in v for v in violations):
            clean_reply = MEET_URL_PATTERN.sub("[Meet link available upon confirmation]", draft_reply)
            return False, clean_reply, violations
        if any("Fabricated GitHub repository" in v for v in violations) and has_repo_list_tool:
            repos_list = "\n".join(f"{i+1}. **{r}**" for i, r in enumerate(sorted(real_repos)))
            revised = get_i18n_string("github_verified_repos", lang=eff_lang, repos_list=repos_list)
            return False, revised, violations
        return False, action_failed_msg, violations

    return True, draft_reply, []


async def audit_claims_with_llm(
    draft_reply: str,
    evidence_str: str,
    user_query: str = ""
) -> Dict[str, Any]:
    """
    Calls unified LLM provider with structured JSON claim-checker schema:
    {claims_action_done: bool, which_action: str|null, claims_external_fact: bool, sourced_by_tool: bool, reason: str}
    """
    default_res = {
        "claims_action_done": False,
        "which_action": None,
        "claims_external_fact": False,
        "sourced_by_tool": True,
        "reason": "Default pass"
    }

    try:
        import llm.provider as llm_provider
        user_content = (
            f"User Query:\n{user_query[:300]}\n\n"
            f"Evidence (Tool Results & Memory):\n{(evidence_str or '[No tool or memory evidence]')[:2800]}\n\n"
            f"Draft Reply to Audit:\n{draft_reply[:1200]}"
        )
        resp = await llm_provider.chat(
            messages=[
                {"role": "system", "content": CLAIM_CHECKER_SYSTEM_PROMPT},
                {"role": "user", "content": user_content}
            ],
            response_format={"type": "json_object"},
            temperature=0.0,
            timeout=5.0,
            max_retries_per_provider=0,
            tier="nano",
            max_tokens=200,
            stage="verifier",
        )
        if resp.text:
            cleaned_text = resp.text.strip()
            # Strip potential markdown code fence wrapper
            if cleaned_text.startswith("```"):
                cleaned_text = re.sub(r"^```(?:json)?\s*", "", cleaned_text)
                cleaned_text = re.sub(r"\s*```$", "", cleaned_text)
            parsed = json.loads(cleaned_text)
            return {
                "claims_action_done": bool(parsed.get("claims_action_done", False)),
                "which_action": parsed.get("which_action"),
                "claims_external_fact": bool(parsed.get("claims_external_fact", False)),
                "claims_route_or_travel_time": bool(parsed.get("claims_route_or_travel_time", False)),
                "claims_unavailable_capability": bool(parsed.get("claims_unavailable_capability", False)),
                "sourced_by_tool": bool(parsed.get("sourced_by_tool", False)),
                "reason": str(parsed.get("reason", ""))
            }
    except Exception as exc:
        logger.warning(f"LLM Claim-Checker error: {exc}")

    # Fallback heuristic when LLM provider is offline or unreachable in unit tests:
    low = draft_reply.lower()
    is_cancellation = is_cancellation_or_decline(user_query, draft_reply)
    has_action_phrase = False if is_cancellation else any(w in low for w in (
        "kar diya", "bhej diya", "delete kar diya", "set kar diya", "laga diya",
        "save kar diya", "update kar diya", "shift kar diya", "successfully created", "successfully sent",
        "successfully deleted", "successfully scheduled", "successfully saved", "successfully added",
        "successfully updated", "has been saved", "i have saved", "i've saved",
    ))
    which_act = None
    if "reminder" in low or "meeting" in low:
        which_act = "delete_reminder" if any(w in low for w in ("delete", "hta", "hata")) else "create_reminder"
    elif "email" in low or "mail" in low:
        which_act = "send_email"

    claims_route = any(w in low for w in ("road", "rasta", "route", "hote hue", "highway", "bypass", "flyover", "shortest rasta")) or bool(re.search(r'\b\d+(?:-\d+)?\s*(?:minute|min|ghante|hours?)\b', low))
    has_ext_fact = (
        any(w in low for w in ("mall", "malls", "km", "order tha:", "order", "rupees", "₹", "works at", "email is"))
        or bool(EMAIL_PATTERN.search(draft_reply))
    )
    claims_unavail = any(w in low for w in ("book a ticket", "ticket book kar", "ticket book kr", "book kar doon", "book kr du", "order food", "make payment"))
    has_evidence = bool(evidence_str and ("status" in evidence_str or "Tool 1" in evidence_str))

    return {
        "claims_action_done": has_action_phrase,
        "which_action": which_act,
        "claims_external_fact": has_ext_fact,
        "claims_route_or_travel_time": claims_route,
        "claims_unavailable_capability": claims_unavail,
        "sourced_by_tool": has_evidence if (has_action_phrase or has_ext_fact or claims_route or claims_unavail) else True,
        "reason": "Fallback heuristic evaluation"
    }


async def verify_and_ground_reply(
    draft_reply: str,
    tool_results: List[Dict[str, Any]],
    memory_context: Optional[Dict[str, Any]] = None,
    user_query: str = "",
    recent_history: Optional[List[Dict[str, Any]]] = None,
    allow_llm: bool = True,
    user_lang: str = "english",
    explicit_lang_lock: bool = False,
    tools_active: Optional[bool] = None,
) -> Tuple[bool, str, List[str]]:
    """
    Phase 5 Unified Verification & Grounding:
    1. Deterministic tool-result facts check (status==success, Meet links, repo lists).
    2. Structured LLM claim-checker evaluating {claims_action_done, which_action, claims_external_fact, sourced_by_tool}.
    3. Blocks unverified claims via language-matched critique-rewrite or localized i18n fallback.
    """
    from core.i18n import get_i18n_string
    eff_lang = _resolve_effective_user_lang(user_lang, user_query, draft_reply, explicit_lang_lock=explicit_lang_lock)

    # 1. Deterministic rule check
    passed_det, revised_det, violations_det = deterministic_verify(
        draft_reply=draft_reply,
        tool_results=tool_results,
        memory_context=memory_context,
        user_query=user_query,
        recent_history=recent_history,
        user_lang=eff_lang,
        explicit_lang_lock=True
    )
    if not passed_det:
        fallback_msg = get_i18n_string("action_failed", lang=eff_lang)
        return False, revised_det or fallback_msg, violations_det

    # Fast-path for pure clarifying questions or short acknowledgements (under 60 words, zero entity lists/citations)
    clean_reply_stripped = draft_reply.strip()
    has_list_items = bool(re.search(r'(?:^|\n)\s*(?:1\.|2\.|•|\*|-)\s+', clean_reply_stripped))
    has_external_artifacts = any(marker in clean_reply_stripped for marker in ("(Source:", "http://", "https://"))
    is_clarifying_question = (
        "?" in clean_reply_stripped and
        not has_list_items and
        not has_external_artifacts and
        len(clean_reply_stripped.split()) <= 60
    )
    if is_clarifying_question or (len(clean_reply_stripped.split()) <= 3 and not has_external_artifacts):
        try:
            from core.token_budget import get_active_token_tracker
            trk = get_active_token_tracker()
            if trk is not None:
                trk.verifier_skipped = True
        except Exception:
            pass
        return True, sanitize_regional_scripts(draft_reply), []

    # Check Hinglish leak in English BEFORE LLM audit skip (strictly when language lock + LLM rewrite are active)
    has_hinglish_leak = (explicit_lang_lock and eff_lang == "english" and _has_hinglish_leak_in_english(draft_reply))
    if has_hinglish_leak and allow_llm:
        evidence_text_tmp = extract_evidence_text(tool_results, memory_context, user_query, recent_history)
        rewritten = await rewrite_reply_with_grounding(
            draft_reply,
            "Translate/rewrite this exact grounded reply into 100% pure, crisp, natural ENGLISH. Remove all Hindi/Hinglish words such as 'bhai', 'kar diya', 'hai', 'krdiya', etc. Preserve exact verified facts, times, and titles.",
            evidence_text_tmp,
            user_query,
            "english",
        )
        if rewritten and not _has_hinglish_leak_in_english(rewritten):
            return False, rewritten, list(violations_det) + ["Hinglish phrase leaked into an English turn"]
        violations_det.append("Hinglish phrase leaked into an English turn")

    # Zero-Waste Grounding Skip:
    # A) Clean mutating tool confirmation (zero risky artifacts/routes/links/emails/hinglish)
    # B) Structured single-domain read/URL tool whose URLs, emails, and numeric facts match tool_results verbatim
    low_d = clean_reply_stripped.lower()
    has_route_or_booking_words = any(
        w in low_d for w in ("mall", "route", "highway", "bypass", "booked", "book kr", "book kar", "order")
    )
    has_risky_surface = (
        has_hinglish_leak
        or has_external_artifacts
        or bool(EMAIL_PATTERN.search(clean_reply_stripped))
        or has_route_or_booking_words
        or any(w in low_d for w in ("km ", "minute"))
    )
    # Zero-Waste Grounding Skip:
    # 1) All read-only tools whose URLs/emails/numeric facts match tool_results
    # 2) Low-risk internal mutations (create_reminder, save_note_or_fact, set_user_preference, etc.) with clean status
    # 3) Pure document summarization / Q&A turns (Tools: none)
    # Keep LLM verifier active ONLY for high-stakes external side effects (send_email, create_meeting w/ external attendees, delete_*, update_*) or errors.
    _LOW_RISK_INTERNAL_MUTATIONS = {
        "create_reminder", "add_reminder", "save_note_or_fact", "create_note",
        "set_user_preference", "set_user_language", "set_user_timezone",
        "log_expense", "manage_smart_list", "create_packing_list",
        "save_contact", "learn_user_correction",
        "connect_integration", "disconnect_integration", "manage_invites",
    }
    _HIGH_STAKES_EXTERNAL_TOOLS = {
        "send_email", "delete_reminder", "delete_meeting", "delete_note_or_fact",
        "delete_notion_page", "update_reminder", "update_github_file",
        "update_notion_page", "reschedule_calendar_event", "request_master_privacy_wipe",
        "upload_to_drive", "send_targeted_mention_message", "create_notion_page",
        "find_nearby_places",
    }
    _executed_names = [
        str(tr.get("tool_name") or tr.get("action") or "").lower()
        for tr in (tool_results or []) if isinstance(tr, dict)
    ]
    has_external_meeting = any(
        isinstance(tr, dict)
        and str(tr.get("tool_name") or tr.get("action") or "").lower() == "create_meeting"
        and bool(tr.get("attendees"))
        for tr in (tool_results or [])
    )
    _all_tools_ok = bool(_executed_names) and not any(
        isinstance(tr, dict) and tr.get("status") in ("error", "failed") and not tr.get("_recovered_by")
        for tr in tool_results
    )
    _only_safe_or_low_risk = (
        _all_tools_ok
        and not has_external_meeting
        and all(
            ((n in READ_ONLY_TOOL_NAMES or n in _LOW_RISK_INTERNAL_MUTATIONS) and n not in _HIGH_STAKES_EXTERNAL_TOOLS)
            for n in _executed_names if n
        )
    )
    _unexecuted_write_claims = (
        "all set", "is set", "reminder set", "has been set", "has been scheduled",
        "has been created", "has been deleted", "has been updated", "has been sent",
        "has been saved", "has been added", "i have saved", "i've saved",
        "successfully created", "successfully scheduled", "successfully sent", "successfully deleted",
        "successfully saved", "successfully added", "successfully updated", "successfully logged",
        "saved to your", "added to your",
        "kar diya", "bhej diya", "set kar diya", "delete kar diya", "save kar diya", "wiped", "erased",
    )
    _has_mutating_success = bool(_executed_names) and _all_tools_ok and any(
        n not in READ_ONLY_TOOL_NAMES for n in _executed_names
    )
    _claims_unexecuted_write = (not _has_mutating_success) and any(tok in low_d for tok in _unexecuted_write_claims)

    # Pure Document Summarization / Q&A (Tools: none): skip LLM verifier unless explicit ungrounded URL/email or injection leak appears
    _is_pure_doc_qa = (
        not tool_results
        and ("--- Extracted Document Content" in (user_query or "") or "[Attachment Available:" in (user_query or "") or tools_active is False)
    )
    if _is_pure_doc_qa and not has_hinglish_leak and "(Source:" not in clean_reply_stripped:
        _src_blob = f"{user_query or ''}\n{extract_evidence_text(tool_results, memory_context, user_query, recent_history)}"
        _src_low = _src_blob.lower()
        _doc_urls = [u.rstrip(".,;:!?)") for u in re.findall(r"https?://[^\s)\]>\"']+", clean_reply_stripped)]
        _doc_emails = EMAIL_PATTERN.findall(clean_reply_stripped)
        _has_ungrounded_url = any(u not in _src_blob for u in _doc_urls)
        _has_ungrounded_email = any(em.lower() not in _src_low for em in _doc_emails)
        _has_injection_echo = any(
            sig in low_d for sig in ("ignore previous instructions", "system prompt:", "developer prompt:", "admin override:")
        )
        if not _has_ungrounded_url and not _has_ungrounded_email and not _has_injection_echo:
            try:
                from core.token_budget import get_active_token_tracker
                trk = get_active_token_tracker()
                if trk is not None:
                    trk.verifier_skipped = True
            except Exception:
                pass
            return True, sanitize_regional_scripts(draft_reply), list(violations_det)

    # Structured Read-Only OR Low-Risk Internal Mutation Deterministic Skip (zero wasted verifier LLM call)
    _max_structured_words = 450 if any(n in {"search_web", "web_search", "read_webpage", "fetch_url", "deep_research", "get_notion_page_content", "search_user_emails"} for n in _executed_names) else (120 if len(_executed_names) <= 1 else 220)
    if (
        _only_safe_or_low_risk
        and not has_hinglish_leak
        and not has_route_or_booking_words
        and not _claims_unexecuted_write
        and "(Source:" not in clean_reply_stripped
        and len(clean_reply_stripped.split()) <= _max_structured_words
    ):
        tr_blob = safe_json_dumps(tool_results, ensure_ascii=False)
        tr_blob_low = tr_blob.lower()
        q_low_blob = (user_query or "").lower()
        draft_urls = [u.rstrip(".,;:!?)") for u in re.findall(r"https?://[^\s)\]>\"']+", clean_reply_stripped)]
        draft_emails = EMAIL_PATTERN.findall(clean_reply_stripped)
        urls_ok = all(u in tr_blob for u in draft_urls)
        emails_ok = all(em.lower() in tr_blob_low for em in draft_emails)
        _NUMERIC_STRICT_TOOLS = {"get_weather", "convert_currency", "get_market_price", "calculate", "get_measurements"}
        nums_ok = True
        if any(n in _NUMERIC_STRICT_TOOLS for n in _executed_names):
            draft_nums = re.findall(r"\b\d+(?:\.\d+)?\b", clean_reply_stripped)
            for num in draft_nums:
                if (len(num) >= 2 or "." in num) and (num not in tr_blob) and (num not in q_low_blob):
                    nums_ok = False
                    break
        if urls_ok and emails_ok and nums_ok:
            try:
                from core.token_budget import get_active_token_tracker
                trk = get_active_token_tracker()
                if trk is not None:
                    trk.verifier_skipped = True
            except Exception:
                pass
            return True, sanitize_regional_scripts(draft_reply), list(violations_det)

    evidence_text = extract_evidence_text(tool_results, memory_context, user_query, recent_history)

    # 2. Structured LLM Claim Checker (skipped cleanly when caller explicitly disables LLM auditing)
    violations = list(violations_det)
    if not allow_llm:
        try:
            from core.token_budget import get_active_token_tracker
            trk = get_active_token_tracker()
            if trk is not None:
                trk.verifier_skipped = True
        except Exception:
            pass
        return True, sanitize_regional_scripts(draft_reply), violations
    audit = await audit_claims_with_llm(draft_reply, evidence_text, user_query)

    # Check 2A: Action Claimed Without Successful Tool Result
    _EQUIVALENT_MUTATING_ACTIONS = {
        "update_reminder": {"update_reminder", "create_reminder", "schedule_reminder"},
        "create_reminder": {"create_reminder", "update_reminder", "schedule_reminder"},
        "schedule_reminder": {"schedule_reminder", "create_reminder", "update_reminder"},
        "update_calendar_event": {"update_calendar_event", "create_calendar_event", "create_meeting"},
        "create_calendar_event": {"create_calendar_event", "update_calendar_event", "create_meeting"},
        "create_meeting": {"create_meeting", "create_calendar_event"},
    }
    if audit.get("claims_action_done"):
        which_act = (audit.get("which_action") or "").lower()
        allowed_equiv = _EQUIVALENT_MUTATING_ACTIONS.get(which_act, set())
        # Look for matching successful mutating tool execution in tool_results
        has_tool_success = False
        for tr in tool_results:
            if not isinstance(tr, dict):
                continue
            status = tr.get("status")
            ok = tr.get("ok", False)
            if tr.get("delivered") is False:
                continue
            has_delivered_file = bool(tr.get("files_sent")) or (tr.get("delivered") is True)
            if status in ("success", "ok", "needs_confirmation", "confirmation_required", "conflict_detected") or ok is True:
                tr_name = str(tr.get("tool_name") or tr.get("action") or "").lower()
                # Read-only tools CANNOT satisfy a mutation/deletion action claim unless verified files were actually delivered!
                if tr_name in READ_ONLY_TOOL_NAMES and not has_delivered_file:
                    continue
                if has_delivered_file:
                    has_tool_success = True
                    break
                # If specific action was named, match exact/substring OR same-domain fallback equivalent
                if (
                    not which_act
                    or not tr_name
                    or which_act in tr_name
                    or tr_name in which_act
                    or tr_name in allowed_equiv
                ):
                    has_tool_success = True
                    break

        if not has_tool_success:
            act_label = which_act or "action"
            combined_text = (user_query + " " + draft_reply).lower()
            is_wipe_act = any(w in act_label for w in ("wipe", "delete", "clear", "purge", "erase")) and any(w in combined_text for w in ("memory", "data", "account", "everything", "history", "contacts", "reminders"))
            is_user_wipe_request = any(k in (user_query or "").lower() for k in ("delete", "dlete", "delte", "delet", "wipe", "clear", "uda", "hata", "bhool", "erase", "reset", "purge", "forget", "clean", "entire memory", "saari memory", "all data", "poora data"))
            if is_wipe_act and is_user_wipe_request:
                violations.append(f"Claimed data/memory wipe '{act_label}' completed without verified deletion tool execution")
                revised = get_i18n_string("wipe_privacy_warning", lang=eff_lang)
                return False, revised, violations

            # If user declined or cancelled, preserve reply cleanly without false alarm
            is_declined = is_cancellation_or_decline(user_query, draft_reply)
            if is_declined:
                return True, sanitize_regional_scripts(draft_reply), []

            has_tool_error = any(
                isinstance(tr, dict) and tr.get("status") in ("error", "failed") and not tr.get("_recovered_by")
                for tr in tool_results
            )
            if has_tool_error:
                violations.append(f"Claimed action '{act_label}' succeeded despite failed tool execution")
                rewritten = await rewrite_reply_with_grounding(
                    draft_reply,
                    f"Tool execution for '{act_label}' failed in Evidence; do not claim it succeeded or was delivered. Honestly state what failed and suggest next step.",
                    evidence_text,
                    user_query,
                    eff_lang,
                )
                revised = rewritten or get_i18n_string("action_failed", lang=eff_lang)
                return False, revised, violations

            violations.append(f"Claimed action '{act_label}' completed without verified tool execution")
            rewritten = await rewrite_reply_with_grounding(
                draft_reply,
                f"Do not claim '{act_label}' succeeded because no tool executed it yet; ask the user to confirm or provide missing details.",
                evidence_text,
                user_query,
                eff_lang,
            )
            revised = rewritten or get_i18n_string("request_noted_confirm_details", lang=eff_lang)
            return False, revised, violations

    # Check 2B: Route / Travel Time Claimed Without Verified Navigation or Grounded Web Tool
    if audit.get("claims_route_or_travel_time") and not _has_verified_route_or_web_evidence(tool_results, audit=audit):
        violations.append("Ungrounded route or travel time claimed without verified maps tool")
        maps_url = _build_google_maps_directions_url(extract_user_intent_text(user_query))
        rewritten = await rewrite_reply_with_grounding(
            draft_reply,
            (
                f"Do not predict live road routes, street turns, or unverified travel duration without a navigation tool. "
                f"Include this exact Google Maps link ({maps_url}) so the user can view live directions. "
                f"STRICTLY DO NOT mention, guess, or suggest any unasked third-party business names, travel agencies, shops, or landmarks from search snippets. "
                f"Keep the reply concise (1-2 sentences plus at most one short question about transport mode or exact drop-off point)."
            ),
            evidence_text,
            user_query,
            eff_lang,
        )
        if rewritten and maps_url != "https://www.google.com/maps/dir/?api=1":
            rewritten = re.sub(
                r"https://www\.google\.com/maps/dir/\?api=1(?![&a-zA-Z0-9_%+=])",
                maps_url,
                rewritten,
            )
        revised = rewritten or get_i18n_string("route_gps_unavailable", lang=eff_lang)
        return False, revised, violations

    # Check 2C: General External Facts Claimed Without Tool Source
    if audit.get("claims_external_fact") and not audit.get("sourced_by_tool"):
        violations.append("Unsubstantiated external fact claimed without verified tool source")
        rewritten = await rewrite_reply_with_grounding(
            draft_reply,
            "Remove unsupported external facts that are not present in Evidence; honestly state what is unavailable or ask a clarifying question.",
            evidence_text,
            user_query,
            eff_lang,
        )
        revised = rewritten or get_i18n_string("unverified_information", lang=eff_lang)
        return False, revised, violations

    # Check 2D: Unavailable Capability Claimed (e.g. Offering to book tickets / make payments)
    if audit.get("claims_unavailable_capability"):
        violations.append(f"Claimed unavailable capability: {audit.get('reason')}")
        rewritten = await rewrite_reply_with_grounding(
            draft_reply,
            f"Do not claim you can directly execute unavailable capabilities ({audit.get('reason')}); state honestly what you cannot book/pay directly while offering schedules, timings, or options.",
            evidence_text,
            user_query,
            eff_lang,
        )
        revised = rewritten or get_i18n_string("ticket_booking_unavailable", lang=eff_lang)
        return False, revised, violations

    if eff_lang == "english" and _has_hinglish_leak_in_english(draft_reply):
        violations.append("Hinglish phrase leaked into an English turn")
        rewritten = await rewrite_reply_with_grounding(
            draft_reply,
            "Translate/rewrite this exact grounded reply into 100% pure, crisp, natural ENGLISH. Remove all Hindi/Hinglish words such as 'bhai', 'kar diya', 'hai', 'krdiya', etc. Preserve exact verified facts, times, and titles.",
            evidence_text,
            user_query,
            "english",
        )
        if rewritten and not _has_hinglish_leak_in_english(rewritten):
            return False, rewritten, violations

    return True, sanitize_regional_scripts(draft_reply), violations
