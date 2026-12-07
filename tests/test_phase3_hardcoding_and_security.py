"""
Phase 3 Hardcoding Removal & Security Hardening Verification Suite.

Proves:
- Zero developer Telegram ID fallbacks in runtime paths (db, heartbeat, main, frontier_router)
- Zero hardcoded ngrok URLs, fallback OAuth HMAC secrets, or Notion client secrets
- Fail-closed OAuth state/callback/session signing in production
- Explicit CORS origin allowlist (wildcard hosting regexes rejected) & safe redirect validation
- Hybrid AI routing & tool narrowing preserved alongside 80-tool / 24-group / 153-route parity
"""
import os
import pathlib
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

import db
import heartbeat
import github_auth
import notion_auth
import google_auth
from core import security
from main import app, _safe_web_redirect


RUNTIME_FILES_SCANNED = [
    "db.py",
    "heartbeat.py",
    "main.py",
    "github_auth.py",
    "notion_auth.py",
    "google_auth.py",
    "core/security.py",
    "services/frontier_router.py",
    "connectors/calendar.py",
    "connectors/drive.py",
    "connectors/gmail.py",
    "connectors/notion.py",
]

FORBIDDEN_RUNTIME_LITERALS = [
    "1758056012",
    "1234828592",
    "tightly-barbell-creamed.ngrok-free.dev",
    "peculiar_github_oauth_fallback_secret",
    "peculiar_notion_oauth_fallback_secret",
    "secret_aiYGwhBh",
    "403d872b-594c-812f-b76e-00379795d784",
    "netlify\\.app|github\\.io|vercel\\.app|onrender\\.com",
]


def test_zero_forbidden_hardcoded_literals_in_runtime_modules():
    root = pathlib.Path(__file__).resolve().parent.parent
    for rel in RUNTIME_FILES_SCANNED:
        text = (root / rel).read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_RUNTIME_LITERALS:
            assert forbidden not in text, f"Forbidden hardcoded literal {forbidden!r} found in {rel}"


def test_identity_consent_and_linking_not_preseeded_to_dev_accounts():
    assert db._CONSENTED_CHAT_IDS_CACHE == set() or not ({1758056012, 1234828592} & set(db._CONSENTED_CHAT_IDS_CACHE))

    unknown_cid = 994411223
    with db.engine.begin() as conn:
        conn.execute(db.text("DELETE FROM users WHERE telegram_chat_id = :c"), {"c": unknown_cid})
    db._CONSENTED_CHAT_IDS_CACHE.discard(unknown_cid)
    assert db.has_consent(unknown_cid) is False

    # Known DB-consented user succeeds through DB lookup
    known_cid = 994411224
    db.ensure_user(known_cid)
    db.give_consent(known_cid)
    db._CONSENTED_CHAT_IDS_CACHE.discard(known_cid)
    assert db.has_consent(known_cid) is True

    # Unknown link stays unlinked; explicit DB link works cleanly
    assert db.canonical_chat_id(unknown_cid) == unknown_cid
    db.link_user_identities(unknown_cid, known_cid, "test_link")
    assert db.canonical_chat_id(unknown_cid) == known_cid


def test_heartbeat_and_active_users_fail_closed_without_dev_fallbacks(monkeypatch):
    monkeypatch.delenv("DEFAULT_ALERT_CHAT_IDS", raising=False)
    monkeypatch.delenv("HEARTBEAT_FALLBACK_CHAT_IDS", raising=False)

    with patch.object(db.engine, "connect", side_effect=OperationalError("stmt", None, Exception("db down"))):
        assert db.get_all_active_telegram_users() == []
        assert heartbeat.get_active_target_chat_ids() == []

        monkeypatch.setenv("DEFAULT_ALERT_CHAT_IDS", "777001, 777002")
        users = db.get_all_active_telegram_users()
        assert [u["chat_id"] for u in users] == [777001, 777002]

        monkeypatch.setenv("HEARTBEAT_FALLBACK_CHAT_IDS", "777003")
        assert heartbeat.get_active_target_chat_ids() == [777003]


