"""
Phase 4 Migration: Frontier Memorae Architecture
- Structured Memory Bubbles (everything, work, travel, health, finance)
- Memories table extension for Multimodal Assets, OCR text, and pgvector cosine search
- User MCP Servers Registry table
Idempotent across Neon PostgreSQL and SQLite.
"""
import logging
import os
import sys
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

logger = logging.getLogger("db_migrations.phase4")

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_BUBBLES = [
    ("everything", "Everything", "#6366F1", "Inbox"),
    ("work", "Work & Projects", "#3B82F6", "Briefcase"),
    ("travel", "Travel & Transit", "#EC4899", "Plane"),
    ("health", "Health & Fitness", "#10B981", "Heart"),
    ("finance", "Finance & Bills", "#F59E0B", "CreditCard"),
]

_PHASE4_APPLIED_ENGINES: set[int] = set()


def log(msg):
    logger.debug(msg)


def ensure_phase4_frontier_schema(engine_obj) -> None:
    """
    Idempotent runtime initializer for Phase 4 Frontier tables (`memory_bubbles`,
    multimodal `memories` columns, and `user_mcp_servers`). Safe across PostgreSQL
    (with or without pgvector) and SQLite, using isolated transactions per DDL group.
    """
    if engine_obj is None or id(engine_obj) in _PHASE4_APPLIED_ENGINES:
        return
    is_postgres = "postgresql" in engine_obj.dialect.name

    # 1. memory_bubbles
    with engine_obj.begin() as conn:
        if is_postgres:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS memory_bubbles (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    slug VARCHAR(64) NOT NULL,
                    name VARCHAR(128) NOT NULL,
                    color_hex VARCHAR(16) DEFAULT '#6366F1',
                    icon_name VARCHAR(64) DEFAULT 'Folder',
                    created_at TIMESTAMPTZ DEFAULT now(),
                    CONSTRAINT unique_user_bubble_slug UNIQUE(user_id, slug)
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_memory_bubbles_user ON memory_bubbles(user_id);"))
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS memory_bubbles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    slug TEXT NOT NULL,
                    name TEXT NOT NULL,
                    color_hex TEXT DEFAULT '#6366F1',
                    icon_name TEXT DEFAULT 'Folder',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, slug)
                );
            """))

    # 2. Extend memories table cleanly
    columns_to_add = [
        ("bubble_slug", "VARCHAR(64) DEFAULT 'everything'" if is_postgres else "TEXT DEFAULT 'everything'"),
        ("title", "TEXT"),
        ("url", "TEXT"),
        ("image_url", "TEXT"),
        ("ocr_extracted_text", "TEXT"),
        ("ai_summary", "TEXT"),
        ("tags", "JSONB DEFAULT '[]'::jsonb" if is_postgres else "TEXT DEFAULT '[]'"),
    ]
    for col_name, col_type in columns_to_add:
        try:
            with engine_obj.begin() as conn:
                if is_postgres:
                    conn.execute(text(f"ALTER TABLE memories ADD COLUMN IF NOT EXISTS {col_name} {col_type};"))
                else:
                    existing = {r[1] for r in conn.execute(text("PRAGMA table_info(memories)")).fetchall()}
                    if existing and col_name not in existing:
                        conn.execute(text(f"ALTER TABLE memories ADD COLUMN {col_name} {col_type};"))
        except Exception:
            pass

    if is_postgres:
        try:
            with engine_obj.begin() as conn:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_memories_bubble_user ON memories(user_id, bubble_slug);"))
        except Exception:
            pass
        try:
            with engine_obj.begin() as conn:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_memories_embedding ON memories USING hnsw (embedding vector_cosine_ops);"))
        except Exception:
            pass

    # 3. user_mcp_servers
    with engine_obj.begin() as conn:
        if is_postgres:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS user_mcp_servers (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    server_name VARCHAR(128) NOT NULL,
                    server_url TEXT NOT NULL,
                    auth_token TEXT,
                    is_active BOOLEAN DEFAULT true,
                    tools_cache JSONB DEFAULT '[]'::jsonb,
                    created_at TIMESTAMPTZ DEFAULT now(),
                    updated_at TIMESTAMPTZ DEFAULT now(),
                    CONSTRAINT unique_user_mcp_server UNIQUE(user_id, server_name)
                );
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_mcp_user ON user_mcp_servers(user_id);"))
        else:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS user_mcp_servers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    server_name TEXT NOT NULL,
                    server_url TEXT NOT NULL,
                    auth_token TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    tools_cache TEXT DEFAULT '[]',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, server_name)
                );
            """))

    # 4. Seed default memory bubbles for existing users
    try:
        with engine_obj.begin() as conn:
            if is_postgres:
                conn.execute(text("""
                    INSERT INTO memory_bubbles (user_id, slug, name, color_hex, icon_name)
                    SELECT u.id, d.slug, d.name, d.color_hex, d.icon_name
                    FROM users u
                    CROSS JOIN (
                        VALUES
                            ('everything', 'Everything', '#6366F1', 'Inbox'),
                            ('work', 'Work & Projects', '#3B82F6', 'Briefcase'),
                            ('travel', 'Travel & Transit', '#EC4899', 'Plane'),
                            ('health', 'Health & Fitness', '#10B981', 'Heart'),
                            ('finance', 'Finance & Bills', '#F59E0B', 'CreditCard')
                    ) AS d(slug, name, color_hex, icon_name)
                    ON CONFLICT (user_id, slug) DO NOTHING;
                """))
            else:
                users = conn.execute(text("SELECT id FROM users")).fetchall()
                for (u_id,) in users:
                    for slug, name, color, icon in DEFAULT_BUBBLES:
                        conn.execute(text("""
                            INSERT OR IGNORE INTO memory_bubbles (user_id, slug, name, color_hex, icon_name)
                            VALUES (:u, :s, :n, :c, :i);
                        """), {"u": u_id, "s": slug, "n": name, "c": color, "i": icon})
    except Exception:
        pass

    _PHASE4_APPLIED_ENGINES.add(id(engine_obj))


def run_migration():
    load_dotenv()
    db_url = os.getenv("DATABASE_URL", "sqlite:///peculiar.db")
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)
    eng = create_engine(db_url)
    ensure_phase4_frontier_schema(eng)


if __name__ == "__main__":
    run_migration()
    print("Phase 4 Frontier Memorae migration complete!")
