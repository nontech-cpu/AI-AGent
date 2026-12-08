"""
PeculiarAI Background Memory Extractor (Phase 0 Hotfix & Phase 2 Architecture)
Continuous cognitive extraction: analyzes user messages ONLY (never assistant replies)
to extract new entities, promises/commitments, facts, and structured numerical measurements.
Zero negative-fact poisoning. Zero reminder clutter in memories table.
"""
import os
import re
import json
import logging
import asyncio
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List
import httpx

from timing import IST
import core.timeutil as timeutil
import db
from memory.store import (
    save_entity,
    save_memory_item,
    find_entity,
    update_commitment_status,
    save_measurement,
    get_measurements
)

logger = logging.getLogger("peculiar_extractor")

# Strong references set to prevent background tasks from being garbage collected
_BACKGROUND_TASKS = set()

EXTRACTION_SYSTEM_PROMPT = """Cognitive memory extractor: extract ONLY explicit facts, entities, commitments, measurements, projects, or behavioral rules stated by the USER (never assistant claims).

RULES:
1. Only positive, explicit facts stated by the User (about self or named people). NEVER extract negative/absence statements ("not shared", "no reading found", "missing").
2. NEVER extract reminders, alarms, timers, or scheduling requests (they belong in reminders/calendar).
3. NEVER extract user questions or report queries.
4. SUBJECT ACCURACY: Use "user", "friend", or exact person name; never attribute a friend's reading to the user.
5. DATES: Resolve relative dates ("aaj", "kal", "today", "yesterday") to absolute YYYY-MM-DD anchored to {CURRENT_DATE_IST}.
6. MEASUREMENTS: Populate "measurements" whenever user states health/fitness numbers (glucose/sugar, BP, weight, heart_rate).
7. PROFILE & IMPORTANCE: Stable facts (home/work, vehicle, name, core preferences) -> memory_type="profile", importance=5; general facts -> "semantic_fact", importance=3; updates -> action="UPDATE".
8. 9. USER CORRECTIONS & BEHAVIORAL FEEDBACK (CRITICAL): If user corrects an error or sets a standing behavioral rule, populate "corrections".

Return valid JSON ONLY (empty lists if nothing new):
{
  "entities": [{"name":"","entity_type":"person|organization","company":null,"role_title":null,"email":null,"phone":null,"relationship":null,"birthday":null,"notes":null}],
  "commitments": [{"entity_name":"","commitment":"","due_date":null}],
  "measurements": [{"subject":"user|friend|Name","metric":"glucose|blood_pressure_systolic|blood_pressure_diastolic|weight|heart_rate","value":0.0,"unit":"mg/dL|kg|mmHg|bpm","context":null,"event_date":"YYYY-MM-DD"}],
  "facts": [{"subject":"user|friend|Name","fact":"","category":"health|preference|personal|work","memory_type":"profile|semantic_fact","importance":3,"action":"ADD|UPDATE|DELETE|NOOP","event_date":"YYYY-MM-DD"}],
  "projects": [{"name":"","objective":null,"tech_stack":null,"architecture":null,"current_tasks":null,"decisions":null}],
  "corrections": [{"wrong_concept":"","correction_rule":"","category":"communication_style|tool_behavior|user_preference|factual_correction"}]
}"""

def is_invalid_or_negative_fact(fact_str: str) -> bool:
    """
    Post-filter dropping negative absence statements, reminders, scheduling, questions,
    and assistant meta-talk from polluting memories.
    """
    if not fact_str or not fact_str.strip():
        return True
    f = fact_str.strip().lower()

    # 1. Negative / absence / missing statements
    if re.search(r"\b(has not|did not|not saved|not shared|never shared|nahi kiya|nahi bataya|nahi mila|koi .* nahi|kuch .* nahi|no record|unrecorded|missing|not recorded|not provided|no .* found|none found|there is no|found no)\b", f, re.I):
        return True

    # 2. Reminder / scheduling / timer requests (belong in reminders table)
    if re.search(r"\b(remind|reminder|schedule|scheduled|alarm|timer|yaad dilana|baje yaad|baje reminder|daily reminder|roj reminder)\b", f, re.I):
        return True

    # 3. User questions / queries / requests
    if fact_str.strip().endswith("?") or re.search(r"\b(did the|did user|does the|does user|is the|are the|what is|kya tha|kya thi|kya hai|tell me|batao|pucha|asked|wants a report|wants to know|user requested)\b", f, re.I):
        return True

    # 4. Meta-assistant statements
    if re.search(r"\b(assistant|records show|bot|ai provider)\b", f, re.I):
        return True

    return False


