import re
"""
SapticAI — Proactive Heartbeat Daemon
Autonomously monitors schedule, reminders, weather anomalies, and evening wrap-up.
Sends proactive executive pings to Telegram & Web Companion without waiting for user to speak.
"""
import os
import asyncio
import logging
from datetime import datetime, date, timedelta
from typing import Optional, Dict, Any, List
import httpx

from timing import IST
import core.timeutil as timeutil
import db
from core.cache import BoundedTTLCache
from utilities import get_weather

from schedule.shutdown import claim_watchdog_slot, is_shutting_down, replay_telegram_dead_letters

logger = logging.getLogger("peculiar_heartbeat")

# DB-backed watchdog deduplication replaces volatile RAM caches (retained as module aliases if inspected)
_EVENING_WRAPUP_SENT = BoundedTTLCache("heartbeat.evening_wrapup", maxsize=100, ttl=86400)

def _configured_fallback_chat_ids() -> list:
    raw = os.getenv("HEARTBEAT_FALLBACK_CHAT_IDS", "").strip()
    out = []
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) > 0:
            out.append(int(part))
    return out


def get_active_target_chat_ids() -> list:
    """Dynamically fetches all registered Telegram chat IDs so all users receive briefings & reminders."""
    try:
        with db.engine.connect() as conn:
            rows = conn.execute(db.text("SELECT DISTINCT telegram_chat_id FROM users WHERE telegram_chat_id > 0")).fetchall()
            ids = [int(r[0]) for r in rows if r[0]]
            if ids:
                return ids
    except Exception:
        pass
    return _configured_fallback_chat_ids()


TARGET_CHAT_IDS: list = _configured_fallback_chat_ids()

