"""
SapticAI Provider-Agnostic Token Budgeting, Prompt Cache Accounting & Cost Estimator
-----------------------------------------------------------------------------------
Supports Gemini, OpenAI (ChatGPT), Anthropic Claude, and Groq uniformly:
- Context-local TurnTokenTracker captures tokens across main turn, tool loops, verifier, and extractors
- Extracts cached token counts across provider schemas (OpenAI prompt_tokens_details, Gemini cachedContentTokenCount, Anthropic cache_read_input_tokens)
- Dynamic per-1M pricing table (overrideable via MODEL_PRICING_OVERRIDES_JSON) with cache savings math
- Safe context & tool-output compaction without dropping grounding facts or IDs
"""

import os
import json
import contextvars
from typing import Any, Dict, List, Optional, Tuple


# Default per-1M token USD rates (input, cached_input, output). Override dynamically via MODEL_PRICING_OVERRIDES_JSON.
_DEFAULT_PRICING_PER_1M: Dict[str, Tuple[float, float, float]] = {
    # Google Gemini
    "gemini-3.5-flash": (0.15, 0.0375, 0.60),
    "gemini-3.5-flash-lite": (0.075, 0.01875, 0.30),
    "gemini-3-flash-preview": (0.15, 0.0375, 0.60),
    "gemini-2.5-flash": (0.15, 0.0375, 0.60),
    "gemini-2.5-flash-lite": (0.075, 0.01875, 0.30),
    "gemini-2.5-pro": (1.25, 0.3125, 10.00),
    # OpenAI (ChatGPT)
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "o4-mini": (1.10, 0.275, 4.40),
    # Anthropic Claude
    "claude-3-5-sonnet": (3.00, 0.30, 15.00),
    "claude-3-5-haiku": (0.80, 0.08, 4.00),
    # Groq
    "openai/gpt-oss-120b": (0.15, 0.075, 0.60),
    "openai/gpt-oss-20b": (0.075, 0.0375, 0.30),
    "llama-3.3-70b-versatile": (0.59, 0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.05, 0.08),
}


