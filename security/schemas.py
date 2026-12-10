"""
Strict Pydantic v2 request validation schemas (`security/schemas.py`).
All models inherit `StrictModel` (`extra="forbid"`, whitespace stripping, strict field bounds)
so unexpected mass-assignment or oversized payloads fail fast with HTTP 422.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    """Base schema rejecting unknown keys (`extra='forbid'`) and trimming strings."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class WebVerifyStartReq(StrictModel):
    phone: str = Field(..., min_length=4, max_length=32)
    device_id: Optional[str] = Field(None, max_length=128)


class WebVerifyCheckReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    otp: str = Field(..., min_length=6, max_length=12)
    device_id: Optional[str] = Field(None, max_length=128)


class WebEmailLinkStartReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    email: str = Field(..., min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        low = v.strip().lower()
        if not _EMAIL_RE.fullmatch(low):
            raise ValueError("Enter a valid email address.")
        return low


class WebEmailLinkStatusReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    email: Optional[str] = Field(None, max_length=254)


class WebSessionActionReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)


class WebGoogleStartReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    device_id: Optional[str] = Field(None, max_length=128)
    return_url: Optional[str] = Field(None, max_length=1024)
    force: bool = False
    change_account: bool = False
    reconnect: bool = False


class WebGoogleStatusReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    device_id: Optional[str] = Field(None, max_length=128)


class WebIntegrationSaveReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    service: str = Field(..., min_length=2, max_length=32)
    api_key: str = Field(..., min_length=4, max_length=512)
    config: Optional[Dict[str, Any]] = Field(default_factory=dict)


class WebIntegrationDisconnectReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    service: str = Field(..., min_length=2, max_length=32)


class WebOAuthStartReq(StrictModel):
    verification_id: str = Field(..., min_length=4, max_length=128)
    return_url: Optional[str] = Field(None, max_length=1024)


class WebNotificationAckReq(StrictModel):
    verification_id: Optional[str] = Field(None, max_length=128)
    ids: List[int] = Field(default_factory=list, max_length=200)


class WebChatReq(StrictModel):
    message: str = Field(..., min_length=1, max_length=4000)
    history: List[Dict[str, str]] = Field(default_factory=list, max_length=20)
