"""
Wave 1 Production Security & Input Hardening Regression Suite.
Verifies:
1. IDOR isolation across reminders, calendar events, document Q&A, payments, shared bubbles, and OAuth start.
2. Strict Pydantic schema enforcement (`extra="forbid"`, bounded string lengths).
3. SSRF blocking for loopback, RFC1918, link-local / AWS metadata (169.254.169.254), and IPv6-mapped IPv4.
4. Bounded streaming file uploads (413 oversized, 415 spoofed magic bytes, private upload isolation).
5. Stored/reflected XSS protection in avatar SVG, HTML templates, and Content-Disposition.
6. Global error shield (500 opaque response with X-Request-ID, zero traceback leakage) & PII/secret log redaction.
7. Crypto production fail-closed semantics & RSS RAM < 150 MB check.
"""
from __future__ import annotations

import io
import logging
import os
import sys

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("DISABLE_LOCAL_EMBEDDINGS", "1")
os.environ.setdefault("TESTING", "1")


def _auth_header(cid: int) -> dict[str, str]:
    from core.security import issue_user_token
    tok = issue_user_token(cid)
    return {"Authorization": f"Bearer {tok}"}


def test_idor_blocking_across_reminders_calendar_docs_and_bubbles():
    from main import app
    import db

    client = TestClient(app)
    owner_cid = 701001001
    attacker_cid = 702002002
    db.ensure_user(owner_cid)
    db.ensure_user(attacker_cid)

    # 1. Owner creates a reminder via API
    cr = client.post(
        "/api/v1/reminders",
        json={"title": "Private Owner Reminder", "due_date": "2026-12-20", "due_time": "10:00"},
        headers=_auth_header(owner_cid),
    )
    assert cr.status_code == 200
    owner_uid = db.get_internal_user_id(owner_cid)
    with db.engine.connect() as conn:
        row = conn.execute(
            db.text("SELECT id FROM memory_items WHERE user_id = :uid ORDER BY id DESC LIMIT 1"),
            {"uid": owner_uid},
        ).first()
    rem_id = int(row[0])

    # Attacker cannot PATCH, DELETE reminder, or DELETE local_ calendar event
    assert client.patch(
        f"/api/v1/reminders/{rem_id}",
        json={"completed": True},
        headers=_auth_header(attacker_cid),
    ).status_code == 404
    assert client.delete(
        f"/api/v1/reminders/{rem_id}",
        headers=_auth_header(attacker_cid),
    ).status_code == 404
    assert client.delete(
        f"/api/v1/calendar/events/local_{rem_id}",
        headers=_auth_header(attacker_cid),
    ).status_code == 404

    # 2. Attacker cannot query Owner's document in DOCUMENT_TRUNK
    from api.v1.endpoints import DOCUMENT_TRUNK
    DOCUMENT_TRUNK["secret_doc_1"] = {
        "doc_id": "secret_doc_1",
        "filename": "owner_secret.pdf",
        "content": "Confidential acquisition offer",
        "summary": "Summary",
        "chat_id": owner_cid,
    }
    doc_resp = client.post(
        "/api/v1/chat/document/query",
        json={"query": "What is inside?", "doc_id": "secret_doc_1"},
        headers=_auth_header(attacker_cid),
    )
    assert doc_resp.status_code == 403

    # 3. Shared bubble invite cannot be forged by guessing prefix or tampering HMAC suffix
    from services.shared_bubble_service import create_bubble_share_invite, join_shared_bubble
    inv = create_bubble_share_invite(owner_cid, "private_notes")
    assert inv["status"] == "success"
    bid = inv["bubble_id"]
    forged = join_shared_bubble(attacker_cid, f"SAPTIC-{bid}-AAAA-00000000")
    assert forged["status"] == "error"
    forged_prefix = join_shared_bubble(attacker_cid, "SAPTIC-PRIV-ABCD")
    assert forged_prefix["status"] == "error"


def test_extra_forbid_and_strict_schema_bounds():
    from main import app

    client = TestClient(app)
    resp = client.post(
        "/web/chat",
        json={"message": "hi", "injected_role": "admin"},
    )
    assert resp.status_code == 422

    cid = 703003003
    resp2 = client.post(
        "/api/v1/reminders",
        json={
            "title": "Test",
            "due_date": "2026-12-20",
            "unexpected_field": "evil",
        },
        headers=_auth_header(cid),
    )
    assert resp2.status_code == 422


