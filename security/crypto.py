"""
Unified AES-256-GCM cryptography wrapper (`security/crypto.py`).
Delegates core cipher operations to `crypto.py` (`aes256gcm$`) and replaces
db.py's static seed fallback with production fail-closed key resolution.
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.security import is_production_env
from crypto import (  # noqa: F401
    AES256GCMCipher,
    PREFIX,
    decrypt_aes256_gcm,
    decrypt_any,
    encrypt_aes256_gcm,
    generate_aes256_key,
    get_aes256_key,
    is_encrypted,
    reset_default_cipher,
)

ENC_LEGACY_GCM_PREFIX = "ENC_AES256_GCM:"
_DEV_FACT_EPHEMERAL_KEY: Optional[bytes] = None


def get_fact_encryption_key() -> bytes:
    """
    Resolves the 32-byte key used for `user_facts`, `user_mcp_servers.auth_token`,
    and `web_verifications.otp_delivery`. Fails closed in production if no secret is set.
    """
    raw_enc = (os.getenv("ENCRYPTION_SECRET_KEY") or "").strip()
    if raw_enc:
        return hashlib.sha256(raw_enc.encode("utf-8")).digest()

    try:
        return get_aes256_key()
    except RuntimeError:
        pass

    app_env = os.getenv("ENVIRONMENT", os.getenv("APP_ENV", "")).lower()
    if app_env in {"production", "prod"} or is_production_env():
        raise RuntimeError(
            "CRITICAL SECURITY ERROR: 'AES_SECRET_KEY' or 'ENCRYPTION_SECRET_KEY' "
            "must be configured in production."
        )

    global _DEV_FACT_EPHEMERAL_KEY
    if _DEV_FACT_EPHEMERAL_KEY is None:
        if os.getenv("TESTING", "").strip() == "1":
            seed = os.getenv("PYTEST_CURRENT_TEST_SEED", "sapticai-local-test-only-ephemeral-seed")
            _DEV_FACT_EPHEMERAL_KEY = hashlib.sha256(seed.encode("utf-8")).digest()
        else:
            _DEV_FACT_EPHEMERAL_KEY = secrets.token_bytes(32)
    return _DEV_FACT_EPHEMERAL_KEY


def encrypt_fact_value(plaintext: str) -> str:
    """Encrypts sensitive DB text using authenticated AES-256-GCM (never static seed)."""
    if not plaintext:
        return plaintext
    if isinstance(plaintext, str) and (
        plaintext.startswith(PREFIX) or plaintext.startswith(ENC_LEGACY_GCM_PREFIX)
    ):
        return plaintext
    key = get_fact_encryption_key()
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, str(plaintext).encode("utf-8"), None)
    return f"{ENC_LEGACY_GCM_PREFIX}{base64.b64encode(nonce).decode('ascii')}:{base64.b64encode(ct).decode('ascii')}"


def decrypt_fact_value(value: str) -> str:
    """Decrypts `aes256gcm$`, `ENC_AES256_GCM:`, or legacy Fernet ciphertexts safely."""
    if not value or not isinstance(value, str):
        return value
    if value.startswith(PREFIX) or value.startswith("gAAAAAB"):
        return decrypt_any(value)
    if not value.startswith(ENC_LEGACY_GCM_PREFIX):
        return value

    parts = value.split(":")
    if len(parts) != 3:
        return value
    nonce = base64.b64decode(parts[1])
    ct = base64.b64decode(parts[2])

    candidates = [get_fact_encryption_key()]
    if not is_production_env():
        candidates.append(hashlib.sha256(b"peculiar-ai-agent-default-master-key-seed-2026").digest())
    for cand in candidates:
        try:
            return AESGCM(cand).decrypt(nonce, ct, None).decode("utf-8")
        except Exception:
            continue
    raise ValueError("Unable to decrypt encrypted DB fact value.")
