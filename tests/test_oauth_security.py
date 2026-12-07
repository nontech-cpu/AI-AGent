"""
Security and lifecycle tests for Google OAuth2, HMAC state integrity, token encryption, and URL sanitization.
"""
import time
import pytest
import google_auth


def test_clean_public_base_url_sanitization(monkeypatch):
    # Strips query strings copied from chatgpt or browser
    malformed = "https://peculiar-ai-backend.onrender.com?utm_source=chatgpt.com/google/callback"
    cleaned = google_auth.clean_public_base_url(malformed)
    assert cleaned == "https://peculiar-ai-backend.onrender.com"

    # Strips trailing slashes
    trailing = "https://peculiar-ai-backend.onrender.com///"
    assert google_auth.clean_public_base_url(trailing) == "https://peculiar-ai-backend.onrender.com"

    # Callback URL construction with explicit public base url
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://peculiar-ai-backend.onrender.com")
    assert google_auth.callback_url() == "https://peculiar-ai-backend.onrender.com/google/callback"


def test_oauth_state_hmac_integrity():
    chat_id = 123456789
    state = google_auth.create_state(chat_id, source="web", return_url="https://myapp.com/dashboard")
    assert "." in state

    # Valid state verifies correctly
    payload = google_auth.verify_state_payload(state)
    assert payload["user_id"] == chat_id
    assert payload["source"] == "web"
    assert payload["return_url"] == "https://myapp.com/dashboard"
    assert google_auth.verify_state(state) == chat_id

    # Tampered state payload fails
    tampered_payload = "eyAidXNlcl9pZCI6IDk5OSB9." + state.split(".")[1]
    with pytest.raises(ValueError, match="signature is invalid"):
        google_auth.verify_state_payload(tampered_payload)

    # Tampered signature fails
    tampered_sig = state[:-4] + "ffff"
    with pytest.raises(ValueError, match="signature is invalid"):
        google_auth.verify_state_payload(tampered_sig)


def test_oauth_state_expiration():
    chat_id = 987654321
    # Create state with expired timestamp
    state = google_auth.create_state(chat_id)
    # Monkey-patch verify_state_payload logic with an artificially old state
    old_data = {"user_id": chat_id, "created_at": int(time.time()) - 1000, "source": "tg"}
    import json, base64
    raw = json.dumps(old_data, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = google_auth._state_signature(payload)
    old_state = f"{payload}.{sig}"

    with pytest.raises(ValueError, match="OAuth link expired"):
        google_auth.verify_state_payload(old_state)


def test_fernet_token_encryption_and_isolation():
    raw_token = "1//04AbCdEfGhIjKlMnOpQrStUvWxYz_1234567890"

    # Encrypt token
    encrypted = google_auth.encrypt_token(raw_token)
    assert encrypted != raw_token
    assert isinstance(encrypted, str)

    # Decrypt token
    decrypted = google_auth.decrypt_token(encrypted)
    assert decrypted == raw_token

    # Invalid ciphertext fails cleanly
    with pytest.raises(ValueError, match="decryption failed"):
        google_auth.decrypt_token("invalid_encrypted_ciphertext_string")

    # Empty token fails validation
    with pytest.raises(ValueError, match="Cannot encrypt an empty token"):
        google_auth.encrypt_token("")


def test_github_oauth_state_hmac_integrity():
    import github_auth
    chat_id = 998877665
    state = github_auth.create_state(chat_id, source="tg")
    assert "." in state

    payload = github_auth.verify_state_payload(state)
    assert payload["user_id"] == chat_id
    assert payload["source"] == "tg"

    # Tampered signature fails
    tampered_sig = state[:-4] + "0000"
    with pytest.raises(ValueError, match="signature is invalid"):
        github_auth.verify_state_payload(tampered_sig)


def test_github_auth_url_construction():
    import github_auth
    from unittest.mock import patch

    with patch.dict("os.environ", {"GITHUB_CLIENT_ID": "mock_gh_client_123"}):
        url = github_auth.build_github_auth_url(123456, source="tg")
        assert "https://github.com/login/oauth/authorize" in url
        assert "client_id=mock_gh_client_123" in url
        assert "scope=repo+read%3Auser" in url or "scope=repo%20read%3Auser" in url
        assert "state=" in url


@pytest.mark.asyncio
async def test_github_callback_endpoint():
    from unittest.mock import patch, AsyncMock
    from fastapi.testclient import TestClient
    from main import app
    import github_auth

    client = TestClient(app)
    chat_id = 77112233
    state = github_auth.create_state(chat_id, source="tg")

    mock_token_data = {"access_token": "gho_mock_access_token_12345", "scope": "repo,read:user"}
    mock_profile_data = {"login": "testdev", "html_url": "https://github.com/testdev", "public_repos": 10}

    with patch("github_auth.exchange_github_code", new_callable=AsyncMock, return_value=mock_token_data), \
         patch("github_auth.get_github_user_profile", new_callable=AsyncMock, return_value=mock_profile_data), \
         patch("main.save_user_integration") as mock_save:

        res = client.get(f"/auth/github/callback?code=mock_code&state={state}")
        assert res.status_code == 200
        assert "GitHub connected successfully" in res.text
        assert "@testdev" in res.text
        mock_save.assert_called_once()



@pytest.mark.asyncio
async def test_oauth_originating_chat_id_routing():
    """
    Verifies that when a tool generates an OAuth URL for a user whose chat ID
    maps to a different canonical ID, the auth URL encodes the originating delivery
    chat ID so callback notifications reach the active chat session.
    """
    from agent.tools import execute_tool
    import google_auth

    delivery_chat = 1234828592
    canonical_chat = 1758056012

    # Mock get_valid_google_connection_by_chat_id to return disconnected
    from unittest.mock import patch, AsyncMock
    with patch("main.get_valid_google_connection_by_chat_id", new_callable=AsyncMock, return_value=(False, None)):
        res = await execute_tool(
            chat_id=canonical_chat,
            tool_name="connect_integration",
            arguments={"service": "google"},
            user_context={"delivery_chat_id": delivery_chat, "originating_chat_id": delivery_chat}
        )
        assert res["status"] == "success"
        auth_url = res["auth_url"]
        assert "state=" in auth_url

        # Extract and verify the state parameter
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(auth_url).query)
        state = qs["state"][0]
        state_data = google_auth.verify_state_payload(state)
        # MUST contain the active delivery chat ID, NOT the canonical ID!
        assert state_data["user_id"] == delivery_chat


