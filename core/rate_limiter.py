"""
PeculiarAI - Webhook Rate Limiter & Token/Replay Expiry Guard
Thread-safe sliding window rate limiter and update freshness validator for external webhooks.
"""

import time
import threading
from typing import List, Tuple, Optional
from fastapi import Request, HTTPException
from core.cache import BoundedTTLCache
from security.rate_limiter import PersistentRateLimiter, get_trusted_client_ip


class WebhookRateLimiter(PersistentRateLimiter):
    """
    Thread-safe rate limiter backed by PostgreSQL/SQLite persistence + L1 memory cache.
    Maintains full API compatibility with legacy callers while surviving restarts.
    """

    def __init__(self, max_requests: int = 60, window_seconds: int = 60, namespace: str = "webhook"):
        super().__init__(max_requests=max_requests, window_seconds=window_seconds, namespace=namespace)

    def check_request(self, request: Request, key_override: Optional[str] = None):
        """Enforces rate limiting using right-to-left trusted proxy IP extraction."""
        client_ip = key_override or get_trusted_client_ip(request)
        allowed, retry_after = self.is_allowed(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Maximum {self.max_requests} requests per {self.window_seconds}s.",
                headers={"Retry-After": str(retry_after)}
            )


# Default singleton instance: 60 requests per 60s
webhook_limiter = WebhookRateLimiter(max_requests=60, window_seconds=60, namespace="webhook_global")


def validate_webhook_freshness(update_dict: dict, max_age_seconds: int = 300) -> bool:
    """
    Validates that a Telegram update was created recently and is not a replayed/stale packet.
    Telegram update message timestamps are unix epoch seconds.
    """
    if not isinstance(update_dict, dict):
        return True

    msg = update_dict.get("message") or update_dict.get("edited_message") or update_dict.get("callback_query", {}).get("message")
    if not isinstance(msg, dict):
        return True

    msg_date = msg.get("date")
    if msg_date is None or not isinstance(msg_date, (int, float)):
        return True

    now = time.time()
    # If the message timestamp is older than max_age_seconds, it is expired/stale
    if (now - msg_date) > max_age_seconds:
        return False

    return True
