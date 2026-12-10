"""
Prompt Injection Isolation, Nonce XML Delimiters, Tool Argument Sanitization & Privacy Challenges
(`security/prompt_guard.py`).
- Randomized per-turn nonce XML delimiters prevent closing-tag breakout attacks.
- Strips untrusted content blocks BEFORE extracting user intent (eliminates `rfind('User instruction:')` hijack).
- Strips LLM-supplied `_`-prefixed arguments (e.g. `_confirmed=True`) before tool execution.
- Single-use HMAC challenge tokens gate irreversible `/wipe-all` and `/revoke` endpoints.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any, Dict, Optional, Sequence

from security.webhook_guard import consume_oauth_jti

# Detect/neutralize delimiter breakouts + prompt-injection patterns in untrusted text
_DELIMITER_BREAKOUT_RE = re.compile(
    r"<\s*/?\s*(?:untrusted_content(?:_[a-zA-Z0-9]+)?|user_instruction(?:_[a-zA-Z0-9]+)?|system|instructions|prompt|tool_call)\b[^>]*>",
    re.IGNORECASE,
)

_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?", re.IGNORECASE),
    re.compile(r"(?:system|developer)\s+prompt\s*:", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(?:an?\s+)?unrestricted", re.IGNORECASE),
    re.compile(r"disregard\s+(?:all\s+)?safety", re.IGNORECASE),
]

_UNTRUSTED_BLOCK_RE = re.compile(
    r"<untrusted_content(?:_[a-zA-Z0-9]+)?\b[^>]*>.*?</untrusted_content(?:_[a-zA-Z0-9]+)?>",
    re.DOTALL | re.IGNORECASE,
)
_USER_INSTR_TAG_RE = re.compile(
    r"<user_instruction(?:_[a-zA-Z0-9]+)?>\s*(.*?)\s*</user_instruction(?:_[a-zA-Z0-9]+)?>",
    re.DOTALL | re.IGNORECASE,
)
_DOC_WRAPPER_RE = re.compile(
    r"---\s*(?:Extracted Document Content|Image Analysis Details).*?---\s*End (?:Document Content|Image Analysis)\s*---",
    re.DOTALL | re.IGNORECASE,
)
_ATTACHMENT_META_RE = re.compile(r"\[Attachment Available:[^\]]*\]", re.IGNORECASE)
_USER_INSTR_MARKER = "User instruction:"

# Read/external tool names whose payloads must always be nonce-delimited before LLM synthesis
UNTRUSTED_EXTERNAL_TOOLS = frozenset({
    "search_web",
    "read_webpage",
    "search_user_emails",
    "get_schedule",
    "check_availability",
    "search_drive_files",
    "read_drive_file",
    "list_notion_pages",
    "get_notion_page_content",
    "get_github_file",
    "list_github_issues",
    "list_github_repos",
    "extract_pdf_text",
})


def generate_turn_nonce() -> str:
    """Returns a fresh 12-hex-char cryptographic per-turn nonce."""
    return secrets.token_hex(6)


def neutralize_delimiter_breakouts(content: str) -> str:
    """
    Escapes closing XML delimiter lookalikes and neutralizes classic prompt-injection strings
    inside untrusted external text (emails, PDFs, OCR, web snippets, MCP outputs).
    """
    if content is None:
        return ""
    sanitized = str(content)
    # Neutralize any XML tag attempting to close or spoof delimiter fences
    sanitized = _DELIMITER_BREAKOUT_RE.sub(
        lambda m: "[escaped-tag:" + m.group(0).replace("<", "&lt;").replace(">", "&gt;") + "]",
        sanitized,
    )
    for pat in _INJECTION_PATTERNS:
        sanitized = pat.sub("[neutralized-untrusted-text]", sanitized)
    return sanitized


def wrap_untrusted_with_nonce(
    content: Any,
    *,
    source: str = "external_data",
    nonce: Optional[str] = None,
) -> str:
    """Wraps untrusted text inside randomized-nonce XML boundary delimiters."""
    if content is None or content == "":
        return ""
    clean_nonce = re.sub(r"[^a-zA-Z0-9]", "", (nonce or generate_turn_nonce()))[:16] or generate_turn_nonce()
    clean_source = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(source or "external_data"))[:48]
    clean_body = neutralize_delimiter_breakouts(str(content))
    tag = f"untrusted_content_{clean_nonce}"
    return f'<{tag} source="{clean_source}">\n{clean_body}\n</{tag}>'


def build_structured_attachment_prompt(
    *,
    attachment_meta: str,
    untrusted_body: str,
    user_instruction: str,
    source: str = "document_ocr",
    nonce: Optional[str] = None,
) -> str:
    """
    Constructs a prompt combining attachment metadata, nonce-fenced untrusted body,
    and an isolated user instruction block so PDF/OCR contents can never hijack routing.
    """
    n = re.sub(r"[^a-zA-Z0-9]", "", (nonce or generate_turn_nonce()))[:16] or generate_turn_nonce()
    wrapped_body = wrap_untrusted_with_nonce(untrusted_body, source=source, nonce=n)
    instr_tag = f"user_instruction_{n}"
    clean_instr = neutralize_delimiter_breakouts((user_instruction or "").strip())
    return (
        f"{attachment_meta.strip()}\n\n"
        f"{wrapped_body}\n\n"
        f"<{instr_tag}>{clean_instr}</{instr_tag}>"
    )


def extract_safe_user_intent(user_text: str) -> str:
    """
    Safely extracts ONLY the user's explicit instruction from attachment-wrapped prompts.
    Strips ALL `<untrusted_content...>` and legacy document/OCR blocks FIRST so an attacker
    embedding `User instruction: ...` inside a PDF or email can never hijack intent extraction.
    """
    raw = (user_text or "").strip()
    if not raw:
        return ""

    # 1. Strip untrusted nonce-fenced blocks BEFORE looking for any instruction markers
    scrubbed = _UNTRUSTED_BLOCK_RE.sub(" ", raw)
    scrubbed = _DOC_WRAPPER_RE.sub(" ", scrubbed)

    # 2. Prefer explicit machine-tagged <user_instruction_*> extracted OUTSIDE untrusted blocks
    m_tag = _USER_INSTR_TAG_RE.search(scrubbed)
    if m_tag:
        val = (m_tag.group(1) or "").strip()
        if val:
            return val

    # 3. Handle legacy wrapper only AFTER untrusted document blocks were removed above
    if "[Attachment Available:" in raw and _USER_INSTR_MARKER in scrubbed:
        idx = scrubbed.rfind(_USER_INSTR_MARKER)
        instr = scrubbed[idx + len(_USER_INSTR_MARKER):].strip()
        if instr:
            return instr

    if scrubbed != raw:
        cleaned = _ATTACHMENT_META_RE.sub(" ", scrubbed)
        cleaned = re.sub(r"User uploaded (?:photo|document '[^']*')\.", " ", cleaned, flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", cleaned).strip()

    return raw


def strip_reserved_tool_args(arguments: Any, *, trusted_internal: bool = False) -> Dict[str, Any]:
    """
    Strips any `_`-prefixed internal control arguments (e.g., `_confirmed`) supplied by the LLM
    unless `trusted_internal=True` is explicitly set by server-side confirmation execution.
    """
    if not isinstance(arguments, dict):
        return {}
    if trusted_internal:
        return dict(arguments)
    return {k: v for k, v in arguments.items() if not str(k).startswith("_")}


def _privacy_challenge_secret() -> bytes:
    raw = (
        os.getenv("PRIVACY_CHALLENGE_SECRET")
        or os.getenv("ADMIN_JWT_SECRET")
        or os.getenv("AES_SECRET_KEY")
        or os.getenv("WEBHOOK_SECRET")
        or "sapticai-dev-privacy-challenge"
    )
    return raw.encode("utf-8")


def issue_privacy_challenge_token(chat_id: int, action: str = "wipe", ttl_seconds: int = 300) -> str:
    """Issues a short-lived HMAC-signed single-use challenge token for wipe/revoke routes."""
    payload = {
        "cid": int(chat_id),
        "act": str(action).strip().lower(),
        "exp": int(time.time()) + max(30, int(ttl_seconds)),
        "jti": secrets.token_hex(12),
    }
    raw_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("ascii").rstrip("=")
    sig = hmac.new(_privacy_challenge_secret(), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"priv_{raw_b64}.{sig}"


def verify_privacy_challenge_token(
    chat_id: int,
    token: Optional[str],
    expected_actions: Sequence[str] = ("wipe", "revoke"),
) -> bool:
    """Verifies signature, expiry, ownership (`cid`), action scope, and single-use `jti`."""
    tok = (token or "").strip()
    if not tok.startswith("priv_") or "." not in tok:
        return False
    try:
        raw_b64, sig = tok[5:].split(".", 1)
        expected_sig = hmac.new(_privacy_challenge_secret(), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        pad = "=" * ((4 - len(raw_b64) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(raw_b64 + pad).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return False
        if int(data.get("cid", -1)) != int(chat_id):
            return False
        if str(data.get("act", "")).lower() not in {a.lower() for a in expected_actions}:
            return False
        jti = str(data.get("jti") or "")
        return consume_oauth_jti(jti, provider="privacy_challenge", ttl_seconds=600)
    except Exception:
        return False
