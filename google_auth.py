
import os
import time
import json
import hmac
import base64
import hashlib
import secrets
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

load_dotenv()

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_TOKEN_KEY = os.getenv("GOOGLE_TOKEN_KEY", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]

STATE_MAX_AGE = 600  # 10 minutes


def clean_public_base_url(url: str | None = None) -> str:
    """Normalize and sanitize the public base URL.

    Strips any accidental query parameters (e.g. ?utm_source=chatgpt.com),
    fragments (#...), or trailing slashes copied from browser address bars.
    """
    raw = (url or os.getenv("PUBLIC_BASE_URL", "") or PUBLIC_BASE_URL).strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw

    parsed = urlparse(raw)
    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/google/callback"):
        base_path = base_path[:-len("/google/callback")]
    elif base_path.endswith("/callback"):
        base_path = base_path[:-len("/callback")]

    scheme = parsed.scheme or "https"
    netloc = parsed.netloc
    return f"{scheme}://{netloc}{base_path}".rstrip("/")


def _check_config():
    missing = []

    if not (os.getenv("GOOGLE_CLIENT_ID", "").strip() or GOOGLE_CLIENT_ID):
        missing.append("GOOGLE_CLIENT_ID")
    if not (os.getenv("GOOGLE_CLIENT_SECRET", "").strip() or GOOGLE_CLIENT_SECRET):
        missing.append("GOOGLE_CLIENT_SECRET")
    if not (os.getenv("GOOGLE_TOKEN_KEY", "").strip() or GOOGLE_TOKEN_KEY):
        missing.append("GOOGLE_TOKEN_KEY")
    if not (os.getenv("WEBHOOK_SECRET", "").strip() or WEBHOOK_SECRET):
        missing.append("WEBHOOK_SECRET")
    if not clean_public_base_url():
        missing.append("PUBLIC_BASE_URL")

    if missing:
        raise RuntimeError(
            "Missing environment variables: " + ", ".join(missing)
        )


from crypto import encrypt_aes256_gcm, decrypt_aes256_gcm, PREFIX as AESGCM_PREFIX


def _fernet():
    _check_config()

    try:
        return Fernet(GOOGLE_TOKEN_KEY.encode("utf-8"))
    except Exception as exc:
        raise RuntimeError(
            "GOOGLE_TOKEN_KEY must be a valid Fernet key. "
            "Generate one using: "
            "python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\""
        ) from exc


def encrypt_token(token: str) -> str:
    """Encrypt a Google refresh token using AES-256-GCM (falling back to authenticated Fernet if AES_SECRET_KEY is unset)."""
    if not token:
        raise ValueError("Cannot encrypt an empty token.")

    try:
        return encrypt_aes256_gcm(token)
    except RuntimeError:
        if os.getenv("GOOGLE_TOKEN_KEY", "").strip() or GOOGLE_TOKEN_KEY:
            return _fernet().encrypt(token.encode("utf-8")).decode("utf-8")
        raise


def decrypt_token(encrypted_token: str) -> str:
    """Decrypt a refresh token retrieved from the database (AES-256-GCM with legacy Fernet fallback)."""
    if not encrypted_token:
        raise ValueError("Cannot decrypt an empty token.")

    if encrypted_token.startswith(AESGCM_PREFIX):
        try:
            return decrypt_aes256_gcm(encrypted_token)
        except Exception as exc:
            raise ValueError(f"Token decryption failed: {exc}") from exc

    # Legacy Fernet token fallback
    try:
        return _fernet().decrypt(
            encrypted_token.encode("utf-8")
        ).decode("utf-8")
    except (InvalidToken, Exception) as exc:
        raise ValueError(
            "Token decryption failed. Check GOOGLE_TOKEN_KEY or encryption key."
        ) from exc


def callback_url() -> str:
    """Must exactly match the Google Cloud OAuth redirect URI."""
    _check_config()
    clean_base = clean_public_base_url()
    return f"{clean_base}/google/callback"