@pytest.mark.asyncio
async def test_google_callback_routes_notification_to_originating_chat():
    """
    Verifies that when Google OAuth callback fires, the Telegram confirmation message
    is dispatched to the originating chat ID (1234828592), not diverted to a different account.
    """
    from unittest.mock import patch, AsyncMock, MagicMock
    from fastapi.testclient import TestClient
    from main import app
    import google_auth

    delivery_chat = 1234828592
    canonical_chat = 1758056012
    state = google_auth.create_state(delivery_chat, source="tg")

    mock_tokens = {
        "access_token": "ya29.mock_access_token",
        "refresh_token": "1//mock_refresh_token",
        "scope": "openid email"
    }

    client = TestClient(app)

    captured_tg_posts = []

    class MockAsyncClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, url, json=None, **kwargs):
            captured_tg_posts.append({"url": url, "json": json})
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            return resp

    with patch("main.exchange_code", new_callable=AsyncMock, return_value=mock_tokens),          patch("main.get_google_email", new_callable=AsyncMock, return_value="neerav@test.com"),          patch("main.has_consent", return_value=True),          patch("httpx.AsyncClient", return_value=MockAsyncClient()),          patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "mock_tg_token_123"}):

        res = client.get(f"/google/callback?code=mock_code_123&state={state}")
        assert res.status_code == 200
        assert "Google connected successfully" in res.text

        # Verify that Telegram message was sent to delivery_chat (English when language is English/default)
        assert len(captured_tg_posts) >= 1
        tg_post = captured_tg_posts[0]
        assert tg_post["json"]["chat_id"] == delivery_chat
        assert "Google account connected successfully!" in tg_post["json"]["text"]
        assert "ho gaya" not in tg_post["json"]["text"].lower()

        # Verify Hinglish preference also still renders localized Hinglish cleanly via DB-backed link
        captured_tg_posts.clear()
        import db
        db.ensure_user(canonical_chat)
        db.link_user_identities(delivery_chat, canonical_chat, "Test linked account")
        db.set_user_language(canonical_chat, "hinglish")
        state_hi = google_auth.create_state(delivery_chat, source="tg")
        res_hi = client.get(f"/google/callback?code=mock_code_123&state={state_hi}")
        assert res_hi.status_code == 200
        assert len(captured_tg_posts) >= 1
        assert "Google account successfully connect ho gaya" in captured_tg_posts[0]["json"]["text"]
        db.set_user_language(canonical_chat, "english")