async def send_proactive_telegram(chat_id: int, message: str) -> bool:
    """Dispatches proactive message directly to user's Telegram with clean HTML rendering."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token or not chat_id:
        return False
    from utilities import convert_tables_to_cards
    from main import format_for_telegram_html, strip_markdown_formatting
    clean_msg = convert_tables_to_cards(message)
    html_msg = format_for_telegram_html(clean_msg)
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": html_msg,
                    "parse_mode": "HTML"
                }
            )
            if resp.status_code == 200:
                return True
            plain = strip_markdown_formatting(clean_msg)
            resp2 = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": plain
                }
            )
            return resp2.status_code == 200
    except Exception as exc:
        logger.error(f"Proactive telegram send error for {chat_id}: {repr(exc)}")
        return False
async def broadcast_alert(message: str, specific_chat_id: Optional[int] = None):
    """Sends alert to Telegram and persists in DB so Web Companion sees it immediately."""
    targets = [specific_chat_id] if specific_chat_id else TARGET_CHAT_IDS
    for cid in targets:
        try:
            # Send to Telegram (only positive valid telegram IDs)
            if cid > 0:
                await send_proactive_telegram(cid, message)
            # Log to DB chat history safely
            try:
                db.log_chat_message(cid, "assistant", message)
            except Exception as log_err:
                logger.debug(f"DB log chat message skipped for {cid}: {log_err}")
        except Exception as exc:
            logger.error(f"Broadcast error for {cid}: {repr(exc)}")


async def check_evening_wrapup(now_ist: datetime):
    """
    Sends a warm evening reflection (9:00 PM - 11:30 PM IST) on pending checklists and day's accomplishments.
    Persisted in database to survive cloud restarts, sleep, and deployments.
    """
    today_str = str(now_ist.date())
    # Resilient target window: 21:00 - 23:30 IST (catches up if container was asleep or woke up late)
    if (now_ist.hour == 21) or (now_ist.hour == 22) or (now_ist.hour == 23 and now_ist.minute <= 30):
        for cid in get_active_target_chat_ids():
            try:
                if db.is_evening_wrapup_sent(cid, today_str):
                    continue
                if not claim_watchdog_slot(f"{today_str}_{cid}_evening", ttl_seconds=86400):
                    continue
                # Mark as dispatched atomically in DB and memory
                db.record_evening_wrapup_sent(cid, today_str)

                cid_can = db.canonical_chat_id(cid)
                lists = []
                try:
                    lists = db.get_smart_lists(cid_can) or []
                except Exception:
                    lists = []

                pending_items = []
                for l in lists:
                    for item in l.get("items", []):
                        if not item.get("checked"):
                            pending_items.append(f"{item.get('title')} ({l.get('name')})")

                name = ""
                try:
                    name = db.get_user_display_name(cid)
                except Exception:
                    pass
                greeting_name = f" {name}" if name else ""

                # Check pending commitments due today
                pending_comms = []
                try:
                    with db.engine.connect() as conn:
                        rows = conn.execute(
                            db.text("SELECT title FROM commitments WHERE user_id = (SELECT id FROM users WHERE telegram_chat_id = :cid) AND status = 'pending' AND (target_date IS NULL OR target_date <= :d)"),
                            {"cid": cid_can, "d": now_ist.date()}
                        ).fetchall()
                        pending_comms = [r[0] for r in rows if r[0]]
                except Exception:
                    pass

                msg_parts = []
                user_lang = "hinglish"
                try:
                    pref = db.get_user_preference(cid) or {}
                    user_lang = (pref.get("reply_language") or db.get_user_language(cid) or "hinglish").strip().lower()
                except Exception:
                    pass
                is_eng = user_lang in ("english", "en", "eng", "en-us", "en-gb")
                if pending_items:
                    preview = ", ".join(pending_items[:3])
                    if is_eng:
                        user_salutation = f"{name}, y" if name else "Y"
                        msg_parts.append(
                            f"🌙 **Evening Wrap-up & Status Check:**\n"
                            f"{user_salutation}ou have {len(pending_items)} items pending in your lists: **{preview}**."
                        )
                    else:
                        user_salutation = f"{name}, a" if name else "A"
                        msg_parts.append(
                            f"🌙 **Evening Wrap-up & Status Check:**\n"
                            f"{user_salutation}aj ke din ke ye {len(pending_items)} items lists mein pending hain: **{preview}**."
                        )
                else:
                    if is_eng:
                        msg_parts.append(
                            f"🌙 **Good Evening{greeting_name}!**\n"
                            f"All major tasks and schedule for today are complete."
                        )
                    else:
                        msg_parts.append(
                            f"🌙 **Good Evening{greeting_name}!**\n"
                            f"Aaj ke saare major tasks aur schedule complete hain."
                        )

                if pending_comms:
                    comm_preview = ", ".join(pending_comms[:2])
                    if is_eng:
                        msg_parts.append(f"\n🤝 **Commitment Check:** You planned: **{comm_preview}**.\nWas this completed or should I carry it forward to tomorrow?")
                    else:
                        msg_parts.append(f"\n🤝 **Commitment Check:** Aaj ke liye aapne promise/plan kiya tha: **{comm_preview}**.\nKya ye complete ho gaya hai ya kal carry-forward karoon?")
                else:
                    if is_eng:
                        msg_parts.append("\nLet me know if you would like to plan for tomorrow. Have a great rest! 😊")
                    else:
                        msg_parts.append("\nKal ke din ki planning karni ho toh batana, aaram se rest karo! 😊")

                await broadcast_alert("\n".join(msg_parts), specific_chat_id=cid)
            except Exception as wrapup_err:
                logger.error(f"Error executing evening wrapup for {cid}: {repr(wrapup_err)}")


_LAST_RECURRING_ROLL_DATE = None

async def roll_daily_recurring_reminders(now_ist: datetime):
    """
    Dynamically advances daily recurring reminders day-by-day.
    Runs at most once per calendar day to avoid locking DB connections in a continuous 60-second loop.
    """
    global _LAST_RECURRING_ROLL_DATE
    today = now_ist.date()
    if _LAST_RECURRING_ROLL_DATE == today:
        return
    _LAST_RECURRING_ROLL_DATE = today

    def _do_roll_sync():
        tomorrow = today + timedelta(days=1)
        for cid in get_active_target_chat_ids():
            try:
                cid_can = db.canonical_chat_id(cid)
                rules = db.get_user_rules(cid_can) or []
                for r in rules:
                    rule_str = r.get("rule", "") if isinstance(r, dict) else str(r)
                    if "daily recurring reminder:" in rule_str.lower():
                        m = re.search(r"daily recurring reminder:\s*(.+?)\s+at\s+(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm)?)", rule_str, re.IGNORECASE)
                        if not m:
                            continue
                        rem_title = m.group(1).strip()
                        rem_time_str = m.group(2).strip()

                        rem_time = None
                        for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M", "%H:%M:%S"):
                            try:
                                rem_time = datetime.strptime(rem_time_str, fmt).time()
                                break
                            except Exception:
                                pass
                        if not rem_time:
                            continue

                        tomorrow_items = db.items_for_date(cid_can, tomorrow) or []
                        has_tomorrow = False
                        for it in tomorrow_items:
                            it_title = it.get("title", "") if isinstance(it, dict) else (it[1] if len(it) > 1 else "")
                            if it_title.strip().lower() == rem_title.lower():
                                has_tomorrow = True
                                break

                        if has_tomorrow:
                            continue

                        try:
                            with db.engine.begin() as conn:
                                conn.execute(
                                    db.text(
                                        "DELETE FROM reminders WHERE item_id IN ("
                                        "  SELECT id FROM memory_items WHERE user_id IN (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                                        "  AND LOWER(title) = LOWER(:t) AND due_date > :tom"
                                        ")"
                                    ),
                                    {"cid": cid_can, "t": rem_title, "tom": tomorrow}
                                )
                                conn.execute(
                                    db.text(
                                        "DELETE FROM memory_items WHERE user_id IN (SELECT id FROM users WHERE telegram_chat_id = :cid) "
                                        "AND LOWER(title) = LOWER(:t) AND due_date > :tom"
                                    ),
                                    {"cid": cid_can, "t": rem_title, "tom": tomorrow}
                                )
                        except Exception as ce:
                            logger.warning(f"Error cleaning future entries during auto-roll: {ce}")

                        cid_mem = db.save_memory(
                            cid_can,
                            category="appointments",
                            title=rem_title,
                            amount=None,
                            due_date=tomorrow,
                            due_time=rem_time
                        )
                        try:
                            from timing import build_plan
                            from db import add_reminders
                            plan = build_plan(tomorrow, rem_time)
                            if plan.get("reminders") and cid_mem:
                                add_reminders(cid_mem, plan["reminders"])
                        except Exception as pe:
                            logger.error(f"Build plan error during recurring roll: {pe}")

                        logger.info(f"Dynamically rolled recurring reminder '{rem_title}' for {tomorrow} for user {cid_can}")
            except Exception as ex:
                logger.error(f"Error rolling daily recurring reminders for {cid}: {ex}")

    await asyncio.to_thread(_do_roll_sync)


_SUB_WATCHDOG_SENT = BoundedTTLCache("heartbeat.sub_watchdog", maxsize=100, ttl=86400)
_BDAY_WATCHDOG_SENT = BoundedTTLCache("heartbeat.bday_watchdog", maxsize=100, ttl=86400)
_FOLLOWUP_SENT = BoundedTTLCache("heartbeat.followup", maxsize=100, ttl=86400)
_WARMTH_SENT = BoundedTTLCache("heartbeat.warmth", maxsize=100, ttl=604800)

def _bulk_expiring_subscriptions_by_chat(days_ahead: int = 3) -> Dict[int, List[Dict[str, Any]]]:
    """Set-based single SQL query across all active users for expiring trials/renewals."""
    today = timeutil.today(IST)
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    try:
        with db.engine.connect() as conn:
            rows = conn.execute(
                db.text("""
                    SELECT u.telegram_chat_id, s.service_name, s.amount,
                           s.next_renewal_date, s.is_trial, s.trial_expiry_date, s.cancel_url
                    FROM user_subscriptions s
                    JOIN users u ON u.id = s.user_id
                    WHERE s.status = 'active' AND u.telegram_chat_id > 0
                    ORDER BY COALESCE(s.trial_expiry_date, s.next_renewal_date) ASC
                    LIMIT 500
                """)
            ).mappings().all()
        for r in rows:
            cid = int(r["telegram_chat_id"])
            if r.get("is_trial") and r.get("trial_expiry_date"):
                t_date = r["trial_expiry_date"]
                if isinstance(t_date, str):
                    t_date = date.fromisoformat(t_date)
                delta = (t_date - today).days
                if 0 <= delta <= days_ahead:
                    grouped.setdefault(cid, []).append({
                        "kind": "trial_expiring",
                        "service": r["service_name"],
                        "days_remaining": delta,
                        "date": str(t_date),
                        "amount": r.get("amount") or "N/A",
                        "cancel_url": r.get("cancel_url"),
                    })
            elif r.get("next_renewal_date"):
                r_date = r["next_renewal_date"]
                if isinstance(r_date, str):
                    r_date = date.fromisoformat(r_date)
                delta = (r_date - today).days
                if 0 <= delta <= days_ahead:
                    grouped.setdefault(cid, []).append({
                        "kind": "renewal_upcoming",
                        "service": r["service_name"],
                        "days_remaining": delta,
                        "date": str(r_date),
                        "amount": r.get("amount") or "N/A",
                        "cancel_url": r.get("cancel_url"),
                    })
    except Exception as exc:
        logger.debug("Bulk subscription watchdog query skipped: %s", type(exc).__name__)
    return grouped


def _bulk_upcoming_birthdays_by_chat(days_ahead: int = 2) -> Dict[int, List[Dict[str, Any]]]:
    """Set-based single SQL query across all active users for upcoming birthdays."""
    today = timeutil.today(IST)
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    try:
        with db.engine.connect() as conn:
            rows = conn.execute(
                db.text("""
                    SELECT u.telegram_chat_id, ur.name, ur.relationship, ur.birthday
                    FROM user_relationships ur
                    JOIN users u ON u.id = ur.user_id
                    WHERE ur.birthday IS NOT NULL AND u.telegram_chat_id > 0
                    LIMIT 1000
                """)
            ).mappings().all()
        for r in rows:
            bday = r.get("birthday")
            if not bday:
                continue
            try:
                if isinstance(bday, str):
                    bday = date.fromisoformat(bday)
                bday_this_year = date(today.year, bday.month, bday.day)
                delta = (bday_this_year - today).days
                if 0 <= delta <= days_ahead:
                    cid = int(r["telegram_chat_id"])
                    grouped.setdefault(cid, []).append({
                        "name": r["name"],
                        "relationship": r["relationship"],
                        "date": bday_this_year,
                        "days_remaining": delta,
                    })
            except ValueError:
                pass
    except Exception as exc:
        logger.debug("Bulk birthday watchdog query skipped: %s", type(exc).__name__)
    return grouped


def _bulk_due_followups_by_chat() -> Dict[int, List[Dict[str, Any]]]:
    """Set-based single SQL query across all active users for overdue followups."""
    today = timeutil.today(IST)
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    try:
        with db.engine.connect() as conn:
            rows = conn.execute(
                db.text("""
                    SELECT u.telegram_chat_id, pf.id, pf.recipient, pf.subject, pf.notes, pf.due_date
                    FROM pending_followups pf
                    JOIN users u ON u.id = pf.user_id
                    WHERE pf.status = 'pending' AND pf.due_date <= :today AND u.telegram_chat_id > 0
                    ORDER BY pf.due_date ASC
                    LIMIT 500
                """),
                {"today": today},
            ).mappings().all()
        for r in rows:
            cid = int(r["telegram_chat_id"])
            grouped.setdefault(cid, []).append({
                "id": r["id"],
                "recipient": r["recipient"],
                "subject": r["subject"],
                "notes": r.get("notes"),
                "due_date": r.get("due_date"),
            })
    except Exception as exc:
        logger.debug("Bulk followup watchdog query skipped: %s", type(exc).__name__)
    return grouped


async def check_subscription_watchdog_daily(now_ist: datetime):
    """Daily set-based check for free-trials and subscriptions expiring in the next 3 days."""
    today_str = str(now_ist.date())
    if now_ist.hour == 10 and 0 <= now_ist.minute <= 10:
        grouped = await asyncio.to_thread(_bulk_expiring_subscriptions_by_chat, 3)
        for cid, expiring in grouped.items():
            key = f"{today_str}_{cid}_sub"
            if not claim_watchdog_slot(key, ttl_seconds=86400):
                continue
            try:
                lines = ["⚠️ **Subscription & Free-Trial Watchdog Alert:**\n"]
                for it in expiring:
                    if it.get("kind") == "trial_expiring":
                        lines.append(f"• ⏳ **{it['service']}** free trial {it['days_remaining']} din me expire ho raha hai ({it['date']})!")
                        if it.get("cancel_url"):
                            lines.append(f"  👉 Cancel Link: {it['cancel_url']}")
                    else:
                        amt = f"₹{it['amount']}" if it.get('amount') else ""
                        lines.append(f"• 💳 **{it['service']}** auto-renew hone wala hai {it['days_remaining']} din me ({it['date']}) {amt}!")
                        if it.get("cancel_url"):
                            lines.append(f"  👉 Manage: {it['cancel_url']}")
                lines.append("\nAgar renew nahi karna hai toh samay par cancel kar lein taaki auto-debit na ho.")
                await broadcast_alert("\n".join(lines), specific_chat_id=cid)
            except Exception as e:
                logger.error(f"Subscription watchdog error for {cid}: {type(e).__name__}")

async def check_birthday_watchdog_daily(now_ist: datetime):
    """Daily set-based check for upcoming birthdays in the user relationship graph."""
    today_str = str(now_ist.date())
    if now_ist.hour == 9 and 0 <= now_ist.minute <= 10:
        grouped = await asyncio.to_thread(_bulk_upcoming_birthdays_by_chat, 2)
        for cid, bdays in grouped.items():
            key = f"{today_str}_{cid}_bday"
            if not claim_watchdog_slot(key, ttl_seconds=86400):
                continue
            try:
                lines = ["🎂 **Upcoming Birthday Watchdog Alert:**\n"]
                for b in bdays:
                    when_str = "aaj hai! 🎉" if b['days_remaining'] == 0 else (f"kal ({b['date'].strftime('%d %b')}) hai!" if b['days_remaining'] == 1 else f"{b['days_remaining']} din me ({b['date'].strftime('%d %b')}) hai!")
                    lines.append(f"• **{b['name']}** ({b['relationship']}) ka birthday {when_str}")
                lines.append("\nKya aapko koi reminder lagana hai ya wish prepare karni hai?")
                await broadcast_alert("\n".join(lines), specific_chat_id=cid)
            except Exception as e:
                logger.error(f"Birthday watchdog error for {cid}: {type(e).__name__}")


async def check_pending_followups_daily(now_ist: datetime):
    """Daily set-based check at 11:00 AM IST for communications waiting for reply past 3 days."""
    today_str = str(now_ist.date())
    if now_ist.hour == 11 and 0 <= now_ist.minute <= 10:
        grouped = await asyncio.to_thread(_bulk_due_followups_by_chat)
        for cid, due in grouped.items():
            key = f"{today_str}_{cid}_followup"
            if not claim_watchdog_slot(key, ttl_seconds=86400):
                continue
            try:
                lines = ["📬 **Follow-up & Ghosting Watchdog Alert:**\n"]
                for d in due:
                    lines.append(f"• **{d['recipient']}** ko '{d['subject']}' bheje 3+ din ho chuke hain, abhi tak reply nahi aaya.")
                lines.append("\nKya polite follow-up draft karun ya ise resolve mark karein? (`/resolve_followup <ID>`)")
                await broadcast_alert("\n".join(lines), specific_chat_id=cid)
            except Exception as e:
                logger.error(f"Followup watchdog error for {cid}: {type(e).__name__}")


async def check_relationship_warmth_weekly(now_ist: datetime):
    """Weekly check on weekends at 11:30 AM IST for contacts not interacted with in 30 days."""
    if now_ist.weekday() in (5, 6) and now_ist.hour == 11 and 30 <= now_ist.minute <= 40:
        week_str = f"{now_ist.year}_W{now_ist.isocalendar()[1]}"
        from services.relationship_service import get_dormant_relationships
        for cid in get_active_target_chat_ids():
            key = f"{week_str}_{cid}_warmth"
            if not claim_watchdog_slot(key, ttl_seconds=604800):
                continue
            try:
                dormant = await asyncio.to_thread(get_dormant_relationships, cid, 30)
                if dormant:
                    lines = ["❤️ **Relationship Warmth & Catch-up Radar:**\n"]
                    for d in dormant:
                        lines.append(f"• **{d['name']}** ({d['relationship']}) se pichle 30+ din se koi contact nahi hua.")
                    lines.append("\nWeekend hai! Ek quick 'Hey, how have you been?' message bhej kar catch-up karein? 😊")
                    await broadcast_alert("\n".join(lines), specific_chat_id=cid)
            except Exception as e:
                logger.error(f"Warmth check error for {cid}: {e}")


_LAST_KEEP_ALIVE_TS = 0.0

async def _ping_keep_alive(now_ist):
    """Optional keep-alive self-ping (disabled by default so serverless Postgres/free instances can auto-suspend)."""
    global _LAST_KEEP_ALIVE_TS
    if os.getenv("ENABLE_SELF_KEEP_ALIVE", "").strip().lower() not in ("1", "true", "yes"):
        return
    import time
    curr_ts = time.time()
    if 7 <= now_ist.hour < 23 and (curr_ts - _LAST_KEEP_ALIVE_TS >= 600):
        _LAST_KEEP_ALIVE_TS = curr_ts
        base_url = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_BASE_URL") or "").strip()
        if not base_url:
            return
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.get(f"{base_url.rstrip('/')}/health")
        except Exception:
            pass


async def heartbeat_loop():
    """Continuous background monitoring daemon running inside FastAPI lifespan."""
    logger.info("Starting Proactive Heartbeat Daemon...")
    await asyncio.sleep(15)  # initial delay for startup
    tick = 0
    try:
        interval_sec = max(60, int(os.getenv("HEARTBEAT_INTERVAL_SEC", "360").strip()))
    except Exception:
        interval_sec = 360

    while not is_shutting_down():
        try:
            if not db.is_db_in_cooldown():
                now_ist = timeutil.now(IST)
                await _ping_keep_alive(now_ist)
                await check_evening_wrapup(now_ist)
                await check_subscription_watchdog_daily(now_ist)
                await check_birthday_watchdog_daily(now_ist)
                await check_pending_followups_daily(now_ist)
                await check_relationship_warmth_weekly(now_ist)
                await roll_daily_recurring_reminders(now_ist)
                if tick % 5 == 0:
                    try:
                        from main import tg
                        await replay_telegram_dead_letters(tg, limit=5)
                    except Exception as dl_err:
                        logger.debug(f"Heartbeat dead-letter replay notice: {dl_err}")
                if tick % 10 == 0:
                    try:
                        from memory.store import backfill_null_embeddings
                        await asyncio.to_thread(backfill_null_embeddings)
                    except Exception as emb_err:
                        logger.debug(f"Heartbeat embedding backfill notice: {emb_err}")
                    try:
                        from memory.extractor import replay_failed_extractions
                        await replay_failed_extractions(batch_size=3)
                    except Exception as ext_err:
                        logger.debug(f"Heartbeat extraction replay notice: {ext_err}")
        except Exception as exc:
            logger.error(f"Heartbeat loop iteration error: {repr(exc)}")
        tick += 1
        await asyncio.sleep(interval_sec)

