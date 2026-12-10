"""
PeculiarAI Cognitive Memory Store (Phase 2)
PostgreSQL-backed CRUD operations for Entities, Aliases, and Layered Memories.
Supports Hybrid Vector (pgvector) + Trigram (pg_trgm) retrieval with fastembed embeddings.
Includes transparent fallback and SQLite-compatibility for test suite isolation.
"""
import os
import json
import logging
import difflib
import time
import re
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple, Union
from sqlalchemy import text
import db
import core.timeutil as timeutil
from timing import IST

logger = logging.getLogger("peculiar_memory")

_EMBED_MODEL = None
_SQLITE_INIT_DONE = False

def _init_sqlite_if_needed():
    global _SQLITE_INIT_DONE
    if _SQLITE_INIT_DONE:
        return
    if db.engine.dialect.name == "sqlite":
        with db.engine.connect() as conn:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS entities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    entity_type TEXT DEFAULT 'person',
                    primary_alias TEXT,
                    attributes TEXT DEFAULT '{}',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS entity_aliases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id INTEGER NOT NULL,
                    alias TEXT NOT NULL,
                    alias_clean TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    memory_type TEXT DEFAULT 'episodic',
                    subject_entity_id INTEGER,
                    content TEXT NOT NULL,
                    structured TEXT DEFAULT '{}',
                    status TEXT DEFAULT 'active',
                    source_type TEXT DEFAULT 'chat',
                    embedding TEXT,
                    superseded_by INTEGER,
                    valid_from TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    valid_to TIMESTAMP,
                    importance INTEGER DEFAULT 3,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS conversation_summaries (
                    user_id INTEGER PRIMARY KEY,
                    summary TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS measurements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    subject_entity_id INTEGER,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    unit TEXT,
                    measured_at TIMESTAMP NOT NULL,
                    context TEXT,
                    source_memory_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS commitments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    subject_entity_id INTEGER,
                    title TEXT NOT NULL,
                    description TEXT,
                    target_date TEXT,
                    condition_type TEXT NOT NULL DEFAULT 'date',
                    condition_details TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    nudge_count INTEGER NOT NULL DEFAULT 0,
                    max_nudges INTEGER NOT NULL DEFAULT 3,
                    last_nudged_at TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS failed_extractions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    raw_text TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    attempts INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS working_contexts (
                    chat_id BIGINT PRIMARY KEY,
                    active_project TEXT,
                    current_topic TEXT,
                    current_task TEXT,
                    last_connector TEXT,
                    document_context TEXT,
                    pending_action TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    objective TEXT,
                    tech_stack TEXT,
                    architecture TEXT,
                    current_tasks TEXT,
                    decisions TEXT,
                    status TEXT DEFAULT 'active',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS memory_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    old_content TEXT NOT NULL,
                    new_content TEXT NOT NULL,
                    change_reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS identity_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_chat_id INTEGER UNIQUE NOT NULL,
                    canonical_chat_id INTEGER NOT NULL,
                    label TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS embedding_retry_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id INTEGER,
                    attempts INTEGER DEFAULT 0,
                    last_error TEXT,
                    status TEXT DEFAULT 'pending',
                    next_retry_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.commit()
    _SQLITE_INIT_DONE = True


def _get_embedding_model():
    """Lazy load FastEmbed embedding model (sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2, 384 dimensions)."""
    # Cloud / Render environment or 512 MB tier: NEVER load heavy ONNX model into 512 MB RAM
    from core.resource_profile import is_local_ml_allowed
    if os.getenv("GEMINI_API_KEY") or os.getenv("RENDER") or not is_local_ml_allowed():
        return None
    global _EMBED_MODEL
    if _EMBED_MODEL is None:
        try:
            from fastembed import TextEmbedding
            _EMBED_MODEL = TextEmbedding(model_name="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
        except Exception as exc:
            logger.warning(f"FastEmbed load error (falling back to trigram search): {exc}")
            _EMBED_MODEL = False
    return _EMBED_MODEL if _EMBED_MODEL is not False else None


from core.cache import BoundedTTLCache

_EMBED_QUERY_CACHE = BoundedTTLCache("memory.embed_query", maxsize=512, ttl=1800)
_EMBED_SESSION = None
_EMBED_MODEL_COOLDOWNS = BoundedTTLCache("memory.embed_model_cooldowns", maxsize=64, ttl=3600)


def _get_embed_session():
    global _EMBED_SESSION
    if _EMBED_SESSION is None:
        import requests
        _EMBED_SESSION = requests.Session()
    return _EMBED_SESSION


def _embed_with_gemini(content: str, is_query: bool = False) -> Optional[List[float]]:
    """Generates 384-dimensional vector embedding using Google Gemini Cloud API with model + backup-key failover."""
    keys = []
    for k in (os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_BACKUP")):
        if k and k.strip() and k.strip() not in keys:
            keys.append(k.strip())
    if not keys:
        return None
    import hashlib
    sess = _get_embed_session()
    text_clean = content.strip()
    now_ts = time.time()
    for api_key in keys:
        key_fp = hashlib.sha256(api_key.encode()).hexdigest()[:10]
        for model_name in ("gemini-embedding-001", "gemini-embedding-2-preview"):
            if _EMBED_MODEL_COOLDOWNS.get((key_fp, model_name), 0) > now_ts:
                continue
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:embedContent?key={api_key}"
                payload = {
                    "model": f"models/{model_name}",
                    "content": {"parts": [{"text": text_clean}]},
                    "outputDimensionality": 384
                }
                res = sess.post(url, json=payload, timeout=1.5)
                if res.status_code == 200:
                    data = res.json()
                    values = data.get("embedding", {}).get("values")
                    if values and len(values) == 384:
                        return values
                elif res.status_code in (401, 403):
                    _EMBED_MODEL_COOLDOWNS[(key_fp, "gemini-embedding-001")] = now_ts + 300.0
                    _EMBED_MODEL_COOLDOWNS[(key_fp, "gemini-embedding-2-preview")] = now_ts + 300.0
                    break  # Credential itself is unauthorized; move to backup key
                elif res.status_code == 429:
                    _EMBED_MODEL_COOLDOWNS[(key_fp, model_name)] = now_ts + 90.0
                    continue  # Try next embedding model on same key before moving to backup key
                elif res.status_code == 404:
                    _EMBED_MODEL_COOLDOWNS[(key_fp, model_name)] = now_ts + 3600.0
                    continue
            except Exception as exc:
                logger.debug(f"Gemini embedding ({model_name}) error: {exc}")
    return None

def embed_text(content: str, is_query: bool = False) -> Optional[List[float]]:
    """Generates 384-dimensional dense vector embedding or returns None on error."""
    if not content or not content.strip():
        return None
    cache_key = (content.strip().lower(), is_query)
    if cache_key in _EMBED_QUERY_CACHE:
        return _EMBED_QUERY_CACHE[cache_key]

    # 1. Primary: Cloud Gemini 384-dim embeddings (0 MB RAM on Render)
    vec = _embed_with_gemini(content, is_query=is_query)
    if vec and len(vec) == 384:
        if len(_EMBED_QUERY_CACHE) > 1000:
            _EMBED_QUERY_CACHE.clear()
        _EMBED_QUERY_CACHE[cache_key] = vec
        return vec

    # 2. Secondary fallback: Local FastEmbed (only if Gemini not available and local allowed)
    model = _get_embedding_model()
    if model:
        try:
            prefix = "query: " if is_query else "passage: "
            embeddings = list(model.embed([f"{prefix}{content.strip()}"]))
            if embeddings:
                vec = embeddings[0].tolist()
                if vec and len(vec) == 384:
                    if len(_EMBED_QUERY_CACHE) > 1000:
                        _EMBED_QUERY_CACHE.clear()
                    _EMBED_QUERY_CACHE[cache_key] = vec
                    return vec
                else:
                    logger.warning(f"embed_text dimension mismatch: expected 384, got {len(vec) if vec else 0}")
        except Exception as exc:
            logger.warning(f"embed_text error: {exc}")

    # Deterministic test harness fallback when external cloud embedding API is unavailable/rate-limited
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("USE_FAKE_LLM", "0") in ("1", "true"):
        import hashlib, math, random
        digest = hashlib.sha256(content.strip().encode()).digest()
        rng = random.Random(digest)
        raw_vec = [rng.gauss(0.0, 1.0) for _ in range(384)]
        norm = math.sqrt(sum(x * x for x in raw_vec)) or 1.0
        normalized = [x / norm for x in raw_vec]
        if len(_EMBED_QUERY_CACHE) > 1000:
            _EMBED_QUERY_CACHE.clear()
        _EMBED_QUERY_CACHE[cache_key] = normalized
        return normalized

    return None


def embed_texts_batch(contents: List[str], is_query: bool = False) -> List[Optional[List[float]]]:
    """
    Batch-generates 384-dimensional embeddings via Gemini :batchEmbedContents in a single HTTP request,
    falling back to per-item embed_text() if offline or partially unfulfilled.
    """
    if not contents:
        return []
    results: List[Optional[List[float]]] = [None] * len(contents)
    missing_indices: List[int] = []
    for idx, text_val in enumerate(contents):
        if not text_val or not text_val.strip():
            continue
        ck = (text_val.strip().lower(), is_query)
        if ck in _EMBED_QUERY_CACHE:
            results[idx] = _EMBED_QUERY_CACHE[ck]
        else:
            missing_indices.append(idx)

    if not missing_indices:
        return results

    keys = []
    for k in (os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_BACKUP")):
        if k and k.strip() and k.strip() not in keys:
            keys.append(k.strip())

    if keys:
        import hashlib
        sess = _get_embed_session()
        now_ts = time.time()
        for chunk_start in range(0, len(missing_indices), 16):
            chunk_idxs = [i for i in missing_indices[chunk_start:chunk_start + 16] if results[i] is None]
            if not chunk_idxs:
                continue
            for api_key in keys:
                key_fp = hashlib.sha256(api_key.encode()).hexdigest()[:10]
                done_chunk = False
                for model_name in ("gemini-embedding-001", "gemini-embedding-2-preview"):
                    if _EMBED_MODEL_COOLDOWNS.get((key_fp, model_name), 0) > now_ts:
                        continue
                    try:
                        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:batchEmbedContents?key={api_key}"
                        reqs = [
                            {
                                "model": f"models/{model_name}",
                                "content": {"parts": [{"text": contents[i].strip()}]},
                                "outputDimensionality": 384,
                            }
                            for i in chunk_idxs
                        ]
                        res = sess.post(url, json={"requests": reqs}, timeout=5.0)
                        if res.status_code == 200:
                            embs = res.json().get("embeddings") or []
                            if len(embs) == len(chunk_idxs):
                                for pos, orig_idx in enumerate(chunk_idxs):
                                    vals = (embs[pos] or {}).get("values")
                                    if vals and len(vals) == 384:
                                        results[orig_idx] = vals
                                        ck = (contents[orig_idx].strip().lower(), is_query)
                                        if len(_EMBED_QUERY_CACHE) > 1000:
                                            _EMBED_QUERY_CACHE.clear()
                                        _EMBED_QUERY_CACHE[ck] = vals
                                done_chunk = True
                                break
                        elif res.status_code in (401, 403):
                            _EMBED_MODEL_COOLDOWNS[(key_fp, "gemini-embedding-001")] = now_ts + 300.0
                            _EMBED_MODEL_COOLDOWNS[(key_fp, "gemini-embedding-2-preview")] = now_ts + 300.0
                            break
                        elif res.status_code == 429:
                            _EMBED_MODEL_COOLDOWNS[(key_fp, model_name)] = now_ts + 90.0
                            continue
                        elif res.status_code == 404:
                            _EMBED_MODEL_COOLDOWNS[(key_fp, model_name)] = now_ts + 3600.0
                            continue
                    except Exception as exc:
                        logger.debug(f"Gemini batchEmbedContents ({model_name}) error: {exc}")
                if done_chunk:
                    break

    for idx in missing_indices:
        if results[idx] is None and contents[idx] and contents[idx].strip():
            results[idx] = embed_text(contents[idx], is_query=is_query)

    return results


_RESOLVED_USER_ID_CACHE = BoundedTTLCache("memory.resolved_uid", maxsize=512, ttl=1800)
_MEASUREMENTS_CACHE = BoundedTTLCache("memory.measurements", maxsize=256, ttl=300)
_CORE_PROFILE_CACHE = BoundedTTLCache("memory.core_profile", maxsize=512, ttl=300)
_CONV_SUMMARY_CACHE = BoundedTTLCache("memory.conv_summary", maxsize=512, ttl=300)
_WORKING_CTX_CACHE = BoundedTTLCache("memory.working_ctx", maxsize=512, ttl=300)
_RECENT_ACTIONS_CACHE = BoundedTTLCache("memory.recent_actions", maxsize=512, ttl=180)
_PROJECTS_CACHE = BoundedTTLCache("memory.projects", maxsize=512, ttl=300)

def enqueue_embedding_retry(memory_id: int, error_msg: str = "Pending embedding"):
    """Enqueues a memory ID into embedding_retry_queue for background processing."""
    _init_sqlite_if_needed()
    try:
        with db.engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO embedding_retry_queue (memory_id, last_error, status, created_at, updated_at)
                VALUES (:mid, :err, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """), {"mid": memory_id, "err": error_msg[:400]})
    except Exception as exc:
        logger.warning(f"Failed to enqueue embedding retry for memory {memory_id}: {exc}")


def process_embedding_retry_queue(batch_size: int = 10) -> int:
    """
    Processes pending items from embedding_retry_queue with exponential backoff and retry tracking.
    Returns count of successfully embedded memories.
    """
    _init_sqlite_if_needed()
    is_pg = db.engine.dialect.name == "postgresql"
    processed = 0

    try:
        with db.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT q.id, q.memory_id, q.attempts, m.content, m.user_id
                FROM embedding_retry_queue q
                JOIN memories m ON m.id = q.memory_id
                WHERE q.status = 'pending' AND q.attempts < 5
                ORDER BY q.created_at ASC
                LIMIT :lim
            """), {"lim": batch_size}).fetchall()
    except Exception as exc:
        logger.warning(f"Error querying embedding_retry_queue: {exc}")
        return 0

    for q_id, mem_id, attempts, mem_content, uid in rows:
        try:
            emb = embed_text(mem_content)
            if emb and len(emb) == 384:
                with db.engine.begin() as conn:
                    if is_pg:
                        conn.execute(text("""
                            UPDATE memories SET embedding = CAST(:emb AS vector), updated_at = CURRENT_TIMESTAMP
                            WHERE id = :mid
                        """), {"mid": mem_id, "emb": str(emb)})
                    else:
                        conn.execute(text("""
                            UPDATE memories SET embedding = :emb, updated_at = CURRENT_TIMESTAMP
                            WHERE id = :mid
                        """), {"mid": mem_id, "emb": json.dumps(emb)})
                    conn.execute(text("""
                        UPDATE embedding_retry_queue
                        SET status = 'completed', updated_at = CURRENT_TIMESTAMP
                        WHERE id = :qid
                    """), {"qid": q_id})
                processed += 1
                logger.info(f"Successfully processed embedding retry for memory {mem_id}")
            else:
                with db.engine.begin() as conn:
                    conn.execute(text("""
                        UPDATE embedding_retry_queue
                        SET attempts = attempts + 1, last_error = 'Embedding returned None or dimension mismatch', updated_at = CURRENT_TIMESTAMP
                        WHERE id = :qid
                    """), {"qid": q_id})
        except Exception as exc:
            with db.engine.begin() as conn:
                conn.execute(text("""
                    UPDATE embedding_retry_queue
                    SET attempts = attempts + 1, last_error = :err, updated_at = CURRENT_TIMESTAMP
                    WHERE id = :qid
                """), {"qid": q_id, "err": str(exc)[:400]})
            logger.warning(f"Embedding retry failed for memory {mem_id} (attempt {attempts+1}): {exc}")

    return processed


def backfill_null_embeddings() -> int:
    """Enqueues all active memories with NULL embedding into embedding_retry_queue and processes them."""
    _init_sqlite_if_needed()
    try:
        with db.engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO embedding_retry_queue (memory_id, status, created_at, updated_at)
                SELECT m.id, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                FROM memories m
                WHERE m.embedding IS NULL AND m.status = 'active'
                  AND NOT EXISTS (
                      SELECT 1 FROM embedding_retry_queue q WHERE q.memory_id = m.id
                  )
            """))
    except Exception as exc:
        logger.warning(f"Error backfilling null embeddings: {exc}")
    return process_embedding_retry_queue(batch_size=50)


def invalidate_memory_caches(user_id: Optional[int] = None):
    """Invalidates core profile, working context, recent actions, projects, summary, and retrieval caches."""
    global _CORE_PROFILE_CACHE, _CONV_SUMMARY_CACHE, _RECENT_ACTIONS_CACHE, _PROJECTS_CACHE, _WORKING_CTX_CACHE
    if user_id is not None:
        _CORE_PROFILE_CACHE.pop(user_id, None)
        _CONV_SUMMARY_CACHE.pop(user_id, None)
        _PROJECTS_CACHE.pop(user_id, None)
        _WORKING_CTX_CACHE.pop(user_id, None)
        for k in list(_RECENT_ACTIONS_CACHE.keys()):
            if k[0] == user_id:
                _RECENT_ACTIONS_CACHE.pop(k, None)
        for k in list(_MEASUREMENTS_CACHE.keys()):
            if k[0] == user_id:
                _MEASUREMENTS_CACHE.pop(k, None)
    else:
        _CORE_PROFILE_CACHE.clear()
        _CONV_SUMMARY_CACHE.clear()
        _WORKING_CTX_CACHE.clear()
        _RECENT_ACTIONS_CACHE.clear()
        _PROJECTS_CACHE.clear()
        _MEASUREMENTS_CACHE.clear()
        _EMBED_MODEL_COOLDOWNS.clear()

    try:
        import memory.retrieval as _ret
        if hasattr(_ret, "_MEM_CTX_CACHE"):
            _ret._MEM_CTX_CACHE.clear()
    except Exception:
        pass



def resolve_user_id(chat_id_or_user_id: int) -> int:
    """Resolves telegram_chat_id or direct user_id into the internal users.id primary key."""
    # Fast path if already resolved as internal users.id
    if chat_id_or_user_id in _RESOLVED_USER_ID_CACHE:
        return _RESOLVED_USER_ID_CACHE[chat_id_or_user_id]
    try:
        from db import canonical_chat_id
        chat_id_or_user_id = canonical_chat_id(chat_id_or_user_id)
    except Exception:
        pass

    if chat_id_or_user_id in _RESOLVED_USER_ID_CACHE:
        return _RESOLVED_USER_ID_CACHE[chat_id_or_user_id]

    _init_sqlite_if_needed()
    with db.engine.connect() as conn:
        try:
            row = conn.execute(
                text(
                    "SELECT id FROM users WHERE telegram_chat_id = :c OR id = :c "
                    "ORDER BY CASE WHEN telegram_chat_id = :c THEN 0 ELSE 1 END LIMIT 1"
                ),
                {"c": chat_id_or_user_id}
            ).fetchone()
            if row:
                uid_val = int(row[0])
                _RESOLVED_USER_ID_CACHE[chat_id_or_user_id] = uid_val
                _RESOLVED_USER_ID_CACHE[uid_val] = uid_val
                return uid_val
        except Exception:
            pass


    # Ensure user exists in users table to satisfy foreign key constraints
    try:
        db.ensure_user(chat_id_or_user_id)
        with db.engine.connect() as conn:
            row3 = conn.execute(
                text("SELECT id FROM users WHERE telegram_chat_id = :c"),
                {"c": chat_id_or_user_id}
            ).fetchone()
            if row3:
                return row3[0]
    except Exception:
        pass

    # If user table not present or empty, fallback to chat_id_or_user_id as user_id
    return chat_id_or_user_id


# ---------------------------------------------------------------------------
# L5: Entity Knowledge Graph & Aliases
# ---------------------------------------------------------------------------

def save_entity(
    user_id: int,
    name: str,
    entity_type: str = "person",
    primary_alias: Optional[str] = None,
    attributes: Optional[Dict[str, Any]] = None
) -> int:
    """
    Inserts or updates an entity (person, company, project) and registers default aliases.
    Returns the entity_id.
    """
    _init_sqlite_if_needed()
    clean_name = name.strip()
    attrs_json = json.dumps(attributes or {})
    p_alias = primary_alias.strip() if primary_alias else None
    is_pg = db.engine.dialect.name == "postgresql"

    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, attributes FROM entities WHERE user_id = :uid AND lower(name) = lower(:name)"),
            {"uid": user_id, "name": clean_name}
        ).fetchone()

        if row:
            entity_id = row[0]
            raw_attrs = row[1]
            existing_attrs = json.loads(raw_attrs) if isinstance(raw_attrs, str) else (raw_attrs or {})
            if attributes:
                existing_attrs.update(attributes)

            if is_pg:
                conn.execute(
                    text("""
                        UPDATE entities
                        SET attributes = CAST(:attrs AS jsonb),
                            primary_alias = COALESCE(:p_alias, primary_alias),
                            entity_type = :entity_type,
                            updated_at = now()
                        WHERE id = :id
                    """),
                    {
                        "attrs": json.dumps(existing_attrs),
                        "p_alias": p_alias,
                        "entity_type": entity_type,
                        "id": entity_id
                    }
                )
            else:
                conn.execute(
                    text("""
                        UPDATE entities
                        SET attributes = :attrs,
                            primary_alias = COALESCE(:p_alias, primary_alias),
                            entity_type = :entity_type,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = :id
                    """),
                    {
                        "attrs": json.dumps(existing_attrs),
                        "p_alias": p_alias,
                        "entity_type": entity_type,
                        "id": entity_id
                    }
                )
        else:
            if is_pg:
                res = conn.execute(
                    text("""
                        INSERT INTO entities (user_id, name, entity_type, primary_alias, attributes)
                        VALUES (:uid, :name, :entity_type, :p_alias, CAST(:attrs AS jsonb))
                        RETURNING id
                    """),
                    {
                        "uid": user_id,
                        "name": clean_name,
                        "entity_type": entity_type,
                        "p_alias": p_alias,
                        "attrs": attrs_json
                    }
                )
                entity_id = res.fetchone()[0]
            else:
                conn.execute(
                    text("""
                        INSERT INTO entities (user_id, name, entity_type, primary_alias, attributes)
                        VALUES (:uid, :name, :entity_type, :p_alias, :attrs)
                    """),
                    {
                        "uid": user_id,
                        "name": clean_name,
                        "entity_type": entity_type,
                        "p_alias": p_alias,
                        "attrs": attrs_json
                    }
                )
                res = conn.execute(text("SELECT last_insert_rowid()"))
                entity_id = res.fetchone()[0]

        conn.commit()

    # Automatically register clean aliases
    add_entity_alias(entity_id, clean_name)
    if p_alias:
        add_entity_alias(entity_id, p_alias)

    # Register relational aliases if applicable (e.g. friend -> dost, frnd, yaar)
    RELATION_SYNONYMS = {
        "friend": ["dost", "frnd", "yaar", "mitra"],
        "dost": ["friend", "frnd", "yaar", "mitra"],
        "father": ["papa", "dad", "pitaji"],
        "papa": ["father", "dad", "pitaji"],
        "mother": ["mummy", "mom", "maa", "mataji"],
        "mummy": ["mother", "mom", "maa", "mataji"],
        "brother": ["bhai", "bro"],
        "bhai": ["brother", "bro"],
        "sister": ["behen", "didi"],
        "behen": ["sister", "didi"]
    }
    cn_low = clean_name.lower()
    if cn_low in RELATION_SYNONYMS:
        for syn in RELATION_SYNONYMS[cn_low]:
            add_entity_alias(entity_id, syn)

    parts = clean_name.split()
    if len(parts) > 1 and len(parts[0]) >= 3:
        add_entity_alias(entity_id, parts[0])

    invalidate_entity_cache(user_id)
    return entity_id


def add_entity_alias(entity_id: int, alias: str):
    """Adds a phonetic / typo-tolerant alias to an entity."""
    _init_sqlite_if_needed()
    clean_alias = alias.strip().lower()
    if not clean_alias:
        return

    is_pg = db.engine.dialect.name == "postgresql"
    with db.engine.connect() as conn:
        if is_pg:
            conn.execute(
                text("""
                    INSERT INTO entity_aliases (entity_id, alias, alias_clean)
                    VALUES (:eid, :alias, :clean)
                    ON CONFLICT (entity_id, alias_clean) DO NOTHING
                """),
                {"eid": entity_id, "alias": alias.strip(), "clean": clean_alias}
            )
        else:
            exists = conn.execute(
                text("SELECT id FROM entity_aliases WHERE entity_id = :eid AND alias_clean = :clean"),
                {"eid": entity_id, "clean": clean_alias}
            ).fetchone()
            if not exists:
                conn.execute(
                    text("INSERT INTO entity_aliases (entity_id, alias, alias_clean) VALUES (:eid, :alias, :clean)"),
                    {"eid": entity_id, "alias": alias.strip(), "clean": clean_alias}
                )
        conn.commit()


_USER_ENTITIES_CACHE = BoundedTTLCache("memory.entities", maxsize=512, ttl=300)

def invalidate_entity_cache(user_id: int):
    _USER_ENTITIES_CACHE.pop(user_id, None)


def find_entity(user_id: int, query: str, threshold: float = 0.22) -> Optional[Dict[str, Any]]:
    """
    Finds an entity by exact match, prefix, trigram similarity, or difflib fallback.
    Cached in-memory per user for 45s for ultra-fast (sub-millisecond) retrieval.
    """
    _init_sqlite_if_needed()
    q_clean = query.strip().lower()
    if not q_clean:
        return None

    now_ts = time.time()
    cached = _USER_ENTITIES_CACHE.get(user_id)
    if not cached or (now_ts - cached["ts"] > 300.0):
        try:
            with db.engine.connect() as conn:
                all_records = conn.execute(
                    text("""
                        SELECT e.id, e.name, e.entity_type, e.primary_alias, e.attributes, a.alias_clean
                        FROM entities e
                        LEFT JOIN entity_aliases a ON a.entity_id = e.id
                        WHERE e.user_id = :uid
                    """),
                    {"uid": user_id}
                ).fetchall()
            _USER_ENTITIES_CACHE[user_id] = {"ts": now_ts, "records": all_records}
        except Exception as exc:
            print("find_entity cache fetch error:", repr(exc))
            all_records = cached.get("records", []) if cached else []
    else:
        all_records = cached["records"]

    if not all_records:
        return None

    RELATION_SYNONYMS = {
        "dost": ["friend", "frnd", "yaar", "mitra"],
        "frnd": ["friend", "dost", "yaar"],
        "friend": ["dost", "frnd", "yaar", "mitra"],
        "papa": ["father", "dad", "pitaji"],
        "father": ["papa", "dad", "pitaji"],
        "mummy": ["mother", "mom", "maa", "mataji"],
        "mother": ["mummy", "mom", "maa", "mataji"],
        "bhai": ["brother", "bro"],
        "brother": ["bhai", "bro"],
        "sister": ["behen", "didi"],
        "behen": ["sister", "didi"]
    }
    candidate_queries = [q_clean] + RELATION_SYNONYMS.get(q_clean, [])

    # 1. Exact match on name, primary_alias, or alias_clean (including relation synonyms)
    for q_cand in candidate_queries:
        for r in all_records:
            name_l = (r[1] or "").lower()
            p_alias_l = (r[3] or "").lower()
            alias_l = (r[5] or "").lower()
            if q_cand in (name_l, p_alias_l, alias_l):
                raw_attrs = r[4]
                attrs = json.loads(raw_attrs) if isinstance(raw_attrs, str) else (raw_attrs or {})
                return {
                    "id": r[0],
                    "name": r[1],
                    "entity_type": r[2],
                    "primary_alias": r[3],
                    "attributes": attrs,
                    "match_similarity": 1.0
                }

    # 2. Fuzzy / Difflib match on all alias strings
    alias_dict = {}
    for r in all_records:
        if r[5]: alias_dict[r[5].lower()] = r
        if r[1]: alias_dict[r[1].lower()] = r
        if r[3]: alias_dict[r[3].lower()] = r

    close_matches = difflib.get_close_matches(q_clean, alias_dict.keys(), n=1, cutoff=0.68)
    if close_matches:
        best_rec = alias_dict[close_matches[0]]
        raw_attrs = best_rec[4]
        attrs = json.loads(raw_attrs) if isinstance(raw_attrs, str) else (raw_attrs or {})
        return {
            "id": best_rec[0],
            "name": best_rec[1],
            "entity_type": best_rec[2],
            "primary_alias": best_rec[3],
            "attributes": attrs,
            "match_similarity": 0.85
        }

    return None


def list_entities(user_id: int, entity_type: Optional[str] = None) -> List[Dict[str, Any]]:
    """Returns all entities saved for a user."""
    _init_sqlite_if_needed()
    query_str = "SELECT id, name, entity_type, primary_alias, attributes FROM entities WHERE user_id = :uid"
    params = {"uid": user_id}
    if entity_type:
        query_str += " AND entity_type = :etype"
        params["etype"] = entity_type
    query_str += " ORDER BY name ASC"

    with db.engine.connect() as conn:
        rows = conn.execute(text(query_str), params).fetchall()
        entities = []
        for r in rows:
            raw_attrs = r[4]
            attrs = json.loads(raw_attrs) if isinstance(raw_attrs, str) else (raw_attrs or {})
            entities.append({
                "id": r[0],
                "name": r[1],
                "entity_type": r[2],
                "primary_alias": r[3],
                "attributes": attrs
            })
        return entities


# ---------------------------------------------------------------------------
# Unified Cognitive Memories (L1, L2, L3, L4, L5)
# ---------------------------------------------------------------------------

def save_memory_item(
    user_id: int,
    content: str,
    memory_type: str = "episodic",
    subject_entity_id: Optional[int] = None,
    structured: Optional[Dict[str, Any]] = None,
    status: str = "active",
    source_type: str = "chat",
    superseded_by: Optional[int] = None,
    valid_from: Optional[Any] = None,
    valid_to: Optional[Any] = None,
    importance: int = 3
) -> int:
    """
    Stores a memory item with an automatic 384-dim dense embedding and versioning metadata.
    """
    _init_sqlite_if_needed()
    clean_content = content.strip()
    struct_json = json.dumps(structured or {})
    emb = embed_text(clean_content)
    is_pg = db.engine.dialect.name == "postgresql"

    with db.engine.connect() as conn:
        if is_pg:
            if emb:
                res = conn.execute(
                    text("""
                        INSERT INTO memories (
                            user_id, memory_type, subject_entity_id, content,
                            structured, status, source_type, embedding,
                            superseded_by, valid_from, valid_to, importance
                        ) VALUES (
                            :uid, :mtype, :eid, :content,
                            CAST(:struct AS jsonb), :status, :source, CAST(:emb AS vector),
                            :sup_by, COALESCE(:vfrom, CURRENT_TIMESTAMP), :vto, :imp
                        ) RETURNING id
                    """),
                    {
                        "uid": user_id,
                        "mtype": memory_type,
                        "eid": subject_entity_id,
                        "content": clean_content,
                        "struct": struct_json,
                        "status": status,
                        "source": source_type,
                        "emb": str(emb),
                        "sup_by": superseded_by,
                        "vfrom": valid_from,
                        "vto": valid_to,
                        "imp": importance
                    }
                )
            else:
                res = conn.execute(
                    text("""
                        INSERT INTO memories (
                            user_id, memory_type, subject_entity_id, content,
                            structured, status, source_type,
                            superseded_by, valid_from, valid_to, importance
                        ) VALUES (
                            :uid, :mtype, :eid, :content,
                            CAST(:struct AS jsonb), :status, :source,
                            :sup_by, COALESCE(:vfrom, CURRENT_TIMESTAMP), :vto, :imp
                        ) RETURNING id
                    """),
                    {
                        "uid": user_id,
                        "mtype": memory_type,
                        "eid": subject_entity_id,
                        "content": clean_content,
                        "struct": struct_json,
                        "status": status,
                        "source": source_type,
                        "sup_by": superseded_by,
                        "vfrom": valid_from,
                        "vto": valid_to,
                        "imp": importance
                    }
                )
            mem_id = res.fetchone()[0]
        else:
            conn.execute(
                text("""
                    INSERT INTO memories (
                        user_id, memory_type, subject_entity_id, content,
                        structured, status, source_type, embedding,
                        superseded_by, valid_from, valid_to, importance
                    ) VALUES (
                        :uid, :mtype, :eid, :content,
                        :struct, :status, :source, :emb,
                        :sup_by, COALESCE(:vfrom, CURRENT_TIMESTAMP), :vto, :imp
                    )
                """),
                {
                    "uid": user_id,
                    "mtype": memory_type,
                    "eid": subject_entity_id,
                    "content": clean_content,
                    "struct": struct_json,
                    "status": status,
                    "source": source_type,
                    "emb": json.dumps(emb) if emb else None,
                    "sup_by": superseded_by,
                    "vfrom": valid_from,
                    "vto": valid_to,
                    "imp": importance
                }
            )
            res = conn.execute(text("SELECT last_insert_rowid()"))
            mem_id = res.fetchone()[0]

        conn.commit()
        if emb is None:
            enqueue_embedding_retry(mem_id, "Initial embedding returned None")
        invalidate_memory_caches(user_id)
        return mem_id


def save_measurement(
    user_id: int,
    metric: str,
    value: float,
    unit: Optional[str],
    measured_at: datetime,
    subject_entity_id: Optional[int] = None,
    context: Optional[str] = None,
    source_memory_id: Optional[int] = None
) -> int:
    """Stores a structured numerical health or physical measurement."""
    _init_sqlite_if_needed()
    is_pg = db.engine.dialect.name == "postgresql"
    with db.engine.begin() as conn:
        if is_pg:
            res = conn.execute(
                text("""
                    INSERT INTO measurements (
                        user_id, subject_entity_id, metric, value, unit, measured_at, context, source_memory_id
                    ) VALUES (
                        :uid, :eid, :metric, :val, :unit, :mat, :ctx, :smid
                    ) RETURNING id
                """),
                {
                    "uid": user_id, "eid": subject_entity_id, "metric": metric.lower().strip(),
                    "val": float(value), "unit": unit.strip() if unit else None,
                    "mat": measured_at, "ctx": context, "smid": source_memory_id
                }
            )
            return res.fetchone()[0]
        else:
            if hasattr(measured_at, "strftime"):
                mat_str = measured_at.strftime("%Y-%m-%d %H:%M:%S")
            else:
                mat_str = str(measured_at).replace("T", " ")[:19]

            conn.execute(
                text("""
                    INSERT INTO measurements (
                        user_id, subject_entity_id, metric, value, unit, measured_at, context, source_memory_id
                    ) VALUES (
                        :uid, :eid, :metric, :val, :unit, :mat, :ctx, :smid
                    )
                """),
                {
                    "uid": user_id, "eid": subject_entity_id, "metric": metric.lower().strip(),
                    "val": float(value), "unit": unit.strip() if unit else None,
                    "mat": mat_str,
                    "ctx": context, "smid": source_memory_id
                }
            )
            res = conn.execute(text("SELECT last_insert_rowid()"))
            return res.fetchone()[0]


_PG_MEAS_COMPAT: Optional[bool] = None
_PG_WC_COMPAT: Optional[bool] = None

def _has_pg_column(table_name: str, col_name: str) -> bool:
    try:
        with db.engine.connect() as conn:
            row = conn.execute(
                text("SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = :c LIMIT 1"),
                {"t": table_name, "c": col_name}
            ).first()
            return bool(row)
    except Exception:
        return False


def get_measurements(
    user_id: int,
    metric: Optional[str] = None,
    subject_entity_id: Optional[int] = None,
    date_from: Optional[Any] = None,
    date_to: Optional[Any] = None,
    limit: int = 10
) -> List[Dict[str, Any]]:
    """Retrieves structured measurements via exact SQL lookup."""
    global _PG_MEAS_COMPAT
    now_ts = time.time()
    ck = (user_id, metric, subject_entity_id, str(date_from), str(date_to), limit)
    if ck in _MEASUREMENTS_CACHE and (now_ts - _MEASUREMENTS_CACHE[ck]["ts"] < 120.0):
        return _MEASUREMENTS_CACHE[ck]["data"]
    _init_sqlite_if_needed()
    if db.engine.dialect.name == "postgresql":
        if _PG_MEAS_COMPAT is None:
            _PG_MEAS_COMPAT = _has_pg_column("measurements", "metric")
        if not _PG_MEAS_COMPAT:
            _MEASUREMENTS_CACHE[ck] = {"ts": now_ts, "data": []}
            return []
    where_clauses = ["m.user_id = :uid"]
    params: Dict[str, Any] = {"uid": user_id, "lim": limit}
    if metric:
        where_clauses.append("LOWER(m.metric) = :metric")
        params["metric"] = metric.lower().strip()
    if subject_entity_id is not None:
        where_clauses.append("m.subject_entity_id = :eid")
        params["eid"] = subject_entity_id
    if date_from:
        d_val = str(date_from).replace("T", " ")
        if len(d_val) == 10:
            d_val = f"{d_val} 00:00:00"
        where_clauses.append("m.measured_at >= :dfrom")
        params["dfrom"] = d_val
    if date_to:
        d_val = str(date_to).replace("T", " ")
        if len(d_val) == 10:
            d_val = f"{d_val} 23:59:59"
        where_clauses.append("m.measured_at <= :dto")
        params["dto"] = d_val

    sql = f"""
        SELECT m.id, m.metric, m.value, m.unit, m.measured_at, m.context, e.name as subject_name
        FROM measurements m
        LEFT JOIN entities e ON e.id = m.subject_entity_id
        WHERE {" AND ".join(where_clauses)}
        ORDER BY m.measured_at DESC
        LIMIT :lim
    """
    with db.engine.connect() as conn:
        rows = conn.execute(text(sql), params).fetchall()
        res_list = [
            {
                "id": r[0],
                "metric": r[1],
                "value": float(r[2]) if r[2] is not None else 0.0,
                "unit": r[3],
                "measured_at": str(r[4]),
                "context": r[5],
                "subject": r[6] or "User",
                "subject_name": r[6] or "User"
            }
            for r in rows
        ]
        _MEASUREMENTS_CACHE[ck] = {"ts": now_ts, "data": res_list}
        return res_list


def search_memories_hybrid(
    user_id: int,
    query: str,
    limit: int = 5,
    memory_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    min_score: float = 0.015
) -> List[Dict[str, Any]]:
    """
    Executes hybrid search via Reciprocal Rank Fusion (RRF, k=60):
    dense vector cosine ops + full-text search (tsvector) + trigram similarity (pg_trgm) + recency boost.
    On SQLite: ranks by content similarity using SequenceMatcher + recency boost.
    """
    _init_sqlite_if_needed()
    q_clean = query.strip()
    if not q_clean:
        return []

    is_pg = db.engine.dialect.name == "postgresql"

    if is_pg:
        q_emb = embed_text(q_clean, is_query=True)
        with db.engine.connect() as conn:
            if q_emb:
                sql = """
                    WITH vector_ranked AS (
                        SELECT m.id,
                               ROW_NUMBER() OVER (ORDER BY m.embedding <=> CAST(:q_emb AS vector) ASC) as v_rank
                        FROM memories m
                        WHERE m.user_id = :uid AND m.status = 'active' AND m.valid_to IS NULL AND m.valid_to IS NULL
                          AND (CAST(:mtype AS text) IS NULL OR m.memory_type = CAST(:mtype AS text))
                          AND (CAST(:eid AS integer) IS NULL OR m.subject_entity_id = CAST(:eid AS integer))
                        LIMIT 25
                    ),
                    fts_ranked AS (
                        SELECT m.id,
                               ROW_NUMBER() OVER (ORDER BY ts_rank_cd(m.tsv, plainto_tsquery('english', :query)) DESC) as f_rank
                        FROM memories m
                        WHERE m.user_id = :uid AND m.status = 'active' AND m.valid_to IS NULL AND m.valid_to IS NULL
                          AND m.tsv @@ plainto_tsquery('english', :query)
                          AND (CAST(:mtype AS text) IS NULL OR m.memory_type = CAST(:mtype AS text))
                          AND (CAST(:eid AS integer) IS NULL OR m.subject_entity_id = CAST(:eid AS integer))
                        LIMIT 25
                    ),
                    trgm_ranked AS (
                        SELECT m.id,
                               ROW_NUMBER() OVER (ORDER BY similarity(m.content, :query) DESC) as t_rank
                        FROM memories m
                        WHERE m.user_id = :uid AND m.status = 'active' AND m.valid_to IS NULL AND m.valid_to IS NULL
                          AND similarity(m.content, :query) > 0.08
                          AND (CAST(:mtype AS text) IS NULL OR m.memory_type = CAST(:mtype AS text))
                          AND (CAST(:eid AS integer) IS NULL OR m.subject_entity_id = CAST(:eid AS integer))
                        LIMIT 25
                    ),
                    candidates AS (
                        SELECT id FROM vector_ranked
                        UNION
                        SELECT id FROM fts_ranked
                        UNION
                        SELECT id FROM trgm_ranked
                    )
                    SELECT m.id, m.memory_type, m.content, m.structured, m.status,
                           m.created_at, e.name AS entity_name,
                           (
                               COALESCE(1.0 / (60.0 + vr.v_rank), 0.0) +
                               COALESCE(1.0 / (60.0 + fr.f_rank), 0.0) +
                               COALESCE(1.0 / (60.0 + tr.t_rank), 0.0) +
                               (0.040 / (1.0 + GREATEST(EXTRACT(EPOCH FROM (NOW() - m.created_at)), 0.0) / 86400.0)) +
                               (0.005 * COALESCE(m.importance, 3))
                           ) AS score
                    FROM candidates c
                    JOIN memories m ON m.id = c.id
                    LEFT JOIN entities e ON e.id = m.subject_entity_id
                    LEFT JOIN vector_ranked vr ON vr.id = c.id
                    LEFT JOIN fts_ranked fr ON fr.id = c.id
                    LEFT JOIN trgm_ranked tr ON tr.id = c.id
                    ORDER BY score DESC
                    LIMIT :lim
                """
                params = {
                    "uid": user_id,
                    "q_emb": str(q_emb),
                    "query": q_clean,
                    "mtype": memory_type,
                    "eid": entity_id,
                    "lim": limit
                }
            else:
                sql = """
                    SELECT m.id, m.memory_type, m.content, m.structured, m.status,
                           m.created_at, e.name AS entity_name,
                           (similarity(m.content, :query) + (0.015 / (1.0 + EXTRACT(EPOCH FROM (NOW() - m.created_at)) / 86400.0))) AS score
                    FROM memories m
                    LEFT JOIN entities e ON e.id = m.subject_entity_id
                    WHERE m.user_id = :uid
                      AND m.status = 'active'
                      AND m.valid_to IS NULL
                      AND similarity(m.content, :query) > 0.08
                      AND (CAST(:mtype AS text) IS NULL OR m.memory_type = CAST(:mtype AS text))
                      AND (CAST(:eid AS integer) IS NULL OR m.subject_entity_id = CAST(:eid AS integer))
                    ORDER BY score DESC
                    LIMIT :lim
                """
                params = {
                    "uid": user_id,
                    "query": q_clean,
                    "mtype": memory_type,
                    "eid": entity_id,
                    "lim": limit
                }

            rows = conn.execute(text(sql), params).fetchall()
            return [
                {
                    "id": r[0],
                    "memory_type": r[1],
                    "content": r[2],
                    "structured": r[3] if isinstance(r[3], dict) else {},
                    "status": r[4],
                    "created_at": str(r[5]),
                    "entity_name": r[6],
                    "score": float(r[7]) if r[7] is not None else 0.0
                }
                for r in rows
                if (float(r[7]) if r[7] is not None else 0.0) >= min_score
            ]
    else:
        # SQLite dialect fallback (for tests)
        with db.engine.connect() as conn:
            rows = conn.execute(
                text("""
                    SELECT m.id, m.memory_type, m.content, m.structured, m.status,
                           m.created_at, e.name AS entity_name, COALESCE(m.importance, 3) AS importance
                    FROM memories m
                    LEFT JOIN entities e ON e.id = m.subject_entity_id
                    WHERE m.user_id = :uid AND m.status = 'active' AND m.valid_to IS NULL
                """),
                {"uid": user_id}
            ).fetchall()

            scored = []
            for r in rows:
                if memory_type and r[1] != memory_type:
                    continue
                content = r[2]
                score = difflib.SequenceMatcher(None, q_clean.lower(), content.lower()).ratio()
                if q_clean.lower() in content.lower():
                    score += 0.5
                score += 0.05 * (r[7] if len(r) > 7 and r[7] else 3)
                raw_struct = r[3]
                struct = json.loads(raw_struct) if isinstance(raw_struct, str) else (raw_struct or {})
                scored.append({
                    "id": r[0],
                    "memory_type": r[1],
                    "content": content,
                    "structured": struct,
                    "status": r[4],
                    "created_at": str(r[5]),
                    "entity_name": r[6],
                    "score": score
                })
            scored = [s for s in scored if s["score"] >= min_score]
            scored.sort(key=lambda x: x["score"], reverse=True)
            return scored[:limit]


def get_commitments_for_user(user_id: int, entity_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Retrieves all active promises, commitments, and deliverables."""
    _init_sqlite_if_needed()
    is_pg = db.engine.dialect.name == "postgresql"

    with db.engine.connect() as conn:
        if is_pg:
            sql = """
                SELECT m.id, m.content, m.structured, m.created_at, e.name AS entity_name, e.id AS entity_id
                FROM memories m
                LEFT JOIN entities e ON e.id = m.subject_entity_id
                WHERE m.user_id = :uid
                  AND m.memory_type = 'commitment'
                  AND m.status = 'active'
                  AND (CAST(:eid AS integer) IS NULL OR m.subject_entity_id = CAST(:eid AS integer))
                ORDER BY m.created_at DESC
            """
            params = {"uid": user_id, "eid": entity_id}
        else:
            sql = """
                SELECT m.id, m.content, m.structured, m.created_at, e.name AS entity_name, e.id AS entity_id
                FROM memories m
                LEFT JOIN entities e ON e.id = m.subject_entity_id
                WHERE m.user_id = :uid
                  AND m.memory_type = 'commitment'
                  AND m.status = 'active'
                ORDER BY m.created_at DESC
            """
            params = {"uid": user_id}

        rows = conn.execute(text(sql), params).fetchall()
        commitments = []
        for r in rows:
            if entity_id and r[5] != entity_id:
                continue
            raw_struct = r[2]
            struct = json.loads(raw_struct) if isinstance(raw_struct, str) else (raw_struct or {})
            commitments.append({
                "id": r[0],
                "commitment": r[1],
                "structured": struct,
                "created_at": str(r[3]),
                "contact_name": r[4] or "General",
                "entity_id": r[5]
            })
        return commitments


# (Legacy duplicate update_commitment_status removed)


# ---------------------------------------------------------------------------
# L4: Semantic Facts & Preferences
# ---------------------------------------------------------------------------

def save_user_semantic_fact(user_id: int, fact: str, category: str = "general") -> int:
    """Saves a permanent fact or life detail about the user."""
    return save_memory_item(
        user_id=user_id,
        content=fact,
        memory_type="semantic_fact",
        structured={"category": category},
        status="active"
    )


_FACTS_CACHE = BoundedTTLCache("memory.facts", maxsize=512, ttl=300)

def get_user_semantic_facts(user_id: int, category: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves saved life facts and preferences."""
    import time as _pytime
    now_ts = _pytime.time()
    ck = (user_id, category)
    if ck in _FACTS_CACHE and (now_ts < _FACTS_CACHE[ck]["exp"]):
        return _FACTS_CACHE[ck]["data"]

    _init_sqlite_if_needed()
    with db.engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT id, content, structured, created_at
                FROM memories
                WHERE user_id = :uid
                  AND memory_type = 'semantic_fact'
                  AND status = 'active'
                ORDER BY created_at DESC
            """),
            {"uid": user_id}
        ).fetchall()

        facts = []
        for r in rows:
            raw_struct = r[2]
            struct = json.loads(raw_struct) if isinstance(raw_struct, str) else (raw_struct or {})
            if category and struct.get("category") != category:
                continue
            facts.append({
                "id": r[0],
                "fact": r[1],
                "category": struct.get("category", "general"),
                "created_at": str(r[3])
            })
        _FACTS_CACHE[ck] = {"exp": now_ts + 120.0, "data": facts}
        return facts


# ---------------------------------------------------------------------------
# Phase 2: Memory Consolidation, Versioning & User Controls
# ---------------------------------------------------------------------------

def consolidate_and_save_fact(
    user_id: int,
    content: str,
    subject_entity_id: Optional[int] = None,
    memory_type: str = "semantic_fact",
    structured: Optional[Dict[str, Any]] = None,
    importance: int = 3
) -> Tuple[str, Optional[int]]:
    """
    Consolidates new candidate fact against existing memories for the same user and subject:
    - NOOP: If an identical or highly similar fact (>0.88 similarity / exact content) is already active.
    - UPDATE: If the new fact supersedes an older fact (similarity > 0.52).
              Marks old fact valid_to = now, superseded_by = new_id.
    - ADD: If genuinely new knowledge.
    Returns (action, memory_id).
    """
    _init_sqlite_if_needed()
    clean_content = content.strip()
    is_pg = db.engine.dialect.name == "postgresql"
    emb = embed_text(clean_content, is_query=False)

    # Check for active existing memories for this user & subject
    with db.engine.connect() as conn:
        if is_pg and emb:
            existing_rows = conn.execute(text("""
                SELECT id, content, (1.0 - (embedding <=> CAST(:emb AS vector))) as sim
                FROM memories
                WHERE user_id = :uid AND status = 'active' AND valid_to IS NULL
                  AND (CAST(:eid AS integer) IS NULL OR subject_entity_id = CAST(:eid AS integer))
                ORDER BY sim DESC
                LIMIT 5
            """), {"uid": user_id, "eid": subject_entity_id, "emb": str(emb)}).fetchall()
        else:
            rows = conn.execute(text("""
                SELECT id, content FROM memories
                WHERE user_id = :uid AND status = 'active' AND valid_to IS NULL
            """), {"uid": user_id}).fetchall()
            existing_rows = []
            for r in rows:
                sim = difflib.SequenceMatcher(None, clean_content.lower(), r[1].lower()).ratio()
                words_new = set(re.findall(r'\w+', clean_content.lower()))
                words_old = set(re.findall(r'\w+', r[1].lower()))
                overlap = len(words_new & words_old) / max(len(words_new | words_old), 1)
                effective_sim = max(sim, overlap)
                existing_rows.append((r[0], r[1], effective_sim))
            existing_rows.sort(key=lambda x: x[2], reverse=True)

    # 1. NOOP: Exact match or similarity >= 0.95
    if existing_rows:
        top_id, top_content, top_sim = existing_rows[0]
        if top_sim >= 0.95 or clean_content.lower() == top_content.lower():
            return ("NOOP", top_id)

        # 2. UPDATE: If similarity is moderately high (>= 0.45)
        if top_sim >= 0.45:
            new_id = save_memory_item(
                user_id=user_id,
                content=clean_content,
                memory_type=memory_type,
                subject_entity_id=subject_entity_id,
                structured=structured,
                importance=importance
            )
            with db.engine.begin() as w_conn:
                w_conn.execute(text("""
                    UPDATE memories
                    SET valid_to = CURRENT_TIMESTAMP, superseded_by = :nid, status = 'superseded'
                    WHERE id = :oid
                """), {"nid": new_id, "oid": top_id})
            return ("UPDATE", new_id)

    # 3. ADD: Genuinely new fact
    new_id = save_memory_item(
        user_id=user_id,
        content=clean_content,
        memory_type=memory_type,
        subject_entity_id=subject_entity_id,
        structured=structured,
        importance=importance
    )
    return ("ADD", new_id)


def get_active_memories(user_id: int) -> List[Dict[str, Any]]:
    """Lists all active memories (valid_to IS NULL) grouped by subject with IDs."""
    _init_sqlite_if_needed()
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT m.id, m.content, m.memory_type, m.importance, m.created_at, e.name AS subject_name
            FROM memories m
            LEFT JOIN entities e ON e.id = m.subject_entity_id
            WHERE m.user_id = :uid AND m.status = 'active' AND m.valid_to IS NULL
            ORDER BY m.subject_entity_id NULLS FIRST, m.importance DESC, m.created_at DESC
        """), {"uid": user_id}).fetchall()
        return [
            {
                "id": r[0],
                "content": r[1],
                "memory_type": r[2],
                "importance": r[3] if len(r) > 3 and r[3] is not None else 3,
                "created_at": str(r[4])[:10],
                "subject": r[5] or "User"
            }
            for r in rows
        ]


def forget_memory(user_id: int, id_or_keyword: str) -> bool:
    """
    Physical privacy wipe for active memories matching ID or keyword.
    Removes rows AND vector embeddings from memories and clears associated retry queue items and caches.
    """
    _init_sqlite_if_needed()
    deleted_count = 0
    clean = id_or_keyword.strip()

    with db.engine.begin() as conn:
        if clean.isdigit():
            conn.execute(text("DELETE FROM embedding_retry_queue WHERE memory_id = :mid"), {"mid": int(clean)})
            res = conn.execute(text("""
                DELETE FROM memories
                WHERE user_id = :uid AND id = :mid
            """), {"uid": user_id, "mid": int(clean)})
            deleted_count = res.rowcount or 0
        else:
            conn.execute(text("""
                DELETE FROM embedding_retry_queue
                WHERE memory_id IN (
                    SELECT id FROM memories WHERE user_id = :uid AND LOWER(content) LIKE :kw
                )
            """), {"uid": user_id, "kw": f"%{clean.lower()}%"})
            res = conn.execute(text("""
                DELETE FROM memories
                WHERE user_id = :uid AND LOWER(content) LIKE :kw
            """), {"uid": user_id, "kw": f"%{clean.lower()}%"})
            deleted_count = res.rowcount or 0

        # Also purge matching legacy user_facts to prevent legacy resurrection
        try:
            if not clean.isdigit():
                conn.execute(text("""
                    DELETE FROM user_facts
                    WHERE user_id = :uid AND LOWER(fact) LIKE :kw
                """), {"uid": user_id, "kw": f"%{clean.lower()}%"})
        except Exception:
            pass

    invalidate_memory_caches(user_id)
    return deleted_count > 0


def _infer_entity_id_from_text(user_id: int, text_blob: str) -> Optional[int]:
    """Dynamically resolves a known entity ID from text using the user's entity table."""
    if not text_blob or not text_blob.strip():
        return None
    try:
        low_blob = text_blob.lower()
        # Ensure user entities cache is populated cleanly
        if user_id not in _USER_ENTITIES_CACHE:
            find_entity(user_id, "___warm_cache___")
        records = (_USER_ENTITIES_CACHE.get(user_id) or {}).get("records", [])
        best_eid = None
        best_len = 0
        for r in records:
            eid = r[0]
            candidates = [r[1], r[3], r[5]]
            for cand in candidates:
                c_clean = (cand or "").strip().lower()
                if len(c_clean) >= 3 and re.search(rf"\b{re.escape(c_clean)}\b", low_blob):
                    if len(c_clean) > best_len:
                        best_len = len(c_clean)
                        best_eid = eid
        return best_eid
    except Exception:
        return None


def record_action_event(
    chat_id_or_user_id: int,
    action_type: str,
    summary: str,
    details: Optional[Dict[str, Any]] = None,
    subject_name: Optional[str] = None,
    source_type: str = "action_ledger",
    source_id: Optional[str] = None,
    importance: int = 3
) -> int:
    """
    Enterprise Action-Ledger:
    Permanently records an action performed by the bot (e.g. sent email, meeting scheduled, file generated)
    into the cognitive memory ledger linked to the recipient/entity.
    Zero token bloat: Compact, structured, and indexed for instantaneous retrieval.
    Idempotent by (user_id, source_type, source_id).
    """
    _init_sqlite_if_needed()
    user_id = resolve_user_id(chat_id_or_user_id)
    entity_id = None
    if subject_name:
        try:
            ent = find_entity(user_id, subject_name)
            if ent:
                entity_id = ent.get("id")
        except Exception:
            pass
    if entity_id is None:
        entity_id = _infer_entity_id_from_text(user_id, f"{subject_name or ''} {summary}")

    struct_payload = {"action": action_type, **(details or {})}
    if source_id:
        struct_payload["source_id"] = str(source_id)

    # Idempotency check if source_id is provided
    if source_id:
        try:
            with db.engine.connect() as conn:
                is_pg = db.engine.dialect.name == "postgresql"
                if is_pg:
                    existing = conn.execute(
                        text("""
                            SELECT id FROM memories
                            WHERE user_id = :uid AND source_type = :stype
                              AND structured->>'source_id' = :sid
                            LIMIT 1
                        """),
                        {"uid": user_id, "stype": source_type, "sid": str(source_id)}
                    ).fetchone()
                else:
                    existing = conn.execute(
                        text("""
                            SELECT id FROM memories
                            WHERE user_id = :uid AND source_type = :stype
                              AND json_extract(structured, '$.source_id') = :sid
                            LIMIT 1
                        """),
                        {"uid": user_id, "stype": source_type, "sid": str(source_id)}
                    ).fetchone()
                if existing:
                    return existing[0]
        except Exception:
            pass

    return save_memory_item(
        user_id=user_id,
        content=summary,
        memory_type="event",
        subject_entity_id=entity_id,
        structured=struct_payload,
        importance=importance,
        source_type=source_type
    )


def get_recent_actions_for_user(
    chat_id_or_user_id: int,
    entity_id: Optional[int] = None,
    action_type: Optional[str] = None,
    limit: int = 4
) -> List[Dict[str, Any]]:
    """Retrieves most recent actions from the action ledger for this user or specific entity."""
    _init_sqlite_if_needed()
    user_id = resolve_user_id(chat_id_or_user_id)
    now_ts = time.time()
    ck = (user_id, entity_id, action_type, limit)
    cached = _RECENT_ACTIONS_CACHE.get(ck)
    if cached and (now_ts - cached["ts"] < 45.0):
        return cached["data"]

    with db.engine.connect() as conn:
        query = """
            SELECT m.id, m.content, m.structured, m.created_at, e.name as subject_name
            FROM memories m
            LEFT JOIN entities e ON m.subject_entity_id = e.id
            WHERE m.user_id = :uid AND m.memory_type IN ('event', 'action_event') AND m.status = 'active'
        """
        params = {"uid": user_id, "lim": limit}
        if entity_id:
            ent_row = conn.execute(
                text("SELECT name FROM entities WHERE id = :eid AND user_id = :uid"),
                {"eid": entity_id, "uid": user_id}
            ).fetchone()
            ent_name = (ent_row[0] or "").strip().lower() if ent_row else ""
            if len(ent_name) >= 3:
                query += " AND (m.subject_entity_id = :eid OR LOWER(m.content) LIKE :ename_pat)"
                params["eid"] = entity_id
                params["ename_pat"] = f"%{ent_name}%"
            else:
                query += " AND m.subject_entity_id = :eid"
                params["eid"] = entity_id
        if action_type:
            query += " AND (CAST(m.structured AS text) LIKE :atype)" if db.engine.dialect.name == "postgresql" else " AND m.structured LIKE :atype"
            params["atype"] = f"%{action_type}%"
        query += " ORDER BY m.created_at DESC LIMIT :lim"

        rows = conn.execute(text(query), params).fetchall()
        results = []
        for r in rows:
            struct_data = {}
            if r[2]:
                try:
                    struct_data = json.loads(r[2]) if isinstance(r[2], str) else dict(r[2])
                except Exception:
                    pass
            results.append({
                "id": r[0],
                "summary": r[1],
                "details": struct_data,
                "created_at": str(r[3]),
                "subject_name": r[4]
            })
        _RECENT_ACTIONS_CACHE[ck] = {"ts": now_ts, "data": results}
        return results


# ==============================================================================
# PHASE 1 & PHASE 2: MEMORY CONSOLIDATION, WORKING CONTEXT & PROJECTS
# ==============================================================================

def consolidate_memory_item(
    user_id: int,
    action: str,
    content: str,
    category: str = "general",
    memory_type: Optional[str] = None,
    importance: int = 3,
    confidence: float = 0.9,
    entity_id: Optional[int] = None,
    structured_extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Intelligent memory consolidation (Phase 3 single source of truth):
    - ADD: Insert distinct new memory with vector embedding and timestamps.
    - UPDATE: Supersede conflicting/outdated memory (valid_to=now, superseded_by=new_id), store history in memory_versions.
    - DELETE: Soft-delete outdated memory (status='deleted', valid_to=now).
    - NOOP: Ignore duplicate, greeting, or irrelevant small-talk.
    """
    _init_sqlite_if_needed()
    act = (action or "ADD").upper().strip()
    clean_c = content.strip()
    if not clean_c or act == "NOOP":
        return {"status": "noop", "message": "No-op or empty content ignored."}

    eff_mtype = memory_type or ("profile" if category in ("personal", "preference") or importance >= 4 else "semantic_fact")
    eff_importance = importance if importance != 3 else (5 if eff_mtype == "profile" else 3)

    # Duplicate check: check if exact or highly similar content already exists
    with db.engine.connect() as conn:
        existing = conn.execute(
            text("SELECT id, content FROM memories WHERE user_id = :uid AND status = 'active' AND valid_to IS NULL AND LOWER(content) = LOWER(:c) LIMIT 1"),
            {"uid": user_id, "c": clean_c}
        ).fetchone()
        if existing and act == "ADD":
            return {"status": "duplicate_skipped", "id": existing[0], "content": existing[1]}

    if act == "DELETE":
        with db.engine.connect() as conn:
            conn.execute(
                text("UPDATE memories SET status = 'deleted', valid_to = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE user_id = :uid AND valid_to IS NULL AND LOWER(content) LIKE LOWER(:c)"),
                {"uid": user_id, "c": f"%{clean_c[:30]}%"}
            )
            conn.commit()
            invalidate_memory_caches(user_id)
            return {"status": "deleted", "content": clean_c}

    if act == "UPDATE":
        with db.engine.connect() as conn:
            # Match existing active memory strictly by topic/entity/semantic similarity (never wildcard by memory_type!)
            candidate_rows = conn.execute(
                text("""
                    SELECT id, content, subject_entity_id, structured FROM memories
                    WHERE user_id = :uid AND status = 'active' AND valid_to IS NULL
                    ORDER BY id DESC LIMIT 25
                """),
                {"uid": user_id}
            ).fetchall()

            old_mem = None
            best_score = 0.0
            c_low = clean_c.lower()
            c_words = {w for w in re.findall(r"[a-zA-Z0-9\u0900-\u097F]+", c_low) if len(w) >= 3}
            cat_low = (category or "").strip().lower()
            for r in candidate_rows:
                cand_txt = (r[1] or "").strip()
                cand_low = cand_txt.lower()
                if entity_id is not None and r[2] == entity_id:
                    score = 0.90
                else:
                    seq = difflib.SequenceMatcher(None, c_low, cand_low).ratio()
                    cand_words = {w for w in re.findall(r"[a-zA-Z0-9\u0900-\u097F]+", cand_low) if len(w) >= 3}
                    overlap = len(c_words & cand_words) / max(1, min(len(c_words), len(cand_words))) if c_words and cand_words else 0.0
                    same_cat = (cat_low and cat_low != "general" and cat_low in str(r[3] or "").lower())
                    score = max(seq, overlap * 0.85) + (0.12 if same_cat else 0.0)
                if score >= 0.55 and score > best_score:
                    best_score = score
                    old_mem = (r[0], r[1])

            _upd_struct = {"category": category, "confidence": confidence}
            if isinstance(structured_extra, dict):
                _upd_struct.update({k: v for k, v in structured_extra.items() if v is not None})
            new_id = save_memory_item(
                user_id=user_id,
                content=clean_c,
                memory_type=eff_mtype,
                subject_entity_id=entity_id,
                structured=_upd_struct,
                importance=eff_importance
            )

            if old_mem:
                old_id, old_txt = old_mem[0], old_mem[1]
                conn.execute(
                    text("UPDATE memories SET superseded_by = :nid, valid_to = CURRENT_TIMESTAMP, status = 'archived' WHERE id = :oid"),
                    {"nid": new_id, "oid": old_id}
                )
                conn.execute(
                    text("INSERT INTO memory_versions (memory_id, user_id, old_content, new_content, change_reason) VALUES (:mid, :uid, :old_c, :new_c, :reason)"),
                    {"mid": new_id, "uid": user_id, "old_c": old_txt, "new_c": clean_c, "reason": "Consolidation UPDATE superseded old fact"}
                )
                conn.commit()
                invalidate_memory_caches(user_id)
                return {"status": "updated", "id": new_id, "superseded_id": old_id}
            else:
                conn.commit()
                invalidate_memory_caches(user_id)
                return {"status": "added", "id": new_id}

    # Default ADD
    _add_struct = {"category": category, "confidence": confidence}
    if isinstance(structured_extra, dict):
        _add_struct.update({k: v for k, v in structured_extra.items() if v is not None})
    new_id = save_memory_item(
        user_id=user_id,
        content=clean_c,
        memory_type=eff_mtype,
        subject_entity_id=entity_id,
        structured=_add_struct,
        importance=eff_importance
    )
    invalidate_memory_caches(user_id)
    return {"status": "added", "id": new_id}


def save_working_context(
    chat_id: int,
    active_project: Optional[str] = None,
    current_topic: Optional[str] = None,
    current_task: Optional[str] = None,
    last_connector: Optional[str] = None,
    document_context: Optional[str] = None,
    pending_action: Optional[Any] = None
) -> None:
    """Persists volatile working context into PostgreSQL/SQLite so context survives server restarts."""
    _init_sqlite_if_needed()
    is_pg = db.engine.dialect.name == "postgresql"
    p_json = json.dumps(pending_action) if pending_action is not None else None

    with db.engine.connect() as conn:
        if is_pg:
            conn.execute(text("""
                INSERT INTO working_contexts (chat_id, active_project, current_topic, current_task, last_connector, document_context, pending_action, updated_at)
                VALUES (:cid, :proj, :topic, :task, :conn, :doc, CAST(:pjson AS jsonb), CURRENT_TIMESTAMP)
                ON CONFLICT (chat_id) DO UPDATE SET
                    active_project = COALESCE(:proj, working_contexts.active_project),
                    current_topic = COALESCE(:topic, working_contexts.current_topic),
                    current_task = COALESCE(:task, working_contexts.current_task),
                    last_connector = COALESCE(:conn, working_contexts.last_connector),
                    document_context = COALESCE(:doc, working_contexts.document_context),
                    pending_action = CASE WHEN :pjson IS NOT NULL THEN CAST(:pjson AS jsonb) ELSE working_contexts.pending_action END,
                    updated_at = CURRENT_TIMESTAMP
            """), {
                "cid": chat_id, "proj": active_project, "topic": current_topic,
                "task": current_task, "conn": last_connector, "doc": document_context,
                "pjson": p_json
            })
        else:
            conn.execute(text("""
                INSERT INTO working_contexts (chat_id, active_project, current_topic, current_task, last_connector, document_context, pending_action, updated_at)
                VALUES (:cid, :proj, :topic, :task, :conn, :doc, :pjson, CURRENT_TIMESTAMP)
                ON CONFLICT (chat_id) DO UPDATE SET
                    active_project = COALESCE(:proj, working_contexts.active_project),
                    current_topic = COALESCE(:topic, working_contexts.current_topic),
                    current_task = COALESCE(:task, working_contexts.current_task),
                    last_connector = COALESCE(:conn, working_contexts.last_connector),
                    document_context = COALESCE(:doc, working_contexts.document_context),
                    pending_action = CASE WHEN :pjson IS NOT NULL THEN :pjson ELSE working_contexts.pending_action END,
                    updated_at = CURRENT_TIMESTAMP
            """), {
                "cid": chat_id, "proj": active_project, "topic": current_topic,
                "task": current_task, "conn": last_connector, "doc": document_context,
                "pjson": p_json
            })
        conn.commit()
        _WORKING_CTX_CACHE.pop(chat_id, None)


def get_working_context(chat_id: int) -> Dict[str, Any]:
    """Retrieves persistent working context across server restarts with short-TTL caching."""
    global _PG_WC_COMPAT
    now_ts = time.time()
    cached = _WORKING_CTX_CACHE.get(chat_id)
    if cached and (now_ts - cached["ts"] < 60.0):
        return cached["data"]
    _init_sqlite_if_needed()
    if db.engine.dialect.name == "postgresql":
        if _PG_WC_COMPAT is None:
            _PG_WC_COMPAT = _has_pg_column("working_contexts", "active_project")
        if not _PG_WC_COMPAT:
            _WORKING_CTX_CACHE[chat_id] = {"ts": now_ts, "data": {}}
            return {}
    with db.engine.connect() as conn:
        row = conn.execute(
            text("SELECT active_project, current_topic, current_task, last_connector, document_context, pending_action, updated_at FROM working_contexts WHERE chat_id = :cid"),
            {"cid": chat_id}
        ).fetchone()
        if not row:
            _WORKING_CTX_CACHE[chat_id] = {"ts": now_ts, "data": {}}
            return {}
        p_act = row[5]
        if isinstance(p_act, str):
            try:
                p_act = json.loads(p_act)
            except Exception:
                pass
        data = {
            "active_project": row[0],
            "current_topic": row[1],
            "current_task": row[2],
            "last_connector": row[3],
            "document_context": row[4],
            "pending_action": p_act,
            "updated_at": str(row[6]) if row[6] else None
        }
        _WORKING_CTX_CACHE[chat_id] = {"ts": now_ts, "data": data}
        return data


def save_project_context(
    user_id: int,
    name: str,
    objective: Optional[str] = None,
    tech_stack: Optional[str] = None,
    architecture: Optional[str] = None,
    current_tasks: Optional[str] = None,
    decisions: Optional[str] = None,
    status: str = "active"
) -> int:
    """Saves or updates a project memory compartment (name, tech stack, architecture, tasks)."""
    _init_sqlite_if_needed()
    clean_name = name.strip()
    with db.engine.connect() as conn:
        existing = conn.execute(
            text("SELECT id FROM projects WHERE user_id = :uid AND LOWER(name) = LOWER(:n)"),
            {"uid": user_id, "n": clean_name}
        ).fetchone()
        if existing:
            conn.execute(text("""
                UPDATE projects SET
                    objective = COALESCE(:obj, objective),
                    tech_stack = COALESCE(:tech, tech_stack),
                    architecture = COALESCE(:arch, architecture),
                    current_tasks = COALESCE(:tasks, current_tasks),
                    decisions = COALESCE(:dec, decisions),
                    status = :status,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :pid
            """), {
                "pid": existing[0], "obj": objective, "tech": tech_stack,
                "arch": architecture, "tasks": current_tasks, "dec": decisions, "status": status
            })
            conn.commit()
            _PROJECTS_CACHE.pop(user_id, None)
            return existing[0]
        else:
            if db.engine.dialect.name == "postgresql":
                res = conn.execute(text("""
                    INSERT INTO projects (user_id, name, objective, tech_stack, architecture, current_tasks, decisions, status)
                    VALUES (:uid, :n, :obj, :tech, :arch, :tasks, :dec, :status)
                    RETURNING id
                """), {
                    "uid": user_id, "n": clean_name, "obj": objective, "tech": tech_stack,
                    "arch": architecture, "tasks": current_tasks, "dec": decisions, "status": status
                })
                pid = res.scalar()
            else:
                conn.execute(text("""
                    INSERT INTO projects (user_id, name, objective, tech_stack, architecture, current_tasks, decisions, status)
                    VALUES (:uid, :n, :obj, :tech, :arch, :tasks, :dec, :status)
                """), {
                    "uid": user_id, "n": clean_name, "obj": objective, "tech": tech_stack,
                    "arch": architecture, "tasks": current_tasks, "dec": decisions, "status": status
                })
                pid = conn.execute(text("SELECT last_insert_rowid()")).scalar()
            conn.commit()
            _PROJECTS_CACHE.pop(user_id, None)
            return pid


def get_active_projects(user_id: int) -> List[Dict[str, Any]]:
    """Retrieves all active project compartments for user with short-TTL caching."""
    now_ts = time.time()
    cached = _PROJECTS_CACHE.get(user_id)
    if cached and (now_ts - cached["ts"] < 120.0):
        return cached["data"]
    _init_sqlite_if_needed()
    with db.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT id, name, objective, tech_stack, architecture, current_tasks, decisions, status, updated_at FROM projects WHERE user_id = :uid AND status = 'active' ORDER BY updated_at DESC"),
            {"uid": user_id}
        ).fetchall()
        res = [
            {
                "id": r[0], "name": r[1], "objective": r[2], "tech_stack": r[3],
                "architecture": r[4], "current_tasks": r[5], "decisions": r[6],
                "status": r[7], "updated_at": str(r[8]) if r[8] else None
            }
            for r in rows
        ]
        _PROJECTS_CACHE[user_id] = {"ts": now_ts, "data": res}
        return res


def search_project_memory(user_id: int, query: str, limit: int = 3) -> List[Dict[str, Any]]:
    """Semantic/keyword search across user's cached active project compartments."""
    _init_sqlite_if_needed()
    projects = get_active_projects(user_id)
    clean_q = query.strip().lower()
    if not clean_q:
        return projects[:limit]
    matched = [
        p for p in projects
        if any(clean_q in str(p.get(k) or "").lower() for k in ("name", "objective", "tech_stack", "architecture", "decisions"))
    ]
    return matched[:limit]



def normalize_fact_text(text_val: str) -> str:
    """Strips date prefixes, bullet markers, and trailing date anchors for comparison."""
    cleaned = re.sub(r"^\s*[•*-]\s*", "", (text_val or "").strip())
    cleaned = re.sub(r"^\d{4}-\d{2}-\d{2}:\s*", "", cleaned)
    cleaned = re.sub(r"\s*\(added \d{4}-\d{2}-\d{2}\)\s*$", "", cleaned)
    return cleaned.strip().lower()


def is_semantic_fact_duplicate(
    candidate_norm: str,
    candidate_tokens: set,
    seen_entries: list,
) -> bool:
    """Returns True if candidate overlaps semantically with any already-seen entry."""
    if not candidate_norm:
        return True
    for prev_norm, prev_toks in seen_entries:
        if candidate_norm == prev_norm:
            return True
        if min(len(candidate_norm), len(prev_norm)) >= 12 and (
            candidate_norm in prev_norm or prev_norm in candidate_norm
        ):
            return True
        if difflib.SequenceMatcher(None, candidate_norm, prev_norm).ratio() >= 0.80:
            return True
        min_len = min(len(candidate_tokens), len(prev_toks))
        if min_len >= 4 and (len(candidate_tokens & prev_toks) / min_len) >= 0.85:
            return True
    return False


def get_core_profile(user_id: int) -> str:
    """Loads deduplicated, temporally-anchored core user profile (budgeted to prevent context starvation)."""
    now_ts = time.time()
    if user_id in _CORE_PROFILE_CACHE and (now_ts - _CORE_PROFILE_CACHE[user_id]["ts"] < 300.0):
        return _CORE_PROFILE_CACHE[user_id]["data"]
    _init_sqlite_if_needed()
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT content, created_at FROM memories
            WHERE user_id = :uid AND status = 'active' AND valid_to IS NULL
              AND memory_type NOT IN ('event', 'action_event')
              AND (importance >= 4 OR memory_type IN ('preference', 'profile'))
            ORDER BY importance DESC, created_at DESC
            LIMIT 25
        """), {"uid": user_id}).fetchall()
        facts = []
        seen_entries = []
        for r in rows:
            c = (r[0] or "").strip()
            if not c:
                continue
            c_norm = normalize_fact_text(c)
            toks = set(re.findall(r"[a-zA-Z0-9]+", c_norm))
            if is_semantic_fact_duplicate(c_norm, toks, seen_entries):
                continue
            seen_entries.append((c_norm, toks))
            d = str(r[1])[:10] if r[1] else ""
            date_anchor = f" (added {d})" if d else ""
            facts.append(f"• {c}{date_anchor}")
            if len(facts) >= 8:
                break
        if not facts:
            _CORE_PROFILE_CACHE[user_id] = {"ts": now_ts, "data": ""}
            return ""
        res_profile = "\n".join(facts)
        # Keep core profile bounded (~750 chars) so recent actions and RAG results always fit
        if len(res_profile) > 750:
            res_profile = res_profile[:740].rsplit("\n", 1)[0] + "\n• ..."
        _CORE_PROFILE_CACHE[user_id] = {"ts": now_ts, "data": res_profile}
        return res_profile


def get_conversation_summary(user_id: int) -> Optional[str]:
    """Retrieves cached running summary of earlier conversation turns."""
    now_ts = time.time()
    if user_id in _CONV_SUMMARY_CACHE and (now_ts - _CONV_SUMMARY_CACHE[user_id]["ts"] < 300.0):
        return _CONV_SUMMARY_CACHE[user_id]["summary"]
    _init_sqlite_if_needed()
    with db.engine.connect() as conn:
        row = conn.execute(text("""
            SELECT summary FROM conversation_summaries WHERE user_id = :uid
        """), {"uid": user_id}).fetchone()
        sum_val = row[0] if row else None
        _CONV_SUMMARY_CACHE[user_id] = {"ts": now_ts, "summary": sum_val}
        return sum_val


def save_conversation_summary(user_id: int, summary: str):
    _CONV_SUMMARY_CACHE[user_id] = {"ts": time.time(), "summary": summary}
    """Saves or updates running conversation summary."""
    _init_sqlite_if_needed()
    is_pg = db.engine.dialect.name == "postgresql"
    with db.engine.begin() as conn:
        if is_pg:
            conn.execute(text("""
                INSERT INTO conversation_summaries (user_id, summary, updated_at)
                VALUES (:uid, :summary, CURRENT_TIMESTAMP)
                ON CONFLICT (user_id) DO UPDATE SET summary = :summary, updated_at = CURRENT_TIMESTAMP
            """), {"uid": user_id, "summary": summary.strip()})
        else:
            conn.execute(text("""
                INSERT OR REPLACE INTO conversation_summaries (user_id, summary, updated_at)
                VALUES (:uid, :summary, CURRENT_TIMESTAMP)
            """), {"uid": user_id, "summary": summary.strip()})


# ==============================================================================
# Phase 3: Commitments State Machine & Proactive Nudge Storage
# ==============================================================================

def create_commitment(
    user_id: int,
    title: str,
    description: Optional[str] = None,
    target_date: Optional[Union[datetime, str]] = None,
    condition_type: str = "date",
    condition_details: Optional[Dict[str, Any]] = None,
    subject_entity_id: Optional[int] = None
) -> int:
    """Creates a commitment entry with pending status."""
    _init_sqlite_if_needed()
    is_pg = db.engine.dialect.name == "postgresql"
    cond_details_json = json.dumps(condition_details or {}, ensure_ascii=False)

    with db.engine.begin() as conn:
        if is_pg:
            res = conn.execute(
                text("""
                    INSERT INTO commitments (
                        user_id, subject_entity_id, title, description, target_date,
                        condition_type, condition_details, status, nudge_count, max_nudges
                    ) VALUES (
                        :uid, :eid, :title, :desc, :tdate,
                        :ctype, CAST(:cdetails AS JSONB), 'pending', 0, 3
                    ) RETURNING id
                """),
                {
                    "uid": user_id, "eid": subject_entity_id, "title": title.strip(),
                    "desc": description.strip() if description else None,
                    "tdate": target_date, "ctype": condition_type,
                    "cdetails": cond_details_json
                }
            )
            return res.fetchone()[0]
        else:
            tdate_str = target_date.strftime("%Y-%m-%d %H:%M:%S") if hasattr(target_date, "strftime") else (str(target_date) if target_date else None)
            res = conn.execute(
                text("""
                    INSERT INTO commitments (
                        user_id, subject_entity_id, title, description, target_date,
                        condition_type, condition_details, status, nudge_count, max_nudges
                    ) VALUES (
                        :uid, :eid, :title, :desc, :tdate,
                        :ctype, :cdetails, 'pending', 0, 3
                    )
                """),
                {
                    "uid": user_id, "eid": subject_entity_id, "title": title.strip(),
                    "desc": description.strip() if description else None,
                    "tdate": tdate_str, "ctype": condition_type,
                    "cdetails": cond_details_json
                }
            )
            r = conn.execute(text("SELECT last_insert_rowid()")).fetchone()
            return r[0]


def get_commitments(user_id: int, status: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetches commitments for a given user, optionally filtered by status."""
    _init_sqlite_if_needed()
    query = "SELECT id, user_id, subject_entity_id, title, description, target_date, condition_type, condition_details, status, nudge_count, max_nudges, last_nudged_at, created_at FROM commitments WHERE user_id = :uid"
    params: Dict[str, Any] = {"uid": user_id}
    if status:
        query += " AND status = :st"
        params["st"] = status
    query += " ORDER BY id DESC"

    with db.engine.connect() as conn:
        rows = conn.execute(text(query), params).fetchall()
        result = []
        for r in rows:
            cd = r[7]
            if isinstance(cd, str):
                try:
                    cd = json.loads(cd)
                except Exception:
                    cd = {}
            result.append({
                "id": r[0],
                "user_id": r[1],
                "subject_entity_id": r[2],
                "title": r[3],
                "description": r[4],
                "target_date": r[5].isoformat() if hasattr(r[5], "isoformat") else str(r[5]) if r[5] else None,
                "condition_type": r[6],
                "condition_details": cd or {},
                "status": r[8],
                "nudge_count": r[9],
                "max_nudges": r[10],
                "last_nudged_at": r[11].isoformat() if hasattr(r[11], "isoformat") else str(r[11]) if r[11] else None,
                "created_at": r[12].isoformat() if hasattr(r[12], "isoformat") else str(r[12])
            })
        return result


def update_commitment_status(
    commitment_id: int,
    user_id: int,
    status: Optional[str] = None,
    increment_nudge: bool = False
) -> bool:
    """Updates status or increments nudge_count for a commitment."""
    _init_sqlite_if_needed()
    with db.engine.begin() as conn:
        updates = ["updated_at = CURRENT_TIMESTAMP"]
        params: Dict[str, Any] = {"cid": commitment_id, "uid": user_id}

        if status:
            updates.append("status = :status")
            params["status"] = status

        if increment_nudge:
            updates.append("nudge_count = nudge_count + 1")
            updates.append("last_nudged_at = CURRENT_TIMESTAMP")

        set_clause = ", ".join(updates)
        res = conn.execute(
            text(f"UPDATE commitments SET {set_clause} WHERE id = :cid AND user_id = :uid"),
            params
        )
        return res.rowcount > 0


_PG_COMMIT_DESC_COMPAT: Optional[bool] = None


def get_commitments_due_for_nudge(now_dt: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Returns all pending commitments ready to be nudged (nudge_count < max_nudges)."""
    global _PG_COMMIT_DESC_COMPAT
    _init_sqlite_if_needed()
    now_dt = now_dt or timeutil.now(IST)
    is_pg = db.engine.dialect.name == "postgresql"
    if is_pg:
        if _PG_COMMIT_DESC_COMPAT is None:
            _PG_COMMIT_DESC_COMPAT = _has_pg_column("commitments", "description")
        if not _PG_COMMIT_DESC_COMPAT:
            return []

    with db.engine.connect() as conn:
        if is_pg:
            rows = conn.execute(text("""
                SELECT c.id, c.user_id, u.telegram_chat_id, c.title, c.description, c.nudge_count, c.max_nudges, c.target_date, c.condition_type, c.condition_details
                FROM commitments c
                JOIN users u ON u.id = c.user_id
                WHERE c.status = 'pending'
                  AND c.nudge_count < c.max_nudges
                  AND (c.target_date IS NULL OR c.target_date <= :now OR c.condition_type != 'date')
                ORDER BY c.id ASC
            """), {"now": now_dt}).fetchall()
        else:
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            rows = conn.execute(text("""
                SELECT c.id, c.user_id, u.telegram_chat_id, c.title, c.description, c.nudge_count, c.max_nudges, c.target_date, c.condition_type, c.condition_details
                FROM commitments c
                JOIN users u ON u.id = c.user_id
                WHERE c.status = 'pending'
                  AND c.nudge_count < c.max_nudges
                  AND (c.target_date IS NULL OR c.target_date <= :now OR c.condition_type != 'date')
                ORDER BY c.id ASC
            """), {"now": now_str}).fetchall()

        results = []
        for r in rows:
            results.append({
                "id": r[0],
                "user_id": r[1],
                "chat_id": r[2],
                "title": r[3],
                "description": r[4],
                "nudge_count": r[5],
                "max_nudges": r[6],
                "target_date": str(r[7]) if r[7] else None,
                "condition_type": r[8],
                "condition_details": json.loads(r[9]) if isinstance(r[9], str) else (r[9] or {})
            })
        return results


def claim_commitments_due_for_nudge(
    now_dt: Optional[datetime] = None,
    *,
    cooldown_minutes: int = 15,
    limit: int = 25,
) -> List[Dict[str, Any]]:
    """
    Atomically claims due commitments for nudging with `FOR UPDATE SKIP LOCKED` on PostgreSQL
    and updates `last_nudged_at` in the same transaction so overlapping ticks/workers cannot double-nudge.
    """
    from datetime import timedelta
    global _PG_COMMIT_DESC_COMPAT
    _init_sqlite_if_needed()
    now_dt = now_dt or timeutil.now(IST)
    cooldown_cutoff = now_dt - timedelta(minutes=max(1, int(cooldown_minutes)))
    is_pg = db.engine.dialect.name == "postgresql"
    if is_pg:
        if _PG_COMMIT_DESC_COMPAT is None:
            _PG_COMMIT_DESC_COMPAT = _has_pg_column("commitments", "description")
        if not _PG_COMMIT_DESC_COMPAT:
            return []

    now_iso = now_dt.isoformat()
    cutoff_iso = cooldown_cutoff.isoformat()
    claimed_rows = []
    with db.engine.begin() as conn:
        if is_pg:
            rows = conn.execute(text("""
                SELECT c.id, c.user_id, u.telegram_chat_id, c.title, c.description,
                       c.nudge_count, c.max_nudges, c.target_date, c.condition_type, c.condition_details
                FROM commitments c
                JOIN users u ON u.id = c.user_id
                WHERE c.status = 'pending'
                  AND c.nudge_count < c.max_nudges
                  AND (c.target_date IS NULL OR c.target_date <= :now OR c.condition_type != 'date')
                  AND (c.last_nudged_at IS NULL OR c.last_nudged_at <= :cutoff)
                ORDER BY c.id ASC
                LIMIT :lim
                FOR UPDATE OF c SKIP LOCKED
            """), {"now": now_dt, "cutoff": cutoff_iso, "lim": int(limit)}).fetchall()
        else:
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            rows = conn.execute(text("""
                SELECT c.id, c.user_id, u.telegram_chat_id, c.title, c.description,
                       c.nudge_count, c.max_nudges, c.target_date, c.condition_type, c.condition_details
                FROM commitments c
                JOIN users u ON u.id = c.user_id
                WHERE c.status = 'pending'
                  AND c.nudge_count < c.max_nudges
                  AND (c.target_date IS NULL OR c.target_date <= :now OR c.condition_type != 'date')
                  AND (c.last_nudged_at IS NULL OR c.last_nudged_at <= :cutoff)
                ORDER BY c.id ASC
                LIMIT :lim
            """), {"now": now_str, "cutoff": cutoff_iso, "lim": int(limit)}).fetchall()

        ids = [r[0] for r in rows]
        if ids:
            from sqlalchemy import bindparam
            conn.execute(
                text("UPDATE commitments SET last_nudged_at = :ts WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"ts": now_iso, "ids": ids},
            )
        claimed_rows = rows

    results = []
    for r in claimed_rows:
        results.append({
            "id": r[0],
            "user_id": r[1],
            "chat_id": r[2],
            "title": r[3],
            "description": r[4],
            "nudge_count": r[5],
            "max_nudges": r[6],
            "target_date": str(r[7]) if r[7] else None,
            "condition_type": r[8],
            "condition_details": json.loads(r[9]) if isinstance(r[9], str) else (r[9] or {}),
        })
    return results


