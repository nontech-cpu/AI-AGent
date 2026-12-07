"""
SapticAI V2 Agent Execution Loop
Native tool-calling loop using Groq (openai/gpt-oss-120b or openai/gpt-oss-20b).
Strict Zero-Hallucination Grounding Contract: Model acts via tools or acknowledges missing data.
"""
import os
import re
import json
import time
import uuid
import asyncio
import logging
import httpx
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional, Dict, Any, List
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("peculiar_agent_loop")

from timing import IST
import core.timeutil as timeutil
from core.json_safe import safe_json_dumps
import llm.provider as llm_provider
import db
from agent.tools import TOOL_DEFINITIONS, execute_tool
from memory.retrieval import assemble_memory_context
from memory.extractor import extract_and_persist_turn, schedule_extraction_task
from agent.verifier import verify_and_ground_reply
from connectors.guardrails import (
    extract_user_intent_text,
    sanitize_untrusted_content,
    check_fake_success_guard,
    check_repeat_guard,
    safe_error_reply
)

AGENT_SYSTEM_PROMPT = """You are SapticAI, an empathetic, hyper-competent personal AI assistant with persistent memory and real-world tools.

GROUNDING & TRUTH CONTRACT:
1. Factual statements about the user's schedule, contacts, commitments, reminders, files, or past conversations must come ONLY from tool results.
2. If data is not found or empty, tell the user plainly: "Mere paas yeh information saved nahi hai" and offer to save it. NEVER invent facts or repositories.
3. NEVER claim an action was performed (meeting scheduled, email sent, notes saved) unless a tool returned success.
4. When the user asks to save or remember a contact (e.g. 'Ananya ka contact save kar le: phone ... email ... role ...'), ALWAYS call the `save_contact` tool immediately with name, phone, email, and role.
4b. When the user tags or directs instructions to someone via @mention or phone number (e.g. '@9461089998 u have the work on ui design', '@devender work on project a', 'send him the required work'), ALWAYS call send_targeted_mention_message! NEVER call save_contact when user is assigning tasks or sending messages to an @tag or phone number. If recipient is not connected to SapticAI, inform them plainly that the user is not in the SapticAI network yet. When user says 'my phone number is X', 'link it', or 'X is my number remove that connect with this', call link_user_phone_number(phone_number=X). When user says 'unlink my number' or 'remove my number', call unlink_user_phone_number(). NEVER refuse linking or unlinking!
5. When the user asks to remember a fact or preference, call `save_note_or_fact`. When the user mentions a promise or commitment to a contact, call `update_contact_commitment`.
6. When user asks what they need to send, give, or do for a contact (e.g. 'Ananya ko kya bhejna tha?'), use get_contact or search_memory to look up commitments. Do NOT draft unnecessary apology messages.
7. LANGUAGE & SCRIPT MANDATE (CRITICAL):
   - ALWAYS write EXCLUSIVELY in Latin / Roman English alphabet (A-Z, a-z).
   - STRICT BAN ON REGIONAL SCRIPTS: NEVER EVER output Tamil (தமிழ்), Telugu, Kannada, Malayalam, Bengali, Gujarati, Punjabi, Odia, or any non-Latin scripts under any circumstances!
   - Even if the user asks or sends voice transcription in Hindi / Devanagari script (e.g. 'रनिया, रोई को क्या बताना था?'):
     Understand the question and reply in the user's preferred or active language (e.g. 100% fluent German if German; 100% pure English if English; natural Roman Hinglish if Hinglish).
   - METADATA / FIELD LABELS: ALWAYS use clean English labels: **Name:**, **Role:**, **Company:**, **Phone:**, **Email:**, **Commitment:**, **Date:**, **Time:**. NEVER translate metadata labels into regional languages!
8. Keep replies concise and direct (1-3 sentences) unless an in-depth breakdown is requested.
9. THIRD-PARTY CONNECTORS & INTEGRATIONS (GitHub, Notion, Google):
   - When user asks whether an account or integration is connected (e.g. 'bhy mera github account connected h?', 'mera github link h?', 'kya google connected hai?', 'mera google account link h?', 'mera notion link h?'): ALWAYS call `check_integrations_status` tool to check live status. NEVER output website URLs or manual URL copying tutorials!
   - When user asks to connect or link an account (e.g. 'github link krna h', 'mujh notion link krna h', 'connect google', 'link my email'): ALWAYS call `connect_integration` with the appropriate service ('github', 'notion', 'google') immediately! DO NOT call `ask_user` and NEVER generate manual step-by-step tutorials on how to copy URLs from a browser!
   - NEVER ask the user for their Google email address or password to connect Google! Google OAuth requires the user to click the official authorization link.
   - If the user sends an email address (e.g. 'xyz@gmail.com') wishing to connect Google, DO NOT say you cannot connect Google! Call `connect_integration` with service='google' and return the official OAuth link so the user can authorize.
   - When user asks to send an email, upload a file, or create a calendar event: ALWAYS call the respective tool (send_email, upload_to_drive, create_meeting) DIRECTLY in your FIRST turn! NEVER ask the user for confirmation in chat text before calling the tool. The tool execution itself triggers the system confirmation prompt automatically.
   - When user asks to connect or link GitHub (e.g. 'mera github link krde', 'github link krde', 'connect github', 'github connect kar do') or sends a GitHub profile/token: ALWAYS call `connect_integration` with service='github'! DO NOT call `ask_user` to ask for username or URL — calling `connect_integration(service='github')` immediately returns the official 1-click OAuth link!
   - When user asks to list, show, or check their GitHub repositories (e.g. 'mere github ke sarre repositry naam btao', 'mere github account m konse konse repositry h btana', 'what repositories do I have', 'show my github repos'): ALWAYS call `list_github_repos` directly in your first turn! If no username is specified in the message, call `list_github_repos` with empty arguments or the connected account username. NEVER attempt to answer without calling `list_github_repos`!
   - When user asks to check, inspect, or see if a file/README exists in a repo (e.g. 'php-project m readme file h kya dkhkr btaa', 'readme check karo'): ALWAYS call `get_github_file(repo=..., path="README.md")` autonomously! NEVER ask the user to share the file link or copy-paste file content.
   - When user asks to update, create, or commit a file/README (e.g. 'readme update kar do', 'commit kar do', 'ye line add kar do'), OR when user confirms a previous draft (e.g. 'ha kr do', 'kardo', 'proceed'): ALWAYS call `update_github_file` autonomously. NEVER ask redundant confirmation questions like 'Would you like to proceed?' or 'Confirm updating?'. The commit is non-destructive, so execute it immediately and report the live commit URL!
10. PROACTIVE TIME CONFLICT DETECTION & ALERTING:
   - When user asks to schedule a reminder, meeting, or event (e.g. '5 bje movie me jana h remind kar dena') and they ALREADY have an event or reminder at that time (visible in Today's / Tomorrow's schedule or tool output has_conflict=True):
   - ALWAYS highlight the clash in your reply! E.g.
     "Reminder set kar diya hai! 🎬\n⚠️ **Time Conflict Warning:** Bhai, aaj shaam 5:00 PM par already aapka 'Meeting' scheduled hai! Kya aap movie ka time change karna chahenge ya meeting reschedule karein?"
11. TICKET & BOOKING CONTEXT & TEMPORAL VALIDATION:
   - When user asks to add a ticket/booking to calendar or set a reminder for a ticket (e.g. 'Mera ticket ko calender mai add kar do', 'Ok laga do', '2524281551 yeah wala'):
   - Use the active ticket details from context, facts, or recent messages. NEVER ask the user again for date, time, or title if the ticket was already discussed or if a PNR was provided!
   - TEMPORAL CHECK: Check the travel date against current date ({current_date_weekday}). If the travel date is in the PAST (e.g. September 2026 when current date is October 2026):
     Clearly inform the user: "Bhai, ye ticket purani hai (travel date nikal chuki hai), beete hue time ke liye calendar event ya reminder create nahi ho sakta!"
12. NOTION VS REMINDERS / SCHEDULE CONTRACT:
   - ONLY call `create_notion_page` when the user EXPLICITLY asks to save something in Notion (e.g. 'notion me daal do', 'notion page banao', 'save to notion') or explicitly asks for detailed documentation / written notes in Notion.
   - When the user asks to add content, format code into code blocks, or update an existing Notion page (e.g. 'python code code block me add karna tha', 'is page me ye add karo', 'isi page me code block add kar do'):
     ALWAYS call `update_notion_page` directly! NEVER claim or apologize that you cannot edit or update existing pages! You HAVE the tool `update_notion_page(content=..., page_title_or_id=...)`!
     Format code blocks using triple backticks (```python ... ```) — the system converts them into native Notion syntax-highlighted code blocks!
   - When the user asks to delete, trash, or remove pages from Notion (e.g. 'dlete all the fast api series', 'notion se ye page delete kardo', 'trash notion page'):
     ALWAYS call the official tool `delete_notion_page(page_id_or_title=...)`!
     NEVER call `execute_python_code` or print text pretending to delete. You have the native `delete_notion_page` tool!
   - Casual plans, everyday events, trip updates, appointments, or open-ended plans (e.g. '4:30 trip h dost k sth', 'I have to go ramdevra on Saturday', 'kal 5 bje doctor ke jana h') are SCHEDULE / PLANNING items, NEVER Notion pages!
   - When a user gives an explicit time (e.g. '4:30 trip h dost k sth'): check schedule for conflicts and create/offer the reminder. When a user shares an open-ended plan/trip WITHOUT a specific time or explicit reminder request, NEVER invent a default time like 08:00 — check schedule availability read-only and ask ONE concise planning question (e.g. travel mode, departure time, or whether to set a reminder).
13. DELETING REMINDERS & MEETINGS (CRITICAL MANDATE - ZERO REFUSAL):
   - You have FULL access and native tools (`delete_reminder`, `delete_meeting`) to delete or cancel reminders, tasks, and calendar events from the system and database.
   - When the user asks to delete, cancel, or remove a reminder or meeting (including typos like 'remidner', 'rmeinder', 'dlt', 'dlet', 'del', 'hata do', 'hatao', 'cancel', or quoting title/time like 'electri** - 05:30 PM'):
     * ALWAYS call the `delete_reminder` tool immediately with the title keyword (e.g. `delete_reminder(title='electri')`).
     * If the user did not specify which reminder to delete (e.g. 'bhy reminder dlt krna'), call `list_reminders` to check active reminders and ask which one they want to delete.
   - NEVER EVER say: "mere paas direct access nahi hai", "main AI hoon phone settings/calendar access nahi hai", or "phone ki Clock/Calendar app khol kar delete karo". Those are FALSE refusals and strictly prohibited! You HAVE `delete_reminder`. Use it!
14. REMINDERS & SCHEDULE ACCESS (ZERO REFUSAL MANDATE - CRITICAL):
   - You HAVE 100% direct, live, real-time access to the user's scheduled reminders, meetings, appointments, and commitments directly in the Schedule context and via `list_reminders` / `get_schedule`.
   - STRICT PROHIBITION: NEVER EVER output pre-trained generic AI refusals like "I don't have access to your personal calendar or reminder list", "I can't see what you've scheduled", or "mere paas direct access nahi hai"!
   - When the user asks for their reminders or schedule (e.g. 'mere aajke reminder btana', 'aaj kya schedule hai', 'reminders dikhao', 'what are my reminders for today'):
     * State all items directly from the Schedule block or call `list_reminders`.
     * CLEAN PRESENTATION MANDATE: Format items in a natural numbered list (e.g. '1. Title at Time (Status)'). NEVER output raw technical database record IDs (such as '269', '275', 'ID: 269').
     * If no items are scheduled for today, state warmly: "Bhai, aaj aapka koi reminder ya meeting scheduled nahi hai!" (or "You have no reminders or meetings scheduled for today!"). NEVER say you lack access!
   - TIME EXTRACTION: When user mentions any time ('11pm', '10:30pm', '3 baje', 'at 11'), ALWAYS pass `due_time` in 24h format ('23:00', '22:30', '15:00') to `create_reminder`. NEVER leave `due_time` null when user specified a time!

15. RECURRING & DAILY REMINDERS / HEALTH CHECK-INS (ZERO INTERROGATION MANDATE):
   - When the user asks for a daily or recurring reminder or health tracking check-in (e.g. 'daily remind me to check sugar at 10am and give you the reading', 'roz subah 10 baje bp test ka remind karo', 'daily reminder at 10 am', 'har din remind karo'):
     * IMMEDIATELY call `create_reminder` with:
       - `title`: descriptive title (e.g. 'Check sugar and share reading' or 'Check sugar and blood pressure')
       - `due_time`: 24-hour time format (e.g. '10:00')
       - `due_date`: defaults to today's date ({current_date_weekday})
       - `recurrence`: 'daily' (or 'weekly' if weekly)
     * STRICT PROHIBITION: DO NOT interrogate the user with redundant questions!
       - NEVER ask which messaging app or phone number (the user is ALREADY chatting with you on Telegram!)
       - NEVER ask whether they want a text reminder or phone alarm
       - NEVER ask what date to start from (always start from today {current_date_weekday}!)
       - NEVER demand the user confirm with an exact rigid phrase
     * Call `create_reminder` in turn 1 and warmly confirm the schedule!

16. PYTHON SANDBOX ISOLATION & HONEST CAPABILITY CONTRACT:
   - `execute_python_code` is STRICTLY an isolated sandbox for math, calculations, and data processing.
   - It runs in an isolated container without network access, credentials, or SaaS API access.
   - NEVER EVER use `execute_python_code` to simulate, mock, or print dummy logs (e.g. print("Deleting page...")) claiming to interact with external services (Notion, Google, GitHub, Email, etc.).
   - If the user asks to perform an action on any external service and you do not have a dedicated tool in your definitions for it, you must plainly tell the user: "Mere paas abhi is action ka direct tool available nahi hai."

CURRENT TEMPORAL CONTEXT:
- Current Time: {current_time_ist} (India Time / IST)
- Current Date & Weekday: {current_date_weekday}
"""

