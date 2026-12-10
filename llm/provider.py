"""
llm/provider.py - Unified LLM Provider Adapter and Resilient Execution Engine.
Single source of truth for all LLM calls (Gemini, Groq, OpenAI, Anthropic, FakeLLM).
"""

import os
import re
import json
import time
import hashlib
import random
import logging
import asyncio
import threading
from email.utils import parsedate_to_datetime
from dotenv import load_dotenv
from core.cache import BoundedTTLCache
from core.json_safe import safe_json_dumps
from core.token_budget import extract_cached_tokens, get_active_token_tracker

load_dotenv()
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Union, Tuple
import httpx

logger = logging.getLogger("llm.provider")

# Bounded per-credential and per-model circuit breaker cooldowns
_PROVIDER_COOLDOWNS = BoundedTTLCache("llm.provider_cooldowns", maxsize=64, ttl=3600.0)
_MODEL_COOLDOWNS = BoundedTTLCache("llm.model_cooldowns", maxsize=128, ttl=3600.0)


def _parse_retry_after(headers: Any = None, body_text: str = "", default: float = 1.5) -> float:
    """Extracts retry delay in seconds from HTTP `Retry-After` headers (seconds or HTTP-date) or response body."""
    val: Optional[float] = None
    if headers:
        raw_hdr = None
        for k in ("retry-after", "Retry-After"):
            if hasattr(headers, "get"):
                raw_hdr = headers.get(k)
                if raw_hdr:
                    break
        if raw_hdr is not None:
            s_hdr = str(raw_hdr).strip()
            try:
                val = float(s_hdr)
            except ValueError:
                try:
                    dt = parsedate_to_datetime(s_hdr)
                    val = max(0.5, dt.timestamp() - time.time())
                except Exception:
                    val = None
    if val is None and body_text:
        m = re.search(r"(?:retry|try\s+again)\s+in\s+(\d+(?:\.\d+)?)\s*(ms|s|sec|seconds|m|min)?", body_text, re.IGNORECASE)
        if m:
            num = float(m.group(1))
            unit = (m.group(2) or "s").lower()
            if unit == "ms":
                val = num / 1000.0
            elif unit.startswith("m"):
                val = num * 60.0
            else:
                val = num
    if val is None:
        val = default
    return min(max(float(val), 0.1), 120.0)


class CircuitBreaker:
    """
    Thread-safe bounded state machine (`CLOSED` -> `OPEN` -> `HALF_OPEN`) with single-probe locking
    so multiple concurrent requests do not stampede recovering LLM providers.
    """

    def __init__(self, failure_threshold: int = 2, max_entries: int = 256):
        self.failure_threshold = max(1, int(failure_threshold))
        self.max_entries = max(32, int(max_entries))
        self._lock = threading.Lock()
        self._circuits: Dict[str, Dict[str, Any]] = {}

    def _entry(self, key: str) -> Dict[str, Any]:
        ent = self._circuits.get(key)
        if ent is None:
            if len(self._circuits) >= self.max_entries:
                oldest_key = min(self._circuits, key=lambda k: self._circuits[k].get("updated_at", 0.0))
                self._circuits.pop(oldest_key, None)
            ent = {
                "state": "CLOSED",
                "failures": 0,
                "open_until": 0.0,
                "probe_in_flight": False,
                "updated_at": time.time(),
            }
            self._circuits[key] = ent
        return ent

    def get_state(self, key: str) -> str:
        with self._lock:
            ent = self._circuits.get(key)
            if not ent:
                return "CLOSED"
            if ent["state"] == "OPEN" and time.time() >= float(ent["open_until"]):
                ent["state"] = "HALF_OPEN"
                ent["probe_in_flight"] = False
            return str(ent["state"])

    def allow_request(self, key: str) -> Tuple[bool, str]:
        now = time.time()
        with self._lock:
            ent = self._entry(key)
            ent["updated_at"] = now
            st = ent["state"]
            if st == "OPEN":
                if now >= float(ent["open_until"]):
                    ent["state"] = "HALF_OPEN"
                    ent["probe_in_flight"] = True
                    return True, "HALF_OPEN"
                return False, "OPEN"
            if st == "HALF_OPEN":
                if ent.get("probe_in_flight"):
                    return False, "HALF_OPEN_BUSY"
                ent["probe_in_flight"] = True
                return True, "HALF_OPEN"
            return True, "CLOSED"

    def record_success(self, key: str) -> None:
        with self._lock:
            ent = self._entry(key)
            ent["state"] = "CLOSED"
            ent["failures"] = 0
            ent["open_until"] = 0.0
            ent["probe_in_flight"] = False
            ent["updated_at"] = time.time()

    def record_failure(self, key: str, cooldown_seconds: float = 30.0, immediate_open: bool = False) -> str:
        now = time.time()
        with self._lock:
            ent = self._entry(key)
            ent["updated_at"] = now
            was_half_open = (ent["state"] == "HALF_OPEN")
            ent["probe_in_flight"] = False
            ent["failures"] = int(ent.get("failures", 0)) + 1
            if was_half_open or immediate_open or ent["failures"] >= self.failure_threshold:
                ent["state"] = "OPEN"
                ent["open_until"] = now + max(0.01, float(cooldown_seconds))
            return str(ent["state"])

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._circuits.items()}

    def reset(self) -> None:
        with self._lock:
            self._circuits.clear()


_CIRCUIT_BREAKER = CircuitBreaker(failure_threshold=2, max_entries=256)


def get_circuit_breaker() -> CircuitBreaker:
    return _CIRCUIT_BREAKER


def get_circuit_breaker_states() -> Dict[str, Dict[str, Any]]:
    return _CIRCUIT_BREAKER.snapshot()


def reset_provider_cooldowns() -> None:
    """Clear provider and model circuit breaker cooldowns (used in test harness / test isolation)."""
    _PROVIDER_COOLDOWNS.clear()
    _MODEL_COOLDOWNS.clear()
    _CIRCUIT_BREAKER.reset()


def _credential_cooldown_key(prov: "BaseLLMProvider") -> str:
    """Build an isolated circuit-breaker key per provider credential."""
    raw_key = getattr(prov, "api_key", "") or ""
    if raw_key:
        key_fp = hashlib.sha256(str(raw_key).encode()).hexdigest()[:12]
        return f"{prov.name}:{key_fp}"
    return prov.name

# ---------------------------------------------------------------------------
# Typed Exceptions
# ---------------------------------------------------------------------------

class LLMError(Exception):
    """Base exception for all LLM adapter operations."""
    def __init__(
        self,
        message: str,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        status_code: Optional[int] = None,
        error_type: str = "llm_error"
    ):
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.model = model
        self.status_code = status_code
        self.error_type = error_type


class ProviderTimeoutError(LLMError):
    """Provider timed out during HTTP request."""
    def __init__(self, message: str, provider: Optional[str] = None, model: Optional[str] = None):
        super().__init__(message, provider, model, status_code=408, error_type="provider_timeout")


class RateLimitedError(LLMError):
    """Provider returned HTTP 429 Too Many Requests."""
    def __init__(self, message: str, provider: Optional[str] = None, model: Optional[str] = None, retry_after: float = 1.5):
        super().__init__(message, provider, model, status_code=429, error_type="rate_limited")
        self.retry_after = retry_after


