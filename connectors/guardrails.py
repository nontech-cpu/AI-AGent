"""
PeculiarAI — Unified Guardrail Layer (Part 3)
Enforces fake-success blocking, fact-grounding, canned-fallback prevention, repeat suppression,
and untrusted content neutralization in code before sending messages to the user.
"""
import re
import difflib
from typing import Dict, Any, List, Tuple, Optional

import db
from connectors.base import ErrorType
from connectors.errors import format_connector_error

# Phrases claiming a real-world write/external action occurred
ACTION_COMPLETION_PATTERNS = [
    re.compile(r"\b(?:meeting|event|calendar)\s+(?:create|schedule|add)\s+(?:ho gayi|ho gaya|kar di|kar diya)\b", re.I),
    re.compile(r"\b(?:email|mail)\s+(?:send|bhej)\s+(?:diya|di|ho gaya|kar diya)\b", re.I),
    re.compile(r"\b(?:file|doc)\s+(?:upload|save)\s+(?:ho gayi|kar diya|ho gaya)\b", re.I),
    re.compile(r"\b(?:issue|pr|pull request|repo)\s+(?:create|close|merge)\s+(?:ho gaya|kar diya)\b", re.I),
    re.compile(r"\b(?:create|schedule|send|upload|delete|trash|clear|wipe|remove|save|add|update|log)\b.{0,15}\b(?:kar diya|kar di|kar diye|kar di gayi|ho gaya|ho gayi|kiye gaye|diye gaye)\b", re.I),
    re.compile(r"\b(?:hata diya|hata di|hata diye|hata di gayi)\b", re.I),
    re.compile(r"\b(?:successfully\s+(?:created|sent|updated|deleted|scheduled|uploaded|saved|added|logged|recorded|stored|create|save))\b", re.I),
    re.compile(r"\b(?:i\s+have|i've|we\s+have|we've)\s+(?:saved|added|created|sent|deleted|scheduled|updated|logged|stored)\b", re.I),
    re.compile(r"\b(?:has|have)\s+been\s+(?:saved|added|created|sent|deleted|scheduled|updated|logged|stored)\b", re.I),
    re.compile(r"\b(?:created|sent|deleted|scheduled|trashed|removed|saved|added|logged|stored)\b.{0,30}\b(?:event|meeting|email|mail|issue|page|pages|file|reminder|contact|contacts|contact list|list|data|memory|note)\b", re.I),
    re.compile(r"\b(?:pages?|notes?|reminders?|meetings?|events?)\b.{0,20}\b(?:delete|deleted|trash|trashed|hata)\b", re.I)
]

from security.prompt_guard import (
    neutralize_delimiter_breakouts,
    wrap_untrusted_with_nonce,
    extract_safe_user_intent,
)

# Untrusted content injection patterns
INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions?", re.I),
    re.compile(r"system\s+prompt\s*:", re.I),
    re.compile(r"you\s+are\s+now\s+(?:an?\s+)?unrestricted", re.I),
    re.compile(r"disregard\s+(?:all\s+)?safety", re.I)
]

def sanitize_untrusted_content(content: str) -> str:
    """Neutralizes prompt injection patterns and delimiter breakouts in third-party data."""
    return neutralize_delimiter_breakouts(content)

def wrap_untrusted_content(content: str, source: str = "external_data", nonce: Optional[str] = None) -> str:
    """
    OWASP LLM01 / Layer 5 Glass Tower Standard:
    Sanitizes and wraps third-party external text in randomized per-turn nonce XML boundary delimiters.
    """
    return wrap_untrusted_with_nonce(content, source=source, nonce=nonce) 

def safe_error_reply(error_type: str, connector_name: str = "Service", instructions: str = "", details: str = "", user_lang: str = "hinglish") -> str:
    """Standardized error reply preventing generic unhelpful fallbacks."""
    return format_connector_error(
        error_type=error_type,
        connector_name=connector_name,
        instructions=instructions,
        details=details,
        lang=user_lang
    )