async def extract_and_persist_turn(chat_id: int, user_text: str, assistant_reply: Optional[str] = None):
    """
    Executes in background task. Calls fast LLM tier with JSON extraction prompt
    analyzing the USER message only. Runs blocking DB ops off the event loop.
    """
    try:
        from memory.store import resolve_user_id
        user_id = await asyncio.to_thread(resolve_user_id, chat_id)
        gemini_key = os.getenv("GEMINI_API_KEY")
        groq_key = os.getenv("GROQ_API_KEY")
        if not (gemini_key or groq_key or os.getenv("OPENAI_API_KEY") or os.getenv("ANTHROPIC_API_KEY")):
            return

        # Strip bulky injected document dumps / attachment tags before cognitive extraction
        cleaned_input = re.sub(r"\[Attachment Available:[^\]]*\]\s*", "", user_text or "")
        cleaned_input = re.sub(r"--- Extracted Document Content.*?--- End Document Content ---\s*", "", cleaned_input, flags=re.DOTALL).strip()
        if not cleaned_input:
            return

        # Skip trivial greetings or confirmations using lightweight length/token check (LLM call budget)
        clean_user = cleaned_input.lower()
        if len(clean_user.split()) <= 2 and clean_user in {"hi", "hello", "hey", "yes", "no", "haan", "ok", "theek", "theek hai", "cancel", "thanks", "thank you"}:
            return
        # Per Rule 4: short pure interrogatives without statements yield no persistent user facts
        if clean_user.endswith("?") and len(clean_user.split()) <= 9 and not any(k in clean_user for k in ("remember", "wrong", "mistake", "rule", "galat", "always", "never", "sugar", "bp", "weight")):
            return

        now_ist = timeutil.now(IST)
        today_iso = now_ist.strftime("%Y-%m-%d")

        system_prompt = EXTRACTION_SYSTEM_PROMPT.replace("{CURRENT_DATE_IST}", today_iso)

        # Build user turn context; if assistant_reply is available, provide it as passive context for correction extraction
        user_turn_content = f"User message: {cleaned_input[:1500]}"
        if assistant_reply and len(str(assistant_reply).strip()) > 5:
            clean_asst = str(assistant_reply).strip()[:400].replace("\n", " ")
            user_turn_content = f"[Assistant Prior Reply (context for evaluating corrections)]: {clean_asst}\n[User Message]: {cleaned_input[:1500]}"

        # Debounce slightly to prioritize foreground user turns over background extraction
        await asyncio.sleep(1.5)

        data_json = None

        # Call Unified LLM Adapter on nano/fast tier (preserves primary model quota & cuts extraction cost)
        try:
            import llm.provider as llm_provider
            resp = await llm_provider.chat(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_turn_content}
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                timeout=6.0,
                max_retries_per_provider=0,
                tier="nano",
                max_tokens=500,
                stage="extractor",
            )
            if resp.text:
                data_json = resp.text
        except Exception as ext_err:
            logger.warning(f"Memory extraction error: {ext_err}")

        if not data_json:
            await asyncio.to_thread(_log_failed_extraction, user_id, cleaned_input, "Extraction failed on fast candidates")
            return

        try:
            parsed = json.loads(data_json)
        except Exception as json_err:
            await asyncio.to_thread(_log_failed_extraction, user_id, cleaned_input, f"JSON parse error: {repr(json_err)}")
            return

        # 1. Persist Entities
        entity_id_map = {}
        user_self_names = set()
        try:
            import db
            with db.engine.connect() as conn:
                urow = conn.execute(
                    db.text("SELECT first_name, username FROM users WHERE id = :u"),
                    {"u": user_id}
                ).first()
                if urow:
                    if urow[0]: user_self_names.add(str(urow[0]).strip().lower())
                    if urow[1]: user_self_names.add(str(urow[1]).strip().lower())
        except Exception:
            pass
        EXCLUDED_ENTITIES = {"user", "assistant", "bot", "me", "myself", "i", "self", "friend", "admin", "ai", "companion"}.union(user_self_names)
        for ent in parsed.get("entities", []):
            name = (ent.get("name") or "").strip()
            if not name or len(name) < 2 or name.lower() in EXCLUDED_ENTITIES:
                continue
            attrs = {}
            for k in ["company", "role_title", "email", "phone"]:
                if ent.get(k):
                    attrs[k] = ent[k]
            if ent.get("notes"):
                attrs["context_notes"] = ent["notes"]
            eid = save_entity(
                user_id=user_id,
                name=name,
                entity_type=ent.get("entity_type", "person"),
                attributes=attrs
            )
            entity_id_map[name.lower()] = eid

            # Only save to contact_memories if real contact information exists (phone/email/role or explicit contact notes)
            if ent.get("phone") or ent.get("email") or ent.get("role_title") or (ent.get("notes") and "contact" in ent.get("notes").lower()):
                try:
                    db.save_contact_memory(
                        chat_id=chat_id,
                        name=name,
                        phone=ent.get("phone") or "",
                        email=ent.get("email") or "",
                        role_title=ent.get("role_title") or "",
                        company=ent.get("company") or "",
                        context_notes=ent.get("notes") or "Saved via Cognitive Extractor"
                    )
                except Exception:
                    pass

            # Persist relationship / birthday into relationship knowledge graph (Item 4a)
            if ent.get("relationship") or ent.get("birthday"):
                try:
                    from services.relationship_service import upsert_relationship
                    upsert_relationship(
                        user_id_or_chat_id=chat_id,
                        name=name,
                        relationship=ent.get("relationship") or "friend",
                        birthday=ent.get("birthday")
                    )
                except Exception:
                    pass

        # 2. Persist Commitments
        for comm in parsed.get("commitments", []):
            comm_text = comm.get("commitment")
            if not comm_text:
                continue
            ent_name = comm.get("entity_name")
            eid = None
            if ent_name:
                eid = entity_id_map.get(ent_name.lower())
                if not eid:
                    existing = find_entity(user_id, ent_name)
                    eid = existing["id"] if existing else save_entity(user_id, ent_name)

            save_memory_item(
                user_id=user_id,
                content=comm_text,
                memory_type="commitment",
                subject_entity_id=eid,
                structured={"due_date": comm.get("due_date")}
            )

        # 3. Persist Structured Health & Fitness Measurements
        for meas in parsed.get("measurements", []):
            try:
                metric = meas.get("metric", "").strip().lower()
                raw_val = meas.get("value")
                if not metric or raw_val is None:
                    continue
                val = float(raw_val)
                unit = meas.get("unit") or ("mg/dL" if "glucose" in metric or "sugar" in metric else "")
                ctx = meas.get("context")
                ev_date_str = meas.get("event_date") or today_iso
                try:
                    m_date = datetime.strptime(ev_date_str, "%Y-%m-%d").replace(tzinfo=IST)
                except Exception:
                    m_date = now_ist

                subj_str = str(meas.get("subject", "user")).lower().strip()
                subj_eid = None
                if subj_str not in ("user", "self", "me", "assistant"):
                    subj_eid = entity_id_map.get(subj_str)
                    if not subj_eid:
                        existing = find_entity(user_id, subj_str)
                        subj_eid = existing["id"] if existing else save_entity(user_id, subj_str)

                # Dedupe: check if identical measurement for same subject and date already exists
                existing_meas = get_measurements(user_id, metric=metric, subject_entity_id=subj_eid, limit=3)
                is_dupe = False
                for em in existing_meas:
                    if abs(em["value"] - val) < 0.01 and str(em["measured_at"]).startswith(ev_date_str):
                        is_dupe = True
                        break

                if not is_dupe:
                    save_measurement(
                        user_id=user_id,
                        metric=metric,
                        value=val,
                        unit=unit,
                        measured_at=m_date,
                        subject_entity_id=subj_eid,
                        context=ctx
                    )
            except Exception as m_err:
                logger.warning(f"Error persisting measurement: {repr(m_err)}")

        # 4. Persist Facts with Rigorous Post-Filter
        for fact_item in parsed.get("facts", []):
            fact_str = fact_item.get("fact", "").strip()
            if not fact_str or is_invalid_or_negative_fact(fact_str):
                continue

            subj_str = str(fact_item.get("subject", "user")).lower().strip()
            subj_eid = None
            if subj_str not in ("user", "self", "me", "friend", "assistant"):
                subj_eid = entity_id_map.get(subj_str)
                if not subj_eid:
                    existing = find_entity(user_id, subj_str)
                    subj_eid = existing["id"] if existing else save_entity(user_id, subj_str)

            ev_date = fact_item.get("event_date") or today_iso
            fact_action = fact_item.get("action", "ADD")

            # Phase 3: Memory write consolidation (single source of truth with memory_type & importance)
            from memory.store import consolidate_memory_item
            m_type = fact_item.get("memory_type")
            if not m_type:
                m_type = "profile" if fact_item.get("category") == "personal" or fact_item.get("importance", 3) >= 4 else "semantic_fact"
            imp = fact_item.get("importance")
            if imp is None:
                imp = 5 if m_type == "profile" else 3

            res_cons = consolidate_memory_item(
                user_id=user_id,
                action=fact_action,
                content=fact_str,
                category=fact_item.get("category", "general"),
                memory_type=m_type,
                importance=int(imp),
                confidence=0.95,
                entity_id=subj_eid,
                structured_extra={"event_date": ev_date} if ev_date else None,
            )

            # Verification read-back
            if res_cons.get("status") in ("added", "updated") and hasattr(db, "save_user_fact"):
                try:
                    db.save_user_fact(chat_id, fact_str, fact_item.get("category", "general"))
                except Exception:
                    pass

        # 4.5. Phase 2: Persist Projects & Active Working Context
        for prj in parsed.get("projects", []):
            p_name = prj.get("name", "").strip()
            if p_name and len(p_name) >= 2:
                try:
                    from memory.store import save_project_context, save_working_context
                    pid = save_project_context(
                        user_id=user_id,
                        name=p_name,
                        objective=prj.get("objective"),
                        tech_stack=prj.get("tech_stack"),
                        architecture=prj.get("architecture"),
                        current_tasks=prj.get("current_tasks"),
                        decisions=prj.get("decisions")
                    )
                    save_working_context(
                        chat_id=chat_id,
                        active_project=p_name,
                        current_topic=f"Working on {p_name}"
                    )
                except Exception as prj_save_err:
                    logger.warning(f"Error saving project context: {prj_save_err}")

        # 5. Persist Corrections (Self-Learning from User Feedback)
        for corr in parsed.get("corrections", []):
            wrong = corr.get("wrong_concept")
            rule = corr.get("correction_rule")
            if wrong and rule:
                db.save_user_correction(chat_id, wrong, rule, corr.get("category", "user_correction"))

    except Exception as exc:
        logger.error(f"Error in extract_and_persist_turn: {repr(exc)}")


