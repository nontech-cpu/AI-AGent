"""
Global log secret & PII redaction utilities (`core/logging_utils.py`).
Automatically strips API keys, Bearer tokens, OAuth tokens, DB credentials,
email addresses, and phone numbers from all Python logger output.
"""
from __future__ import annotations

import logging
import re
from typing import Tuple

_REDACT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    # App / Admin / Provider tokens
    (re.compile(r"\bsapp_[A-Za-z0-9._-]{8,}"), "sapp_[REDACTED]"),
    (re.compile(r"\bsadm_[A-Za-z0-9._-]{8,}"), "sadm_[REDACTED]"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}"), "ya29.[REDACTED]"),
    (re.compile(r"\bgsk_[A-Za-z0-9_-]{12,}"), "gsk_[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}"), "AIza[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "ghp_[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "github_pat_[REDACTED]"),
    (re.compile(r"\bntn_[A-Za-z0-9]{16,}"), "ntn_[REDACTED]"),
    (re.compile(r"\bsecret_[A-Za-z0-9]{16,}"), "secret_[REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}"), "sk-[REDACTED]"),
    # Authorization headers
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._+/=-]{8,}"), r"\1[REDACTED]"),
    # Database URLs with embedded credentials
    (re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:\s/]+:)[^@\s/]+(@)"), r"\1[REDACTED]\2"),
    # Telegram bot token inside URLs
    (re.compile(r"(bot\d{6,}:)[A-Za-z0-9_-]{20,}"), r"\1[REDACTED]"),
    # Generic key/secret/password query or JSON fields
    (
        re.compile(
            r'(?i)(["\']?(?:api_key|apikey|access_token|refresh_token|secret|password|app_secret|bot_token)["\']?\s*[:=]\s*["\']?)([^"\'\s,&}]{6,})'
        ),
        r"\1[REDACTED]",
    ),
    # Email addresses (preserve domain mask minimally for debugging)
    (
        re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"),
        r"\1***@\2",
    ),
)

# Careful phone regex: only match clear phone numbers (+country code + 8-14 digits, or 10-12 digits not preceded by chat_id/id/ref)
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:\+\d{1,3}[\s.-]?\(?\d{2,5}\)?[\s.-]?\d{3,5}[\s.-]?\d{3,5}|(?:91)?[6-9]\d{9})(?![A-Za-z0-9_])"
)


def sanitize_log_text(value: object) -> str:
    """Redacts secrets, tokens, emails, and phone numbers from any log string."""
    text_val = str(value or "")
    if not text_val:
        return ""
    for pat, repl in _REDACT_PATTERNS:
        text_val = pat.sub(repl, text_val)

    def _mask_phone(m: re.Match[str]) -> str:
        raw = m.group(0)
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) < 10 or len(digits) > 15:
            return raw
        return f"***{digits[-4:]}"

    return _PHONE_RE.sub(_mask_phone, text_val)


class SecretAndPIIRedactingFilter(logging.Filter):
    """Logging filter that redacts secrets and PII in formatted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            sanitized = sanitize_log_text(rendered)
            if sanitized != rendered:
                record.msg = sanitized
                record.args = ()
            if record.exc_text:
                record.exc_text = sanitize_log_text(record.exc_text)
        except Exception:
            pass
        return True


_INSTALLED = False


def install_log_redaction() -> None:
    """Idempotently installs the global redaction filter across root and server loggers."""
    global _INSTALLED
    filt = SecretAndPIIRedactingFilter()
    logger_names = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "peculiar_main", "httpx")
    for name in logger_names:
        lg = logging.getLogger(name)
        if not any(isinstance(existing, SecretAndPIIRedactingFilter) for existing in lg.filters):
            lg.addFilter(filt)
        for handler in lg.handlers:
            if not any(isinstance(existing, SecretAndPIIRedactingFilter) for existing in handler.filters):
                handler.addFilter(filt)
    _INSTALLED = True