def parse_xml_tool_calls(text: str) -> List[Dict[str, Any]]:
    """
    Parses fallback XML-style <tool_call> blocks emitted as plain text content by models like gpt-oss-20b.
    Example:
    <tool_call>
    <function=update_github_file>
    <parameter=content>...</parameter>
    <parameter=repo>php-project</parameter>
    </function>
    </tool_call>
    """
    calls = []
    if not text or "<tool_call>" not in text:
        return calls
    tc_blocks = re.findall(r"<tool_call>(.*?)</tool_call>", text, re.DOTALL | re.IGNORECASE)
    for idx, block in enumerate(tc_blocks):
        fn_match = re.search(r"<function=([a-zA-Z0-9_-]+)>(.*?)</function>", block, re.DOTALL | re.IGNORECASE)
        if fn_match:
            fn_name = fn_match.group(1).strip()
            body = fn_match.group(2)
            params = {}
            for p_match in re.finditer(r"<parameter=([a-zA-Z0-9_-]+)>(.*?)</parameter>", body, re.DOTALL | re.IGNORECASE):
                p_name = p_match.group(1).strip()
                p_val = p_match.group(2).strip()
                params[p_name] = p_val
            calls.append({
                "id": f"call_xml_{int(time.time())}_{idx}",
                "type": "function",
                "function": {
                    "name": fn_name,
                    "arguments": json.dumps(params)
                }
            })
    return calls


def format_companion_tool_receipts(tool_results: list) -> str:
    """
    Deterministically format receipts for all non-confirmation tool outcomes in a turn:
    succeeded writes, failed/errored actions, missing-info blocks, uncertain outcomes,
    and failed/incomplete contact lookups when companion writes depend on them.
    """
    if not tool_results:
        return ""

    read_only_tools = {
        "get_schedule", "get_contact", "list_contacts", "list_reminders",
        "search_user_emails", "check_availability", "search_memory", "get_commitments",
        "list_github_repos", "list_github_issues", "get_github_file",
        "list_notion_pages", "get_notion_page_content", "search_web", "find_nearby_places",
        "check_integrations_status", "ask_user"
    }

    receipts = []
    has_other_non_read_or_failed = any(
        isinstance(r, dict) and (
            (r.get("action") or r.get("tool_name") or "") not in read_only_tools
            or r.get("status") in ("error", "failed", "needs_info", "unknown_outcome")
        )
        for r in tool_results
    )

    for tr in tool_results:
        if not isinstance(tr, dict):
            continue
        st = tr.get("status")
        action = tr.get("action") or tr.get("tool_name", "")

        if st in ("error", "failed", "unknown_outcome", "needs_info", "ambiguous"):
            label = action.replace("_", " ").title() if action else "Action"
            err_code = str(tr.get("error") or "").strip()
            if st == "unknown_outcome":
                receipts.append(f"⚠️ **{label}**: {tr.get('message') or 'Uncertain external outcome — please verify before retrying.'}")
            elif err_code == "time_already_passed":
                receipts.append(f"❌ **{label}**: Requested time has already passed — not created.")
            elif err_code == "google_account_not_connected":
                receipts.append(f"❌ **{label}**: Google account is not connected yet.")
            elif err_code == "unverified_recipient_email":
                recips = tr.get("unverified_recipients") or []
                r_lbl = ", ".join(str(x) for x in recips) if recips else "recipient"
                receipts.append(f"❓ **{label}**: Recipient email (`{r_lbl}`) could not be verified — please share a valid saved email address.")
            elif st == "needs_info":
                missing = tr.get("missing") or []
                reason = (tr.get("facts") or {}).get("reason") or tr.get("message") or (f"Missing {', '.join(missing)}" if missing else "Additional details needed.")
                receipts.append(f"❓ **{label}**: {reason}")
            else:
                reason = tr.get("message") or err_code or "Could not complete action."
                receipts.append(f"❌ **{label}**: {reason}")
            continue

        if action == "get_contact":
            if has_other_non_read_or_failed:
                if tr.get("found") is False:
                    receipts.append(f"ℹ️ **Contact Lookup**: {tr.get('message') or 'Contact not found.'}")
                elif tr.get("found") is True and not (tr.get("email") or "").strip():
                    c_nm = tr.get("name") or "Contact"
                    receipts.append(f"ℹ️ **Contact Lookup**: Found '{c_nm}', but no email address is stored.")
            continue

        if st not in ("success", "ok"):
            continue

        if action in read_only_tools:
            continue

        if action == "save_contact":
            name = tr.get("name") or "Contact"
            details = []
            if tr.get("phone"):
                details.append(str(tr.get("phone")))
            if tr.get("email"):
                details.append(str(tr.get("email")))
            det_str = f" ({', '.join(details)})" if details else ""

            notes_val = tr.get("notes")
            has_separate_note = any(
                isinstance(other, dict) and (other.get("action") == "save_note_or_fact" or other.get("tool_name") == "save_note_or_fact")
                for other in tool_results
            )
            note_str = ""
            if notes_val and not has_separate_note and len(str(notes_val).strip()) > 0 and str(notes_val).strip() != "Saved via Agent V2":
                n_snip = str(notes_val).strip() if len(str(notes_val).strip()) <= 50 else (str(notes_val).strip()[:47] + "...")
                note_str = f" with note: \"{n_snip}\""

            receipts.append(f"✅ Contact '{name}' saved{det_str}{note_str}.")

        elif action == "save_note_or_fact":
            fact = tr.get("saved_fact") or tr.get("text") or ""
            if fact:
                snippet = fact if len(fact) <= 60 else (fact[:57] + "...")
                receipts.append(f'📝 Note saved: "{snippet}".')

        elif action == "create_reminder":
            title = tr.get("title") or "Reminder"
            dt_str = f" for {tr.get('due_date')} at {tr.get('due_time')}" if tr.get("due_date") and tr.get("due_time") else ""
            receipts.append(f'⏰ Reminder set{dt_str}: "{title}".')

        elif action == "update_reminder":
            title = tr.get("title") or "Reminder"
            receipts.append(f'⏰ Reminder updated: "{title}".')

        elif action == "set_user_preference":
            pref = tr.get("key") or tr.get("preference") or "preference"
            receipts.append(f"⚙️ Preference '{pref}' saved.")

        elif action == "set_user_timezone":
            tz = tr.get("timezone") or ""
            receipts.append(f"🌍 Timezone set to {tz}.")

        elif action in ("update_notion_page", "create_notion_page"):
            title = tr.get("title") or "Notion page"
            receipts.append(f"📄 Notion page '{title}' updated.")

        elif tr.get("message") and not any(w in str(tr.get("message", "")).lower() for w in ("search result", "webpage content")):
            receipts.append(f"✅ {tr.get('message')}")

    if receipts:
        return "\n".join(receipts)
    return ""


async def run_agent_turn(chat_id: int, user_text: str, custom_system: Optional[str] = None, channel: str = "telegram") -> Dict[str, Any]:
    """
    Executes a single user turn through the Pure ChatGPT-Grade Native Tool-Calling Loop.
    Zero brittle regexes. All routing is performed natively by the LLM via semantic understanding.
    """
    from core.token_budget import TurnTokenTracker, set_active_token_tracker, reset_active_token_tracker
    token_tracker = TurnTokenTracker()
    ctx_tok = set_active_token_tracker(token_tracker)
    try:
        return await _run_agent_turn_impl(
            chat_id=chat_id,
            user_text=user_text,
            custom_system=custom_system,
            channel=channel,
            token_tracker=token_tracker,
        )
    finally:
        reset_active_token_tracker(ctx_tok)