def test_frontier_router_fails_closed_no_default_dev_user(monkeypatch):
    from fastapi import HTTPException
    from services.frontier_router import resolve_chat_id

    mini = FastAPI()

    @mini.get("/probe")
    def _probe(request: Request):
        return {"chat_id": resolve_chat_id(request)}

    mini_client = TestClient(mini)

    # Strict mode rejects missing auth & raw headers (no 1234828592 fallback!)
    monkeypatch.setenv("ALLOW_UNVERIFIED_CHAT_ID", "false")
    res_unauth = mini_client.get("/probe")
    assert res_unauth.status_code == 401

    res_hdr_only = mini_client.get("/probe", headers={"X-Chat-Id": "555999111"})
    assert res_hdr_only.status_code == 401

    # Valid signed token works and rejects cross-user mismatch
    tok = security.issue_user_token(555999111)
    res_ok = mini_client.get("/probe", headers={"Authorization": f"Bearer {tok}"})
    assert res_ok.status_code == 200
    assert res_ok.json()["chat_id"] == 555999111

    res_cross = mini_client.get(
        "/probe",
        headers={"Authorization": f"Bearer {tok}", "X-Chat-Id": "555999222"},
    )
    assert res_cross.status_code == 403


def test_oauth_secrets_and_urls_fail_closed(monkeypatch):
    # Signing secret missing in production must raise RuntimeError (no ephemeral fallback)
    for key in ("APP_SESSION_SECRET", "ADMIN_JWT_SECRET", "AES_SECRET_KEY", "WEBHOOK_SECRET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RENDER", "true")
    with pytest.raises(RuntimeError, match="signing secret missing"):
        security._app_signing_secret()

    # GitHub OAuth fails closed without WEBHOOK_SECRET / PUBLIC_BASE_URL / HTTPS in prod
    monkeypatch.delenv("GITHUB_STATE_SECRET", raising=False)
    monkeypatch.setattr(github_auth, "WEBHOOK_SECRET", "")
    with pytest.raises(RuntimeError, match="WEBHOOK_SECRET"):
        github_auth.create_state(123456)

    monkeypatch.setenv("WEBHOOK_SECRET", "prod_strong_secret_key_xyz")
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setattr(github_auth, "PUBLIC_BASE_URL", "")
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL"):
        github_auth.github_callback_url()

    monkeypatch.setenv("PUBLIC_BASE_URL", "http://insecure.example.com")
    with pytest.raises(RuntimeError, match="HTTPS"):
        github_auth.github_callback_url()

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://api.example.com")
    assert github_auth.github_callback_url() == "https://api.example.com/auth/github/callback"

    # Notion OAuth: no hardcoded client secret default, fails closed without secret/URL
    monkeypatch.delenv("NOTION_CLIENT_ID", raising=False)
    monkeypatch.delenv("NOTION_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(notion_auth, "NOTION_CLIENT_ID", "")
    monkeypatch.setattr(notion_auth, "NOTION_CLIENT_SECRET", "")
    assert notion_auth.is_notion_oauth_configured() is False

    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("NOTION_STATE_SECRET", raising=False)
    monkeypatch.setattr(notion_auth, "WEBHOOK_SECRET", "")
    with pytest.raises(RuntimeError, match="WEBHOOK_SECRET"):
        notion_auth.create_state(123456)

    monkeypatch.setenv("WEBHOOK_SECRET", "prod_strong_secret_key_xyz")
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.setattr(notion_auth, "PUBLIC_BASE_URL", "")
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL"):
        notion_auth.notion_callback_url()

    monkeypatch.setenv("PUBLIC_BASE_URL", "http://insecure.example.com")
    with pytest.raises(RuntimeError, match="HTTPS"):
        notion_auth.notion_callback_url()


def test_cors_allowlist_and_safe_redirect_no_wildcards(monkeypatch):
    # Production env disables wildcard hosting domains & localhost wildcard regex
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("ALLOWED_ORIGIN_REGEX", raising=False)
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://app.saptic.ai")
    assert security.get_allowed_cors_origin_regex() is None
    prod_origins = security.get_allowed_cors_origins()
    assert "https://app.saptic.ai" in prod_origins
    assert "http://localhost:3000" not in prod_origins
    assert all("ngrok-free.dev" not in o for o in prod_origins)

    # Live TestClient rejects wildcard hosting subdomains & ngrok, accepts explicit origin
    tc = TestClient(app)
    for evil in (
        "https://evil-phish.netlify.app",
        "https://evil-phish.github.io",
        "https://evil-phish.vercel.app",
        "https://evil-phish.onrender.com",
        "https://tightly-barbell-creamed.ngrok-free.dev",
    ):
        r = tc.options(
            "/api/v1/auth/session",
            headers={"Origin": evil, "Access-Control-Request-Method": "POST"},
        )
        assert r.headers.get("access-control-allow-origin") != evil

    ok = tc.options(
        "/api/v1/auth/session",
        headers={"Origin": "https://sapticai.shapebytes.com", "Access-Control-Request-Method": "POST"},
    )
    assert ok.status_code == 200
    assert ok.headers.get("access-control-allow-origin") == "https://sapticai.shapebytes.com"

    # _safe_web_redirect rejects untrusted external hosts & protocol-relative URLs
    monkeypatch.setenv("FRONTEND_URL", "https://sapticai.shapebytes.com")
    assert _safe_web_redirect("https://evil.netlify.app/callback", "ok=1").startswith("https://sapticai.shapebytes.com/connect.html")
    assert _safe_web_redirect("//evil.com/steal", "ok=1").startswith("https://sapticai.shapebytes.com/connect.html")
    assert _safe_web_redirect("https://tightly-barbell-creamed.ngrok-free.dev/x", "ok=1").startswith("https://sapticai.shapebytes.com/connect.html")
    assert _safe_web_redirect("https://sapticai.shapebytes.com/dashboard", "ok=1") == "https://sapticai.shapebytes.com/dashboard?ok=1"


def test_connectors_connect_instructions_never_emit_ngrok():
    from connectors.calendar import CalendarConnector
    from connectors.drive import DriveConnector
    from connectors.gmail import GmailConnector
    from connectors.notion import NotionConnector

    for conn in (CalendarConnector(), DriveConnector(), GmailConnector(), NotionConnector()):
        txt = conn.connect_instructions(888111222)
        assert "ngrok-free.dev" not in txt


def test_hybrid_ai_routing_and_registry_parity_preserved():
    from agent.tools import TOOL_DEFINITIONS, TOOL_GROUPS, narrow_tools_for_turn
    from agent.tool_metadata import TOOL_METADATA

    assert len(TOOL_DEFINITIONS) == 80
    assert len(TOOL_GROUPS) == 24
    registered_names = {t["function"]["name"] for t in TOOL_DEFINITIONS}
    assert registered_names.issubset(TOOL_METADATA.keys())
    def _flat_routes(router_or_routes):
        out = []
        items = getattr(router_or_routes, "routes", router_or_routes)
        for r in items:
            orig = getattr(r, "original_router", None)
            if orig is not None:
                out.extend(_flat_routes(orig))
            elif hasattr(r, "routes"):
                out.extend(_flat_routes(r))
            else:
                out.append(r)
        return out

    assert len(_flat_routes(app.routes)) >= 153

    # Domain narrowing still shrinks schemas aggressively without losing capabilities
    narrowed_mail = narrow_tools_for_turn(TOOL_DEFINITIONS, "send email to Rahul about invoice")
    assert 0 < len(narrowed_mail) < len(TOOL_DEFINITIONS)
    names = {t["function"]["name"] for t in narrowed_mail}
    assert "send_email" in names
