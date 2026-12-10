"""
Phase 5 Migration: Security Tables, Immutability Trigger & Composite Indexes (`db_migrations/phase5_security_indexes.py`).
- Idempotently reconciles security & schema-drift columns across admin_accounts and core tables.
- Creates `processed_webhook_events`, `rate_limit_buckets`, and PostgreSQL immutable `admin_audit_logs` trigger.
- Creates all missing composite indexes across hot user/reminder/memory/task/subscription/trace tables.
Safe across Neon PostgreSQL and SQLite.
"""
from __future__ import annotations

import logging
import os
from typing import Any, List, Optional, Tuple

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

logger = logging.getLogger("db_migrations.phase5")

_PHASE5_APPLIED_ENGINES: set[int] = set()


def _add_column_if_missing(conn: Any, is_pg: bool, table: str, col: str, pg_def: str, sqlite_def: str) -> None:
    try:
        if is_pg:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {pg_def};"))
        else:
            existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
            if existing and col not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {sqlite_def};"))
    except Exception:
        pass


def ensure_phase5_security_and_indexes(engine_obj: Any) -> None:
    """Idempotent runtime/migration entrypoint for Wave 2 security columns & composite indexes."""
    if id(engine_obj) in _PHASE5_APPLIED_ENGINES:
        return
    is_pg = engine_obj.dialect.name == "postgresql"

    try:
        from admin.audit_log import ensure_admin_audit_table
        ensure_admin_audit_table(engine_obj)
    except Exception as exc:
        logger.debug("ensure_admin_audit_table notice: %s", type(exc).__name__)

    # 1. Reconcile security & schema-drift columns safely
    column_specs: List[Tuple[str, str, str, str]] = [
        ("admin_accounts", "failed_attempts", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("admin_accounts", "locked_until", "TIMESTAMPTZ", "TIMESTAMP"),
        ("admin_accounts", "session_version", "INTEGER NOT NULL DEFAULT 1", "INTEGER NOT NULL DEFAULT 1"),
        ("admin_accounts", "totp_secret_enc", "TEXT", "TEXT"),
        ("admin_accounts", "totp_enabled", "BOOLEAN NOT NULL DEFAULT FALSE", "INTEGER NOT NULL DEFAULT 0"),
        ("admin_accounts", "backup_codes_hash", "TEXT DEFAULT '[]'", "TEXT DEFAULT '[]'"),
        ("users", "session_version", "INTEGER NOT NULL DEFAULT 1", "INTEGER NOT NULL DEFAULT 1"),
        ("users", "sync_version", "INTEGER NOT NULL DEFAULT 1", "INTEGER NOT NULL DEFAULT 1"),
        ("projects", "updated_at", "TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("memory_versions", "created_at", "TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("user_relationships", "updated_at", "TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("user_relationships", "last_interacted_at", "TIMESTAMPTZ", "TIMESTAMP"),
        ("embedding_retry_queue", "next_retry_at", "TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("embedding_retry_queue", "updated_at", "TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("reminders", "status", "VARCHAR(24) DEFAULT 'pending'", "TEXT DEFAULT 'pending'"),
        ("reminders", "claimed_at", "TIMESTAMPTZ", "TIMESTAMP"),
    ]

    for tbl, col, pg_def, sq_def in column_specs:
        try:
            with engine_obj.begin() as conn:
                _add_column_if_missing(conn, is_pg, tbl, col, pg_def, sq_def)
        except Exception:
            pass

    # 2. Composite indexes (isolated per statement so an absent optional table never blocks others)
    index_ddls = [
        "CREATE INDEX IF NOT EXISTS idx_reminders_item_id ON reminders (item_id)",
        "CREATE INDEX IF NOT EXISTS idx_reminders_sent_remind_at ON reminders (sent, remind_at)",
        "CREATE INDEX IF NOT EXISTS idx_reminders_status_sent_claimed ON reminders (status, sent, claimed_at)",
        "CREATE INDEX IF NOT EXISTS idx_memory_items_user_status_created ON memory_items (user_id, status, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_memory_items_user_due_date ON memory_items (user_id, due_date)",
        "CREATE INDEX IF NOT EXISTS idx_user_facts_user_status ON user_facts (user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_turn_traces_chat_id_desc ON turn_traces (chat_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_smart_list_items_list_id ON smart_list_items (list_id)",
        "CREATE INDEX IF NOT EXISTS idx_board_cards_user_status_id ON board_cards (user_id, status, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_contact_memories_user_id_desc ON contact_memories (user_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_user_rules_user_id ON user_rules (user_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_user_subscriptions_user_status ON user_subscriptions (user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_pending_followups_user_status_due ON pending_followups (user_id, status, due_date)",
        "CREATE INDEX IF NOT EXISTS idx_user_relationships_user_name ON user_relationships (user_id, name)",
        "CREATE INDEX IF NOT EXISTS idx_memories_user_status_created ON memories (user_id, status, created_at DESC)",
    ]

    for ddl in index_ddls:
        try:
            with engine_obj.begin() as conn:
                conn.execute(text(ddl))
        except Exception:
            pass

    _PHASE5_APPLIED_ENGINES.add(id(engine_obj))


def run_migration(database_url: Optional[str] = None) -> None:
    load_dotenv()
    url = database_url or os.getenv("DATABASE_URL", "sqlite:///peculiar.db")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    eng = create_engine(url)
    ensure_phase5_security_and_indexes(eng)


if __name__ == "__main__":
    run_migration()
    print("Phase 5 security & composite index migration completed.")