def _log_failed_extraction(user_id: int, text_content: str, error_msg: str):
    """Logs extraction failures for audit and retry."""
    try:
        from sqlalchemy import text
        with db.engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO failed_extractions (user_id, raw_text, error_message, attempts)
                    VALUES (:uid, :raw, :err, 3)
                """),
                {"uid": user_id, "raw": text_content[:500], "err": error_msg[:500]}
            )
    except Exception as log_err:
        logger.warning(f"Could not log failed extraction: {log_err}")


def schedule_extraction_task(chat_id: int, user_text: str, assistant_reply: Optional[str] = None):
    """
    Schedules extract_and_persist_turn with strong references to prevent GC.
    """
    task = asyncio.create_task(extract_and_persist_turn(chat_id, user_text, assistant_reply))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def replay_failed_extractions(batch_size: int = 3) -> int:
    """
    Background worker consuming rows logged in `failed_extractions` (max 5 attempts),
    re-running extraction and clearing resolved rows.
    """
    from sqlalchemy import text
    rows = []
    try:
        with db.engine.connect() as conn:
            rows = conn.execute(
                text("""
                    SELECT fe.id, u.telegram_chat_id, fe.raw_text, COALESCE(fe.attempts, 1)
                    FROM failed_extractions fe
                    JOIN users u ON u.id = fe.user_id
                    WHERE u.telegram_chat_id IS NOT NULL AND COALESCE(fe.attempts, 1) < 5
                    ORDER BY fe.id ASC
                    LIMIT :lim
                """),
                {"lim": max(1, int(batch_size or 3))},
            ).fetchall()
    except Exception as exc:
        logger.debug(f"replay_failed_extractions query notice: {exc}")
        return 0

    replayed = 0
    for fe_id, chat_id, raw_text, attempts in rows:
        try:
            with db.engine.begin() as conn:
                conn.execute(text("DELETE FROM failed_extractions WHERE id = :id"), {"id": fe_id})
            await extract_and_persist_turn(int(chat_id), str(raw_text or ""), None)
            replayed += 1
        except Exception as exc:
            logger.debug(f"replay_failed_extractions error id={fe_id}: {exc}")
    return replayed