def test_encrypt_token_production_fallback_when_aes_secret_key_missing(monkeypatch):
    """If AES_SECRET_KEY is missing in ENVIRONMENT=production while GOOGLE_TOKEN_KEY is set, encrypt_token must fall back cleanly to Fernet."""
    import crypto
    from cryptography.fernet import Fernet
    fernet_k = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AES_SECRET_KEY", "")
    monkeypatch.setenv("GOOGLE_TOKEN_KEY", fernet_k)
    monkeypatch.setattr(google_auth, "GOOGLE_TOKEN_KEY", fernet_k)
    crypto.reset_default_cipher()
    try:
        enc = google_auth.encrypt_token("1//prod_refresh_token_xyz")
        assert enc != "1//prod_refresh_token_xyz"
        assert google_auth.decrypt_token(enc) == "1//prod_refresh_token_xyz"
    finally:
        crypto.reset_default_cipher()


def test_google_callback_missing_code_and_invalid_grant_idempotency():
    """Verify clear error on missing code and idempotent success if user refreshes callback after token save."""
    from unittest.mock import patch, AsyncMock
    from fastapi.testclient import TestClient
    from main import app

    chat_id = 1234828592
    state = google_auth.create_state(chat_id, source="tg")
    client = TestClient(app)

    # 1. Missing authorization code returns clear message
    r_missing = client.get(f"/google/callback?state={state}")
    assert r_missing.status_code == 200
    assert "Missing authorization code from Google" in r_missing.text

    # 2. Duplicate/refresh invalid_grant when google_tokens already exists -> clean success
    with patch("main.exchange_code", new_callable=AsyncMock, side_effect=RuntimeError("Google token exchange failed (invalid_grant): Bad Request")), \
         patch("main.has_consent", return_value=True), \
         patch("main.get_google_token", return_value={"email": "neerav@test.com", "refresh_token_enc": "enc_tok"}):
        r_dup = client.get(f"/google/callback?code=used_code&state={state}")
        assert r_dup.status_code == 200
        assert "Google connected successfully" in r_dup.text
        assert "neerav@test.com" in r_dup.text


def test_encrypt_token_production_fernet_fallback_without_aes_secret(monkeypatch):
    """When ENVIRONMENT=production lacks AES_SECRET_KEY but has GOOGLE_TOKEN_KEY, OAuth token encryption falls back cleanly to Fernet."""
    import crypto
    from cryptography.fernet import Fernet
    raw_token = "1//09TestRefreshToken_ProdFallback"
    fk = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AES_SECRET_KEY", "")
    monkeypatch.setenv("GOOGLE_TOKEN_KEY", fk)
    monkeypatch.setattr(google_auth, "GOOGLE_TOKEN_KEY", fk)
    crypto.reset_default_cipher()
    try:
        enc = google_auth.encrypt_token(raw_token)
        assert enc != raw_token
        assert google_auth.decrypt_token(enc) == raw_token
    finally:
        crypto.reset_default_cipher()


def test_google_callback_diagnostics_and_idempotent_refresh():
    """Verify clear callback diagnostics (missing code, expired state) and idempotent reload after invalid_grant."""
    from fastapi.testclient import TestClient
    from unittest.mock import patch, AsyncMock
    import db
    from main import app

    chat_id = 1234828592
    db.ensure_user(chat_id)
    db.give_consent(chat_id)
    client = TestClient(app)
    state = google_auth.create_state(chat_id, source="tg")

    # 1. Missing code yields explicit actionable message
    r_missing = client.get(f"/google/callback?state={state}")
    assert r_missing.status_code == 200
    assert "Missing authorization code from Google" in r_missing.text

    # 2. Idempotent reload when exchange_code returns invalid_grant after recent token save
    with patch("main.get_google_token", return_value={"email": "neerav@test.com", "refresh_token_enc": "enc"}), \
         patch("main.exchange_code", new_callable=AsyncMock, side_effect=RuntimeError("Google token exchange failed (invalid_grant): Code was already redeemed.")):
        r_reload = client.get(f"/google/callback?code=used_code&state={state}")
        assert r_reload.status_code == 200
        assert "Google connected successfully" in r_reload.text
        assert "neerav@test.com" in r_reload.text
