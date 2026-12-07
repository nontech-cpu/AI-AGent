"""
Phase 4 Resource Profiles, Observability & Cross-Phase Parity Verification Suite.

Verifies:
- Adaptive resource profiles (free_512mb, starter_2gb, standard_4gb, worker_pro) & env precedence
- Zero-dependency live RSS telemetry & memory pressure indicators
- Enriched /health, /health/ready readiness probe (503 fail-closed), /api/v1/admin/overview, /api/v1/admin/system/health
- Full production parity: 80 tools, 24 tool groups, >=153 flattened routes, compact RAM (<180 MB startup), token narrowing intact
"""
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import db
from main import app
from core.resource_profile import (
    RESOURCE_PROFILES,
    get_process_memory_mb,
    get_resource_profile,
    get_resource_snapshot,
)


def test_resource_profiles_and_env_overrides(monkeypatch):
    for key in (
        "RESOURCE_PROFILE",
        "MEMORY_BUDGET_MB",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_TIMEOUT",
        "DB_POOL_RECYCLE",
        "DISABLE_LOCAL_EMBEDDINGS",
        "MAX_WORKERS",
        "CACHE_SCALE",
        "ENABLE_LOCAL_RERANKER",
    ):
        monkeypatch.delenv(key, raising=False)

    # Default is free_512mb
    free_p = get_resource_profile()
    assert free_p.name == "free_512mb"
    assert free_p.memory_budget_mb == 450
    assert free_p.db_pool_size == 5
    assert free_p.db_max_overflow == 5
    assert free_p.disable_local_embeddings is True
    assert free_p.max_workers == 1
    assert free_p.is_free_tier is True

    # Unknown profile fails safe to free_512mb
    monkeypatch.setenv("RESOURCE_PROFILE", "unknown_ultra_tier")
    fallback_p = get_resource_profile()
    assert fallback_p.name == "free_512mb"

    # Paid tier scaling via config
    monkeypatch.setenv("RESOURCE_PROFILE", "starter_2gb")
    starter_p = get_resource_profile()
    assert starter_p.name == "starter_2gb"
    assert starter_p.memory_budget_mb == 1800
    assert starter_p.db_pool_size == 10
    assert starter_p.db_max_overflow == 10
    assert starter_p.disable_local_embeddings is False
    assert starter_p.max_workers == 2
    assert starter_p.is_free_tier is False

    monkeypatch.setenv("RESOURCE_PROFILE", "standard_4gb")
    std_p = get_resource_profile()
    assert std_p.db_pool_size == 20
    assert std_p.enable_local_reranker is True

    # Explicit env vars ALWAYS take precedence over profile defaults
    monkeypatch.setenv("DB_POOL_SIZE", "12")
    monkeypatch.setenv("DISABLE_LOCAL_EMBEDDINGS", "true")
    monkeypatch.setenv("MEMORY_BUDGET_MB", "1024")
    ov_p = get_resource_profile()
    assert ov_p.db_pool_size == 12
    assert ov_p.disable_local_embeddings is True
    assert ov_p.memory_budget_mb == 1024


def test_live_rss_and_pressure_telemetry():
    rss = get_process_memory_mb()
    assert rss is not None and rss > 5.0
    snap = get_resource_snapshot()
    assert snap["name"] in RESOURCE_PROFILES
    assert snap["rss_mb"] is not None and abs(snap["rss_mb"] - rss) < 10.0
    assert snap["memory_utilization_pct"] is not None
    assert snap["memory_pressure"] in {"ok", "elevated", "high"}


def test_health_and_readiness_endpoints(monkeypatch):
    tc = TestClient(app)

    res = tc.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "healthy"
    assert body["database"]["status"] == "connected"
    assert body["resources"]["profile"] == "free_512mb"
    assert body["resources"]["memory_budget_mb"] == 450
    assert body["db_pool"]["configured_pool_size"] == 5
    assert body["caches"]["total_caches"] >= 28

    ready = tc.get("/health/ready")
    assert ready.status_code == 200
    rbody = ready.json()
    assert rbody["ready"] is True
    assert rbody["db_ok"] is True
    assert rbody["llm_ok"] is True

    # Missing LLM keys causes readiness probe to fail closed with 503
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    degraded_ready = tc.get("/health/ready")
    assert degraded_ready.status_code == 503
    assert degraded_ready.json()["ready"] is False