class ToolExecutionError(Exception):
    """Tool execution failed during function calling."""
    def __init__(self, message: str, tool_name: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.tool_name = tool_name
        self.error_type = "tool_failed"


class DatabaseUnavailableError(Exception):
    """Database connection failed or timed out."""
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message
        self.error_type = "db_unavailable"


class ValidationError(Exception):
    """Tool argument or parameter schema validation error."""
    def __init__(self, message: str, field_name: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.field_name = field_name
        self.error_type = "validation_error"


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class ToolCall:
    """Normalized tool call returned by an LLM."""
    id: str
    name: str
    arguments: Union[Dict[str, Any], str]

    def to_dict(self) -> Dict[str, Any]:
        raw_args = json.dumps(self.arguments) if isinstance(self.arguments, dict) else str(self.arguments)
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": raw_args
            }
        }


@dataclass
class UsageInfo:
    """Token usage metadata."""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens
        }


@dataclass
class LLMResponse:
    """
    Normalized response returned by any provider.
    Accessible both as attributes (resp.text) and dictionary keys (resp['text']).
    """
    text: Optional[str] = None
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    usage: Dict[str, int] = field(default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    provider: str = ""
    model: str = ""
    error: Optional[str] = None
    fallback_used: bool = False
    fallback_reason: Optional[str] = None
    raw_response: Optional[Dict[str, Any]] = None

    @property
    def content(self) -> str:
        return self.text or ""

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def __setitem__(self, key: str, value: Any) -> None:
        setattr(self, key, value)

    def __contains__(self, key: str) -> bool:
        return hasattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "tool_calls": self.tool_calls,
            "usage": self.usage,
            "provider": self.provider,
            "model": self.model,
            "error": self.error,
            "fallback_used": self.fallback_used,
            "fallback_reason": self.fallback_reason,
        }


# ---------------------------------------------------------------------------
# Abstract Provider Interface
# ---------------------------------------------------------------------------

class BaseLLMProvider(ABC):
    """Abstract base class for all LLM providers."""

    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        temperature: float = 0.2,
        timeout: float = 30.0,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
        client: Optional[httpx.AsyncClient] = None,
        **kwargs
    ) -> LLMResponse:
        """Execute a chat completion request and return normalized LLMResponse."""
        pass

    @abstractmethod
    def get_models(self) -> List[str]:
        """Return configured model list in priority order."""
        pass


# ---------------------------------------------------------------------------
# Helper: XML Tool Call Parser
# ---------------------------------------------------------------------------

def parse_xml_tool_calls(text: str) -> List[Dict[str, Any]]:
    """Parse XML-style function calls emitted in free text by fallback models."""
    if not text:
        return []
    calls = []
    pattern = re.compile(r"<function=([a-zA-Z0-9_-]+)>(.*?)</function>", re.DOTALL)
    for m in pattern.finditer(text):
        fname = m.group(1).strip()
        body = m.group(2).strip()
        try:
            parsed_args = json.loads(body)
        except Exception:
            parsed_args = {"raw": body}
        calls.append({
            "id": f"call_xml_{int(time.time() * 1000)}_{len(calls)}",
            "type": "function",
            "function": {
                "name": fname,
                "arguments": json.dumps(parsed_args) if isinstance(parsed_args, dict) else str(parsed_args)
            }
        })
    return calls


# ---------------------------------------------------------------------------
# Gemini Provider Implementation
# ---------------------------------------------------------------------------

class GeminiProvider(BaseLLMProvider):
    """
    Google Gemini Provider using Generative Language OpenAI-compatible endpoint.
    Primary tier with 1M token context and native function calling.
    """

    DEFAULT_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3-flash-preview"]

    def __init__(self, api_key: Optional[str] = None, models: Optional[List[str]] = None, name: str = "Gemini", backup_key: Optional[str] = None):
        super().__init__(name)
        self.api_key = api_key or os.getenv("TEST_LLM_KEY") or os.getenv("GEMINI_API_KEY", "")
        self.backup_key = backup_key or os.getenv("GEMINI_API_KEY_BACKUP", "")
        env_models = os.getenv("GEMINI_MODELS", "")
        if models:
            self.models = models
        elif env_models:
            parsed_models = [m.strip() for m in env_models.split(",") if m.strip()]
            # Preserve configured order while keeping default Gemini fallback models available
            self.models = parsed_models + [m for m in self.DEFAULT_MODELS if m not in parsed_models]
        else:
            self.models = list(self.DEFAULT_MODELS)
        self.endpoint = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

    def get_models(self) -> List[str]:
        return self.models

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        temperature: float = 0.2,
        timeout: float = 30.0,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
        client: Optional[httpx.AsyncClient] = None,
        **kwargs
    ) -> LLMResponse:
        if not self.is_configured():
            raise LLMError("Gemini API key is not configured", provider=self.name, status_code=401)

        target_model = model or self.models[0]
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature,
        }
        if kwargs.get("max_tokens"):
            payload["max_tokens"] = int(kwargs["max_tokens"])
        if any(tag in target_model.lower() for tag in ("gemini-2.5", "gemini-3", "gemini-3.5")):
            payload["reasoning_effort"] = str(kwargs.get("reasoning_effort") or "minimal")

        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice

        if response_format:
            payload["response_format"] = response_format

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        should_close_client = False
        if client is None:
            client = httpx.AsyncClient(timeout=timeout)
            should_close_client = True

        try:
            resp = await client.post(self.endpoint, headers=headers, json=payload, timeout=timeout)
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers, resp.text, default=1.5)
                raise RateLimitedError(
                    f"Gemini {target_model} rate limited (HTTP 429): {resp.text[:500]}",
                    provider=self.name,
                    model=target_model,
                    retry_after=retry_after
                )
            if resp.status_code >= 500:
                raise LLMError(
                    f"Gemini {target_model} server error ({resp.status_code}): {resp.text[:120]}",
                    provider=self.name,
                    model=target_model,
                    status_code=resp.status_code
                )
            if resp.status_code != 200:
                raise LLMError(
                    f"Gemini {target_model} returned status {resp.status_code}: {resp.text[:120]}",
                    provider=self.name,
                    model=target_model,
                    status_code=resp.status_code
                )

            data = resp.json()
            choice = data["choices"][0]
            choice_msg = choice.get("message", {})
            text = choice_msg.get("content") or ""
            tool_calls = choice_msg.get("tool_calls") or []

            # Check for XML tool call fallback if content has them and no tool_calls emitted
            if not tool_calls and text:
                xml_calls = parse_xml_tool_calls(text)
                if xml_calls:
                    tool_calls = xml_calls

            usage_raw = data.get("usage", {})
            cached_tok = extract_cached_tokens(usage_raw, self.name) or extract_cached_tokens(data.get("usageMetadata"), self.name)
            usage = {
                "prompt_tokens": int(usage_raw.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage_raw.get("completion_tokens", 0) or 0),
                "total_tokens": int(usage_raw.get("total_tokens", 0) or 0),
                "cached_tokens": int(cached_tok or 0),
            }

            return LLMResponse(
                text=text,
                tool_calls=tool_calls,
                usage=usage,
                provider=self.name,
                model=target_model,
                raw_response=data
            )

        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                f"Gemini request timed out after {timeout}s: {exc}",
                provider=self.name,
                model=target_model
            )
        except (RateLimitedError, ProviderTimeoutError, LLMError):
            raise
        except Exception as exc:
            raise LLMError(
                f"Gemini request error: {str(exc)}",
                provider=self.name,
                model=target_model
            )
        finally:
            if should_close_client:
                await client.aclose()