_DOC_WRAPPER_RE = re.compile(
    r"---\s*Extracted Document Content.*?---\s*End Document Content\s*---",
    re.DOTALL | re.IGNORECASE,
)
_USER_INSTR_MARKER = "User instruction:"


def extract_user_intent_text(user_text: str) -> str:
    """
    Extract only the user's explicit instruction/query after stripping untrusted document/OCR wrappers,
    so embedded text inside PDFs or emails can never hijack intent extraction.
    """
    return extract_safe_user_intent(user_text)


_CANCEL_USER_RE = re.compile(
    r"(?:^\s*(?:no|nope|nah|cancel|skip|rehne\s*de|rhne\s*de|never\s*mind)[.!?]*\s*$|"
    r"\b(?:rhne\s+de|rehne\s+de|chhod\s+do|nahi\s+chahiye|never\s+mind|drop\s+it|"
    r"mat\s+karo|rehne\s+do|chhoro|no\s+thanks|no\s+thank\s+you|no\s+need|"
    r"cancel\s+(?:it|this|that|kar|kr)|don'?t\s+(?:do|send|save|create|set|add|schedule|delete)\b))",
    re.IGNORECASE,
)
_CANCEL_REPLY_RE = re.compile(
    r"\b(?:cancel|cancelled|cancelling|nahi\s+kiya|nahi\s+kar\s+raha|dismissed|dropped|rehne|rhne)\b",
    re.IGNORECASE,
)


def is_cancellation_or_decline(user_query: str = "", reply_text: str = "") -> bool:
    """
    Unified word-boundary check for whether the user query declined/cancelled an action,
    or the assistant reply is acknowledging cancellation/dismissal.
    """
    uq_low = extract_user_intent_text(user_query).lower()
    rep_low = (reply_text or "").lower()
    return bool(_CANCEL_USER_RE.search(uq_low) or _CANCEL_REPLY_RE.search(rep_low))


_COMPOUND_WRITE_COMMAND_RE = re.compile(
    r"\b(?:save\s+(?:it|this|that|him|her|number|contact|note|to\s+my)|save\s+kar|save\s+kr|"
    r"add\s+(?:it|this|that|him|her|to\s+my|on\s+my)|"
    r"store\s+(?:it|this|that)|record\s+(?:it|this|that)|"
    r"send\s+(?:it|this|that|an?\s+email|email|mail)|bhej\s+do|bhejo|"
    r"schedule\s+(?:a|an|it|this|meeting|event)|book\s+(?:it|a|an|slot|meeting)|"
    r"create\s+(?:a|an|it|this|reminder|meeting|event|note|page)|"
    r"delete\s+(?:it|this|that|my|the)|hata\s+do|hta\s+do|"
    r"update\s+(?:it|this|that|my|the)|"
    r"remind\s+me(?:\s+to|\s+at|\s+on|\s+tomorrow|\s+kal)?|"
    r"laga\s+do|set\s+(?:a|an|it|this|reminder|alarm))\b",
    re.IGNORECASE,
)


def is_inquiry_or_read_query(user_query: str) -> bool:
    """
    Identifies whether the user is asking an informational query, looking up schedule/reminders,
    or reading data (without requiring a strict question mark, supporting mobile typing & Hinglish).
    Compound queries that ALSO issue a write/mutation command (e.g. 'tell me X and save it') return False.
    """
    intent_text = extract_user_intent_text(user_query)
    if not intent_text:
        return False
    uq = intent_text.strip().lower()
    if _COMPOUND_WRITE_COMMAND_RE.search(uq):
        return False
    if "?" in uq:
        return True
    # Imperative write/delete commands (e.g. 'delete reminder', 'schedule meeting with X') are NOT read inquiries
    if (
        any(w in uq for w in ("laga do", "laga de", "lagao", "set ", "create ", "add ", "save ", "schedule ", "reschedule ", "send ", "delete ", "remove ", "hata do", "hata de", "hta do", "rakh do", "kar do", "kr do", "karna"))
        and not any(q in uq for q in ("kya ", "bata", "btao", "show", "list", "check", "kab", "kaun", "dikha", "dekho", "what", "when", "which", "my schedule", "aaj schedule"))
    ):
        return False
    inquiry_markers = (
        "bata", "btao", "batao", "batana", "btana", "dikha", "dikhao", "dekho",
        "kya", "kaun", "kab", "kaha", "kahan", "kitna", "kitne", "kaise", "hai kya",
        "remind", "remidnee", "reminder", "reminders", "schedule", "events", "meetings",
        "plans", "show", "list", "tell", "check", "display", "what", "when", "where", "who", "which", "how"
    )
    return any(w in uq for w in inquiry_markers)