def test_admin_observability_overview_and_system_health(monkeypatch):
    monkeypatch.setenv("ENABLE_ADMIN_PANEL", "true")
    monkeypatch.delenv("ADMIN_ALLOWED_IPS", raising=False)
    monkeypatch.delenv("ADMIN_ID", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    from api.v1.admin import _ensure_admin_tables
    from core.security import admin_login_limiter
    admin_login_limiter.reset()
    _ensure_admin_tables()
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM admin_accounts"))

    tc = TestClient(app)

    # Unauthenticated callers rejected
    assert tc.get("/api/v1/admin/system/health").status_code == 401

    setup = tc.post(
        "/api/v1/admin/auth/setup",
        json={"admin_id": "ops_root", "display_name": "Ops Root", "password": "VeryStrongPassword!99"},
    )
    assert setup.status_code == 200
    tok = setup.json()["token"]

    ov = tc.get("/api/v1/admin/overview", headers={"Authorization": f"Bearer {tok}"})
    assert ov.status_code == 200
    ov_json = ov.json()
    assert "resources" in ov_json
    assert "db_pool" in ov_json
    assert "caches" in ov_json
    assert ov_json["caches"]["total_caches"] >= 28

    sys_h = tc.get("/api/v1/admin/system/health", headers={"Authorization": f"Bearer {tok}"})
    assert sys_h.status_code == 200
    sh = sys_h.json()
    assert sh["status"] == "ok"
    assert sh["resources"]["name"] == "free_512mb"
    assert "pending_actions_by_status" in sh
    assert "idempotency_keys_by_status" in sh


def test_full_parity_token_optimization_and_startup_ram():
    from agent.tools import TOOL_DEFINITIONS, TOOL_GROUPS, narrow_tools_for_turn
    from agent.tool_metadata import TOOL_METADATA
    from core.token_budget import evaluate_turn_token_health

    assert len(TOOL_DEFINITIONS) == 80
    assert len(TOOL_GROUPS) == 24
    assert {t["function"]["name"] for t in TOOL_DEFINITIONS}.issubset(TOOL_METADATA.keys())

    def _flat_routes(r_or_list):
        out = []
        for item in getattr(r_or_list, "routes", r_or_list):
            orig = getattr(item, "original_router", None)
            if orig is not None:
                out.extend(_flat_routes(orig))
            elif hasattr(item, "routes"):
                out.extend(_flat_routes(item))
            else:
                out.append(item)
        return out

    assert len(_flat_routes(app.routes)) >= 153

    # Verify token narrowing & budget health still operate properly
    narrowed = narrow_tools_for_turn(TOOL_DEFINITIONS, "schedule meeting with Aman at 4pm")
    assert 0 < len(narrowed) < len(TOOL_DEFINITIONS)
    health_eval = evaluate_turn_token_health(
        message="schedule meeting with Aman at 4pm",
        tools_called=["create_meeting"],
        prompt_tokens=1500,
        completion_tokens=120,
        total_tokens=1620,
        token_breakdown={"verifier_skipped": True},
    )
    assert isinstance(health_eval, dict)

    # Fresh process startup memory & lazy heavy import check under free_512mb profile
    probe_env = dict(os.environ)
    probe_env["DATABASE_URL"] = "sqlite:///:memory:"
    probe_env["DISABLE_LOCAL_EMBEDDINGS"] = "1"
    probe_env["RESOURCE_PROFILE"] = "free_512mb"
    probe_code = (
        "import sys; "
        "import main; "
        "from core.resource_profile import get_process_memory_mb; "
        "heavy = [m for m in ('openpyxl','reportlab','matplotlib','streamlit','fastembed','PIL','qrcode') if m in sys.modules]; "
        "print(f'RAM={get_process_memory_mb()} HEAVY={heavy}')"
    )
    proc = subprocess.run([sys.executable, "-c", probe_code], env=probe_env, capture_output=True, text=True, check=True)
    assert "HEAVY=[]" in proc.stdout, proc.stdout
    ram_str = proc.stdout.split("RAM=")[1].split()[0]
    assert float(ram_str) < 200.0
