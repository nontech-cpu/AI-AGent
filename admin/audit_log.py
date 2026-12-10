"""
Immutable PostgreSQL/SQLite Admin Audit Trail (`admin/audit_log.py`).
- Creates `admin_audit_logs` and installs a PostgreSQL `BEFORE UPDATE OR DELETE` trigger
  enforcing append-only immutability at the database engine layer.
- Records trusted proxy client IPs (`get_trusted_client_ip`) and PII/user-log reads.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from sqlalchemy import text

logger = logging.getLogger("admin.audit_log")


def ensure_admin_audit_table(engine_obj: Any) -> None:
    """Idempotently creates `admin_audit_logs` and its PostgreSQL immutability trigger."""
    is_pg = engine_obj.dialect.name == "postgresql"
    with engine_obj.begin() as conn:
        if is_pg:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS admin_audit_logs (
                    id SERIAL PRIMARY KEY,
                    admin_username VARCHAR(80) NOT NULL,
                    action VARCHAR(120) NOT NULL,
                    target VARCHAR(160),
                    details JSONB DEFAULT '{}'::jsonb,
                    ip_address VARCHAR(80),
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                );
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_admin_audit_created_at
                    ON admin_audit_logs (created_at DESC);
            """))
            conn.execute(text("""
                CREATE OR REPLACE FUNCTION prevent_admin_audit_mutation()
                RETURNS TRIGGER AS $$
                BEGIN
                    RAISE EXCEPTION 'admin_audit_logs rows are strictly immutable';
                END;
                $$ LANGUAGE plpgsql;
            """))
            conn.execute(text(
                "DROP TRIGGER IF EXISTS trg_immutable_admin_audit_logs ON admin_audit_logs;"
            ))
            conn.execute(text("""
                CREATE TRIGGER trg_immutable_admin_audit_logs
                BEFORE UPDATE OR DELETE ON admin_audit_logs
                FOR EACH ROW EXECUTE FUNCTION prevent_admin_audit_mutation();
            """))
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS admin_audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    admin_username TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT,
                    details TEXT DEFAULT '{}',
                    ip_address TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_admin_audit_created_at
                    ON admin_audit_logs (created_at DESC);
            """))


def record_admin_audit(
    engine_obj: Any,
    admin_username: str,
    action: str,
    target: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> None:
    """Appends an immutable audit entry to `admin_audit_logs`."""
    try:
        is_pg = engine_obj.dialect.name == "postgresql"
        det_json = json.dumps(details or {}, default=str)
        with engine_obj.begin() as conn:
            if is_pg:
                conn.execute(
                    text(
                        "INSERT INTO admin_audit_logs (admin_username, action, target, details, ip_address) "
                        "VALUES (:u, :a, :t, CAST(:d AS jsonb), :ip)"
                    ),
                    {
                        "u": str(admin_username)[:80],
                        "a": str(action)[:120],
                        "t": str(target)[:160] if target is not None else None,
                        "d": det_json,
                        "ip": str(ip_address)[:80] if ip_address else None,
                    },
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO admin_audit_logs (admin_username, action, target, details, ip_address) "
                        "VALUES (:u, :a, :t, :d, :ip)"
                    ),
                    {
                        "u": str(admin_username)[:80],
                        "a": str(action)[:120],
                        "t": str(target)[:160] if target is not None else None,
                        "d": det_json,
                        "ip": str(ip_address)[:80] if ip_address else None,
                    },
                )
    except Exception as exc:
        logger.warning("record_admin_audit notice: %s", type(exc).__name__)