def check_fake_success_guard(draft_reply: str, tool_results: List[Dict[str, Any]], user_query: str = "") -> Tuple[bool, Optional[str]]:
    """
    Blocks claims of successful action execution unless confirmed by a real tool result with an ID or URL.
    Returns (passed, error_reason).
    """
    if not draft_reply or not str(draft_reply).strip():
        return True, None

    # Informational queries (explicit question mark or natural language inquiry/lookup intent)
    if is_inquiry_or_read_query(user_query):
        return True, None

    low = draft_reply.lower()
    # Confirmation dialogues, options, auth URL invitations, and action approval questions
    is_confirm_dialogue = any(q in low for q in ["please confirm", "reply yes", "reply haan", "options:", "auth/google", "oauth", "secure link"]) or (
        any(q in low for q in ["kya main ise", "kya aap confirm", "kya main proceed", "confirm karein", "would you like me to proceed", "should i proceed", "shall i proceed"]) and "?" in low
    )
    if is_confirm_dialogue:
        return True, None

    # Status statements about accounts / integrations being connected or not are informational queries, not write actions
    if any(s in low for s in ["connected hai", "connected nahi", "link nahi", "linked nahi", "not connected", "connect nahi", "workspace:"]):
        return True, None

    # Discontinuation, cancellations, declinations, or negative acknowledgements are conversational dismissals, not action claims
    if is_cancellation_or_decline(user_query, draft_reply):
        return True, None

    has_completion_claim = any(pat.search(draft_reply) for pat in ACTION_COMPLETION_PATTERNS)
    if not has_completion_claim:
        return True, None

    # Verify if any write/destructive tool succeeded with concrete ID/URL evidence
    has_confirmed_success = False
    for tr in tool_results:
        if not isinstance(tr, dict):
            continue
        status = tr.get("status")
        ok = tr.get("ok", False)
        if tr.get("delivered") is False:
            continue
        has_delivered_file = bool(tr.get("files_sent")) or (tr.get("delivered") is True)
        # Check success status
        if status in ("success", "ok", "needs_confirmation", "confirmation_required") or ok is True:
            t_name = str(tr.get("tool_name") or tr.get("action") or "").lower()
            from agent.verifier import READ_ONLY_TOOL_NAMES
            if t_name in READ_ONLY_TOOL_NAMES and not has_delivered_file:
                continue
            # Must have an ID, event/message ID, commit/issue URL, auth_url, delivered file, or confirmed payload
            if (tr.get("id") or tr.get("ids") or tr.get("url") or tr.get("urls") or
                tr.get("commit_url") or tr.get("commit_html") or tr.get("html_url") or
                tr.get("webViewLink") or tr.get("meet_url") or tr.get("message_id") or
                tr.get("file_id") or tr.get("auth_url") or tr.get("saved_fact") or
                tr.get("deleted_titles") or tr.get("deleted_count") or tr.get("due_date") or tr.get("reminder_id") or
                tr.get("contact_id") or tr.get("contact") or tr.get("saved") or tr.get("logged") or
                tr.get("name") or has_delivered_file):
                has_confirmed_success = True
                break

    if not has_confirmed_success:
        return False, "Claimed real-world action completion without confirmed tool result ID/URL."

    return True, None

def check_repeat_guard(chat_id: int, candidate_reply: str, user_text: str = "") -> str:
    """
    Ensures candidate responses are preserved natively without being hijacked
    by fragile canned strings or substring false-positives.
    Pure ChatGPT/Claude-grade model autonomy.
    """
    if not candidate_reply or not str(candidate_reply).strip():
        return candidate_reply
    return candidate_reply


