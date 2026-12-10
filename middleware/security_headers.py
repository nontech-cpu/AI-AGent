"""
Security Headers, Strict Admin CSP, CORS Allowlists & Streaming Pre-Read Body Cap
(`middleware/security_headers.py`).
- Enforces HTTP security headers across all responses (`X-Content-Type-Options`,
  `X-Frame-Options: DENY`, `Strict-Transport-Security`, `Cache-Control: no-store` on auth/admin).
- Attaches a strict Content-Security-Policy on `/admin` UI routes.
- Streams request bodies with strict `MAX_JSON_BODY_BYTES` ceiling returning HTTP `413`
  before buffering oversized non-multipart payloads into RAM (defeating chunked-encoding floods).
"""
from __future__ import annotations

import json
import os
from typing import Callable, List

from fastapi import Request
from fastapi.responses import JSONResponse

ALLOWED_CORS_METHODS: List[str] = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
ALLOWED_CORS_HEADERS: List[str] = [
    "Authorization",
    "Content-Type",
    "Accept",
    "Origin",
    "X-Requested-With",
    "X-Chat-Id",
    "X-Session-Token",
    "X-Device-Id",
    "X-CSRF-Token",
    "X-Admin-Bootstrap-Token",
    "X-Admin-2FA-Code",
    "X-Privacy-Challenge",
    "X-Challenge-Token",
    "X-Telegram-Bot-Api-Secret-Token",
    "X-Hub-Signature-256",
]

ADMIN_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: https:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_AUTH_NO_STORE_PREFIXES = (
    "/api/v1/admin",
    "/api/v1/security",
    "/api/v1/auth",
    "/web/verification",
    "/auth/",
    "/google/",
)


def max_json_body_bytes() -> int:
    try:
        return max(16 * 1024, int(os.getenv("MAX_JSON_BODY_BYTES", str(1024 * 1024)).strip()))
    except Exception:
        return 1024 * 1024


class _BodyTooLargeError(Exception):
    pass


class StreamingBodyLimitMiddleware:
    """
    Pure ASGI streaming body size guard.
    Rejects oversized non-multipart requests with HTTP `413` before buffering them into RAM,
    checking both `Content-Length` header and live streamed chunks (handles chunked encoding).
    """

    def __init__(self, app, max_bytes: int | None = None):
        self.app = app
        self._explicit_max = max_bytes

    def _limit(self) -> int:
        return self._explicit_max if self._explicit_max is not None else max_json_body_bytes()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = (scope.get("method") or "GET").upper()
        if method in {"GET", "HEAD", "OPTIONS", "DELETE"}:
            await self.app(scope, receive, send)
            return

        headers_map = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in (scope.get("headers") or [])}
        ctype = (headers_map.get("content-type") or "").lower()
        # Multipart uploads have dedicated byte-streaming guards in security/upload_guard.py
        if "multipart/form-data" in ctype:
            await self.app(scope, receive, send)
            return

        limit = self._limit()
        raw_cl = headers_map.get("content-length")
        if raw_cl is not None:
            try:
                if int(raw_cl) > limit:
                    resp = JSONResponse(
                        {"detail": f"Request payload too large (max {limit} bytes)."},
                        status_code=413,
                    )
                    await resp(scope, receive, send)
                    return
            except ValueError:
                pass

        received_total = 0

        async def limited_receive():
            nonlocal received_total
            msg = await receive()
            if msg.get("type") == "http.request":
                chunk = msg.get("body") or b""
                received_total += len(chunk)
                if received_total > limit:
                    raise _BodyTooLargeError()
            return msg

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLargeError:
            resp = JSONResponse(
                {"detail": f"Request payload exceeded streaming limit ({limit} bytes)."},
                status_code=413,
            )
            await resp(scope, receive, send)


async def apply_security_headers_middleware(request: Request, call_next: Callable):
    """Unified security-headers middleware preserving strict CSP on `/admin` and no-store on auth routes."""
    response = await call_next(request)
    path = request.url.path or ""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), geolocation=(), payment=(), usb=(), microphone=(self)"
    if (
        request.headers.get("x-forwarded-proto", "").lower() == "https"
        or request.url.scheme == "https"
    ):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if path == "/admin" or path.startswith("/admin/"):
        response.headers["Content-Security-Policy"] = ADMIN_CSP_HEADER
        response.headers["Cache-Control"] = "no-store"
    elif any(path.startswith(p) for p in _AUTH_NO_STORE_PREFIXES):
        response.headers["Cache-Control"] = "no-store"
    return response


def register_security_middleware(app) -> None:
    """Attaches security headers and streaming body-cap ASGI middleware to FastAPI."""
    app.middleware("http")(apply_security_headers_middleware)
    app.add_middleware(StreamingBodyLimitMiddleware)