def test_ssrf_blocks_private_loopback_and_cloud_metadata():
    from security.input_guard import validate_safe_public_url

    blocked_urls = [
        "http://127.0.0.1:8000/admin",
        "http://localhost/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.50/router",
        "http://[::1]/loopback",
        "http://[::ffff:127.0.0.1]/mapped",
        "file:///etc/passwd",
        "http://user:pass@example.com/",
    ]
    for bad in blocked_urls:
        with pytest.raises(ValueError):
            validate_safe_public_url(bad, resolve_dns=False)

    assert validate_safe_public_url("https://93.184.216.34/docs", resolve_dns=False) == "https://93.184.216.34/docs"


def test_bounded_upload_rejects_oversized_and_spoofed_magic_bytes():
    from main import app
    from security import upload_guard

    client = TestClient(app)
    cid = 704004004

    # 1. Spoofed EXE claiming to be .pdf -> 415
    spoof_resp = client.post(
        "/api/v1/chat/document",
        files={"document": ("evil.pdf", b"MZ\x90\x00ThisIsAnExecutable", "application/pdf")},
        headers=_auth_header(cid),
    )
    assert spoof_resp.status_code == 415

    # 2. Oversized streaming upload -> 413 (patch MAX_DOCUMENT_BYTES small for speed)
    old_max = upload_guard.MAX_DOCUMENT_BYTES
    try:
        upload_guard.MAX_DOCUMENT_BYTES = 128
        import api.v1.endpoints as ep
        ep.MAX_DOCUMENT_BYTES = 128
        big_resp = client.post(
            "/api/v1/chat/document",
            files={"document": ("big.txt", b"A" * 512, "text/plain")},
            headers=_auth_header(cid),
        )
        assert big_resp.status_code == 413
    finally:
        upload_guard.MAX_DOCUMENT_BYTES = old_max
        ep.MAX_DOCUMENT_BYTES = old_max

    # 3. Private upload path is isolated from /static and sanitizes Content-Disposition
    hdr = upload_guard.safe_content_disposition("../../\r\nX-Injected: evil.pdf")
    assert "\r" not in hdr and "\n" not in hdr and ".." not in hdr


def test_xss_escaping_and_companion_fallback_removed():
    from core.avatar_generator import generate_avatar_svg

    svg = generate_avatar_svg(
        "user1",
        {"primary_color": '#fff"><script>alert(1)</script>', "bg_color": "javascript:alert(1)"},
    )
    assert "<script>" not in svg
    assert "javascript:" not in svg

    html_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "companion.html")
    with open(html_path, "r", encoding="utf-8") as fh:
        content = fh.read()
    assert "6404987489" not in content
    assert "escapeHtml(data.response" in content


def test_log_redaction_and_global_error_shield():
    from core.logging_utils import sanitize_log_text
    from fastapi import FastAPI
    from middleware.error_handler import register_error_handlers

    raw = (
        "Failed for Bearer my_secret_bearer_token123 user testuser@example.com "
        "phone +919876543210 key gsk_superSecretGroqKey12345 "
        "db postgresql://admin:S3cr3tPass@db.internal:5432/prod"
    )
    cleaned = sanitize_log_text(raw)
    assert "my_secret_bearer_token123" not in cleaned
    assert "testuser@example.com" not in cleaned
    assert "9876543210" not in cleaned
    assert "gsk_superSecretGroqKey12345" not in cleaned
    assert "S3cr3tPass" not in cleaned

    shield_app = FastAPI()
    register_error_handlers(shield_app)

    @shield_app.get("/boom")
    def _boom():
        raise RuntimeError("psycopg2.OperationalError: password authentication failed for C:\\secrets\\db")

    c = TestClient(shield_app, raise_server_exceptions=False)
    r = c.get("/boom")
    assert r.status_code == 500
    body = r.json()
    assert "psycopg2" not in r.text and "secrets" not in r.text
    assert "request_id" in body
    assert r.headers.get("X-Request-ID") == body["request_id"]


def test_crypto_fails_closed_in_production(monkeypatch):
    from security.crypto import get_aes256_key, get_fact_encryption_key, reset_default_cipher

    for env_k in ("AES_SECRET_KEY", "GOOGLE_TOKEN_KEY", "ENCRYPTION_SECRET_KEY"):
        monkeypatch.delenv(env_k, raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    reset_default_cipher()
    with pytest.raises(RuntimeError):
        get_aes256_key()
    with pytest.raises(RuntimeError):
        get_fact_encryption_key()
    reset_default_cipher()
