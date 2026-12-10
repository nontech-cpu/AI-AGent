"""
Pure-Python RFC 6238 TOTP Two-Factor Authentication (`security/two_factor.py`).
Zero external C or heavy QR dependencies — uses stdlib `hmac`, `hashlib`, `struct`, `base64`, `secrets`.
Secrets are encrypted at rest via `security.crypto` (`AES-256-GCM`) and backup recovery codes
are stored solely as PBKDF2/SHA-256 hashes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from typing import List, Optional, Tuple
from urllib.parse import quote

from security.crypto import decrypt_fact_value, encrypt_fact_value

TOTP_PERIOD_SECONDS = 30
TOTP_DIGITS = 6


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Generates a random 160-bit Base32 TOTP secret (unpadded)."""
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def encrypt_totp_secret(secret_b32: str) -> str:
    return encrypt_fact_value(secret_b32.strip().upper())


def decrypt_totp_secret(stored: str) -> str:
    return decrypt_fact_value(stored).strip().upper()


def _normalize_b32(secret_b32: str) -> bytes:
    cleaned = "".join(ch for ch in (secret_b32 or "").strip().upper() if ch.isalnum())
    pad_len = (-len(cleaned)) % 8
    return base64.b32decode(cleaned + ("=" * pad_len), casefold=True)


def compute_totp_code(secret_b32: str, for_time: Optional[float] = None, step_offset: int = 0) -> str:
    """Computes the RFC 6238 6-digit TOTP code for the given Unix timestamp + time-step offset."""
    key = _normalize_b32(secret_b32)
    ts = time.time() if for_time is None else float(for_time)
    counter = int(ts // TOTP_PERIOD_SECONDS) + int(step_offset)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % (10 ** TOTP_DIGITS):0{TOTP_DIGITS}d}"


def verify_totp_code(
    secret_b32: str,
    code: str,
    *,
    for_time: Optional[float] = None,
    valid_window: int = 1,
) -> bool:
    """Verifies a 6-digit TOTP code across `[-valid_window, +valid_window]` 30s steps."""
    cleaned = (code or "").strip().replace(" ", "")
    if len(cleaned) != TOTP_DIGITS or not cleaned.isdigit():
        return False
    for offset in range(-abs(valid_window), abs(valid_window) + 1):
        expected = compute_totp_code(secret_b32, for_time=for_time, step_offset=offset)
        if hmac.compare_digest(cleaned, expected):
            return True
    return False


def build_provisioning_uri(secret_b32: str, account_name: str, issuer: str = "SapticAI Admin") -> str:
    """Builds an RFC-compatible `otpauth://totp/...` URI for Authenticator apps / QR rendering."""
    label = quote(f"{issuer}:{account_name}")
    iss = quote(issuer)
    return (
        f"otpauth://totp/{label}?secret={secret_b32.strip().upper()}"
        f"&issuer={iss}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD_SECONDS}"
    )


def _hash_backup_code(code: str, salt: str) -> str:
    norm = "".join(ch for ch in (code or "").strip().upper() if ch.isalnum())
    dk = hashlib.pbkdf2_hmac("sha256", norm.encode("utf-8"), salt.encode("utf-8"), 60_000)
    return f"{salt}${dk.hex()}"


def generate_recovery_backup_codes(count: int = 8) -> Tuple[List[str], str]:
    """
    Generates `count` single-use backup codes (format `XXXX-XXXX`)
    and returns `(plaintext_codes, json_hashed_list)`.
    """
    plain: List[str] = []
    hashed: List[str] = []
    for _ in range(max(1, count)):
        raw = secrets.token_hex(4).upper()
        formatted = f"{raw[:4]}-{raw[4:]}"
        salt = secrets.token_hex(8)
        plain.append(formatted)
        hashed.append(_hash_backup_code(formatted, salt))
    return plain, json.dumps(hashed)


def consume_recovery_backup_code(code: str, stored_hashes_json: str) -> Tuple[bool, str]:
    """
    Verifies and consumes a single-use backup recovery code.
    Returns `(matched, updated_hashes_json)`.
    """
    norm = "".join(ch for ch in (code or "").strip().upper() if ch.isalnum())
    if not norm or not stored_hashes_json:
        return False, stored_hashes_json or "[]"
    try:
        entries = json.loads(stored_hashes_json)
        if not isinstance(entries, list):
            return False, "[]"
    except Exception:
        return False, "[]"

    matched_idx: Optional[int] = None
    for idx, entry in enumerate(entries):
        if not isinstance(entry, str) or "$" not in entry:
            continue
        salt, expected_hex = entry.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", norm.encode("utf-8"), salt.encode("utf-8"), 60_000).hex()
        if hmac.compare_digest(dk, expected_hex):
            matched_idx = idx
            break

    if matched_idx is None:
        return False, stored_hashes_json

    remaining = [item for i, item in enumerate(entries) if i != matched_idx]
    return True, json.dumps(remaining)