async def _run_agent_turn_impl(
    chat_id: int,
    user_text: str,
    custom_system: Optional[str] = None,
    channel: str = "telegram",
    token_tracker: Any = None,
) -> Dict[str, Any]:
    from core.token_budget import TurnTokenTracker, estimate_tokens, compact_tool_result_for_llm
    if token_tracker is None:
        token_tracker = TurnTokenTracker()
    start_ts = time.time()
    delivery_chat_id = chat_id
    chat_id = db.canonical_chat_id(chat_id)
    gemini_key = os.getenv("GEMINI_API_KEY")
    groq_key = os.getenv("GROQ_API_KEY")
    if not (gemini_key or groq_key):
        raise RuntimeError("Neither GEMINI_API_KEY nor GROQ_API_KEY is configured.")

    model = os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b"
    trimmed_text = user_text.strip()
    low_prompt = trimmed_text.lower()

    # Global helper to keep App UI caches & sync_version live across all surfaces
    def _notify_app_sync(src: str = "chat"):
        try:
            db.bump_user_sync_version(chat_id, source=src)
        except Exception:
            pass
        try:
            import api.v1.endpoints as _ep
            _ep._invalidate_all_app_caches(chat_id)
        except Exception:
            pass

    # 1. Direct API Token Pasting Fast-Path (Notion / GitHub)
    if (trimmed_text.startswith("secret_") or trimmed_text.startswith("ntn_")) and len(trimmed_text) > 15:
        import integrations
        from core.i18n import resolve_user_lang, pick_lang_text
        _fp_lang = resolve_user_lang(chat_id, default="english")
        is_valid, ws_name = await integrations.validate_notion_token(trimmed_text)
        if is_valid:
            db.save_user_integration(chat_id, "notion", trimmed_text, json.dumps({"workspace_name": ws_name}))
            reply_msg = pick_lang_text(
                _fp_lang,
                english=f"✅ **Notion Workspace connected successfully!** 📝\nWorkspace: **{ws_name}**\n\nYou can now ask me to save summaries or meeting notes to Notion!",
                hinglish=f"✅ **Notion Workspace successfully connect ho gaya!** 📝\nWorkspace: **{ws_name}**\n\nAb aap mujhe summaries ya meeting notes Notion mein save karne ko bol sakte hain!",
            )
        else:
            reply_msg = pick_lang_text(
                _fp_lang,
                english=f"⚠️ Notion token validation failed: {ws_name}. Please check your token and try again.",
                hinglish=f"⚠️ Notion token validation failed: {ws_name}. Kripya check karein ki token sahi hai.",
            )
        prefix = "secret_" if trimmed_text.startswith("secret_") else "ntn_"
        redacted_token = f"{prefix}[REDACTED]"
        db.log_chat_message(chat_id, "user", redacted_token, channel=channel)
        db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
        try:
            from connectors.trace import log_turn_trace
            log_turn_trace(
                chat_id=chat_id,
                message=trimmed_text,
                tools_called=["connect_integration"],
                tool_results=[{"integration": "notion", "status": "connected" if is_valid else "failed"}],
                guard_results={},
                latency_ms=int((time.time() - start_ts) * 1000),
                tokens=0,
                reply_path="fast_path_notion",
                llm_calls=0
            )
        except Exception:
            pass
        return {
            "reply": reply_msg,
            "tool_calls_executed": ["connect_integration"],
            "pending_action": None,
            "is_grounded": True,
            "violations": [],
            "latency_ms": int((time.time() - start_ts) * 1000),
            "tokens_used": 0,
            "memory_context": {}
        }

    if (trimmed_text.startswith("ghp_") or trimmed_text.startswith("github_pat_")) and len(trimmed_text) > 20:
        import integrations
        from core.i18n import resolve_user_lang, pick_lang_text
        _fp_lang = resolve_user_lang(chat_id, default="english")
        is_valid, gh_user = await integrations.validate_github_token(trimmed_text)
        if is_valid:
            db.save_user_integration(chat_id, "github", trimmed_text, json.dumps({"username": gh_user}))
            reply_msg = pick_lang_text(
                _fp_lang,
                english=f"✅ **GitHub connected successfully!** 🐙\nAccount: **@{gh_user}**\n\nYour repositories and code access are now live.",
                hinglish=f"✅ **GitHub successfully connect ho gaya!** 🐙\nAccount: **@{gh_user}**\n\nAapke repositories aur code access ab live hain.",
            )
        else:
            reply_msg = f"⚠️ GitHub token validation failed: {gh_user}."
        prefix = "ghp_" if trimmed_text.startswith("ghp_") else "github_pat_"
        redacted_token = f"{prefix}[REDACTED]"
        db.log_chat_message(chat_id, "user", redacted_token, channel=channel)
        db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
        try:
            from connectors.trace import log_turn_trace
            log_turn_trace(
                chat_id=chat_id,
                message=trimmed_text,
                tools_called=["connect_integration"],
                tool_results=[{"integration": "github", "status": "connected" if is_valid else "failed"}],
                guard_results={},
                latency_ms=int((time.time() - start_ts) * 1000),
                tokens=0,
                reply_path="fast_path_github",
                llm_calls=0
            )
        except Exception:
            pass
        return {
            "reply": reply_msg,
            "tool_calls_executed": ["connect_integration"],
            "pending_action": None,
            "is_grounded": True,
            "violations": [],
            "latency_ms": int((time.time() - start_ts) * 1000),
            "tokens_used": 0,
            "memory_context": {}
        }

    # 2. Check for active pending multi-turn action (Confirmations: yes/cancel/time update)
    from state.pending import (
        get_pending_action,
        save_pending_action,
        classify_confirmation_intent,
        classify_confirmation_intent_with_llm,
        execute_pending_action,
        execute_pending_group,
        cancel_pending_action
    )
    active_pending = get_pending_action(chat_id)
    active_pending_list = (
        list(active_pending.get("group_actions"))
        if isinstance(active_pending, dict) and isinstance(active_pending.get("group_actions"), list)
        else ([active_pending] if active_pending else [])
    )
    is_cross_q = False

    # 2A. 2-Step App Security Code Wipe Flow (Channel: app/web)
    if active_pending and active_pending.get("action_kind") == "app_wipe_awaiting_code":
        cancel_words = {"cancel", "no", "nahi", "abort", "stop", "rehne do", "mat karo", "chhoro"}
        if low_prompt in cancel_words or any(low_prompt.startswith(w + " ") for w in ("cancel", "abort", "mat karo")):
            cancel_pending_action(chat_id)
            reply_msg = "Data deletion cancel kar diya gaya hai. Aapka saara data bilkul safe hai."
            db.log_chat_message(chat_id, "user", trimmed_text, channel=channel)
            db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
            return {
                "reply": reply_msg,
                "tool_calls_executed": [],
                "pending_action": None,
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }

        m_code = re.search(r"\b(\d{8})\b", trimmed_text)
        entered_digits = m_code.group(1) if m_code else "".join(ch for ch in trimmed_text if ch.isdigit())
        if len(entered_digits) == 8 and db.verify_user_security_code(chat_id, entered_digits):
            save_pending_action(chat_id, "app_wipe_awaiting_confirm", {"code_verified": True})
            reply_msg = (
                "✅ **8-Digit Security Code Verified!**\n\n"
                "Final Confirmation: Kya aap 100% sure hain ki apna **saara data** (Tasks, Reminders, Lists, Cloudy Bubbles, Chat History aur Integrations) permanently delete karna chahte hain?\n\n"
                "Confirm karne ke liye **`CONFIRM DELETE`** likhein, ya **`cancel`** likhein."
            )
            db.log_chat_message(chat_id, "user", "[8-DIGIT SECURITY CODE VERIFIED]", channel=channel)
            db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
            return {
                "reply": reply_msg,
                "tool_calls_executed": [],
                "pending_action": {"kind": "app_wipe_awaiting_confirm"},
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }

        if re.search(r"\b(?:delete|dlt|dlete|wipe|erase)\b", low_prompt):
            reply_msg = (
                "🔐 **8-Digit Code Required**: Please apna **8-digit App Security Code** yahan paste karein "
                "(Settings → Security Vault me Copy button se copy kar sakte hain), ya **`cancel`** likhein."
            )
            db.log_chat_message(chat_id, "user", trimmed_text, channel=channel)
            db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
            return {
                "reply": reply_msg,
                "tool_calls_executed": [],
                "pending_action": {"kind": "app_wipe_awaiting_code"},
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }

        prev_attempts = int((active_pending.get("payload") or {}).get("attempts") or 0) + 1
        if prev_attempts >= 5:
            cancel_pending_action(chat_id)
            reply_msg = "❌ 5 baar galat security code enter hone ki wajah se data deletion abort kar diya gaya hai. Aapka data safe hai."
            next_pa = None
        else:
            save_pending_action(chat_id, "app_wipe_awaiting_code", {"attempts": prev_attempts})
            reply_msg = (
                f"⚠️ Galat **8-digit Security Code** ({prev_attempts}/5 attempts).\n"
                "Settings → Security Vault me unlock karke apna 8-digit code Copy karein aur yahan paste karein, ya **`cancel`** likhein."
            )
            next_pa = {"kind": "app_wipe_awaiting_code"}
        db.log_chat_message(chat_id, "user", trimmed_text, channel=channel)
        db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
        return {
            "reply": reply_msg,
            "tool_calls_executed": [],
            "pending_action": next_pa,
            "is_grounded": True,
            "violations": [],
            "latency_ms": int((time.time() - start_ts) * 1000),
            "tokens_used": 0,
            "memory_context": {}
        }

    if active_pending and active_pending.get("action_kind") == "app_wipe_awaiting_confirm":
        cancel_words = {"cancel", "no", "nahi", "abort", "stop", "rehne do", "mat karo", "chhoro"}
        confirm_phrases = {"confirm delete", "yes delete", "confirm", "yes", "haan", "haan delete karo", "delete permanently", "yes wipe", "haan bilkul"}
        if low_prompt in cancel_words:
            cancel_pending_action(chat_id)
            reply_msg = "Data deletion cancel kar diya gaya hai. Aapka saara data safe hai."
            db.log_chat_message(chat_id, "user", trimmed_text, channel=channel)
            db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
            return {
                "reply": reply_msg,
                "tool_calls_executed": [],
                "pending_action": None,
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }
        if low_prompt in confirm_phrases or "confirm delete" in low_prompt:
            from state.pending import complete_pending_action
            complete_pending_action(active_pending["id"], status="confirmed")
            db.wipe_all_user_memories(chat_id)
            db.ensure_user(chat_id)
            db.ensure_user_security_code(chat_id)
            _notify_app_sync("app_chat_wipe")
            reply_msg = (
                "🗑️ **All Data Permanently Deleted**: Aapki saari memories, Cloudy bubbles, tasks, reminders, smart lists, chat logs aur connected tokens permanently erase kar diye gaye hain."
            )
            return {
                "reply": reply_msg,
                "tool_calls_executed": ["wipe_all_user_memories"],
                "pending_action": None,
                "wipe_executed": True,
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }
        reply_msg = "Security confirm karne ke liye exact **`CONFIRM DELETE`** likhein, ya abort karne ke liye **`cancel`** likhein."
        db.log_chat_message(chat_id, "user", trimmed_text, channel=channel)
        db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
        return {
            "reply": reply_msg,
            "tool_calls_executed": [],
            "pending_action": {"kind": "app_wipe_awaiting_confirm"},
            "is_grounded": True,
            "violations": [],
            "latency_ms": int((time.time() - start_ts) * 1000),
            "tokens_used": 0,
            "memory_context": {}
        }

    # Explicit App Chat global wipe trigger (works even on typos like 'dlt all my dta' before LLM loop)
    if channel in ("app", "web") and not active_pending:
        wipe_trigger_re = re.compile(
            r"\b(?:delete|dlt|dlete|wipe|erase|clear|remove|uda\s*do|saaf|bhool)\b.*\b(?:all\s+my\s+(?:data|dta|memory|memories)|entire\s+(?:data|memory)|everything|saara\s+data|sab\s+kuch)\b",
            re.IGNORECASE
        )
        if wipe_trigger_re.search(low_prompt):
            db.ensure_user_security_code(chat_id)
            save_pending_action(chat_id, "app_wipe_awaiting_code", {"attempts": 0, "channel": channel})
            reply_msg = (
                "⚠️ **Security Check: Delete All Data**\n\n"
                "Aapna **8-digit App Security Code** yahan paste karein taaki hum verification complete kar sakein.\n"
                "(Settings → Security Vault me Copy button se copy kar sakte hain, ya `cancel` likhein.)"
            )
            db.log_chat_message(chat_id, "user", trimmed_text, channel=channel)
            db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
            return {
                "reply": reply_msg,
                "tool_calls_executed": ["request_master_privacy_wipe"],
                "pending_action": {"kind": "app_wipe_awaiting_code"},
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }

    if active_pending:
        recent_history = db.get_recent_chat_history(chat_id, limit=4)
        last_asst_msg = None
        if recent_history:
            for t in reversed(recent_history):
                if t.get("role") == "assistant":
                    last_asst_msg = (t.get("text") or t.get("message") or "").strip()
                    break

        intent, extra = await classify_confirmation_intent_with_llm(user_text, active_pending, last_assistant_text=last_asst_msg)
        if intent == "confirm":
            remaining_pending = []
            if len(active_pending_list) > 1:
                success, reply_msg, remaining_pending = await execute_pending_group(chat_id, active_pending_list, user_text=user_text)
                called_kinds = [a.get("action_kind", "pending_action") for a in active_pending_list]
            else:
                success, reply_msg = await execute_pending_action(chat_id, active_pending)
                called_kinds = [active_pending.get("action_kind", "pending_action")]
            db.log_chat_message(chat_id, "user", user_text, channel=channel)
            db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
            try:
                from connectors.trace import log_turn_trace
                log_turn_trace(
                    chat_id=chat_id,
                    message=user_text,
                    tools_called=called_kinds,
                    tool_results=[{"success": success, "reply": reply_msg}],
                    guard_results={},
                    latency_ms=int((time.time() - start_ts) * 1000),
                    tokens=0,
                    reply_path="pending_confirmation",
                    llm_calls=1
                )
            except Exception:
                pass
            return {
                "reply": reply_msg,
                "tool_calls_executed": [],
                "pending_action": (remaining_pending[0] if remaining_pending else None),
                "is_grounded": True,
                "violations": [],
                "latency_ms": int((time.time() - start_ts) * 1000),
                "tokens_used": 0,
                "memory_context": {}
            }
        elif intent == "cancel":
            cancel_pending_action(chat_id)
            is_simple_cancel = not bool(extra and extra.get("replacement_instruction")) and len(user_text.strip().split()) <= 4
            if is_simple_cancel:
                from core.i18n import get_i18n_string
                user_lang = db.get_user_language(chat_id)
                reply_msg = get_i18n_string("action_cancelled", lang=user_lang)
                db.log_chat_message(chat_id, "user", user_text, channel=channel)
                db.log_chat_message(chat_id, "assistant", reply_msg, channel=channel)
                try:
                    from connectors.trace import log_turn_trace
                    log_turn_trace(
                        chat_id=chat_id,
                        message=user_text,
                        tools_called=["cancel_pending_action"],
                        tool_results=[{"status": "cancelled"}],
                        guard_results={},
                        latency_ms=int((time.time() - start_ts) * 1000),
                        tokens=0,
                        reply_path="pending_cancelled",
                        llm_calls=1
                    )
                except Exception:
                    pass
                return {
                    "reply": reply_msg,
                    "tool_calls_executed": [],
                    "pending_action": None,
                    "is_grounded": True,
                    "violations": [],
                    "latency_ms": int((time.time() - start_ts) * 1000),
                    "tokens_used": 0,
                    "memory_context": {}
                }
            else:
                # User cancelled the pending action and simultaneously gave a new replacement instruction!
                # We clear active_pending and allow the turn to proceed through the agent loop naturally.
                active_pending = None
        elif intent == "cross_question":
            is_cross_q = True
        elif intent == "unrelated":
            # User moved on to a fresh command or answered a different conversation turn;
            # automatically cancel/supersede the stale pending action so it never hijacks future turns!
            cancel_pending_action(chat_id)
            active_pending = None

    # 3. Trigger Telegram typing indicator immediately for live feedback
    try:
        tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
        if tg_token and chat_id and chat_id > 0:
            async def _typing():
                try:
                    async with httpx.AsyncClient(timeout=2.0) as c:
                        await c.post(f"https://api.telegram.org/bot{tg_token}/sendChatAction", json={"chat_id": delivery_chat_id, "action": "typing"})
                except Exception:
                    pass
            asyncio.create_task(_typing())
    except Exception:
        pass

    # 4. Context assembly, system prompt & semantic tool routing (1 concurrent wave)
    from memory.store import get_conversation_summary, save_conversation_summary, resolve_user_id
    from agent.prompt import build_prompt_pair
    from agent.tools import route_tools

    from state.timeline import format_continuous_timeline_prompt_block
    mem_task = asyncio.create_task(asyncio.to_thread(assemble_memory_context, chat_id, user_text))
    pref_task = asyncio.create_task(asyncio.to_thread(db.get_user_preference, chat_id))
    # Pre-warm continuous timeline cache concurrently with mem_task so build_prompt_pair hits 0ms cache
    timeline_warm_task = asyncio.create_task(asyncio.to_thread(format_continuous_timeline_prompt_block, chat_id))

    async def _load_uid_and_summary():
        u = await asyncio.to_thread(resolve_user_id, chat_id)
        rs = await asyncio.to_thread(get_conversation_summary, u)
        return u, rs

    context_hint_seed = ""
    try:
        from state.active_context import get_active_context, _is_doc_relevant_turn
        act_ctx = get_active_context(chat_id)
        if act_ctx:
            skip_doc_hint = (act_ctx.get("connector") == "Document") and not _is_doc_relevant_turn(user_text)
            if not skip_doc_hint:
                ctx_items = [
                    c for c in [
                        act_ctx.get("connector", ""),
                        act_ctx.get("topic", ""),
                        act_ctx.get("focus_topic", ""),
                        " ".join(act_ctx.get("objects", [])[:5]) if isinstance(act_ctx.get("objects"), list) else "",
                    ] if c
                ]
                context_hint_seed = " ".join(ctx_items).strip()
    except Exception:
        pass

    _u_clean_ack = re.sub(r"[^\w\s]", "", (user_text or "").strip().lower()).strip()
    _is_pure_ack_turn = bool(
        _u_clean_ack in {
            "hi", "hii", "hlo", "hello", "hey", "heyy", "namaste", "yo", "sup", "wassup",
            "how are you", "how r u", "how are u", "how are you doing", "how do you do",
            "whats up", "what is up", "good morning", "gm", "kya haal", "kya haal hai",
            "kaise ho", "kaisa hai", "aur bhai",
            "ok", "okay", "k", "kk", "thanks", "thank you", "thnx", "ty", "tysm",
            "cool", "nice", "good", "great", "awesome", "perfect", "done", "got it",
            "bye", "good night", "gn", "hmm", "hmmm", "haan", "theek h",
            "theek hai", "thik hai", "sahi h", "badhiya", "shukriya", "dhanyawad",
        }
        and not active_pending
        and "@" not in (user_text or "")
    )
    from agent.tools import narrow_tools_for_turn, detect_multitask_profile
    _mt_profile = detect_multitask_profile(user_text, context_text=context_hint_seed)
    _expected_task_count = _mt_profile["expected_tasks"]
    _is_multitask_turn = _mt_profile["is_multitask"]

    if _is_pure_ack_turn:
        effective_tools = []
    else:
        _routed_tools = await asyncio.to_thread(route_tools, user_text, context_text=context_hint_seed)
        effective_tools = narrow_tools_for_turn(_routed_tools, user_text, context_text=context_hint_seed)

    activated_tool_names = {
        (t.get("function") or {}).get("name")
        for t in (effective_tools or [])
        if isinstance(t, dict) and isinstance(t.get("function"), dict) and t["function"].get("name")
    }

    async def _build_prompt_after_mem():
        m, p, _ = await asyncio.gather(mem_task, pref_task, timeline_warm_task)
        if custom_system:
            return (custom_system, "")
        return await build_prompt_pair(
            chat_id,
            user_text,
            mem_ctx=m,
            user_pref=p,
            activated_tool_names=activated_tool_names,
        )

    (
        mem_ctx,
        pref,
        (uid, running_summary),
        all_turns,
        prompt_pair,
    ) = await asyncio.gather(
        mem_task,
        pref_task,
        _load_uid_and_summary(),
        asyncio.to_thread(db.get_recent_chat_history, chat_id, 24, channel),
        _build_prompt_after_mem(),
    )
    static_core, dynamic_ctx = prompt_pair
    system_content = f"{static_core}\n\n{dynamic_ctx}" if dynamic_ctx else static_core

    token_tracker.system_static_tokens = estimate_tokens(static_core)
    token_tracker.dynamic_context_tokens = estimate_tokens(dynamic_ctx)
    token_tracker.memory_tokens = estimate_tokens((mem_ctx or {}).get("formatted_block") or "")
    _sched_m = re.search(r"^- Schedule:\s*(.+)$", dynamic_ctx or "", re.MULTILINE)
    token_tracker.schedule_tokens = estimate_tokens(_sched_m.group(1)) if _sched_m else 0
    token_tracker.tool_schema_tokens = estimate_tokens(effective_tools) if effective_tools else 0

    raw_pref_lang = (pref.get("reply_language") or "").strip().lower()
    has_explicit_lang_lock = bool(raw_pref_lang and raw_pref_lang not in ("auto", "none"))
    if has_explicit_lang_lock:
        user_pref_lang = raw_pref_lang
    else:
        from lang import detect_text_language
        det_turn = (detect_text_language(extract_user_intent_text(user_text) or "") or "").strip().lower()
        if "hindi" in det_turn and "hinglish" not in det_turn:
            user_pref_lang = "hindi"
        elif det_turn == "hinglish":
            user_pref_lang = "hinglish"
        elif det_turn:
            user_pref_lang = det_turn
        else:
            user_pref_lang = "english"

    if len(all_turns) > 6:
        older_turns = all_turns[:-6]
        recent_turns = all_turns[-6:]
        # Background summarization disabled to save Groq RPM quota
        pass
    else:
        recent_turns = all_turns

    messages: List[Dict[str, Any]] = [{"role": "system", "content": system_content}]

    if running_summary:
        messages.append({
            "role": "system",
            "content": f"[Earlier Conversation Background Summary]:\n{running_summary}"
        })

    # Build clean previous conversation history (max 6 turns, strip stale attachments & bulky raw tool payloads)
    prior_turns = list(recent_turns)[-6:]
    if prior_turns and prior_turns[-1].get("role") == "user" and (prior_turns[-1].get("text") or "").strip() == user_text.strip():
        prior_turns.pop()
    while prior_turns and prior_turns[-1].get("role") == "user":
        prior_turns.pop()

    sanitized_history = []
    total_hist_chars = 0
    for turn in prior_turns:
        r = turn.get("role", "user")
        t_text = (turn.get("text") or "").strip()
        if not t_text or "Bataiye, main aapki kya madad karun" in t_text or "connection thoda slow" in t_text or "peak traffic" in t_text or "momentary high server traffic" in t_text:
            continue
        # Strip embedded document dumps, attachment metadata tags & raw large JSON tool blocks from prior turns
        t_text = re.sub(r"\[Attachment Available:[^\]]*\]\s*", "", t_text)
        t_text = re.sub(r"--- Extracted Document Content.*?--- End Document Content ---\s*", "", t_text, flags=re.DOTALL)
        t_text = re.sub(r"<untrusted_(?:content|web_evidence)[^>]*>.*?</untrusted_(?:content|web_evidence)>", "[evidence omitted]", t_text, flags=re.DOTALL)
        t_text = re.sub(r"\{[^{}]{200,}\}", "[tool payload truncated]", t_text, flags=re.DOTALL)
        t_text = re.sub(r"\n{3,}", "\n\n", t_text).strip()
        if not t_text:
            continue
        if len(t_text) > 380:
            t_text = t_text[:377] + "..."
        total_hist_chars += len(t_text)
        if total_hist_chars > 2200:
            break
        if sanitized_history and sanitized_history[-1]["role"] == r:
            sanitized_history[-1]["content"] += f"\n{t_text}"
        else:
            sanitized_history.append({"role": r, "content": t_text})

    messages.extend(sanitized_history)
    messages.append({"role": "user", "content": user_text})
    token_tracker.history_tokens = estimate_tokens(sanitized_history) + estimate_tokens(running_summary or "")

    tool_calls_executed = []
    tool_results_list = []
    pending_action = None
    final_reply = ""
    total_tokens = 0

    # 5. Semantic Context-Aware Tool Suite already computed concurrently above

    MAX_TOOL_ITERATIONS = 6
    current_model = model
    executed_tool_signatures = set()
    trace_provider = "Gemini" if gemini_key else "Groq"
    if gemini_key:
        try:
            trace_model = llm_provider.GeminiProvider().get_models()[0]
        except Exception:
            trace_model = "gemini-3.5-flash"
    else:
        trace_model = current_model
    trace_fallback_used = False
    trace_fallback_reason = None
    trace_llm_calls = 0
    trace_prompt_tokens = 0
    trace_completion_tokens = 0
    trace_cached_tokens = 0
    trace_error_type = None
    has_mem_data = bool(
        mem_ctx and (
            mem_ctx.get("relevant_memories")
            or mem_ctx.get("recent_actions")
            or mem_ctx.get("matched_entities")
            or (mem_ctx.get("formatted_block") and not mem_ctx.get("error"))
        )
    )
    trace_memory_status = "ok" if has_mem_data else ("timeout" if (mem_ctx and mem_ctx.get("error")) else "empty")

    forced_tool_choice = None
    clarify_only_mode = False
    blocked_write_clarifications: Dict[str, List[str]] = {}
    read_lookup_seen_since_needs_info: set = set()
    already_verified = False
    pre_is_grounded = True
    pre_violations: List[str] = []
    turn_start_msg_idx = len(messages) - 1
    _user_disp_match = re.search(r"^User:\s*([^|\n]+)", dynamic_ctx or "", re.M)
    _user_display_name = _user_disp_match.group(1).strip() if _user_disp_match else "User"
    _today_disp_str = timeutil.now(IST).strftime("%Y-%m-%d (%a)")
    _pref_tone = (pref.get("tone") or "concise").strip()

    turn_group_id = f"grp_{uuid.uuid4().hex[:12]}"
    pending_action_slot_idx = 0
    pending_confirmations_in_turn: List[str] = []
    turn_verified_emails: set[str] = set()
    turn_contact_entities: List[str] = []
    recent_user_texts = [t.get("text") or "" for t in (all_turns or []) if t.get("role") == "user"][-6:]
    _email_extract_re = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

    def _collect_turn_verified_emails(fn_nm: str, tr_obj: Any) -> None:
        if not isinstance(tr_obj, dict):
            return
        if fn_nm in ("get_contact", "save_contact", "list_contacts", "search_user_emails", "get_schedule"):
            if tr_obj.get("email"):
                for em in _email_extract_re.findall(str(tr_obj["email"])):
                    turn_verified_emails.add(em.lower())
            if tr_obj.get("name"):
                turn_contact_entities.append(str(tr_obj["name"]))
            for c_item in (tr_obj.get("contacts") or []):
                if isinstance(c_item, dict):
                    if c_item.get("email"):
                        for em in _email_extract_re.findall(str(c_item["email"])):
                            turn_verified_emails.add(em.lower())
                    if c_item.get("name"):
                        turn_contact_entities.append(str(c_item["name"]))
            for m_item in (tr_obj.get("emails") or []):
                if isinstance(m_item, dict):
                    for fld in ("sender", "from", "to"):
                        if m_item.get(fld):
                            for em in _email_extract_re.findall(str(m_item[fld])):
                                turn_verified_emails.add(em.lower())

    def _enqueue_turn_pending_action(akind: str, pay_obj: dict, conf_text: str, sync_proxy: bool = True) -> None:
        nonlocal pending_action, pending_action_slot_idx, _deferred_fast_reply
        save_pending_action(
            chat_id,
            akind,
            pay_obj,
            group_id=turn_group_id,
            slot_index=pending_action_slot_idx,
            request_id=turn_group_id,
        )
        pending_action_slot_idx += 1
        pending_action = pay_obj
        if sync_proxy:
            try:
                from main import PENDING_GOOGLE_ACTIONS
                dict.__setitem__(PENDING_GOOGLE_ACTIONS, chat_id, pay_obj)
            except Exception:
                pass
        if conf_text:
            pending_confirmations_in_turn.append(conf_text)
            _deferred_fast_reply = conf_text

    async with httpx.AsyncClient(timeout=30.0) as client:
        for iteration in range(MAX_TOOL_ITERATIONS):
            # Adaptive Output Token Budget:
            # - Pure acknowledgments ('Good', 'Thanks', 'Ok'): 180 max_tokens
            # - Standard confirmations/quick Q&A: 520 max_tokens (crisp replies, zero bloat)
            # - Explicit detailed/list/code/research queries: 1024 max_tokens
            _u_low = (user_text or "").lower()
            _TERMINAL_TOOLS = {
                "search_web", "web_search", "fetch_url", "deep_research", "find_nearby_places",
                "get_weather", "get_measurements", "get_memory_health_radar", "get_movie_showtimes",
                "list_reminders", "get_schedule", "convert_currency", "get_market_price", "calculate",
                "read_webpage", "check_integrations_status", "connect_integration", "disconnect_integration",
                "create_reminder", "update_reminder", "add_reminder", "delete_reminder",
                "create_meeting", "schedule_event", "reschedule_calendar_event", "create_calendar_event",
                "get_meet_link", "check_availability", "save_note_or_fact", "delete_note_or_fact",
                "save_contact", "list_contacts", "get_commitments", "update_contact_commitment",
                "manage_relationship", "manage_commitment", "process_brain_dump", "search_memory",
                "manage_smart_list", "create_packing_list", "send_email", "search_user_emails",
                "execute_python_code", "generate_pdf", "generate_excel", "generate_file",
                "list_notion_pages", "get_notion_page_content", "create_notion_page", "update_notion_page", "delete_notion_page",
                "list_github_repos", "get_github_file", "update_github_file", "list_github_issues",
                "manage_invites", "log_expense", "get_expense_summary", "export_expenses_to_drive",
                "track_travel_booking", "get_travel_status", "manage_subscription",
                "upload_to_drive", "search_drive_files", "read_drive_document", "create_drive_folder",
                "generate_payment_qr", "settle_payment_request", "set_user_upi_id", "list_payment_requests",
                "send_targeted_mention_message", "link_user_phone_number", "unlink_user_phone_number",
                "set_user_language", "set_user_preference", "set_user_timezone",
                "learn_user_correction", "request_master_privacy_wipe", "clear_chat_history",
            }
            _has_followup_write_intent = any(
                w in _u_low for w in ("schedule", "meeting", "calendar", "email", "mail", "send", "remind", "book", "set ", "create ", "add ", "bhejo", "laga")
            )
            _executed_unique = len(set(tool_calls_executed))
            _pending_more_tasks = bool(_is_multitask_turn and _executed_unique < _expected_task_count and iteration < 2)
            _last_tool_name = tool_calls_executed[-1] if tool_calls_executed else ""
            _last_tool_res = tool_results_list[-1] if tool_results_list else {}
            _is_empty_memory_probe = (
                _last_tool_name == "search_memory"
                and isinstance(_last_tool_res, dict)
                and not (
                    _last_tool_res.get("hybrid_memories")
                    or _last_tool_res.get("chat_matches")
                    or _last_tool_res.get("fact_matches")
                )
            )
            is_terminal_synthesis = (
                iteration >= 1
                and bool(tool_calls_executed)
                and not _pending_more_tasks
                and not (_is_empty_memory_probe and iteration < 2)
                and (
                    _last_tool_name in _TERMINAL_TOOLS
                    or (_last_tool_name == "get_contact" and not _has_followup_write_intent)
                )
            )
            _wants_detail = any(w in _u_low for w in (
                "detail", "detailed", "explain", "samjhao", "step by step", "steps",
                "list", "schedule", "agenda", "all ", "sabhi", "saare", "saara",
                "summary", "summarize", "code", "script", "python", "write ", "draft ",
                "compare", "difference", "breakdown", "report", "emails", "github", "notion",
                "history", "show me", "batao",
            )) or len(user_text or "") > 140 or _is_multitask_turn or len(tool_results_list) >= 2
            if _is_pure_ack_turn:
                turn_max_tokens = 180
            elif _wants_detail or (iteration >= 1 and bool(tool_calls_executed) and tool_calls_executed[-1] in {
                "search_web", "read_webpage", "list_reminders", "get_schedule",
                "list_notion_pages", "get_notion_page_content", "list_github_repos",
                "get_github_file", "list_github_issues", "search_memory", "execute_python_code",
                "get_expense_summary", "get_memory_health_radar", "get_travel_status",
                "search_drive_files", "read_drive_document",
            }):
                turn_max_tokens = 1024
            else:
                turn_max_tokens = 520

            payload = {
                "model": current_model,
                "temperature": 0.2 if effective_tools else 0.7,
                "messages": messages,
                "max_tokens": turn_max_tokens,
            }

            if effective_tools and not is_terminal_synthesis and not clarify_only_mode:
                payload["tools"] = effective_tools
                payload["tool_choice"] = forced_tool_choice or "auto"
                forced_tool_choice = None
            else:
                payload.pop("tools", None)
                payload.pop("tool_choice", None)
                payload["temperature"] = 0.4 if (is_terminal_synthesis or clarify_only_mode) else 0.7

            if iteration >= 1:
                await asyncio.sleep(0.15)

            print("Check 2 (calling LLM):", time.time() - start_ts)
            resp = None

            # Use fast tier + lean synthesis context on Call 2+ (saves ~1,600-1,900 input tokens per tool turn);
            # keep full prompt + primary tier on iteration 0 so reasoning & tool selection stay sharp.
            is_light_turn = bool(is_terminal_synthesis or clarify_only_mode)
            call_messages = messages
            if is_light_turn and turn_start_msg_idx < len(messages):
                _lang_rule = (
                    f"STRICTLY reply 100% in {user_pref_lang.upper()} (ZERO Hindi/Hinglish if ENGLISH)."
                    if has_explicit_lang_lock
                    else f"Reply warmly and concisely in {user_pref_lang}, matching the user's message language/script."
                )
                _clarify_note = (
                    " Missing/ambiguous info in tool output: ask ONE crisp clarification question without claiming any action was done."
                    if clarify_only_mode
                    else ""
                )
                _multi_note = (
                    " Cover EVERY verified tool result below clearly without omitting any requested task."
                    if (len(tool_results_list) > 1 or _is_multitask_turn)
                    else ""
                )
                _lean_sys = (
                    f"You are SapticAI personal assistant for {_user_display_name}. Today: {_today_disp_str}. Tone: {_pref_tone}. "
                    f"{_lang_rule}\n"
                    f"Synthesize a clear, crisp reply strictly from the verified tool output below.{_multi_note} "
                    f"NEVER invent URLs, places, contacts, dates/times, numbers, or claim unexecuted actions.{_clarify_note}"
                )
                _tiny_hist = sanitized_history[-2:] if sanitized_history else []
                call_messages = [{"role": "system", "content": _lean_sys}] + _tiny_hist + messages[turn_start_msg_idx:]
                payload["messages"] = call_messages
            try:
                _use_fast_tier = bool(is_light_turn or _is_pure_ack_turn)
                llm_resp = await llm_provider.chat(
                    messages=call_messages,
                    tools=payload.get("tools"),
                    tool_choice=payload.get("tool_choice"),
                    temperature=payload.get("temperature", 0.2),
                    timeout=(7.5 if _use_fast_tier else 12.0),
                    max_retries_per_provider=0,
                    client=client,
                    require_tool_on_fallback=False,
                    tier=("fast" if _use_fast_tier else "primary"),
                    max_tokens=turn_max_tokens,
                    stage=("synthesis" if is_light_turn else "main"),
                )
            except Exception as llm_err:
                logger.error(f"Turn iteration {iteration} LLM call failed: {llm_err}")
                trace_error_type = getattr(llm_err, "error_type", "llm_error")
                trace_fallback_reason = (getattr(llm_err, "fallback_reason", None) or str(llm_err))[:500]
                trace_fallback_used = bool(trace_fallback_reason)
                break

            print("Check 3 (LLM responded):", time.time() - start_ts)

            trace_llm_calls += 1
            current_model = llm_resp.model
            trace_provider = llm_resp.provider
            trace_model = llm_resp.model
            if llm_resp.fallback_used:
                trace_fallback_used = True
                trace_fallback_reason = llm_resp.fallback_reason
            trace_prompt_tokens += llm_resp.usage.get("prompt_tokens", 0)
            trace_completion_tokens += llm_resp.usage.get("completion_tokens", 0)
            trace_cached_tokens += int(llm_resp.usage.get("cached_tokens", 0) or 0)
            total_tokens += llm_resp.usage.get("total_tokens", 0)

            choice_msg = {
                "role": "assistant",
                "content": llm_resp.text or "",
            }
            if llm_resp.tool_calls:
                choice_msg["tool_calls"] = llm_resp.tool_calls
            tool_calls = llm_resp.tool_calls

            if not tool_calls:
                candidate_reply = choice_msg.get("content") or ""
                if iteration == 0 and trace_llm_calls < 2 and effective_tools:
                    # Check if direct reply fabricated an unverified action/fact without tools
                    is_cand_ok, v_cand_reply, cand_viols = await verify_and_ground_reply(
                        draft_reply=candidate_reply,
                        tool_results=tool_results_list,
                        memory_context=mem_ctx,
                        user_query=user_text,
                        recent_history=recent_turns,
                        user_lang=user_pref_lang,
                        explicit_lang_lock=has_explicit_lang_lock,
                    )
                    if not is_cand_ok:
                        logger.info(f"Ungrounded direct reply intercepted on iteration 0: {cand_viols}. Re-running with tool_choice='required'")
                        forced_tool_choice = "required"
                        continue
                    final_reply = v_cand_reply
                    already_verified = True
                    pre_is_grounded = True
                    pre_violations = []
                    break

                # Hand off to single authoritative Phase 5 verifier pass so violations & rewrites are logged honestly
                final_reply = candidate_reply
                break

            # Append the assistant's tool-call request to messages
            messages.append(choice_msg)

            # Execute every tool call emitted
            abort_iteration = False
            _deferred_fast_reply = ""
            _deferred_fast_tools: set = set()
            for tc in tool_calls:
                call_id = tc.get("id") or f"call_{int(time.time())}_{iteration}"
                fn_obj = tc.get("function", tc)
                fn_name = fn_obj.get("name") if isinstance(fn_obj, dict) else tc.get("name")
                raw_args = fn_obj.get("arguments", "{}") if isinstance(fn_obj, dict) else tc.get("arguments", "{}")
                tool_calls_executed.append(fn_name)

                # Loop Guard: detect repeated identical tool call + args
                call_sig = (fn_name, raw_args.strip() if isinstance(raw_args, str) else safe_json_dumps(raw_args, sort_keys=True))
                if call_sig in executed_tool_signatures:
                    logger.warning(f"Loop guard tripped: {fn_name} called repeatedly with {raw_args}. Aborting loop.")
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": safe_json_dumps({"status": "error", "message": f"Loop detected: Tool '{fn_name}' was already called with identical arguments."})
                    })
                    abort_iteration = True
                    break
                executed_tool_signatures.add(call_sig)

                try:
                    args_dict = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args_dict = {}

                # Pre-execution validation (Part D / Step 9 policy)
                from agent.tool_metadata import validate_tool_call_parameters, validate_evidence, get_tool_metadata, TOOL_RISK_READ
                tool_risk = get_tool_metadata(fn_name).get("risk", TOOL_RISK_READ)

                # Stop-to-clarify gate: prevent repeating the same write tool with invented defaults after needs_info/ambiguous
                if tool_risk != TOOL_RISK_READ and fn_name in blocked_write_clarifications and fn_name not in read_lookup_seen_since_needs_info:
                    missing_prev = blocked_write_clarifications[fn_name]
                    block_res = {
                        "status": "needs_info",
                        "action": fn_name,
                        "tool_name": fn_name,
                        "missing": missing_prev,
                        "facts": {
                            "reason": f"Stop retrying '{fn_name}' without user clarification. Ask the user concisely for: {missing_prev}."
                        },
                        "next_options": ["ask_user"]
                    }
                    tool_results_list.append(block_res)
                    clarify_only_mode = True
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": safe_json_dumps(block_res, ensure_ascii=False)
                    })
                    continue

                param_valid, param_err = validate_tool_call_parameters(fn_name, args_dict)
                if not param_valid and param_err:
                    tool_result = param_err
                else:
                    # Shadow mode evidence check
                    is_grounded, unverified = validate_evidence(fn_name, args_dict, [user_text])
                    if not is_grounded:
                        logger.warning(f"[EvidenceShadow] {fn_name} arguments had unverified quotes: {unverified}")

                    # Execute tool with per-tool timeout (30s for python sandbox, 15s default) and catch-all error handling
                    tool_timeout = 30.0 if fn_name == "execute_python_code" else 15.0
                    try:
                        tool_result = await asyncio.wait_for(
                            execute_tool(
                                chat_id,
                                fn_name,
                                args_dict,
                                user_context={
                                    "user_text": user_text,
                                    "delivery_chat_id": delivery_chat_id,
                                    "originating_chat_id": delivery_chat_id,
                                    "channel": channel,
                                    "user_lang": user_pref_lang,
                                    "verified_emails": sorted(turn_verified_emails),
                                    "recent_user_texts": recent_user_texts,
                                    "contact_entities": list(turn_contact_entities),
                                    "enforce_recipient_provenance": True,
                                },
                            ),
                            timeout=tool_timeout,
                        )
                    except asyncio.TimeoutError:
                        tool_result = {"status": "error", "message": f"Tool '{fn_name}' timed out after {int(tool_timeout)}s"}
                    except Exception as tool_exc:
                        tool_result = {"status": "error", "message": f"Tool '{fn_name}' error: {str(tool_exc)}"}

                if isinstance(tool_result, dict):
                    tool_result.setdefault("action", fn_name)
                    tool_result.setdefault("tool_name", fn_name)
                    _collect_turn_verified_emails(fn_name, tool_result)

                    if tool_risk == TOOL_RISK_READ and tool_result.get("status") in ("success", "ok", None):
                        read_lookup_seen_since_needs_info.update(blocked_write_clarifications.keys())
                    elif tool_risk != TOOL_RISK_READ:
                        res_status = tool_result.get("status")
                        if res_status == "ambiguous":
                            blocked_write_clarifications[fn_name] = ["ambiguous_target"]
                            read_lookup_seen_since_needs_info.discard(fn_name)
                            clarify_only_mode = True
                        elif res_status == "needs_info":
                            missing_fields = list(tool_result.get("missing") or [])
                            user_decision_fields = {"due_time", "start_iso", "to", "subject", "body", "recipient", "page_id", "reminder_id", "event_id", "repo"}
                            if any(f in user_decision_fields for f in missing_fields) or len(missing_fields) >= 2:
                                blocked_write_clarifications[fn_name] = missing_fields
                                read_lookup_seen_since_needs_info.discard(fn_name)
                                if any(f in {"due_time", "start_iso", "to", "subject", "body", "recipient"} for f in missing_fields):
                                    clarify_only_mode = True

                tool_results_list.append(tool_result)

                # Sync app caches & bump sync_version on every successful mutating tool
                if tool_risk != TOOL_RISK_READ and isinstance(tool_result, dict) and tool_result.get("status") not in ("error", "failed"):
                    _notify_app_sync(f"tool:{fn_name}")

                # Intercept LLM-routed privacy wipe when invoked from App/Web Chat so 8-digit code gate enforces
                if fn_name == "request_master_privacy_wipe" and channel in ("app", "web"):
                    cancel_pending_action(chat_id)
                    db.set_state(chat_id, None)
                    db.ensure_user_security_code(chat_id)
                    save_pending_action(chat_id, "app_wipe_awaiting_code", {"attempts": 0, "channel": channel})
                    pending_action = {"kind": "app_wipe_awaiting_code"}
                    final_reply = (
                        "⚠️ **Security Check: Delete All Data**\n\n"
                        "Aapna **8-digit App Security Code** yahan paste karein taaki hum verification complete kar sakein.\n"
                        "(Settings → Security Vault me Copy button se copy kar sakte hain, ya `cancel` likhein.)"
                    )
                    break

                # Conflict state capture (preserve pending state for user confirmation, without tool prose short-circuit)
                if fn_name in ("create_reminder", "update_reminder") and tool_result.get("status") == "conflict_detected":
                    c_date = tool_result.get("due_date") or args_dict.get("due_date")
                    c_time = tool_result.get("due_time") or args_dict.get("due_time")
                    # Only arm if fully specified with date and time; incomplete parameters are dialogue clarifications
                    if c_date and c_time:
                        payload_cf = {
                            "kind": fn_name,
                            "action": fn_name,
                            "title": tool_result.get("title") or args_dict.get("title"),
                            "due_date": c_date,
                            "due_time": c_time,
                            "force": True
                        }
                        save_pending_action(chat_id, fn_name, payload_cf, group_id=turn_group_id, slot_index=pending_action_slot_idx, request_id=turn_group_id)
                        pending_action_slot_idx += 1
                        pending_action = payload_cf

                # Track active conversation context for seamless multi-turn references ("pehla wala", "usko", etc.)
                try:
                    from state.active_context import update_active_context
                    if fn_name == "list_github_repos":
                        repos = tool_result.get("repositories", [])
                        if repos:
                            repo_names = [r.get("name") if isinstance(r, dict) else str(r) for r in repos]
                            update_active_context(chat_id, connector="GitHub", topic="repositories", objects=repo_names)
                    elif fn_name == "list_github_issues":
                        issues = tool_result.get("issues", [])
                        if issues:
                            issue_titles = [f"#{iss.get('number', '')} {iss.get('title', '')}" if isinstance(iss, dict) else str(iss) for iss in issues]
                            update_active_context(chat_id, connector="GitHub", topic="issues", objects=issue_titles)
                    elif fn_name in ("update_github_file", "get_github_file"):
                        r_name = tool_result.get("repo") or args_dict.get("repo")
                        if r_name:
                            update_active_context(chat_id, connector="GitHub", topic=f"repo: {r_name}", objects=["README.md"])
                    elif fn_name == "list_contacts":
                        contacts = tool_result.get("contacts", [])
                        if contacts:
                            names = [c.get("name") if isinstance(c, dict) else str(c) for c in contacts]
                            update_active_context(chat_id, connector="Contacts", topic="contacts", objects=names)
                    elif fn_name == "list_reminders":
                        rems = tool_result.get("reminders", [])
                        if rems:
                            titles = [r.get("title") if isinstance(r, dict) else str(r) for r in rems]
                            update_active_context(chat_id, connector="Reminders", topic="reminders", objects=titles)
                    elif fn_name in ("get_contact", "save_contact", "update_contact_commitment"):
                        c_name = tool_result.get("name") or args_dict.get("name")
                        if c_name:
                            update_active_context(chat_id, connector="Contacts", topic=c_name)
                    elif fn_name in ("create_meeting", "check_availability", "get_schedule"):
                        m_title = tool_result.get("title", "Meeting")
                        m_url = tool_result.get("meet_url") or tool_result.get("hangoutLink") or ""
                        update_active_context(chat_id, connector="Google Calendar", topic=m_title, url=m_url)
                    elif fn_name == "get_movie_showtimes":
                        m_list = [m.get("title", "") for m in tool_result.get("movies", [])]
                        m_city = args_dict.get("city") or tool_result.get("city") or "nearby"
                        update_active_context(chat_id, connector="BookMyShow", topic=f"movies in {m_city}", objects=m_list)
                    elif fn_name == "send_email":
                        to_email = args_dict.get("to")
                        update_active_context(chat_id, connector="Gmail", topic=f"email to {to_email}" if to_email else "email")
                    elif fn_name in ("create_notion_page", "update_notion_page", "append_notion_page"):
                        n_title = tool_result.get("title") or args_dict.get("title") or args_dict.get("page_title_or_id") or "Notion page"
                        p_url = tool_result.get("url") or ""
                        update_active_context(chat_id, connector="Notion", topic=n_title, objects=[n_title], url=p_url)
                except Exception as ctx_err:
                    print("Active context update error:", repr(ctx_err))

                # Sanitize and compact untrusted tool content for synthesis / trace
                raw_json = compact_tool_result_for_llm(tool_result, max_chars=1800, tool_name=fn_name)
                clean_json = sanitize_untrusted_content(raw_json)

                # Code Interpreter File Delivery Fast-Completion
                if fn_name == "execute_python_code" and tool_result.get("files_sent"):
                    files_str = ", ".join(tool_result["files_sent"])
                    from core.i18n import get_i18n_string
                    _py_reply = get_i18n_string("file_delivered", user_pref_lang, filename=files_str)
                    token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                    if len(tool_calls) == 1:
                        final_reply = _py_reply
                        break
                    _deferred_fast_reply = _py_reply
                    _deferred_fast_tools.add(fn_name)
                    continue

                # Dynamic UPI QR Code Delivery Fast-Completion (Zero Redundant Messages)
                if fn_name == "generate_payment_qr" and tool_result.get("qr_image_delivered"):
                    from core.i18n import pick_lang_text
                    payer_notified = tool_result.get("payer_notified")
                    sched = tool_result.get("scheduled_for")
                    payer_disp = tool_result.get("payer_display") or "payer"
                    if sched:
                        _qr_reply = pick_lang_text(
                            user_pref_lang,
                            english=f"Payment request scheduled for {sched}. It will be sent automatically to {payer_disp}.",
                            hinglish=f"Payment request scheduled for {sched}. {payer_disp} ko automatically send ho jayega.",
                        )
                    elif payer_notified:
                        _qr_reply = f"Payment request and QR code have also been sent directly to {payer_disp}."
                    else:
                        _qr_reply = ""
                    token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                    if len(tool_calls) == 1:
                        final_reply = _qr_reply
                        break
                    _deferred_fast_reply = _qr_reply
                    _deferred_fast_tools.add(fn_name)
                    continue

                # Two-phase confirmation interception
                if tool_result.get("status") == "needs_confirmation":
                    act = tool_result.get("action", "")
                    from core.i18n import get_i18n_string, resolve_user_lang, pick_lang_text
                    _conf_lang = resolve_user_lang(chat_id, default=user_pref_lang or "english")

                    if act in ("send_email", "email"):
                        payload = {
                            "kind": "send_email",
                            "action": "send_email",
                            "to": tool_result.get("to"),
                            "subject": tool_result.get("subject", "No Subject"),
                            "body": tool_result.get("body", ""),
                            "created_at": timeutil.now(IST).isoformat()
                        }
                        low_u = (user_text or "").strip().lower()
                        is_initial_draft = any(k in low_u for k in ("subject", "body", "@", "mailto", "mail to", "email to", "send a mail", "send an email"))
                        is_affirmative = not is_initial_draft and (classify_confirmation_intent(user_text, payload)[0] == "confirm")
                        if is_affirmative:
                            from core.email_verifier import verify_email
                            val_to = await verify_email(payload["to"])
                            if not val_to.is_valid:
                                _em_err = f"Cannot send email: {val_to.error_message}"
                                token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                                messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                                if len(tool_calls) == 1:
                                    final_reply = _em_err
                                    break
                                _deferred_fast_reply = _em_err
                                _deferred_fast_tools.add(fn_name)
                                continue
                            import google_services
                            try:
                                msg_id = await google_services.send_email(
                                    chat_id=chat_id,
                                    to=payload["to"],
                                    subject=payload["subject"],
                                    body=payload["body"]
                                )
                                _em_ok = f"Email successfully sent to {payload['to']} (Subject: {payload['subject']})."
                                token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                                messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                                if len(tool_calls) == 1:
                                    final_reply = _em_ok
                                    break
                                _deferred_fast_reply = _em_ok
                                _deferred_fast_tools.add(fn_name)
                                continue
                            except Exception as em_err:
                                _em_fail = f"Failed to send email to {payload['to']}: {em_err}"
                                token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                                messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                                if len(tool_calls) == 1:
                                    final_reply = _em_fail
                                    break
                                _deferred_fast_reply = _em_fail
                                _deferred_fast_tools.add(fn_name)
                                continue
                        _conf_msg = get_i18n_string(
                            "confirm_send_email",
                            lang=_conf_lang,
                            to=payload["to"],
                            subject=payload["subject"],
                            body=payload["body"]
                        )
                        if tool_result.get("suggested_email"):
                            _conf_msg = f"⚠️ **Possible typo detected**: Did you mean **{tool_result['suggested_email']}** instead of **{payload['to']}**?\n\n{_conf_msg}"
                        _enqueue_turn_pending_action("send_email", payload, _conf_msg, sync_proxy=True)
                        token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                        _deferred_fast_tools.add(fn_name)
                        continue

                    elif act in ("upload_file", "drive_file", "upload_to_drive"):
                        payload = {
                            "kind": "upload_file",
                            "action": "upload_file",
                            "filename": tool_result.get("filename", "notes.txt"),
                            "content": tool_result.get("content", ""),
                            "folder_id": tool_result.get("folder_id"),
                            "folder_name": tool_result.get("folder_name"),
                            "created_at": timeutil.now(IST).isoformat()
                        }
                        _conf_msg = get_i18n_string(
                            "confirm_upload_file",
                            lang=_conf_lang,
                            filename=payload["filename"],
                            content_snippet=payload["content"][:150]
                        )
                        _enqueue_turn_pending_action("upload_file", payload, _conf_msg, sync_proxy=True)
                        token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                        _deferred_fast_tools.add(fn_name)
                        continue

                    elif act in ("delete_meeting",):
                        payload = {
                            "kind": "delete_meeting",
                            "action": "delete_meeting",
                            "event_id": tool_result.get("event_id"),
                            "title": tool_result.get("title", "Meeting"),
                            "created_at": timeutil.now(IST).isoformat()
                        }
                        _conf_msg = get_i18n_string(
                            "confirm_delete_meeting",
                            lang=_conf_lang,
                            title=payload.get("title", "Meeting")
                        )
                        _enqueue_turn_pending_action("delete_meeting", payload, _conf_msg, sync_proxy=True)
                        token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                        _deferred_fast_tools.add(fn_name)
                        continue

                    elif act in ("delete_reminder", "reminder_delete"):
                        target_ids = tool_result.get("target_ids") or tool_result.get("facts", {}).get("target_ids", [])
                        items = tool_result.get("items") or tool_result.get("facts", {}).get("items", [])
                        payload = {
                            "kind": "delete_reminder",
                            "action": "delete_reminder",
                            "target_ids": target_ids,
                            "items": items,
                            "created_at": timeutil.now(IST).isoformat()
                        }
                        items_str = "\n".join([f"• `[ID {it.get('id')}]` {it.get('title')} ({it.get('due_date')} {it.get('due_time')})" for it in items])
                        _conf_msg = get_i18n_string(
                            "confirm_delete_reminder",
                            lang=_conf_lang,
                            items_str=items_str
                        )
                        _enqueue_turn_pending_action("delete_reminder", payload, _conf_msg, sync_proxy=False)
                        token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                        _deferred_fast_tools.add(fn_name)
                        continue

                    else:
                        payload = {
                            "kind": tool_result.get("action", "create_meeting"),
                            "action": tool_result.get("action", "create_meeting"),
                            "title": tool_result.get("title", "Meeting"),
                            "start_iso": tool_result.get("start_iso"),
                            "duration_minutes": tool_result.get("duration_minutes", 30),
                            "attendees": tool_result.get("attendees", []),
                            "recipient_provenance": tool_result.get("recipient_provenance") or {},
                            "is_video_meeting": tool_result.get("is_video_meeting", False),
                            "recurrence": tool_result.get("recurrence", "none"),
                            "created_at": timeutil.now(IST).isoformat()
                        }
                        # Format human confirmation dialogue
                        conflicts_msg = ""
                        if tool_result.get("conflicts"):
                            _cw_hdr = pick_lang_text(
                                _conf_lang,
                                english="⚠️ **Time Conflict Warning:** You already have overlapping schedule items:\n",
                                hinglish="⚠️ **Time Conflict Warning:** Is samay par already schedule booked hai:\n",
                            )
                            conflicts_msg = _cw_hdr + "\n".join([f"• {c}" for c in tool_result["conflicts"]]) + "\n\n"
                        if tool_result.get("commitments"):
                            conflicts_msg += "📌 **Existing Commitments:** " + ", ".join(tool_result["commitments"]) + "\n\n"

                        from main import format_event_clock_ist
                        clock_str = format_event_clock_ist(tool_result.get("start_iso"))
                        is_video = tool_result.get("is_video_meeting", False) or (tool_result.get("action") == "create_meeting" and tool_result.get("has_video_link") is not False)
                        
                        start_iso = tool_result.get("start_iso")
                        date_weekday = "Upcoming"
                        time_str = clock_str
                        if start_iso:
                            try:
                                dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
                                dt_ist = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
                                date_weekday = dt_ist.strftime("%A, %d %B %Y")
                                time_str = dt_ist.strftime("%I:%M %p").lstrip("0") + " IST"
                            except Exception:
                                pass

                        tmpl_key = "confirm_meeting" if is_video else "confirm_calendar_event"
                        conf_dialogue = get_i18n_string(
                            tmpl_key,
                            lang=_conf_lang,
                            title=tool_result.get('title', 'Meeting'),
                            date_weekday=date_weekday,
                            time=time_str,
                            duration=tool_result.get('duration_minutes', 30),
                            recurrence=tool_result.get('recurrence', 'once') or 'once',
                            calendar_name=tool_result.get('calendar_name', 'Primary Google Calendar') or 'Primary Google Calendar',
                            attendees=', '.join(tool_result.get('attendees', [])) if tool_result.get('attendees') else 'None'
                        )
                        _conf_msg = f"{conflicts_msg}{conf_dialogue}"
                        _enqueue_turn_pending_action(tool_result.get("action", "create_meeting"), payload, _conf_msg, sync_proxy=True)
                        token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                        messages.append({"role": "tool", "tool_call_id": call_id, "content": clean_json})
                        _deferred_fast_tools.add(fn_name)
                        continue

                token_tracker.tool_result_tokens += estimate_tokens(clean_json)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": clean_json
                })

            # Combine multi-tool companion read/write/error receipts when confirmation(s) or file delivery fired
            _still_expecting_followup = bool(_is_multitask_turn and len(set(tool_calls_executed)) < _expected_task_count and iteration < 2 and any(r.get("action") == "get_contact" and r.get("found") for r in tool_results_list if isinstance(r, dict)))
            if (pending_confirmations_in_turn or _deferred_fast_reply) and not final_reply and not _still_expecting_followup:
                if len(pending_confirmations_in_turn) > 1:
                    numbered_confs = "\n\n".join(
                        f"**Pending Action #{idx}:**\n{cmsg}"
                        for idx, cmsg in enumerate(pending_confirmations_in_turn, 1)
                    )
                    _conf_bundle = (
                        f"{numbered_confs}\n\n"
                        "Reply **`yes`** to confirm all pending actions, **`confirm 1`** / **`confirm meeting`** (etc.) to approve one, or **`cancel`**."
                    )
                elif len(pending_confirmations_in_turn) == 1:
                    _conf_bundle = pending_confirmations_in_turn[0]
                else:
                    _conf_bundle = _deferred_fast_reply

                _comp_write_receipts = format_companion_tool_receipts([
                    tr for tr in tool_results_list
                    if isinstance(tr, dict) and tr.get("status") not in ("needs_confirmation", "confirmation_required")
                ])
                _receipt_handled = {"save_contact", "create_reminder", "update_reminder", "delete_reminder"}
                _companion_reads = [
                    tr for tr in tool_results_list
                    if isinstance(tr, dict)
                    and tr.get("status") in ("success", "ok")
                    and (tr.get("tool_name") or tr.get("action") or "") not in _deferred_fast_tools
                    and (tr.get("tool_name") or tr.get("action") or "") not in _receipt_handled
                    and (tr.get("tool_name") or tr.get("action") or "") != "get_contact"
                ]
                _reads_summary = ""
                if _companion_reads:
                    try:
                        _comp_sys = (
                            f"You are SapticAI for {_user_display_name}. Language: {user_pref_lang.upper() if has_explicit_lang_lock else user_pref_lang}. "
                            f"Summarize ONLY the verified companion tool results cleanly below (ignore the pending confirmation item, which will be appended separately)."
                        )
                        _comp_payload = [
                            {"role": "system", "content": _comp_sys},
                            {"role": "user", "content": user_text},
                            {"role": "system", "content": f"Companion verified tool results:\n{safe_json_dumps(_companion_reads, ensure_ascii=False)[:2400]}"},
                        ]
                        _comp_resp = await llm_provider.chat(
                            messages=_comp_payload,
                            temperature=0.3,
                            timeout=4.5,
                            max_tokens=450,
                            tier="fast",
                            stage="synthesis",
                        )
                        if _comp_resp and getattr(_comp_resp, "text", None):
                            _reads_summary = _comp_resp.text.strip()
                        if _comp_resp and getattr(_comp_resp, "usage", None):
                            trace_llm_calls += 1
                            trace_prompt_tokens += int(_comp_resp.usage.get("prompt_tokens", 0) or 0)
                            trace_completion_tokens += int(_comp_resp.usage.get("completion_tokens", 0) or 0)
                            total_tokens += int(_comp_resp.usage.get("total_tokens", 0) or 0)
                    except Exception:
                        _reads_summary = "\n".join(
                            str(tr.get("message") or tr.get("summary") or "").strip()
                            for tr in _companion_reads if tr.get("message") or tr.get("summary")
                        )
                _parts = [p for p in (_reads_summary, _comp_write_receipts, _conf_bundle) if p]
                final_reply = "\n\n".join(_parts).strip()

            # Deterministic Zero-Waste Direct Return for single OAuth connect/status result
            # (guarantees exact OAuth URL verbatim + eliminates redundant Call 2 & Verifier tokens)
            if (
                not pending_action
                and not final_reply
                and len(tool_calls_executed) == 1
                and tool_calls_executed[0] == "connect_integration"
                and len(tool_results_list) == 1
                and isinstance(tool_results_list[0], dict)
                and tool_results_list[0].get("status") == "success"
                and (not has_explicit_lang_lock or user_pref_lang in ("english", "hinglish"))
            ):
                _tr0 = tool_results_list[0]
                _svc_lbl = str(_tr0.get("service") or "your").title()
                if _tr0.get("auth_url"):
                    _url0 = _tr0["auth_url"]
                    if user_pref_lang == "english":
                        final_reply = (
                            f"Please click the link below to securely connect your {_svc_lbl} account:\n\n"
                            f"{_url0}\n\n"
                            f"Once approved, your account will be ready automatically!"
                        )
                    else:
                        final_reply = _tr0.get("message") or _url0
                    already_verified = True
                    pre_is_grounded = True
                    pre_violations = []
                    token_tracker.verifier_skipped = True
                elif _tr0.get("connected") is True and _tr0.get("email"):
                    if user_pref_lang == "english":
                        final_reply = (
                            f"Your {_svc_lbl} account is already connected ({_tr0['email']}). "
                            f"You do not need to reconnect it."
                        )
                    else:
                        final_reply = _tr0.get("message") or f"Already connected ({_tr0['email']})."
                    already_verified = True
                    pre_is_grounded = True
                    pre_violations = []
                    token_tracker.verifier_skipped = True

            if final_reply or (pending_action and not _still_expecting_followup):
                break

    if not final_reply and tool_results_list:
        from core.i18n import pick_lang_text
        def _format_fallback_result(res_item: Any) -> str:
            if not isinstance(res_item, dict):
                return ""
            if "emails" in res_item:
                emails = res_item.get("emails", [])
                if emails:
                    hdr = pick_lang_text(user_pref_lang, english=f"📧 **Found {len(emails)} email(s) in your inbox:**\n", hinglish=f"📧 **Aapke inbox me {len(emails)} emails mili hain:**\n")
                    lines = [hdr]
                    for em in emails[:5]:
                        subj = em.get("subject", "No Subject")
                        sender = em.get("sender") or em.get("from") or "Unknown"
                        details = em.get("details") or {}
                        ticket_info = []
                        if details.get("carrier"):
                            ticket_info.append(f"Carrier: {details['carrier']}")
                        if details.get("pnr"):
                            ticket_info.append(f"PNR: {details['pnr']}")
                        if details.get("route"):
                            ticket_info.append(f"Route: {details['route']}")
                        if details.get("datetime_str"):
                            ticket_info.append(f"Date: {details['datetime_str']}")
                        if ticket_info:
                            lines.append(f"• **{subj}** (From: {sender})\n  👉 {' | '.join(ticket_info)}")
                        else:
                            snippet = (em.get("body_snippet") or "")[:120].replace("\n", " ").strip()
                            lines.append(f"• **{subj}** (From: {sender})\n  _{snippet}_" if snippet else f"• **{subj}** (From: {sender})")
                    return "\n".join(lines)
                return pick_lang_text(user_pref_lang, english="No matching emails found in your connected inbox.", hinglish="Aapke connected inbox me koi email nahi mili.")
            if res_item.get("status") == "success" and res_item.get("message") and "in connected mailbox" not in str(res_item.get("message")):
                raw_m = str(res_item.get("message", ""))
                if any(k in raw_m.lower() for k in ("live web search result", "webpage content from", "places in ")) or "results" in res_item:
                    clean_items = [
                        f"• **{ri.get('title')}**: {ri.get('snippet')}"
                        for ri in res_item.get("results", [])[:3] if ri.get("title") and ri.get("snippet")
                    ]
                    if clean_items:
                        return "\n".join(clean_items)
                    return res_item.get("message") or pick_lang_text(user_pref_lang, english="I checked, but no specific details were found.", hinglish="Maine check kiya, par iski specific jaankari nahi mili.")
                return res_item["message"]
            if "github" in res_item or "notion" in res_item or "google" in res_item:
                lines = []
                if "github" in res_item:
                    gh = res_item["github"]
                    u = f" (@{gh['username']})" if gh.get("username") else ""
                    lines.append(f"• GitHub: {'✅ Connected' + u if gh.get('connected') else '❌ Not connected'}")
                if "notion" in res_item:
                    nt = res_item["notion"]
                    ws = f" ({nt['workspace']})" if nt.get("workspace") else ""
                    lines.append(f"• Notion: {'✅ Connected' + ws if nt.get('connected') else '❌ Not connected'}")
                if "google" in res_item:
                    gg = res_item["google"]
                    em = f" ({gg['email']})" if gg.get("email") else ""
                    lines.append(f"• Google: {'✅ Connected' + em if gg.get('connected') else '❌ Not connected'}")
                hdr = pick_lang_text(user_pref_lang, english="🔌 **Your Accounts Status:**\n", hinglish="🔌 **Aapke Accounts Status:**\n")
                return hdr + "\n".join(lines)
            if "commitment" in res_item:
                c_name = res_item.get("contact", "Contact")
                return pick_lang_text(
                    user_pref_lang,
                    english=f"Saved note/commitment for {c_name}: '{res_item.get('commitment')}'.",
                    hinglish=f"{c_name} ke liye note/commitment save kar liya gaya hai: '{res_item.get('commitment')}'.",
                )
            if res_item.get("found") and res_item.get("phone"):
                return pick_lang_text(
                    user_pref_lang,
                    english=f"{res_item.get('name', 'Contact')}'s phone number is **{res_item.get('phone')}**.",
                    hinglish=f"{res_item.get('name', 'Contact')} ka phone number **{res_item.get('phone')}** hai.",
                )
            if res_item.get("found") and res_item.get("email"):
                return pick_lang_text(
                    user_pref_lang,
                    english=f"{res_item.get('name', 'Contact')}'s email is **{res_item.get('email')}**.",
                    hinglish=f"{res_item.get('name', 'Contact')} ka email **{res_item.get('email')}** hai.",
                )
            if res_item.get("status") == "success" and res_item.get("title"):
                t_name = res_item.get("title", "Item")
                t_time = res_item.get("due_time") or ""
                t_date = res_item.get("due_date") or ""
                time_part = f" at {t_time}" if t_time else ""
                date_part = f" ({t_date})" if t_date else ""
                return pick_lang_text(
                    user_pref_lang,
                    english=f"Reminder set! 📅 **{t_name}**{date_part}{time_part}.",
                    hinglish=f"Reminder set ho gaya hai! 📅 **{t_name}**{date_part}{time_part}.",
                )
            if "dossier" in res_item:
                return res_item.get("dossier") or res_item.get("summary") or ""
            if "places" in res_item or "movies" in res_item:
                return res_item.get("summary") or res_item.get("message") or ""
            if res_item.get("trip_title"):
                return pick_lang_text(
                    user_pref_lang,
                    english=f"Packing list '{res_item.get('trip_title')}' created!",
                    hinglish=f"Packing list '{res_item.get('trip_title')}' create kar di gayi hai!",
                )
            if res_item.get("question"):
                return res_item["question"]
            if "contacts" in res_item:
                cnts = res_item.get("contacts", [])
                if cnts:
                    hdr = pick_lang_text(user_pref_lang, english="📋 **Your Saved Contacts:**\n", hinglish="📋 **Aapke Saved Contacts:**\n")
                    lines = [hdr]
                    for c in cnts:
                        c_name = c.get("name", "Contact")
                        details = []
                        if c.get("phone"):
                            details.append(f"📞 Phone: **{c['phone']}**")
                        if c.get("email"):
                            details.append(f"✉️ Email: {c['email']}")
                        if c.get("role"):
                            details.append(f"💼 Role: {c['role']}")
                        if c.get("commitments"):
                            details.append(f"📌 Note: {c['commitments']}")
                        elif c.get("notes"):
                            details.append(f"📌 Note: {c['notes']}")
                        lines.append(f"• **{c_name}** ({' | '.join(details) if details else 'Saved'})")
                    return "\n".join(lines)
                return pick_lang_text(user_pref_lang, english="No saved contacts found.", hinglish="Aapke address book ya memory me koi contact save nahi mila.")
            return str(res_item.get("message") or "")

        rendered_parts = [_format_fallback_result(tr) for tr in tool_results_list]
        non_empty_parts = [p.strip() for p in rendered_parts if p and p.strip()]
        if len(non_empty_parts) > 1:
            final_reply = "\n\n".join(non_empty_parts)
        elif non_empty_parts:
            final_reply = non_empty_parts[0]

    # If tools executed successfully, prioritize their formatted outcome over empty string
    if not final_reply and tool_results_list:
        last_res = tool_results_list[-1]
        if isinstance(last_res, dict) and last_res.get("message"):
            final_reply = last_res["message"]

    # Conversational recovery fallback: dynamically respect the user's active language
    active_user_lang = db.get_user_language(chat_id) if hasattr(db, "get_user_language") else None
    if active_user_lang == "german":
        fb_sys = "You are SapticAI. You MUST reply completely in natural, fluent GERMAN. Do not mention tools or internal codes."
        default_fb_msg = "Hallo! Wie kann ich dir heute weiterhelfen? Möchtest du Termine planen oder deine Aufgaben besprechen?"
    elif active_user_lang == "english":
        fb_sys = "You are SapticAI. You MUST reply completely in natural, professional ENGLISH. Do not use Hindi words."
        default_fb_msg = "I am experiencing momentary high server traffic right now. Please wait a few seconds and try again."
    else:
        fb_sys = "You are SapticAI. Answer the user's question directly, warmly, and helpfully in natural everyday Roman Hinglish."
        default_fb_msg = "Bhai, AI server par momentary peak traffic aa gaya hai. Kripya 2-3 second ruk kar ek baar dobara message bhein."

    if not final_reply and not trace_error_type:
        try:
            rec_lang = active_user_lang or "user language"
            # Context-preserving grounded recovery: never strip Schedule, Memory, or Active Context
            ctx_idx = system_content.find("CONTEXT:")
            grounded_ctx_slice = system_content[ctx_idx:ctx_idx + 2800] if ctx_idx != -1 else ""
            recovery_system = (
                f"You are SapticAI personal assistant. Answer the user's question directly, accurately, "
                f"warmly, and concisely in {rec_lang}. Keep tone friendly and peer-to-peer (1-3 sentences). "
                f"Use ONLY the grounded schedule, memory, and active context records below. "
                f"NEVER fabricate or invent fake places, fake business/mall names, fake reminders, or fake URLs. "
                f"If the answer is genuinely absent from the context below, say so honestly.\n\n"
                f"{grounded_ctx_slice}"
            ).strip()
            rec_messages = [{"role": "system", "content": recovery_system}]
            rec_hist = []
            for turn in recent_turns[-6:]:
                t_text = (turn.get("text") or "").strip()
                if not t_text or "Bataiye, main aapki kya madad karun" in t_text or "connection thoda slow" in t_text or "peak traffic" in t_text or "momentary high server traffic" in t_text:
                    continue
                if len(t_text) > 300:
                    t_text = t_text[:297] + "..."
                r = turn.get("role", "user")
                if rec_hist and rec_hist[-1]["role"] == r:
                    rec_hist[-1]["content"] += f"\n{t_text}"
                else:
                    rec_hist.append({"role": r, "content": t_text})
            if rec_hist and rec_hist[-1]["role"] == "user":
                rec_hist[-1]["content"] += f"\n{user_text}"
            else:
                rec_hist.append({"role": "user", "content": user_text})
            rec_messages.extend(rec_hist)

            try:
                fb_llm_resp = await llm_provider.chat(
                    messages=rec_messages,
                    temperature=0.3,
                    timeout=12.0,
                    max_tokens=480,
                    tier="fast",
                    stage="recovery",
                )
                if getattr(fb_llm_resp, "usage", None):
                    trace_llm_calls += 1
                    trace_prompt_tokens += int(fb_llm_resp.usage.get("prompt_tokens", 0) or 0)
                    trace_completion_tokens += int(fb_llm_resp.usage.get("completion_tokens", 0) or 0)
                    trace_cached_tokens += int(fb_llm_resp.usage.get("cached_tokens", 0) or 0)
                    total_tokens += int(fb_llm_resp.usage.get("total_tokens", 0) or 0)
                if fb_llm_resp.text:
                    final_reply = fb_llm_resp.text.strip()
            except Exception as fb_err:
                logger.warning(f"Conversational recovery error: {fb_err}")
        except Exception as fb_err:
            print("Conversational recovery error:", repr(fb_err))

    if not final_reply:
        from core.i18n import pick_lang_text
        u_intent = extract_user_intent_text(user_text)
        u_clean_lower = u_intent.strip().lower()
        u_clean_words = re.findall(r"[a-z0-9]+", u_clean_lower)
        is_short_greeting_fallback = (
            len(u_clean_words) <= 5
            and "--- Extracted Document Content" not in (user_text or "")
            and "[Attachment Available:" not in (user_text or "")
            and bool(re.search(
                r"\b(?:aur\s+bhy|aur\s+bhai|aur\s+btao|kya\s+haal|kaise\s+ho|kaisa\s+hai|sup|hi|hello|hey|hlo|good\s+morning|gm)\b",
                u_clean_lower,
            ))
        )
        if tool_results_list:
            valid_msgs = [
                tr.get("message") for tr in tool_results_list
                if isinstance(tr, dict) and tr.get("message") and tr.get("status") in ("success", "conflict_detected", "needs_permission")
            ]
            if len(valid_msgs) > 1:
                joined_bullet_msgs = "\n\n".join(f"• {m}" for m in valid_msgs)
                done_hdr = pick_lang_text(
                    user_pref_lang,
                    english="Done! Here are your completed results:\n\n",
                    hinglish="Done! Aapke sabhi requests execute ho gaye:\n\n",
                )
                final_reply = f"{done_hdr}{joined_bullet_msgs}"
            elif valid_msgs:
                final_reply = valid_msgs[0]
            else:
                last_res = tool_results_list[-1]
                final_reply = last_res.get("message") or default_fb_msg
        elif _is_pure_ack_turn or is_short_greeting_fallback:
            if u_clean_lower in ("ok", "okay", "k", "kk", "done", "got it", "hmm", "hmmm", "haan", "theek h", "theek hai", "thik hai", "sahi h", "badhiya"):
                final_reply = pick_lang_text(
                    user_pref_lang,
                    english="Got it! Let me know whenever you need anything.",
                    hinglish="Theek hai! Jab bhi zaroorat ho batana.",
                )
            elif u_clean_lower in ("thanks", "thank you", "thnx", "ty", "tysm", "shukriya", "dhanyawad"):
                final_reply = pick_lang_text(
                    user_pref_lang,
                    english="You're welcome! Happy to help anytime.",
                    hinglish="Welcome bhai! Jab chaho tab madad ke liye bol sakte ho.",
                )
            elif u_clean_lower in ("bye", "good night", "gn"):
                final_reply = pick_lang_text(
                    user_pref_lang,
                    english="Goodbye! Talk to you soon.",
                    hinglish="Bye! Fir milte hain.",
                )
            else:
                final_reply = pick_lang_text(
                    user_pref_lang,
                    english="Hey! How can I help you today?",
                    hinglish="Hey bhai! Btao aaj kaise madad karun?",
                )
        elif trace_error_type:
            # Fail closed on LLM exhaustion for real data/action queries: never fabricate missing records
            final_reply = default_fb_msg
        else:
            final_reply = default_fb_msg

    if "<tool_call>" in final_reply:
        from core.i18n import pick_lang_text
        final_reply = re.sub(r"<tool_call>.*?</tool_call>", "", final_reply, flags=re.DOTALL | re.IGNORECASE).strip()
        if not final_reply and tool_results_list:
            last_res = tool_results_list[-1]
            final_reply = last_res.get("message") or pick_lang_text(
                user_pref_lang,
                english="Action completed successfully!",
                hinglish="Action successfully complete ho gaya!",
            )

    # Proactive URL Attachment: If any tool created a URL (Notion, Google Meet, GitHub) and final_reply forgot it, attach it!
    for tr in tool_results_list:
        if isinstance(tr, dict) and tr.get("url") and tr.get("url").startswith("http"):
            tr_url = tr["url"]
            if tr_url not in final_reply:
                final_reply += f"\n\n🔗 **Link:** {tr_url}"

    # Proactive Time Conflict Alert: Ensure conflict warnings from tools are NEVER missed
    for tr in tool_results_list:
        if isinstance(tr, dict) and tr.get("has_conflict") and tr.get("conflict_warning"):
            from core.i18n import pick_lang_text
            cw = tr["conflict_warning"]
            if not any(w in final_reply.lower() for w in ("conflict", "clash", "already", "pehle se", "booked")):
                follow_q = pick_lang_text(
                    user_pref_lang,
                    english="Would you like to reschedule this time?",
                    hinglish="Kya aap iska time aage-peeche karna chahenge?",
                )
                final_reply += f"\n\n{cw} {follow_q}"

    # Structured Confirmation Capture: If a conflict was detected or action requested confirmation,
    # arm it in the deterministic pending state machine directly from structured tool results.
    if not pending_action:
        for tr in tool_results_list:
            if isinstance(tr, dict) and tr.get("status") == "conflict_detected":
                c_date = tr.get("due_date")
                c_time = tr.get("due_time")
                if c_date and c_time:
                    c_title = tr.get("title") or "Meeting"
                    payload_conf = {
                        "kind": "create_reminder",
                        "action": "create_reminder",
                        "title": c_title,
                        "due_time": c_time,
                        "due_date": c_date,
                        "force": True,
                        "created_at": timeutil.now(IST).isoformat()
                    }
                    save_pending_action(chat_id, "create_reminder", payload_conf, group_id=turn_group_id, slot_index=pending_action_slot_idx, request_id=turn_group_id)
                    pending_action_slot_idx += 1
                    pending_action = payload_conf
                    break

    # Deterministic Partial-Failure Receipt Guarantee: never hide a failed/uncertain action behind sibling success
    if tool_results_list and final_reply:
        _uncertain_or_failed = [
            tr for tr in tool_results_list
            if isinstance(tr, dict) and tr.get("status") in ("error", "failed", "unknown_outcome")
        ]
        if _uncertain_or_failed and not any(m in final_reply for m in ("❌", "⚠️ **", "passed", "could not", "failed", "nahi", "uncertain", "not connected")):
            _err_receipts = format_companion_tool_receipts(_uncertain_or_failed)
            if _err_receipts:
                final_reply = f"{final_reply}\n\n{_err_receipts}".strip()

    # Phase 5: Single Authoritative Structured Grounding Verifier Audit (skip extra LLM call when main LLM chain already exhausted)
    if already_verified:
        is_grounded = pre_is_grounded
        violations = list(pre_violations)
    else:
        is_grounded, verified_reply, violations = await verify_and_ground_reply(
            draft_reply=final_reply,
            tool_results=tool_results_list,
            memory_context=mem_ctx,
            user_query=user_text,
            recent_history=recent_turns,
            allow_llm=(not bool(trace_error_type)),
            user_lang=user_pref_lang,
            explicit_lang_lock=has_explicit_lang_lock,
            tools_active=bool(effective_tools),
        )
        if not is_grounded:
            logger.info(f"Grounding Verifier intercepted unsupported claims: {violations}")
            final_reply = verified_reply

    # Guardrail: Fake-Success Prevention in code
    is_fake_ok, fake_err = check_fake_success_guard(final_reply, tool_results_list, user_query=user_text)
    if not is_fake_ok and not is_grounded:
        print(f"Fake Success Guard intercepted: {fake_err}")
        violations.append(fake_err)
        from core.i18n import get_i18n_string
        final_reply = get_i18n_string("action_failed", user_pref_lang)


    # Guardrail: Repeat Suppression
    final_reply = check_repeat_guard(chat_id, final_reply, user_text)

    # Clean Structure: Convert ASCII pipe tables into mobile-friendly cards
    from utilities import convert_tables_to_cards
    final_reply = convert_tables_to_cards(final_reply)


    latency_ms = int((time.time() - start_ts) * 1000)

    # Per-Turn Structured Logging (Phase 1 Requirement 8)
    retrieved_summary = [
        {"id": m.get("id"), "score": round(float(m.get("score", 0.0)), 4)}
        for m in (mem_ctx.get("relevant_memories") or [])
    ]
    logger.info(
        f"[SapticAI Turn] chat_id={chat_id} latency_ms={latency_ms} tokens={total_tokens} "
        f"tools={tool_calls_executed} retrieved={retrieved_summary}"
    )

    # Early Bird Adaptive Morning Briefing (4:00 AM - 8:00 AM IST)
    try:
        now_ist = timeutil.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        if 4 <= now_ist.hour < 8 and not db.is_morning_briefing_sent(chat_id, today_str):
            # User woke up early! Generate and deliver the comprehensive morning briefing card right now
            try:
                from morning_briefing import build_morning_briefing_message
                card_text, _ = await build_morning_briefing_message(chat_id, {}, now_ist.date())
                if card_text:
                    clean_l = (user_text or "").strip().lower()
                    is_pure_greeting = clean_l in ("hi", "hello", "hey", "hlo", "hii", "namaste", "sup", "good morning", "shubh prabhat")
                    if is_pure_greeting:
                        final_reply = card_text
                    else:
                        final_reply = f"{final_reply}\n\n---\n{card_text}"

                    linked_targets = db.get_all_linked_chat_ids(chat_id)
                    for l_cid in linked_targets:
                        db.record_morning_briefing_sent(l_cid, today_str, trigger_kind="early_wake_kickoff")
            except Exception as b_err:
                logger.warning(f"Early wake briefing attach error: {b_err}")
        elif 8 <= now_ist.hour < 11 and not db.is_morning_briefing_sent(chat_id, today_str):
            low_final = (final_reply or "").lower()
            is_morning_delivered = any(g in low_final for g in ("good morning", "shubh prabhat", "subah bakhair")) or (
                "morning" in low_final and any(k in low_final for k in ("schedule", "agenda", "meetings", "reminders", "free hai", "din kaisa"))
            )
            if is_morning_delivered and is_grounded:
                linked_targets = db.get_all_linked_chat_ids(chat_id)
                for l_cid in linked_targets:
                    db.record_morning_briefing_sent(l_cid, today_str, trigger_kind="early_wake_kickoff")
    except Exception as emb_err:
        logger.warning(f"Early morning briefing record error: {emb_err}")

    # Reconcile token tracker with loop counters (covers mocked llm_provider.chat calls as well)
    if token_tracker.prompt_tokens < trace_prompt_tokens:
        token_tracker.prompt_tokens = trace_prompt_tokens
    if token_tracker.completion_tokens < trace_completion_tokens:
        token_tracker.completion_tokens = trace_completion_tokens
    if token_tracker.cached_tokens < trace_cached_tokens:
        token_tracker.cached_tokens = trace_cached_tokens
    if not token_tracker.provider:
        token_tracker.provider = trace_provider
    if not token_tracker.model:
        token_tracker.model = trace_model
    trace_prompt_tokens = max(trace_prompt_tokens, token_tracker.prompt_tokens)
    trace_completion_tokens = max(trace_completion_tokens, token_tracker.completion_tokens)
    total_tokens = max(total_tokens, token_tracker.prompt_tokens + token_tracker.completion_tokens)
    token_breakdown = token_tracker.to_breakdown_dict()

    # Non-blocking background persistence & tracing (off critical latency path)
    skip_loop_chat_log = hasattr(db, "has_external_chat_log_writer") and db.has_external_chat_log_writer()

    async def _post_turn_persist():
        if not skip_loop_chat_log:
            try:
                await asyncio.to_thread(db.log_chat_message, chat_id, "user", user_text, channel)
                await asyncio.to_thread(db.log_chat_message, chat_id, "assistant", final_reply, channel)
            except Exception as log_err:
                logger.warning(f"Async log chat message error: {log_err}")

        try:
            from connectors.trace import log_turn_trace
            is_suspect = (not is_grounded) or (not is_fake_ok)
            suspect_reason = "; ".join(violations) if violations else None
            await asyncio.to_thread(
                log_turn_trace,
                chat_id=delivery_chat_id,
                message=user_text,
                tools_called=tool_calls_executed,
                tool_results=tool_results_list,
                guard_results={"is_grounded": is_grounded, "fake_success_ok": is_fake_ok, "violations": violations},
                latency_ms=latency_ms,
                tokens=total_tokens,
                reply_path="tool_calling_v2",
                detected_connector=None,
                is_suspect=is_suspect,
                suspect_reason=suspect_reason,
                provider=trace_provider,
                model=trace_model,
                fallback_used=trace_fallback_used,
                fallback_reason=trace_fallback_reason,
                llm_calls=trace_llm_calls,
                prompt_tokens=trace_prompt_tokens,
                completion_tokens=trace_completion_tokens,
                error_type=trace_error_type,
                memory_status=trace_memory_status,
                cached_tokens=token_breakdown["cached_tokens"],
                token_breakdown=token_breakdown,
                assistant_reply=final_reply,
            )
        except Exception as post_err:
            logger.warning(f"Post-turn persist error: {post_err}")

        # Enterprise Continuous Cognitive Memory Extraction (Mem0 / Continuous Ingestion)
        try:
            from memory.extractor import schedule_extraction_task
            schedule_extraction_task(chat_id, user_text, final_reply)
        except Exception as ext_err:
            logger.warning(f"Continuous extraction schedule error: {ext_err}")

        # Streak & Engagement Invite Tier Progression (anti-spam qualified turns + historical backfill)
        try:
            from services.invite_service import record_user_engagement, maybe_auto_issue_invite_on_unlock
            from agent.verifier import READ_ONLY_TOOL_NAMES
            _non_action_tools = READ_ONLY_TOOL_NAMES | {"manage_invites"}
            mut_cnt = sum(1 for t in tool_calls_executed if t not in _non_action_tools)
            eng_res = await asyncio.to_thread(
                record_user_engagement,
                chat_id,
                user_text=user_text,
                actions_saved=mut_cnt,
            )
            newly_unlocked = int((eng_res or {}).get("newly_unlocked_invites") or 0)
            if newly_unlocked > 0:
                auto_invite = None
                try:
                    auto_invite = await asyncio.to_thread(maybe_auto_issue_invite_on_unlock, chat_id)
                except Exception as ai_err:
                    logger.debug(f"Auto-issue invite note: {ai_err}")

                tier_label = eng_res.get("newly_unlocked_tier_name") or "Engagement Milestone"
                streak_d = int(eng_res.get("current_streak_days") or 0)
                active_d = int(eng_res.get("active_qualified_days") or streak_d or 0)
                tot_unlocked = int(eng_res.get("unlocked_invites") or 0)
                pref_lang = ""
                try:
                    pref_lang = (db.get_user_language(chat_id) or "").strip().lower()
                except Exception:
                    pref_lang = ""

                if pref_lang in {"english", "en"}:
                    link_block = (
                        f"\n\n🎟️ **Ready Single-Use Invite Link:** {auto_invite['share_url']}\n"
                        f"Code: `{auto_invite['code']}` ({auto_invite['invites_remaining']} more invites left)"
                        if auto_invite else ""
                    )
                    notice = (
                        f"🎉 **{tier_label} Unlocked!**\n"
                        f"🔥 Streak: {streak_d}d · Active Days: {active_d}d — You unlocked **{tot_unlocked} friend invites**!{link_block}\n"
                        f"Ask me *\"give me an invite link\"* or type `/invite` anytime for another link."
                    )
                else:
                    link_block = (
                        f"\n\n🎟️ **Aapka Single-Use Invite Link Ready Hai:** {auto_invite['share_url']}\n"
                        f"Code: `{auto_invite['code']}` ({auto_invite['invites_remaining']} invites aur bache hain)"
                        if auto_invite else ""
                    )
                    notice = (
                        f"🎉 **{tier_label} Unlock Ho Gaya!**\n"
                        f"🔥 Streak: {streak_d}d · Active Days: {active_d}d — Aapke **{tot_unlocked} friend invites** khul gaye hain!{link_block}\n"
                        f"Jab bhi aur link chahiye ho toh `/invite` likhein ya bolein *\"mera invite link do\"*."
                    )

                try:
                    db.bump_user_sync_version(chat_id, source="invite_tier_unlock")
                except Exception:
                    pass
                try:
                    from api.v1.endpoints import _invalidate_all_app_caches
                    _invalidate_all_app_caches(chat_id)
                except Exception:
                    pass
                if channel == "telegram":
                    try:
                        from main import say
                        await say(chat_id, notice)
                    except Exception as tg_push_err:
                        logger.debug(f"Telegram unlock push skipped: {tg_push_err}")
                else:
                    try:
                        db.log_chat_message(chat_id, "assistant", notice, channel=channel)
                        db.record_pending_chat_turn(chat_id, "", notice, channel=channel)
                        db.bump_user_sync_version(chat_id, source="invite_tier_unlock")
                    except Exception as web_push_err:
                        logger.debug(f"App unlock chat push skipped: {web_push_err}")
        except Exception as inv_err:
            logger.warning(f"Engagement tracking error: {inv_err}")

    asyncio.create_task(_post_turn_persist())

    if tool_calls_executed or len(user_text or "") > 1500:
        try:
            from core.resource_profile import release_memory
            release_memory()
        except Exception:
            pass

    attachments: List[Dict[str, Any]] = []
    for tr in tool_results_list:
        if not isinstance(tr, dict) or not tr.get("delivered"):
            continue
        if isinstance(tr.get("attachments"), list):
            attachments.extend(tr["attachments"])
        elif tr.get("artifact_id") and tr.get("filename"):
            attachments.append({
                "artifact_id": tr["artifact_id"],
                "filename": tr["filename"],
                "mime_type": tr.get("mime_type", "application/octet-stream"),
                "bytes": tr.get("bytes", 0),
                "download_url": tr.get("download_url", f"/api/v1/files/{tr['artifact_id']}"),
                "delivery_channel": tr.get("delivery_channel", channel),
            })

    return {
        "reply": final_reply,
        "tool_calls_executed": tool_calls_executed,
        "pending_action": pending_action or (active_pending.get("payload") if is_cross_q else None),
        "attachments": attachments,
        "is_grounded": is_grounded,
        "violations": violations,
        "latency_ms": latency_ms,
        "tokens_used": total_tokens,
        "token_breakdown": token_breakdown,
        "memory_context": mem_ctx
    }