def _state_signature(payload: str) -> str:
    secret = os.getenv("WEBHOOK_SECRET", "").strip() or WEBHOOK_SECRET
    if not secret:
        raise RuntimeError("Google OAuth security error: WEBHOOK_SECRET is required.")
    return hmac.new(
        secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_state(user_id: int, source: str = "tg", return_url: str = None, device_id: str = None, phone: str = None) -> str:
    """Create a signed OAuth state containing the Telegram user ID and optional metadata."""
    _check_config()

    data = {
        "user_id": int(user_id),
        "created_at": int(time.time()),
        "source": str(source),
        "jti": secrets.token_hex(12),
    }
    if return_url:
        data["return_url"] = str(return_url)
    if device_id:
        data["device_id"] = str(device_id)
    if phone:
        data["phone"] = str(phone)

    raw = json.dumps(
        data, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")

    payload = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    signature = _state_signature(payload)

    return f"{payload}.{signature}"


def verify_state_payload(state: str, *, consume: bool = False) -> dict:
    """Validate OAuth state signature, timestamp, and optional single-use jti nonce."""
    if not state or "." not in state:
        raise ValueError("Invalid OAuth state.")

    payload, supplied_signature = state.rsplit(".", 1)
    expected_signature = _state_signature(payload)

    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise ValueError("OAuth state signature is invalid.")

    padded_payload = payload + "=" * (-len(payload) % 4)

    try:
        data = json.loads(
            base64.urlsafe_b64decode(padded_payload.encode("ascii"))
        )
        user_id = int(data["user_id"])
        created_at = int(data["created_at"])
    except Exception as exc:
        raise ValueError("OAuth state payload is invalid.") from exc

    age = int(time.time()) - created_at

    if age < -30 or age > STATE_MAX_AGE:
        raise ValueError("OAuth link expired. Request a new link.")

    if consume:
        jti = str(data.get("jti") or "").strip()
        from security.webhook_guard import consume_oauth_jti
        if not jti or not consume_oauth_jti(jti, "google", ttl_seconds=STATE_MAX_AGE + 60):
            raise ValueError("OAuth state nonce already used or invalid. Request a new link.")

    return data


def verify_state(state: str, *, consume: bool = True) -> int:
    """Validate the OAuth state (consuming single-use jti nonce by default) and return user ID."""
    return verify_state_payload(state, consume=consume)["user_id"]


def build_auth_url(user_id: int, source: str = "tg", return_url: str = None, device_id: str = None, phone: str = None) -> str:
    """Generate the Google consent URL for a user."""
    _check_config()

    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": callback_url(),
        "response_type": "code",
        "scope": " ".join(GOOGLE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": create_state(user_id, source=source, return_url=return_url, device_id=device_id, phone=phone),
    }

    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_code(code: str) -> dict:
    """Exchange the callback authorization code for Google tokens."""
    _check_config()

    if not code:
        raise ValueError("Google did not provide an authorization code.")

    payload = {
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": callback_url(),
        "grant_type": "authorization_code",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(GOOGLE_TOKEN_URL, data=payload)
        if response.status_code >= 400:
            err_code = f"http_{response.status_code}"
            err_desc = response.text[:240]
            try:
                err_json = response.json()
                err_code = err_json.get("error") or err_code
                err_desc = err_json.get("error_description") or err_desc
            except Exception:
                pass
            raise RuntimeError(f"Google token exchange failed ({err_code}): {err_desc}")
        tokens = response.json()

    if not tokens.get("access_token"):
        raise RuntimeError("Google did not return an access token.")

    return tokens


async def get_google_email(access_token: str) -> str:
    """Fetch the email address of the connected Google account."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        response.raise_for_status()
        profile = response.json()

    email = profile.get("email")

    if not email:
        raise RuntimeError("Could not retrieve the Google account email.")

    return email


async def refresh_access_token(refresh_token: str) -> dict:
    """Get a fresh access token using a stored refresh token."""
    _check_config()

    if not refresh_token:
        raise ValueError("Google refresh token is missing.")

    payload = {
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(GOOGLE_TOKEN_URL, data=payload)
        if response.status_code >= 400:
            err_code = f"http_{response.status_code}"
            err_desc = response.text[:240]
            try:
                err_json = response.json()
                err_code = err_json.get("error") or err_code
                err_desc = err_json.get("error_description") or err_desc
            except Exception:
                pass
            raise RuntimeError(f"Google token exchange failed ({err_code}): {err_desc}")
        tokens = response.json()

    if not tokens.get("access_token"):
        raise RuntimeError("Google did not return a refreshed access token.")

    return tokens