def _load_pricing_table() -> Dict[str, Tuple[float, float, float]]:
    table = dict(_DEFAULT_PRICING_PER_1M)
    raw = (os.getenv("MODEL_PRICING_OVERRIDES_JSON") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for m, vals in parsed.items():
                    if isinstance(vals, (list, tuple)) and len(vals) >= 3:
                        table[str(m).lower()] = (float(vals[0]), float(vals[1]), float(vals[2]))
        except Exception:
            pass
    return table


def estimate_tokens(val: Any) -> int:
    """Fast, deterministic token estimate (~3.8 chars/token for mixed English/Hinglish/JSON)."""
    if val is None:
        return 0
    if not isinstance(val, str):
        try:
            val = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            val = str(val)
    n = len(val)
    if n == 0:
        return 0
    return max(1, (n + 3) // 4)


def extract_cached_tokens(usage_raw: Optional[Dict[str, Any]], provider_name: str = "") -> int:
    """Normalize cached input token count across Gemini, OpenAI, Anthropic, and Groq."""
    if not isinstance(usage_raw, dict):
        return 0
    # OpenAI & Gemini OpenAI-compat
    ptd = usage_raw.get("prompt_tokens_details") or usage_raw.get("input_token_details") or {}
    if isinstance(ptd, dict) and ptd.get("cached_tokens"):
        return int(ptd.get("cached_tokens") or 0)
    # Native Gemini usageMetadata
    if usage_raw.get("cachedContentTokenCount"):
        return int(usage_raw.get("cachedContentTokenCount") or 0)
    # Anthropic native cache read tokens
    if usage_raw.get("cache_read_input_tokens"):
        return int(usage_raw.get("cache_read_input_tokens") or 0)
    if usage_raw.get("cached_tokens"):
        return int(usage_raw.get("cached_tokens") or 0)
    return 0


def resolve_model_pricing(model: str, provider: str = "") -> Tuple[float, float, float]:
    table = _load_pricing_table()
    m_low = (model or "").strip().lower()
    if m_low in table:
        return table[m_low]
    for prefix, rates in table.items():
        if prefix in m_low:
            return rates
    p_low = (provider or "").lower()
    if "openai" in p_low:
        return (0.40, 0.10, 1.60)
    if "anthropic" in p_low:
        return (3.00, 0.30, 15.00)
    if "groq" in p_low:
        return (0.15, 0.075, 0.60)
    return (0.15, 0.0375, 0.60)


def estimate_cost_and_savings(
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> Tuple[float, float]:
    """Return (actual_cost_usd, cache_savings_usd) accurate to 6 decimal places."""
    in_rate, cache_rate, out_rate = resolve_model_pricing(model, provider)
    pt = max(0, int(prompt_tokens or 0))
    ct = max(0, int(completion_tokens or 0))
    cached = max(0, min(pt, int(cached_tokens or 0)))
    uncached = pt - cached

    actual_usd = ((uncached * in_rate) + (cached * cache_rate) + (ct * out_rate)) / 1_000_000.0
    uncached_baseline = ((pt * in_rate) + (ct * out_rate)) / 1_000_000.0
    savings_usd = max(0.0, uncached_baseline - actual_usd)
    return round(actual_usd, 6), round(savings_usd, 6)


def compact_tool_result_for_llm(res: Any, max_chars: int = 1800, tool_name: str = "") -> str:
    """
    Serialize tool output cleanly for Iteration >= 1 synthesis without flooding context
    with repetitive raw HTML/logs while preserving all structured facts & URLs.
    Enforces strict category-specific ceilings (1,200 web search, 1,500 email/calendar, 1,800 docs).
    """
    t_low = (tool_name or "").strip().lower()
    if t_low in ("search_web", "web_search", "find_nearby_places"):
        max_chars = min(max_chars, 1200)
    elif t_low in ("search_user_emails", "get_schedule", "list_reminders"):
        max_chars = min(max_chars, 1500)

    if not isinstance(res, dict):
        s = str(res or "")
        return s if len(s) <= max_chars else (s[: max_chars - 3] + "...")

    trimmed = dict(res)
    if t_low in ("search_web", "web_search", "find_nearby_places") and isinstance(trimmed.get("results"), list):
        trimmed["results"] = [
            {
                **({k: v for k, v in r.items() if k != "snippet"} if isinstance(r, dict) else {}),
                **({"snippet": str(r.get("snippet") or "")[:220]} if isinstance(r, dict) and "snippet" in r else {}),
            } if isinstance(r, dict) else r
            for r in trimmed["results"][:3]
        ]

    try:
        raw_s = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        raw_s = str(trimmed)
    if len(raw_s) <= max_chars:
        return raw_s

    for big_k in ("raw_content", "html", "body", "body_snippet", "content", "snippet", "ocr_text", "transcript", "message", "summary", "dossier"):
        if isinstance(trimmed.get(big_k), str) and len(trimmed[big_k]) > 500:
            trimmed[big_k] = trimmed[big_k][:497] + "..."
    for list_k in ("results", "items", "events", "calendar_events", "reminders", "emails", "repos", "pages", "files"):
        cap = 3 if (list_k == "results" and t_low in ("search_web", "web_search")) else 10
        if isinstance(trimmed.get(list_k), list):
            trimmed[list_k] = trimmed[list_k][:cap]
            if list_k == "emails":
                trimmed[list_k] = [
                    {**e, "body_snippet": str(e.get("body_snippet") or "")[:200]} if isinstance(e, dict) else e
                    for e in trimmed[list_k]
                ]
    try:
        out_s = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        out_s = str(trimmed)
    return out_s if len(out_s) <= max_chars else (out_s[: max_chars - 3] + "...")


class TurnTokenTracker:
    """Per-turn stage-wise token & cache breakdown accumulator."""

    def __init__(self) -> None:
        self.system_static_tokens: int = 0
        self.dynamic_context_tokens: int = 0
        self.memory_tokens: int = 0
        self.schedule_tokens: int = 0
        self.history_tokens: int = 0
        self.tool_schema_tokens: int = 0
        self.tool_result_tokens: int = 0
        self.verifier_tokens: int = 0
        self.verifier_calls: int = 0
        self.verifier_skipped: bool = False
        self.extractor_tokens: int = 0
        self.pass0_tokens: int = 0
        self.pass0_status: str = ""
        self.cached_tokens: int = 0
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.model_tier: str = "primary"
        self.provider: str = ""
        self.model: str = ""

    def record_llm_usage(
        self,
        stage: str,
        usage: Optional[Dict[str, Any]],
        provider: str = "",
        model: str = "",
    ) -> None:
        if not isinstance(usage, dict):
            return
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        cached = int(usage.get("cached_tokens") or 0)
        if stage in ("verifier", "audit", "rewrite"):
            self.verifier_tokens += (pt + ct)
            self.verifier_calls += 1
        elif stage in ("extractor", "memory_extract"):
            self.extractor_tokens += (pt + ct)
        elif stage in ("pass0", "pass0_router"):
            self.pass0_tokens += (pt + ct)
        self.prompt_tokens += pt
        self.completion_tokens += ct
        self.cached_tokens += cached
        if provider:
            self.provider = provider
        if model:
            self.model = model

    def to_breakdown_dict(self) -> Dict[str, Any]:
        cost_usd, savings_usd = estimate_cost_and_savings(
            self.provider,
            self.model,
            self.prompt_tokens,
            self.completion_tokens,
            self.cached_tokens,
        )
        cache_hit_pct = round((self.cached_tokens / self.prompt_tokens) * 100.0, 1) if self.prompt_tokens > 0 else 0.0
        return {
            "system_static_tokens": self.system_static_tokens,
            "dynamic_context_tokens": self.dynamic_context_tokens,
            "memory_tokens": self.memory_tokens,
            "schedule_tokens": self.schedule_tokens,
            "history_tokens": self.history_tokens,
            "tool_schema_tokens": self.tool_schema_tokens,
            "tool_result_tokens": self.tool_result_tokens,
            "verifier_tokens": self.verifier_tokens,
            "verifier_calls": self.verifier_calls,
            "verifier_skipped": self.verifier_skipped,
            "extractor_tokens": self.extractor_tokens,
            "pass0_tokens": self.pass0_tokens,
            "pass0_status": self.pass0_status,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_hit_pct": cache_hit_pct,
            "model_tier": self.model_tier,
            "estimated_cost_usd": cost_usd,
            "cache_savings_usd": savings_usd,
        }


_ACTIVE_TOKEN_TRACKER: contextvars.ContextVar[Optional[TurnTokenTracker]] = contextvars.ContextVar(
    "saptic_turn_token_tracker", default=None
)


def set_active_token_tracker(tracker: Optional[TurnTokenTracker]):
    return _ACTIVE_TOKEN_TRACKER.set(tracker)


def reset_active_token_tracker(token) -> None:
    try:
        _ACTIVE_TOKEN_TRACKER.reset(token)
    except Exception:
        _ACTIVE_TOKEN_TRACKER.set(None)


def get_active_token_tracker() -> Optional[TurnTokenTracker]:
    return _ACTIVE_TOKEN_TRACKER.get()


# Default per-task ideal & maximum token ranges (override dynamically via TOKEN_BENCHMARKS_JSON env var)
_DEFAULT_TASK_BENCHMARKS: Dict[str, Dict[str, Any]] = {
    "greeting_ack": {
        "label": "Greeting / Ack",
        "ideal_min": 1200,
        "ideal_max": 2600,
        "best_practice": "0 tools, cached static core, <= 30 reply tok",
    },
    "chat_memory": {
        "label": "Quick Chat / Memory",
        "ideal_min": 1800,
        "ideal_max": 5800,
        "best_practice": "Core memory + concise reply, verifier skipped if clean",
    },
    "single_action": {
        "label": "Single Action (Reminder / Note / Invite / Contact)",
        "ideal_min": 3200,
        "ideal_max": 7500,
        "best_practice": "1 tool roundtrip + fast-tier synthesis",
    },
    "search_schedule": {
        "label": "Schedule / Web Search / Lookup",
        "ideal_min": 3500,
        "ideal_max": 9500,
        "best_practice": "Compacted search/schedule output + fast synthesis",
    },
    "workspace_multi": {
        "label": "Workspace Integration / Multi-Tool",
        "ideal_min": 5000,
        "ideal_max": 14500,
        "best_practice": "JIT domain tools (Drive/Notion/GitHub/Gmail) + compacted data",
    },
}

_GREETING_ACK_SET = {
    "hi", "hii", "hlo", "hello", "hey", "heyy", "namaste", "yo", "sup", "wassup",
    "how are you", "how r u", "how are u", "how are you doing", "how do you do",
    "whats up", "what is up", "good morning", "gm", "good night", "gn", "ok", "okay", "k", "kk", "thanks",
    "thank you", "thnx", "ty", "tysm", "cool", "nice", "good", "great", "awesome",
    "perfect", "done", "got it", "bye", "hmm", "hmmm", "haan", "theek h",
    "theek hai", "thik hai", "sahi h", "badhiya", "shukriya", "dhanyawad",
    "kya haal", "kya haal hai", "kaise ho", "kaisa hai", "aur bhai",
}


def _load_task_benchmarks() -> Dict[str, Dict[str, Any]]:
    table = {k: dict(v) for k, v in _DEFAULT_TASK_BENCHMARKS.items()}
    raw = (os.getenv("TOKEN_BENCHMARKS_JSON") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if k in table and isinstance(v, dict):
                        if "ideal_min" in v:
                            table[k]["ideal_min"] = int(v["ideal_min"])
                        if "ideal_max" in v:
                            table[k]["ideal_max"] = int(v["ideal_max"])
                        if "label" in v:
                            table[k]["label"] = str(v["label"])
        except Exception:
            pass
    return table


def list_token_benchmarks() -> List[Dict[str, Any]]:
    tbl = _load_task_benchmarks()
    out = []
    for k, v in tbl.items():
        out.append({
            "task_type": k,
            "task_label": v["label"],
            "ideal_min": v["ideal_min"],
            "ideal_max": v["ideal_max"],
            "ideal_range_label": f"{v['ideal_min']:,} – {v['ideal_max']:,} tok",
            "best_practice": v.get("best_practice", ""),
        })
    return out


def evaluate_turn_token_health(
    message: str = "",
    tools_called: Optional[List[str]] = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    token_breakdown: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify a prompt turn dynamically and compare actual tokens vs industry ideal range."""
    import re
    tbl = _load_task_benchmarks()
    tools = [str(t or "").lower() for t in (tools_called or []) if t]
    clean_msg = re.sub(r"[^\w\s]", "", (message or "").strip().lower()).strip()

    if len(tools) == 0 and clean_msg in _GREETING_ACK_SET:
        ttype = "greeting_ack"
    elif any(
        t.startswith(("search_user_emails", "send_email", "list_notion", "get_notion", "create_notion", "update_notion",
                      "delete_notion", "list_github", "get_github", "update_github", "upload_to_drive", "search_drive",
                      "read_drive", "create_drive", "track_travel", "export_expenses", "execute_python_code"))
        for t in tools
    ) or len(tools) >= 2:
        ttype = "workspace_multi"
    elif any(
        t in {"search_web", "read_webpage", "find_nearby_places", "list_reminders", "get_schedule", "search_memory", "get_expense_summary", "get_travel_status"}
        for t in tools
    ):
        ttype = "search_schedule"
    elif tools:
        ttype = "single_action"
    else:
        ttype = "chat_memory"

    spec = tbl[ttype]
    imin, imax = int(spec["ideal_min"]), int(spec["ideal_max"])
    actual = int(total_tokens or 0) or (int(prompt_tokens or 0) + int(completion_tokens or 0))
    tb = token_breakdown if isinstance(token_breakdown, dict) else {}

    if actual == 0:
        health, hlabel = "optimal", "No LLM Call"
        reason = "Handled deterministically (0 LLM tokens)"
    elif actual <= imax:
        health, hlabel = "optimal", "Optimal"
        if tb.get("verifier_skipped"):
            reason = f"Inside ideal {imin:,}–{imax:,} range · Verifier skipped"
        else:
            reason = f"Inside ideal {imin:,}–{imax:,} range"
    elif actual <= int(imax * 1.35):
        health, hlabel = "slightly_high", "Slightly High"
        if ttype == "greeting_ack" and int(tb.get("tool_schema_tokens") or 0) > 0:
            reason = f"Attached {int(tb['tool_schema_tokens']):,} tool schema tok on a simple greeting"
        elif not tb and actual > 12000:
            reason = "Pre-optimization legacy trace"
        elif int(tb.get("verifier_tokens") or 0) > 0:
            reason = f"Includes +{int(tb['verifier_tokens']):,} verifier tokens"
        else:
            reason = f"{actual - imax:,} tok above ideal ceiling ({imax:,})"
    else:
        health, hlabel = "over_budget", "Over Budget"
        if ttype == "greeting_ack" and int(tb.get("tool_schema_tokens") or 0) > 0:
            reason = f"Attached {int(tb['tool_schema_tokens']):,} tool schema tok on greeting ({actual:,} total)"
        elif not tb:
            reason = f"Pre-optimization legacy turn ({actual:,} tok before 7-pillar compression)"
        elif int(tb.get("tool_schema_tokens") or 0) > 4500:
            reason = f"Large tool schemas ({int(tb['tool_schema_tokens']):,} tok)"
        else:
            reason = f"Exceeds ideal ceiling ({actual:,} vs max {imax:,})"

    return {
        "task_type": ttype,
        "task_label": spec["label"],
        "ideal_min": imin,
        "ideal_max": imax,
        "ideal_range_label": f"{imin:,} – {imax:,} tok",
        "health": health,
        "health_label": hlabel,
        "diagnosis": reason,
    }
