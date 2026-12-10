"""
SapticAI — Pass 0 Semantic Nano Router
====================================
Replaces brittle regex/keyword phrase matching with a fast, low-cost Nano LLM
pre-classifier constrained by a strict 1.5s wall-clock timeout and safe fallback.

Outputs:
- intent: "chat" | "doc_qa" | "action" | "clarify"
- domains: list of narrow domain keys for agent.tools.select_tools_for_pass0
- needs_memory: whether long-term episodic/relational memory search helps
- doc_relevant: whether the active attached document relates to this turn
- fallback: True if timeout/parse failure triggered minimal core toolset fallback
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger("sapticai.router")

PASS0_TIMEOUT_SEC = 2.5
PASS0_TIMEOUT_SECONDS = PASS0_TIMEOUT_SEC

PASS0_VALID_DOMAINS = (
    "reminders_read",
    "reminders_write",
    "calendar_read",
    "calendar_write",
    "email_read",
    "email_write",
    "contacts",
    "memory_read",
    "memory_write",
    "weather",
    "finance_calc",
    "web_search",
    "places",
    "movies",
    "drive",
    "notion",
    "github",
    "files",
    "expenses",
    "travel",
    "upi",
    "lists",
    "health",
    "integrations",
    "preferences",
    "mentions",
    "invites",
    "subscriptions",
    "braindump",
    "privacy",
)

_PASS0_VALID_DOMAIN_SET = frozenset(PASS0_VALID_DOMAINS)

PASS0_ROUTER_PROMPT = (
    "Classify the user message for tool routing. Return ONLY valid JSON with keys:\n"
    '{"intent":"chat|doc_qa|action|clarify","domains":[],"needs_memory":false,"doc_relevant":false}\n'
    "Rules:\n"
    '- intent="chat": greetings, thanks, casual banter, or general concepts needing zero personal data/tools.\n'
    '- intent="doc_qa": summarizing/answering questions SOLELY about the attached document (needs 0 tools, doc_relevant=true).\n'
    '- intent="action": user wants to check, create, update, search, or compute something using tools.\n'
    '- intent="clarify": user request needs tools or action, possibly underspecified.\n'
    "- Choose ONLY minimal needed domains (0-4 max) from:\n"
    f"  {', '.join(PASS0_VALID_DOMAINS)}\n"
    "- Multi-Step Compound Rule: When user asks to look up something AND save/send/schedule/remember it (e.g., find a business number and save contact, search web and email it), include BOTH the lookup domain (web_search/places) AND the write domain (contacts/memory_write/email_write/reminders_write/calendar_write).\n"
    "- Reminder-Only Rule: When user is setting, updating, or listing a reminder (even with a person's name like 'call Raj'), output ONLY 'reminders_write' or 'reminders_read' — NEVER add 'contacts' unless user explicitly asks to look up or save contact details, send an email/message, or invite someone to a calendar meeting.\n"
    "- Never add unrelated domains (e.g., no contacts on a pure reminder; no github/notion unless requested).\n"
    "- needs_memory=true ONLY when personal history, past facts, contacts, relationships, or preferences may help.\n"
    "- doc_relevant=true ONLY when an attachment exists AND the user refers to that document."
)


def _fallback_result(
    reason: str,
    has_doc_payload: bool = False,
    pass0_status: str = "fallback_error",
) -> Dict[str, Any]:
    return {
        "intent": "action",
        "domains": [],
        "needs_memory": True,
        "doc_relevant": bool(has_doc_payload),
        "fallback": True,
        "reason": reason,
        "pass0_status": pass0_status,
    }


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    return txt.strip()


def _normalize_pass0_payload(data: Dict[str, Any], has_doc_payload: bool = False) -> Dict[str, Any]:
    raw_intent = str(data.get("intent") or "action").strip().lower()
    if raw_intent not in ("chat", "doc_qa", "action", "clarify"):
        raw_intent = "action"

    raw_domains = data.get("domains") or []
    domains: List[str] = []
    if isinstance(raw_domains, list):
        for item in raw_domains:
            key = str(item or "").strip().lower()
            if key in _PASS0_VALID_DOMAIN_SET and key not in domains:
                domains.append(key)
            if len(domains) >= 4:
                break

    # Reminder-only guard: pure reminder turns mentioning a person's name ("call Raj")
    # must NOT attach contacts unless user also needs email, calendar invites, or mentions.
    if (
        ("reminders_write" in domains or "reminders_read" in domains)
        and "contacts" in domains
        and not (set(domains) & {"email_write", "email_read", "calendar_write", "mentions"})
    ):
        domains = [d for d in domains if d != "contacts"]

    # Pure doc Q&A turns carry the document text inline -> load zero tools.
    if raw_intent == "doc_qa" and not domains:
        doc_rel = bool(data.get("doc_relevant", True)) if has_doc_payload else False
        return {
            "intent": "doc_qa" if doc_rel else "chat",
            "domains": [],
            "needs_memory": False,
            "doc_relevant": doc_rel,
            "fallback": False,
            "reason": "nano_doc_qa",
            "pass0_status": "ok",
        }

    needs_memory = bool(data.get("needs_memory", raw_intent in ("action", "clarify")))
    doc_relevant = bool(data.get("doc_relevant", False)) if has_doc_payload else False

    return {
        "intent": raw_intent,
        "domains": domains,
        "needs_memory": needs_memory,
        "doc_relevant": doc_relevant,
        "fallback": False,
        "reason": "nano_classified",
        "pass0_status": "ok",
    }


async def _call_pass0_llm(messages: List[Dict[str, Any]], timeout: float = PASS0_TIMEOUT_SECONDS) -> Any:
    import llm.provider as llm_provider

    return await llm_provider.chat(
        messages=messages,
        tools=None,
        temperature=0.0,
        max_tokens=160,
        timeout=timeout,
        response_format={"type": "json_object"},
        max_retries_per_provider=0,
        tier="nano",
        stage="pass0_router",
    )


def _is_legacy_mocked_chat() -> bool:
    """
    Detect unit tests that patch `llm.provider.chat`, `llm.provider.get_available_providers`,
    or `httpx.AsyncClient.post` specifically for main-loop turns so Pass 0 does not consume
    Pass 1's queued fake response unless PASS0_FORCE_IN_TESTS=1 is explicitly set.
    """
    if os.getenv("PASS0_FORCE_IN_TESTS", "").strip() == "1":
        return False
    try:
        import llm.provider as llm_provider
        chat_fn = getattr(llm_provider, "chat", None)
        if chat_fn is not None:
            se = getattr(chat_fn, "side_effect", None)
            if se is not None and isinstance(se, (list, tuple)):
                return True
            mod = getattr(chat_fn, "__module__", "") or ""
            if mod and not mod.startswith("llm."):
                return True

        get_provs = getattr(llm_provider, "get_available_providers", None)
        if get_provs is not None:
            if hasattr(get_provs, "assert_called"):
                return True
            provs = get_provs() or []
            if any("fake" in (getattr(p, "name", "") or "").lower() for p in provs):
                return True

        import httpx
        post_fn = getattr(httpx.AsyncClient, "post", None)
        if post_fn is not None and (
            hasattr(post_fn, "assert_called")
            or getattr(post_fn, "side_effect", None) is not None
        ):
            return True
    except Exception:
        pass
    return False


async def classify_turn_pass0(
    user_text: str,
    has_doc_payload: bool = False,
    doc_filename: Optional[str] = None,
    has_pending: bool = False,
    recent_summary: str = "",
    timeout_seconds: float = PASS0_TIMEOUT_SEC,
    allow_legacy_mock_bypass: bool = False,
) -> Dict[str, Any]:
    """
    Semantic Pass 0 Nano Router with strict 2.5s timeout and safe core toolset fallback.
    """
    text = (user_text or "").strip()
    if not text and not has_doc_payload:
        return {
            "intent": "chat",
            "domains": [],
            "needs_memory": False,
            "doc_relevant": False,
            "fallback": False,
            "reason": "empty_turn",
            "pass0_status": "ok",
        }

    if allow_legacy_mock_bypass and _is_legacy_mocked_chat():
        return _fallback_result("legacy_mock_bypass", has_doc_payload=has_doc_payload, pass0_status="bypassed")

    meta_parts = [
        f"has_attachment={bool(has_doc_payload)}",
        f"has_pending={bool(has_pending)}",
    ]
    if has_doc_payload and doc_filename:
        meta_parts.append(f"attachment_name={str(doc_filename)[:60]}")
    if recent_summary:
        meta_parts.append(f"recent_context={str(recent_summary)[:180]}")

    user_payload = f"[{'; '.join(meta_parts)}]\nUser: {text[:500]}"
    messages = [
        {"role": "system", "content": PASS0_ROUTER_PROMPT},
        {"role": "user", "content": user_payload},
    ]

    eff_timeout = max(0.2, float(timeout_seconds or PASS0_TIMEOUT_SEC))
    try:
        resp = await asyncio.wait_for(
            _call_pass0_llm(messages, timeout=eff_timeout),
            timeout=eff_timeout,
        )
        raw_text = _strip_json_fences(getattr(resp, "text", "") or "")
        if not raw_text:
            logger.warning("Pass 0 router returned empty text; falling back to minimal core toolset.")
            return _fallback_result("empty_response", has_doc_payload=has_doc_payload, pass0_status="fallback_error")
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            logger.warning("Pass 0 router JSON was not an object; falling back to minimal core toolset.")
            return _fallback_result("non_object_json", has_doc_payload=has_doc_payload, pass0_status="fallback_error")
        res = _normalize_pass0_payload(parsed, has_doc_payload=has_doc_payload)
        logger.info("Pass 0 telemetry: pass0_status=%s intent=%s domains=%s", res.get("pass0_status"), res.get("intent"), res.get("domains"))
        return res
    except asyncio.TimeoutError:
        logger.warning("Pass 0 telemetry: pass0_status=fallback_timeout timeout=%.2fs; falling back to minimal core toolset.", eff_timeout)
        return _fallback_result("timeout", has_doc_payload=has_doc_payload, pass0_status="fallback_timeout")
    except json.JSONDecodeError as exc:
        logger.warning("Pass 0 telemetry: pass0_status=fallback_error reason=json_decode_error (%s); falling back to minimal core toolset.", exc)
        return _fallback_result("json_decode_error", has_doc_payload=has_doc_payload, pass0_status="fallback_error")
    except Exception as exc:
        logger.warning("Pass 0 telemetry: pass0_status=fallback_error reason=%s (%s); falling back to minimal core toolset.", type(exc).__name__, exc)
        return _fallback_result(f"error:{type(exc).__name__}", has_doc_payload=has_doc_payload, pass0_status="fallback_error")
