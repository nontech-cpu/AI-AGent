"""
Global Error Shield & Request-ID Middleware (`middleware/error_handler.py`).
Ensures zero raw tracebacks, SQL errors, file paths, or secrets ever leak to clients,
while logging redacted diagnostics tied to an opaque `X-Request-ID`.
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Dict, List

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from core.logging_utils import sanitize_log_text
from core.security import is_production_env

_LOGGER = logging.getLogger("peculiar_main")
_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,48}$")

_SENSITIVE_DETAIL_MARKERS = (
    "traceback",
    "sqlalchemy",
    "psycopg",
    "sqlite3",
    "file \"",
    "line ",
    "key=",
    "token",
    "password",
    "select ",
    "insert ",
    "update ",
    "delete ",
)


def resolve_request_id(request: Request) -> str:
    existing = getattr(getattr(request, "state", None), "request_id", None)
    if existing:
        return str(existing)
    hdr = (request.headers.get("X-Request-ID") or "").strip()
    if hdr and _SAFE_REQ_ID_RE.fullmatch(hdr):
        rid = hdr
    else:
        rid = uuid.uuid4().hex[:16]
    try:
        request.state.request_id = rid
    except Exception:
        pass
    return rid


def _is_safe_http_detail(detail: Any, status_code: int) -> bool:
    if status_code < 500:
        return True
    if not isinstance(detail, str):
        return False
    low = detail.lower()
    return not any(marker in low for marker in _SENSITIVE_DETAIL_MARKERS)


def register_error_handlers(app: FastAPI) -> None:
    """Installs Request-ID propagation and global opaque exception handlers on `app`."""

    @app.middleware("http")
    async def _request_id_middleware(request: Request, call_next):
        req_id = resolve_request_id(request)
        response = await call_next(request)
        response.headers.setdefault("X-Request-ID", req_id)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
        req_id = resolve_request_id(request)
        detail = exc.detail
        if exc.status_code >= 500 and (is_production_env() or not _is_safe_http_detail(detail, exc.status_code)):
            _LOGGER.error(
                "[%s] HTTP %s on %s %s: %s",
                req_id,
                exc.status_code,
                request.method,
                request.url.path,
                sanitize_log_text(detail),
            )
            detail = "Service temporarily unavailable. Please try again later."
        elif isinstance(detail, str):
            detail = sanitize_log_text(detail)
        headers = dict(getattr(exc, "headers", None) or {})
        headers.setdefault("X-Request-ID", req_id)
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": detail, "request_id": req_id},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(request: Request, exc: RequestValidationError):
        req_id = resolve_request_id(request)
        cleaned_errors: List[Dict[str, Any]] = []
        for err in exc.errors()[:10]:
            cleaned_errors.append(
                {
                    "loc": [str(part) for part in err.get("loc", ())],
                    "msg": str(err.get("msg", "Invalid value")),
                    "type": str(err.get("type", "value_error")),
                }
            )
        return JSONResponse(
            status_code=422,
            content={
                "detail": cleaned_errors,
                "message": "Invalid request payload.",
                "request_id": req_id,
            },
            headers={"X-Request-ID": req_id},
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception):
        req_id = resolve_request_id(request)
        _LOGGER.error(
            "[%s] Unhandled exception on %s %s: %s: %s",
            req_id,
            request.method,
            request.url.path,
            type(exc).__name__,
            sanitize_log_text(repr(exc)),
        )
        return JSONResponse(
            status_code=500,
            content={
                "detail": "An unexpected internal error occurred. Please try again later.",
                "request_id": req_id,
            },
            headers={"X-Request-ID": req_id},
        )