# ---------------------------------------------------------------------------
# Groq Provider Implementation
# ---------------------------------------------------------------------------

class GroqProvider(BaseLLMProvider):
    """
    Groq Cloud Provider using OpenAI-compatible endpoint.
    Ultra-low latency fallback tier with Llama / Qwen / Mistral architectures.
    """

    DEFAULT_MODELS = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    ]

    def __init__(self, api_key: Optional[str] = None, models: Optional[List[str]] = None, name: str = "Groq"):
        super().__init__(name)
        self.api_key = api_key or os.getenv("TEST_LLM_KEY") or os.getenv("GROQ_API_KEY", "")
        self.backup_key = os.getenv("GROQ_API_KEY_BACKUP", "")
        env_models = os.getenv("GROQ_MODELS", "")
        if models:
            self.models = models
        elif env_models:
            self.models = [m.strip() for m in env_models.split(",") if m.strip()]
        else:
            self.models = list(self.DEFAULT_MODELS)
        self.endpoint = "https://api.groq.com/openai/v1/chat/completions"

    def get_models(self) -> List[str]:
        return self.models

    def is_configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _slim_tool_schemas(selected_tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Creates shallow copies of tool definitions with compact descriptions to fit strict TPM budgets."""
        slimmed = []
        for t in selected_tools:
            if not isinstance(t, dict) or "function" not in t:
                slimmed.append(t)
                continue
            fn = dict(t["function"])
            desc = str(fn.get("description") or "")
            if len(desc) > 120:
                fn["description"] = desc[:117] + "..."
            params = fn.get("parameters")
            if isinstance(params, dict) and isinstance(params.get("properties"), dict):
                new_props = {}
                for pk, pv in params["properties"].items():
                    if isinstance(pv, dict):
                        pv_copy = dict(pv)
                        p_desc = str(pv_copy.get("description") or "")
                        if len(p_desc) > 85:
                            pv_copy["description"] = p_desc[:82] + "..."
                        new_props[pk] = pv_copy
                    else:
                        new_props[pk] = pv
                new_params = dict(params)
                new_params["properties"] = new_props
                fn["parameters"] = new_params
            t_copy = dict(t)
            t_copy["function"] = fn
            slimmed.append(t_copy)
        return slimmed

    @classmethod
    def _build_groq_payload(
        cls,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Union[str, Dict[str, Any]]],
        target_model: str,
        temperature: float,
        response_format: Optional[Dict[str, Any]],
        max_tools: int = 12,
        max_est_tokens: int = 6000,
        max_hist_turns: int = 4,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": [dict(m) for m in (messages or [])],
            "temperature": temperature,
        }

        selected_tools: List[Dict[str, Any]] = []
        if tools and len(tools) > max_tools:
            try:
                from agent.tools import select_semantic_tools_for_budget
                selected_tools = select_semantic_tools_for_budget(messages, tools, max_tools=max_tools)
            except Exception:
                selected_tools = list(tools[:max_tools])
        elif tools:
            selected_tools = list(tools)

        slim_tools = cls._slim_tool_schemas(selected_tools) if selected_tools else []
        if slim_tools:
            payload["tools"] = slim_tools
            if tool_choice:
                payload["tool_choice"] = tool_choice

        if response_format:
            payload["response_format"] = response_format

        def _est_tokens(p: Dict[str, Any]) -> float:
            try:
                raw_len = len(safe_json_dumps({"m": p["messages"], "t": p.get("tools", [])}, ensure_ascii=False))
            except Exception:
                raw_len = sum(len(str(m)) for m in p["messages"]) + len(str(p.get("tools", [])))
            return (raw_len / 3.1) + 300.0

        if _est_tokens(payload) <= max_est_tokens:
            return payload

        # 1. Trim older completed conversation turns while preserving system prompt & active turn/tool results
        msgs = payload["messages"]
        if len(msgs) > 2 and msgs[0].get("role") == "system":
            sys_msg = msgs[0]
            rest = msgs[1:]
            active_tail_start = max(0, len(rest) - 1)
            for idx in range(len(rest) - 1, -1, -1):
                if rest[idx].get("role") == "user":
                    active_tail_start = idx
                    break
            prior = rest[:active_tail_start]
            active_tail = rest[active_tail_start:]
            kept_prior = prior[-max_hist_turns:] if max_hist_turns > 0 else []
            compact_prior = []
            for pm in kept_prior:
                pm_c = dict(pm)
                cap_len = 400 if pm_c.get("role") == "system" else 220
                if isinstance(pm_c.get("content"), str) and len(pm_c["content"]) > cap_len:
                    pm_c["content"] = pm_c["content"][: cap_len - 3] + "..."
                compact_prior.append(pm_c)
            payload["messages"] = [sys_msg] + compact_prior + active_tail

        # 2. Compact dynamic CONTEXT section first (keeps STATIC_SYSTEM_CORE prefix cache intact on normal turns)
        if _est_tokens(payload) > max_est_tokens and payload["messages"] and payload["messages"][0].get("role") == "system":
            sys_copy = dict(payload["messages"][0])
            sys_str = str(sys_copy.get("content") or "")
            if "\nCONTEXT:\n" in sys_str:
                p_head, p_ctx = sys_str.split("\nCONTEXT:\n", 1)
                ctx_budget = max(800, int((max_est_tokens - 1400) * 2.8) - len(p_head))
                if len(p_ctx) > ctx_budget:
                    p_ctx = p_ctx[:ctx_budget].rsplit("\n", 1)[0]
                sys_copy["content"] = f"{p_head}\nCONTEXT:\n{p_ctx}"
                payload["messages"][0] = sys_copy
            # Emergency 413 guard ONLY when pre-context instructions themselves exceed token ceiling
            if _est_tokens(payload) > max_est_tokens and "\nCONTEXT:\n" in sys_copy.get("content", ""):
                p_head, p_ctx = sys_copy["content"].split("\nCONTEXT:\n", 1)
                overage_chars = int((_est_tokens(payload) - max_est_tokens) * 3.0) + 400
                keep_head = max(400, len(p_head) - overage_chars)
                if len(p_head) > keep_head:
                    p_head = p_head[:keep_head].rsplit("\n", 1)[0] + "\n...[trimmed]"
                    sys_copy["content"] = f"{p_head}\nCONTEXT:\n{p_ctx}"
                    payload["messages"][0] = sys_copy

        return payload

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        temperature: float = 0.2,
        timeout: float = 30.0,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
        client: Optional[httpx.AsyncClient] = None,
        use_backup_key: bool = False,
        **kwargs
    ) -> LLMResponse:
        key_to_use = (self.backup_key if use_backup_key and self.backup_key else self.api_key)
        if not key_to_use:
            raise LLMError("Groq API key is not configured", provider=self.name, status_code=401)

        target_model = model or self.models[0]
        payload = self._build_groq_payload(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            target_model=target_model,
            temperature=temperature,
            response_format=response_format,
            max_tools=12,
            max_est_tokens=6000,
            max_hist_turns=4,
        )
        if kwargs.get("max_tokens"):
            mt = int(kwargs["max_tokens"])
            if "gpt-oss" in target_model.lower() and mt < 768:
                mt = 768
            payload["max_tokens"] = mt
        elif "gpt-oss" in target_model.lower():
            payload["max_tokens"] = 768
        if "gpt-oss" in target_model.lower():
            payload["reasoning_effort"] = "low"

        headers = {
            "Authorization": f"Bearer {key_to_use}",
            "Content-Type": "application/json"
        }

        should_close_client = False
        if client is None:
            client = httpx.AsyncClient(timeout=timeout)
            should_close_client = True

        try:
            resp = await client.post(self.endpoint, headers=headers, json=payload, timeout=timeout)
            if resp.status_code == 413 and (len(payload.get("tools", [])) > 8 or len(payload.get("messages", [])) > 2):
                logger.warning(f"Groq {target_model} hit 413; compacting payload to <=8 semantic tools and retrying once.")
                saved_max_tok = payload.get("max_tokens")
                saved_reasoning = payload.get("reasoning_effort")
                payload = self._build_groq_payload(
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    target_model=target_model,
                    temperature=temperature,
                    response_format=response_format,
                    max_tools=8,
                    max_est_tokens=4600,
                    max_hist_turns=2,
                )
                if saved_max_tok is not None:
                    payload["max_tokens"] = saved_max_tok
                if saved_reasoning is not None:
                    payload["reasoning_effort"] = saved_reasoning
                resp = await client.post(self.endpoint, headers=headers, json=payload, timeout=timeout)

            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers, resp.text, default=1.5)
                raise RateLimitedError(
                    f"Groq {target_model} rate limited (HTTP 429): {resp.text[:500]}",
                    provider=self.name,
                    model=target_model,
                    retry_after=retry_after,
                )
            if resp.status_code >= 500:
                raise LLMError(
                    f"Groq {target_model} server error ({resp.status_code}): {resp.text[:120]}",
                    provider=self.name,
                    model=target_model,
                    status_code=resp.status_code
                )
            if resp.status_code != 200:
                raise LLMError(
                    f"Groq {target_model} returned status {resp.status_code}: {resp.text[:120]}",
                    provider=self.name,
                    model=target_model,
                    status_code=resp.status_code
                )

            data = resp.json()
            choice = data["choices"][0]
            choice_msg = choice.get("message", {})
            text = choice_msg.get("content") or ""
            tool_calls = choice_msg.get("tool_calls") or []

            if not tool_calls and text:
                xml_calls = parse_xml_tool_calls(text)
                if xml_calls:
                    tool_calls = xml_calls

            usage_raw = data.get("usage", {})
            usage = {
                "prompt_tokens": int(usage_raw.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage_raw.get("completion_tokens", 0) or 0),
                "total_tokens": int(usage_raw.get("total_tokens", 0) or 0),
                "cached_tokens": extract_cached_tokens(usage_raw, self.name),
            }

            return LLMResponse(
                text=text,
                tool_calls=tool_calls,
                usage=usage,
                provider=self.name,
                model=target_model,
                raw_response=data
            )

        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                f"Groq request timed out after {timeout}s: {exc}",
                provider=self.name,
                model=target_model
            )
        except (RateLimitedError, ProviderTimeoutError, LLMError):
            raise
        except Exception as exc:
            raise LLMError(
                f"Groq request error: {str(exc)}",
                provider=self.name,
                model=target_model
            )
        finally:
            if should_close_client:
                await client.aclose()


# ---------------------------------------------------------------------------
# OpenAI Provider Stub & Integration Guide
# ---------------------------------------------------------------------------

class OpenAIProvider(BaseLLMProvider):
    """
    OpenAI Provider Stub.
    
    HOW TO ENABLE & CONFIGURE OPENAI:
    1. Set OPENAI_API_KEY in your .env or Render dashboard.
    2. Add 'openai' to LLM_PROVIDER_CHAIN (e.g. LLM_PROVIDER_CHAIN="openai,gemini,groq").
    3. Optionally customize OPENAI_MODELS (e.g. "gpt-4o,gpt-4o-mini").
    4. The implementation below uses standard OpenAI /v1/chat/completions endpoint.
    """

    DEFAULT_MODELS = ["gpt-4o", "gpt-4o-mini"]

    def __init__(self, api_key: Optional[str] = None, models: Optional[List[str]] = None):
        super().__init__("OpenAI")
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        env_models = os.getenv("OPENAI_MODELS", "")
        if models:
            self.models = models
        elif env_models:
            self.models = [m.strip() for m in env_models.split(",") if m.strip()]
        else:
            self.models = list(self.DEFAULT_MODELS)
        self.endpoint = "https://api.openai.com/v1/chat/completions"

    def get_models(self) -> List[str]:
        return self.models

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        temperature: float = 0.2,
        timeout: float = 30.0,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
        client: Optional[httpx.AsyncClient] = None,
        **kwargs
    ) -> LLMResponse:
        if not self.is_configured():
            raise LLMError("OpenAI API key is not configured. Set OPENAI_API_KEY in .env.", provider=self.name, status_code=401)

        target_model = model or self.models[0]
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature,
        }
        if kwargs.get("max_tokens"):
            payload["max_tokens"] = int(kwargs["max_tokens"])
        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
        if response_format:
            payload["response_format"] = response_format

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=timeout)
            should_close = True

        try:
            resp = await client.post(self.endpoint, headers=headers, json=payload, timeout=timeout)
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers, resp.text, default=1.5)
                raise RateLimitedError(
                    f"OpenAI 429: {resp.text[:200]}",
                    provider=self.name,
                    model=target_model,
                    retry_after=retry_after,
                )
            if resp.status_code != 200:
                raise LLMError(f"OpenAI error {resp.status_code}: {resp.text[:100]}", provider=self.name, model=target_model, status_code=resp.status_code)
            
            data = resp.json()
            choice = data["choices"][0]
            choice_msg = choice.get("message", {})
            raw_u = data.get("usage", {})
            return LLMResponse(
                text=choice_msg.get("content") or "",
                tool_calls=choice_msg.get("tool_calls") or [],
                usage={
                    "prompt_tokens": int(raw_u.get("prompt_tokens", 0) or 0),
                    "completion_tokens": int(raw_u.get("completion_tokens", 0) or 0),
                    "total_tokens": int(raw_u.get("total_tokens", 0) or 0),
                    "cached_tokens": extract_cached_tokens(raw_u, self.name),
                },
                provider=self.name,
                model=target_model,
                raw_response=data
            )
        except httpx.TimeoutException:
            raise ProviderTimeoutError(f"OpenAI timeout after {timeout}s", provider=self.name, model=target_model)
        finally:
            if should_close:
                await client.aclose()


# ---------------------------------------------------------------------------
# Anthropic Provider Stub & Integration Guide
# ---------------------------------------------------------------------------

class AnthropicProvider(BaseLLMProvider):
    """
    Anthropic Claude Provider Stub.

    HOW TO ENABLE & CONFIGURE ANTHROPIC:
    1. Set ANTHROPIC_API_KEY in your .env or Render dashboard.
    2. Add 'anthropic' to LLM_PROVIDER_CHAIN (e.g. LLM_PROVIDER_CHAIN="anthropic,gemini,groq").
    3. Anthropic Messages API requires:
       - Header 'x-api-key: <key>'
       - Header 'anthropic-version: 2023-06-01'
       - System prompt passed as top-level 'system' parameter rather than inside 'messages'.
       - Tools defined using Anthropic tool format ({name, description, input_schema}).
    """

    DEFAULT_MODELS = ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022"]

    def __init__(self, api_key: Optional[str] = None, models: Optional[List[str]] = None):
        super().__init__("Anthropic")
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        env_models = os.getenv("ANTHROPIC_MODELS", "")
        if models:
            self.models = models
        elif env_models:
            self.models = [m.strip() for m in env_models.split(",") if m.strip()]
        else:
            self.models = list(self.DEFAULT_MODELS)
        self.endpoint = "https://api.anthropic.com/v1/messages"

    def get_models(self) -> List[str]:
        return self.models

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        temperature: float = 0.2,
        timeout: float = 30.0,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
        client: Optional[httpx.AsyncClient] = None,
        **kwargs
    ) -> LLMResponse:
        if not self.is_configured():
            raise LLMError("Anthropic API key is not configured. Set ANTHROPIC_API_KEY in .env.", provider=self.name, status_code=401)

        target_model = model or self.models[0]
        # Translate OpenAI-format messages into Anthropic Messages API schema (preserving cache blocks)
        system_blocks = []
        claude_messages: List[Dict[str, Any]] = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                txt = str(m.get("content") or "").strip()
                if txt:
                    if len(system_blocks) == 0 and "\n\nRUNTIME SESSION & CONTEXT:" in txt:
                        static_part, dyn_part = txt.split("\n\nRUNTIME SESSION & CONTEXT:", 1)
                        blk_static: Dict[str, Any] = {"type": "text", "text": static_part.strip()}
                        if len(static_part) >= 1024:
                            blk_static["cache_control"] = {"type": "ephemeral"}
                        system_blocks.append(blk_static)
                        system_blocks.append({"type": "text", "text": "RUNTIME SESSION & CONTEXT:" + dyn_part})
                    else:
                        blk: Dict[str, Any] = {"type": "text", "text": txt}
                        if len(system_blocks) == 0 and len(txt) >= 1024:
                            blk["cache_control"] = {"type": "ephemeral"}
                        system_blocks.append(blk)
            elif role == "assistant" and m.get("tool_calls"):
                blocks: List[Dict[str, Any]] = []
                txt = str(m.get("content") or "").strip()
                if txt:
                    blocks.append({"type": "text", "text": txt})
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments", "{}")
                    try:
                        parsed_in = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    except Exception:
                        parsed_in = {}
                    blocks.append({
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"tu_{len(blocks)}"),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_in if isinstance(parsed_in, dict) else {},
                    })
                claude_messages.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                tool_blk = {
                    "type": "tool_result",
                    "tool_use_id": str(m.get("tool_call_id") or ""),
                    "content": str(m.get("content") or ""),
                }
                if claude_messages and claude_messages[-1]["role"] == "user" and isinstance(claude_messages[-1]["content"], list):
                    claude_messages[-1]["content"].append(tool_blk)
                else:
                    claude_messages.append({"role": "user", "content": [tool_blk]})
            else:
                txt = str(m.get("content") or "")
                if claude_messages and claude_messages[-1]["role"] == role and isinstance(claude_messages[-1]["content"], str):
                    claude_messages[-1]["content"] += f"\n{txt}"
                else:
                    claude_messages.append({"role": role, "content": txt})

        payload: Dict[str, Any] = {
            "model": target_model,
            "max_tokens": int(kwargs.get("max_tokens") or 4096),
            "messages": claude_messages,
            "temperature": temperature,
        }
        if system_blocks:
            payload["system"] = system_blocks

        # Transform tools to Anthropic format (pin cache_control on last tool for prompt caching)
        if tools:
            anthropic_tools = []
            for t in tools:
                fn = t.get("function", {})
                anthropic_tools.append({
                    "name": fn.get("name"),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}})
                })
            if anthropic_tools:
                anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
            payload["tools"] = anthropic_tools
            if tool_choice:
                if tool_choice == "required":
                    payload["tool_choice"] = {"type": "any"}
                elif tool_choice == "auto":
                    payload["tool_choice"] = {"type": "auto"}
                elif tool_choice == "none":
                    payload["tool_choice"] = {"type": "none"}
                elif isinstance(tool_choice, dict):
                    fn_nm = (tool_choice.get("function") or {}).get("name") or tool_choice.get("name")
                    if fn_nm:
                        payload["tool_choice"] = {"type": "tool", "name": fn_nm}

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json"
        }

        should_close = False
        if client is None:
            client = httpx.AsyncClient(timeout=timeout)
            should_close = True

        try:
            resp = await client.post(self.endpoint, headers=headers, json=payload, timeout=timeout)
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers, resp.text, default=1.5)
                raise RateLimitedError(
                    f"Anthropic 429: {resp.text[:200]}",
                    provider=self.name,
                    model=target_model,
                    retry_after=retry_after,
                )
            if resp.status_code != 200:
                raise LLMError(f"Anthropic error {resp.status_code}: {resp.text[:100]}", provider=self.name, model=target_model, status_code=resp.status_code)
            
            data = resp.json()
            out_text = ""
            tool_calls = []
            for block in data.get("content", []):
                if block.get("type") == "text":
                    out_text += block.get("text", "")
                elif block.get("type") == "tool_use":
                    tool_calls.append({
                        "id": block.get("id"),
                        "type": "function",
                        "function": {
                            "name": block.get("name"),
                            "arguments": json.dumps(block.get("input", {}))
                        }
                    })

            u_raw = data.get("usage", {})
            p_tok = int(u_raw.get("input_tokens", 0) or 0) + int(u_raw.get("cache_read_input_tokens", 0) or 0)
            c_tok = int(u_raw.get("output_tokens", 0) or 0)
            return LLMResponse(
                text=out_text,
                tool_calls=tool_calls,
                usage={
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "total_tokens": p_tok + c_tok,
                    "cached_tokens": extract_cached_tokens(u_raw, self.name),
                },
                provider=self.name,
                model=target_model,
                raw_response=data
            )
        except httpx.TimeoutException:
            raise ProviderTimeoutError(f"Anthropic timeout after {timeout}s", provider=self.name, model=target_model)
        finally:
            if should_close:
                await client.aclose()


# ---------------------------------------------------------------------------
# FakeLLM Provider (Deterministic Test Harness)
# ---------------------------------------------------------------------------

class FakeLLMProvider(BaseLLMProvider):
    """
    Deterministic scripted LLM Provider for unit and hermetic testing.
    Can script exact tool calls, poisoned dates, malformed JSON, and exceptions.
    """

    def __init__(self):
        super().__init__("FakeLLM")
        self.scripted_queue: List[Union[LLMResponse, Exception]] = []
        self.history: List[Dict[str, Any]] = []

    def get_models(self) -> List[str]:
        return ["fake-model-v1"]

    def queue_response(self, text: Optional[str] = None, tool_calls: Optional[List[Dict[str, Any]]] = None) -> None:
        self.scripted_queue.append(LLMResponse(
            text=text,
            tool_calls=tool_calls or [],
            usage={"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            provider=self.name,
            model="fake-model-v1"
        ))

    def queue_error(self, exc: Exception) -> None:
        self.scripted_queue.append(exc)

    def queue_poisoned_tool_call(self, tool_name: str, arguments: Dict[str, Any]) -> None:
        self.queue_response(
            text="",
            tool_calls=[{
                "id": f"call_fake_{int(time.time() * 1000)}",
                "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(arguments)
                }
            }]
        )

    def clear(self) -> None:
        self.scripted_queue.clear()
        self.history.clear()

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        temperature: float = 0.2,
        timeout: float = 30.0,
        model: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
        client: Optional[httpx.AsyncClient] = None,
        **kwargs
    ) -> LLMResponse:
        self.history.append({
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "model": model,
            "temperature": temperature
        })
        if not self.scripted_queue:
            if response_format and response_format.get("type") == "json_object":
                return LLMResponse(
                    text=json.dumps({
                        "claims_action_done": False,
                        "which_action": None,
                        "claims_external_fact": False,
                        "sourced_by_tool": True,
                        "is_grounded": True,
                        "final_reply": "FakeLLM default scripted response.",
                        "reason": "Default hermetic test response"
                    }),
                    tool_calls=[],
                    provider=self.name,
                    model="fake-model-v1"
                )
            return LLMResponse(
                text="FakeLLM default scripted response.",
                tool_calls=[],
                provider=self.name,
                model="fake-model-v1"
            )
        item = self.scripted_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


# ---------------------------------------------------------------------------
# Global Registry & Resilient Orchestration Engine
# ---------------------------------------------------------------------------

_FAKE_PROVIDER_INSTANCE: Optional[FakeLLMProvider] = None

def get_fake_llm() -> FakeLLMProvider:
    global _FAKE_PROVIDER_INSTANCE
    if _FAKE_PROVIDER_INSTANCE is None:
        _FAKE_PROVIDER_INSTANCE = FakeLLMProvider()
    return _FAKE_PROVIDER_INSTANCE


def reset_fake_llm() -> None:
    global _FAKE_PROVIDER_INSTANCE
    if _FAKE_PROVIDER_INSTANCE is not None:
        _FAKE_PROVIDER_INSTANCE.clear()
        _FAKE_PROVIDER_INSTANCE = None


def get_available_providers() -> List[BaseLLMProvider]:
    """
    Build ordered provider chain based on environment configuration.
    Prioritizes Gemini -> GeminiBackup -> Groq -> GroqBackup by default, or follows LLM_PROVIDER_CHAIN.
    """
    if os.getenv("USE_FAKE_LLM", "0") in ("1", "true"):
        return [get_fake_llm()]

    chain_env = os.getenv("LLM_PROVIDER_CHAIN", "").strip().lower()
    gemini_primary_key = (os.getenv("TEST_LLM_KEY") or os.getenv("GEMINI_API_KEY", "")).strip()
    gemini_backup_key = os.getenv("GEMINI_API_KEY_BACKUP", "").strip()
    groq_primary_key = (os.getenv("TEST_LLM_KEY") or os.getenv("GROQ_API_KEY", "")).strip()
    groq_backup_key = os.getenv("GROQ_API_KEY_BACKUP", "").strip()

    default_order = ["gemini"]
    if gemini_backup_key and gemini_backup_key != gemini_primary_key:
        default_order.append("gemini_backup")
    default_order.append("groq")
    if groq_backup_key and groq_backup_key != groq_primary_key:
        default_order.append("groq_backup")

    configured_order = [p.strip() for p in chain_env.split(",") if p.strip()] if chain_env else default_order

    gemini_backup_obj = GeminiProvider(api_key=gemini_backup_key, name="GeminiBackup") if gemini_backup_key else None
    groq_backup_obj = GroqProvider(api_key=groq_backup_key, name="GroqBackup") if groq_backup_key else None

    provider_map: Dict[str, BaseLLMProvider] = {
        "gemini": GeminiProvider(),
        "gemini_backup": gemini_backup_obj,
        "groq": GroqProvider(),
        "groq_backup": groq_backup_obj,
        "openai": OpenAIProvider(),
        "anthropic": AnthropicProvider(),
        "fake": get_fake_llm()
    }

    providers = []
    for p_name in configured_order:
        p_obj = provider_map.get(p_name)
        if p_obj and (p_obj.name == "FakeLLM" or getattr(p_obj, "is_configured", lambda: True)()):
            providers.append(p_obj)

    # Always ensure at least Groq or Gemini if keys are present
    if not providers:
        gemini = GeminiProvider()
        if gemini.is_configured():
            providers.append(gemini)
        groq = GroqProvider()
        if groq.is_configured():
            providers.append(groq)

    return providers


def select_models_for_tier(prov: BaseLLMProvider, tier: str = "primary", explicit_model: Optional[str] = None) -> List[str]:
    """Select ordered candidate models for any configured provider according to routing tier ('primary'|'fast'|'nano')."""
    if explicit_model and explicit_model in prov.get_models():
        return [explicit_model]
    candidate_models = list(prov.get_models())
    tier_low = (tier or "primary").strip().lower()
    if tier_low in ("fast", "nano") and len(candidate_models) > 1:
        if isinstance(prov, GeminiProvider):
            fast_first = [m for m in candidate_models if "lite" in m.lower()]
            mid = [m for m in candidate_models if "flash" in m.lower() and "preview" not in m.lower() and m not in fast_first]
            prev = [m for m in candidate_models if "preview" in m.lower() and m not in fast_first and m not in mid]
            rest = [m for m in candidate_models if m not in fast_first and m not in mid and m not in prev]
            candidate_models = fast_first + mid + prev + rest
        elif isinstance(prov, GroqProvider):
            fast_first = [m for m in candidate_models if "20b" in m.lower() or "8b" in m.lower()]
            rest = [m for m in candidate_models if m not in fast_first]
            candidate_models = fast_first + rest
        elif isinstance(prov, OpenAIProvider):
            fast_first = [m for m in candidate_models if "nano" in m.lower() or "mini" in m.lower()]
            rest = [m for m in candidate_models if m not in fast_first]
            candidate_models = fast_first + rest
        elif isinstance(prov, AnthropicProvider):
            fast_first = [m for m in candidate_models if "haiku" in m.lower()]
            rest = [m for m in candidate_models if m not in fast_first]
            candidate_models = fast_first + rest
    return candidate_models


async def chat(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
    temperature: float = 0.2,
    timeout: float = 30.0,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    response_format: Optional[Dict[str, Any]] = None,
    max_retries_per_provider: int = 1,
    client: Optional[httpx.AsyncClient] = None,
    require_tool_on_fallback: bool = False,
    tier: str = "primary",
    **kwargs
) -> LLMResponse:
    """
    ONE centralized entry point for all LLM calls.
    
    Implements:
    1. Provider & model chain resolution from config.
    2. Retry same provider once with exponential backoff + jitter on 429/5xx/timeout.
    3. Seamless failover to fallback providers when retries fail.
    4. Structured tracking of fallback_used, fallback_reason, latency, and tokens.
    5. Automatic tool_choice='required' retry if fallback model drops tool call when required.
    """
    all_providers = get_available_providers()
    if not all_providers:
        raise LLMError("No LLM provider is configured. Please set GEMINI_API_KEY or GROQ_API_KEY in .env.", status_code=503)

    if provider:
        matched = [p for p in all_providers if p.name.lower() == provider.lower()]
        others = [p for p in all_providers if p.name.lower() != provider.lower()]
        all_providers = matched + others if matched else all_providers

    last_error: Optional[Exception] = None
    fallback_used = False
    fallback_reasons: List[str] = []
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_tokens = 0
    total_cached_tokens = 0
    stage_name = str(kwargs.pop("stage", "main") or "main")
    turn_deadline_sec = float(kwargs.pop("turn_deadline_sec", None) or os.getenv("LLM_TURN_DEADLINE_SECONDS", "45.0"))
    deadline_monotonic = time.monotonic() + max(1.0, turn_deadline_sec)

    should_close_client = False
    if client is None:
        client = httpx.AsyncClient(timeout=timeout)
        should_close_client = True

    try:
        primary_provider_name = all_providers[0].name

        for p_idx, prov in enumerate(all_providers):
            if time.monotonic() >= deadline_monotonic:
                fallback_reasons.append("turn deadline exceeded before provider attempt")
                last_error = ProviderTimeoutError("Cumulative LLM turn deadline exceeded", provider=prov.name)
                break

            cred_key = _credential_cooldown_key(prov)
            # Check per-credential circuit breaker state (CLOSED -> OPEN -> HALF_OPEN single-probe)
            cooldown_until = _PROVIDER_COOLDOWNS.get(cred_key, 0)
            if cooldown_until > time.time() and len(all_providers) > 1:
                logger.info(f"{prov.name} is in quota cooldown ({int(cooldown_until - time.time())}s left). Skipping to next provider.")
                fallback_used = True
                fallback_reasons.append(f"{prov.name} quota cooldown")
                continue

            prov_allowed, prov_cb_state = _CIRCUIT_BREAKER.allow_request(cred_key)
            if not prov_allowed and len(all_providers) > 1:
                logger.info(f"{prov.name} circuit is {prov_cb_state}. Failing over cleanly to next provider.")
                fallback_used = True
                fallback_reasons.append(f"{prov.name} circuit {prov_cb_state}")
                continue

            # Staging Mode provider failover simulation
            staging_mode = os.getenv("STAGING_MODE", "").strip() == "1"
            force_fail = os.getenv("FORCE_PROVIDER_FAIL", "").strip().lower()
            if staging_mode and force_fail and (force_fail in prov.name.lower() or force_fail == "all"):
                logger.warning(f"FORCE_PROVIDER_FAIL active: Simulating failure for {prov.name}")
                fallback_reasons.append(f"FORCE_PROVIDER_FAIL: {prov.name} simulated failure")
                last_error = RateLimitedError(f"Simulated failure for {prov.name}", provider=prov.name)
                continue

            candidate_models = select_models_for_tier(prov, tier=tier, explicit_model=model)
            is_fallback_provider = (p_idx > 0)
            if is_fallback_provider:
                fallback_used = True

            skip_current_provider = False
            quota_exhausted_models = 0
            for m_candidate in candidate_models:
                if skip_current_provider:
                    break
                rem_budget = deadline_monotonic - time.monotonic()
                if rem_budget <= 0.2:
                    fallback_reasons.append(f"turn deadline exceeded before {prov.name} {m_candidate}")
                    last_error = ProviderTimeoutError("Cumulative LLM turn deadline exceeded", provider=prov.name, model=m_candidate)
                    skip_current_provider = True
                    break

                model_cb_key = f"{cred_key}:{m_candidate}"
                m_cooldown_until = _MODEL_COOLDOWNS.get((cred_key, m_candidate), 0)
                if m_cooldown_until > time.time() and (len(candidate_models) > 1 or len(all_providers) > 1):
                    quota_exhausted_models += 1
                    fallback_used = True
                    fallback_reasons.append(f"{prov.name} {m_candidate} model quota cooldown")
                    continue
                m_allowed, m_cb_state = _CIRCUIT_BREAKER.allow_request(model_cb_key)
                if not m_allowed and (len(candidate_models) > 1 or len(all_providers) > 1):
                    fallback_used = True
                    fallback_reasons.append(f"{prov.name} {m_candidate} circuit {m_cb_state}")
                    continue

                # Per-provider retry attempt with cumulative deadline cap
                for attempt in range(max_retries_per_provider + 1):
                    rem_attempt_budget = deadline_monotonic - time.monotonic()
                    if rem_attempt_budget <= 0.2:
                        last_error = ProviderTimeoutError("Cumulative LLM turn deadline exceeded", provider=prov.name, model=m_candidate)
                        break
                    call_timeout = min(float(timeout), max(1.0, rem_attempt_budget))
                    try:
                        logger.info(f"LLM call -> Provider={prov.name}, Model={m_candidate}, Attempt={attempt + 1}")
                        resp = await prov.chat(
                            messages=messages,
                            tools=tools,
                            tool_choice=tool_choice,
                            temperature=temperature,
                            timeout=call_timeout,
                            model=m_candidate,
                            response_format=response_format,
                            client=client,
                            **kwargs
                        )

                        # Reject empty non-tool completions (even on final candidate) so fallbacks run and failures never return silent empty text
                        if not resp.tool_calls and not (resp.text or "").strip() and "fake" not in prov.name.lower():
                            raise LLMError(
                                f"{prov.name} {m_candidate} returned empty completion with no tool_calls",
                                provider=prov.name,
                                model=m_candidate,
                                status_code=502,
                            )

                        # Enforce tool requirement if verifier says one was required and model returned no tools
                        if require_tool_on_fallback and tools and not resp.tool_calls and tool_choice != "none":
                            logger.info(f"{prov.name} returned no tool call when required. Retrying once with tool_choice='required'...")
                            try:
                                resp = await prov.chat(
                                    messages=messages,
                                    tools=tools,
                                    tool_choice="required",
                                    temperature=temperature,
                                    timeout=timeout,
                                    model=m_candidate,
                                    response_format=response_format,
                                    client=client,
                                    **kwargs
                                )
                            except Exception as forced_err:
                                logger.warning(f"Forced tool call retry failed: {forced_err}")

                        # Successful completion -> close both credential & model circuit breakers cleanly
                        _CIRCUIT_BREAKER.record_success(cred_key)
                        _CIRCUIT_BREAKER.record_success(model_cb_key)
                        resp.fallback_used = fallback_used
                        if fallback_used and fallback_reasons:
                            resp.fallback_reason = " | ".join(fallback_reasons)

                        # Accumulate token metrics & report to active turn stage tracker
                        u = resp.usage
                        resp.usage = {
                            "prompt_tokens": total_prompt_tokens + int(u.get("prompt_tokens", 0) or 0),
                            "completion_tokens": total_completion_tokens + int(u.get("completion_tokens", 0) or 0),
                            "total_tokens": total_tokens + int(u.get("total_tokens", 0) or 0),
                            "cached_tokens": total_cached_tokens + int(u.get("cached_tokens", 0) or 0),
                        }
                        tracker = get_active_token_tracker()
                        if tracker is not None:
                            tracker.record_llm_usage(
                                stage_name,
                                u,
                                provider=resp.provider,
                                model=resp.model,
                            )
                        return resp

                    except (RateLimitedError, ProviderTimeoutError, LLMError) as err:
                        last_error = err
                        err_reason = f"{prov.name} {m_candidate} (Attempt {attempt+1}): {str(err)}"
                        logger.warning(err_reason)
                        fallback_reasons.append(err_reason)

                        status_code = getattr(err, "status_code", None)
                        err_str = str(err).lower()

                        # Instant fast-failover on invalid API key (401) scoped strictly to this credential
                        if status_code == 401 or "invalid_api_key" in err_str:
                            logger.warning(f"{prov.name} API key invalid (401): fast-failing credential immediately.")
                            _PROVIDER_COOLDOWNS[cred_key] = time.time() + 3600.0
                            _CIRCUIT_BREAKER.record_failure(cred_key, cooldown_seconds=3600.0, immediate_open=True)
                            _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=3600.0, immediate_open=True)
                            skip_current_provider = True
                            break

                        # Fast-failover on 5xx server errors:
                        # - 503 (high demand) opens model circuit briefly and moves to next model.
                        # - 500/502/504 opens provider circuit briefly and immediately fails over to next provider.
                        if status_code and status_code == 503:
                            logger.warning(f"{prov.name} model {m_candidate} returned 503: cooling candidate 45s and trying next model.")
                            _MODEL_COOLDOWNS[(cred_key, m_candidate)] = time.time() + 45.0
                            _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=45.0, immediate_open=True)
                            break
                        if status_code and status_code in (500, 502, 504):
                            logger.warning(f"{prov.name} server error {status_code}: fast-failing provider immediately to next provider.")
                            _CIRCUIT_BREAKER.record_failure(cred_key, cooldown_seconds=30.0, immediate_open=True)
                            _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=30.0, immediate_open=True)
                            skip_current_provider = True
                            break

                        # Per-model / per-credential 429 & Groq TPM/RPM/quota classification
                        parsed_retry = float(getattr(err, "retry_after", 0.0) or _parse_retry_after(body_text=err_str, default=0.0))
                        is_429 = (status_code == 429 or isinstance(err, RateLimitedError))
                        is_tpm_or_rpm = is_429 and any(
                            r in err_str for r in ("perminute", "per_minute", "rpm", "tpm", "tokens per minute", "requests per minute")
                        )
                        is_quota_msg = is_429 and any(
                            q in err_str for q in (
                                "insufficient_quota", "check your plan and billing details",
                                "exceeded your current quota", "tokens per day", "tpd", "rate_limit_exceeded"
                            )
                        )
                        if is_tpm_or_rpm or is_quota_msg:
                            is_daily_or_billing = any(
                                d in err_str for d in ("perday", "per_day", "requests per day", "tokens per day", "tpd", "limit: 0", "insufficient_quota", "billing")
                            )
                            if is_tpm_or_rpm or (0 < parsed_retry <= 90.0 and not is_daily_or_billing):
                                cool_secs = min(max(parsed_retry, 15.0), 65.0)
                                logger.warning(f"{prov.name} model {m_candidate} transient RPM/TPM 429: opening model circuit for {cool_secs:.0f}s.")
                                _MODEL_COOLDOWNS[(cred_key, m_candidate)] = time.time() + cool_secs
                                _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=cool_secs, immediate_open=True)
                            else:
                                cool_model_secs = 1800.0 if ("exceeded your current quota" in err_str or "limit: 0" in err_str) else 300.0
                                logger.warning(f"{prov.name} model {m_candidate} daily/billing quota exhausted (429): cooling {cool_model_secs:.0f}s.")
                                _MODEL_COOLDOWNS[(cred_key, m_candidate)] = time.time() + cool_model_secs
                                _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=cool_model_secs, immediate_open=True)
                                quota_exhausted_models += 1
                                if quota_exhausted_models >= len(candidate_models):
                                    _prov_cool_secs = 1800.0 if ("exceeded your current quota" in err_str or "limit: 0" in err_str or "per day" in err_str) else 180.0
                                    _PROVIDER_COOLDOWNS[cred_key] = time.time() + _prov_cool_secs
                                    _CIRCUIT_BREAKER.record_failure(cred_key, cooldown_seconds=_prov_cool_secs, immediate_open=True)
                            break

                        if status_code and status_code in (400, 404, 413):
                            logger.warning(f"{prov.name} model {m_candidate} returned {status_code}. Fast-skipping to next candidate model.")
                            _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=20.0, immediate_open=False)
                            break

                        # On timeout when fallback models/providers exist, cool stalled model down and fail over immediately
                        if isinstance(err, ProviderTimeoutError) and (len(candidate_models) > 1 or len(all_providers) > 1):
                            logger.warning(f"{prov.name} model {m_candidate} timed out: cooling down 180s and failing over to next candidate.")
                            _MODEL_COOLDOWNS[(cred_key, m_candidate)] = time.time() + 180.0
                            _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=180.0, immediate_open=True)
                            break

                        _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=max(10.0, parsed_retry), immediate_open=False)

                        # If rate limited / transient timeout, apply deadline-bounded backoff and retry same provider once
                        if attempt < max_retries_per_provider and isinstance(err, (RateLimitedError, ProviderTimeoutError)):
                            retry_sec = getattr(err, "retry_after", 1.0)
                            jitter = random.uniform(0.1, 0.5)
                            sleep_dur = min(max(retry_sec, 0.2) + jitter, 2.5, max(0.0, deadline_monotonic - time.monotonic() - 1.0))
                            if sleep_dur > 0.05:
                                logger.info(f"Backing off for {sleep_dur:.2f}s before retry...")
                                await asyncio.sleep(sleep_dur)
                            continue
                        else:
                            break  # Fall back to next model / provider

                    except Exception as unk_err:
                        _CIRCUIT_BREAKER.record_failure(model_cb_key, cooldown_seconds=15.0, immediate_open=False)
                        last_error = unk_err
                        err_reason = f"{prov.name} {m_candidate} unexpected error: {repr(unk_err)}"
                        logger.error(err_reason)
                        fallback_reasons.append(err_reason)
                        break

        # If every candidate provider and model failed
        logger.error(f"All LLM candidates exhausted. Last error: {last_error}")
        joined_reasons = " | ".join(fallback_reasons)
        if isinstance(last_error, (RateLimitedError, ProviderTimeoutError, LLMError)):
            try:
                last_error.fallback_reason = joined_reasons
            except Exception:
                pass
            raise last_error
        raise LLMError(f"All LLM candidate providers failed. Reasons: {joined_reasons}", status_code=503)

    finally:
        if should_close_client:
            await client.aclose()


def chat_sync(*args, **kwargs) -> LLMResponse:
    """Synchronous helper wrapper for chat()."""
    return asyncio.run(chat(*args, **kwargs))
