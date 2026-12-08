"""Autonomous Incoming Email Intelligence Engine.

Inspects incoming emails from connected user accounts, intelligently identifies
high-importance emails (interviews/meetings with video links, flight/train ticket
bookings with PNR, credit card / utility bills with due dates, and urgent deliveries/OTPs),
filters out marketing/promotional spam without hallucinations, and generates
instant structured alerts.
"""

import os
import re
import json
from datetime import datetime
from typing import Optional, Dict, Any

# Meeting link patterns
MEET_LINK_REGEX = re.compile(
    r"https?://(?:meet\.google\.com/[a-z0-9\-]+|"
    r"(?:[a-zA-Z0-9_\-]+\.)?zoom\.us/(?:j|my|s)/[0-9a-zA-Z?=&._\-]+|"
    r"teams\.microsoft\.com/(?:l/meetup-join/[a-zA-Z0-9%?=_&/.\-]+|[a-zA-Z0-9?=_&/.\-]+)|"
    r"[a-zA-Z0-9.\-_]*webex\.com/[a-zA-Z0-9?=_&/.\-]+)",
    re.IGNORECASE,
)

# PNR / Booking ID patterns
PNR_REGEX = re.compile(
    r"\b(?:pnr|booking\s*(?:id|ref|reference|no|number)?)\s*[:\-#]?\s*([A-Za-z0-9]{5,12})\b",
    re.IGNORECASE,
)

# Amount patterns (₹, Rs, INR, $)
AMOUNT_REGEX = re.compile(
    r"(?:(?:total\s*(?:amount\s*)?due|amount\s*payable|bill\s*amount|total\s*due)\s*[:\-]?\s*)?"
    r"(?:₹|rs\.?|inr|\$)\s*([\d,]+(?:\.\d{2})?)",
    re.IGNORECASE,
)

# Due Date patterns
DUE_DATE_REGEX = re.compile(
    r"(?:payment\s*)?due\s*date\s*[:\-]?\s*([0-9]{1,2}[-/\s][0-9]{1,2}[-/\s][0-9]{2,4}|"
    r"[0-9]{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+(?:\s+[0-9]{2,4})?|"
    r"[A-Za-z]+\s+[0-9]{1,2}(?:st|nd|rd|th)?,?\s+[0-9]{2,4})",
    re.IGNORECASE,
)

# Delivery OTP patterns
DELIVERY_OTP_REGEX = re.compile(
    r"\b(?:delivery\s*otp|delivery\s*pin|share\s*(?:this\s*)?(?:otp|pin)\s*with\s*delivery|"
    r"otp\s*for\s*delivery|otp\s*is|secret\s*code\s*is)\s*[:\-]?\s*(\d{4,8})\b",
    re.IGNORECASE,
)

# Pure promotional / spam / job-board newsletter signals
PROMOTIONAL_REGEX = re.compile(
    r"\b(?:unsubscribe|view\s*in\s*browser|opt\s*out|promotional|flash\s*sale|"
    r"discount\s*code|special\s*offer|exclusive\s*deal|50%\s*off|flat\s*\d+%\s*off|"
    r"newsletter|weekly\s*digest|shop\s*now|best\s*deals|clearance\s*sale)\b",
    re.IGNORECASE,
)

JOB_BOARD_PROMO_REGEX = re.compile(
    r"(?:unstop\.com|naukri\.com|internshala\.com|glassdoor\.|indeed\.com|foundit\.in|"
    r"wellfound\.com|shine\.com|timesjobs\.com|hirist\.|cutshort\.io|instahyre\.com|"
    r"superset|jobs-noreply@linkedin\.com|jobalerts-noreply@linkedin\.com|"
    r"\bis\s+hiring(?:\s+for)?\b|\bhiring\s+for\s+(?:full[-\s]?time|intern|fresher|multiple)\s+roles?\b|"
    r"\bjob\s+alert\b|\brecommended\s+jobs\b|\bnew\s+jobs\s+for\s+you\b|\bapply\s+now\b|"
    r"\bhiring\s+challenge\b|\boff[-\s]?campus\b|\bcareer\s+opportunit(?:y|ies)\b|"
    r"\bview\s+(?:all\s+)?jobs\b|\bjobs\s+you\s+may\s+be\s+interested\s+in\b)",
    re.IGNORECASE,
)

PERSONAL_INTERVIEW_REGEX = re.compile(
    r"\b(?:your\s+interview|interview\s+(?:scheduled|is\s+scheduled|invitation|invite|with|slot|round)|"
    r"invitation\s+to\s+interview|shortlisted\s+(?:you\s+)?for\s+(?:an?\s+)?interview|"
    r"technical\s+round|hr\s+round|screening\s+call|take-home\s+assignment|calendly\.com)\b",
    re.IGNORECASE,
)


def _heuristic_analyze(sender: str, subject: str, body: str) -> Dict[str, Any]:
    """Fast, deterministic pattern matching fallback for classifying emails."""
    combined = f"From: {sender}\nSubject: {subject}\n{body}"
    combined_lower = combined.casefold()

    # Routine system login / device sign-in / security notices are NOT actionable documents
    is_routine_security_alert = any(
        w in combined_lower
        for w in (
            "logged into your account", "new device logged in", "new device login",
            "security alert", "sign-in attempt", "new sign-in", "login alert",
            "successful login", "two-factor authentication", "verification code",
            "one-time password", "password reset", "reset your password",
            "a new device logged into"
        )
    )
    if is_routine_security_alert and not any(k in combined_lower for k in ("interview", "pnr", "booking confirmed", "due date", "out for delivery")):
        return {
            "is_important": False,
            "category": "system_notification",
            "alert_text": None,
            "raw_data": {"subject": subject}
        }

    meet_match = MEET_LINK_REGEX.search(combined)
    meet_url = meet_match.group(0) if meet_match else None

    is_personal_interview = bool(PERSONAL_INTERVIEW_REGEX.search(combined))
    is_job_board_blast = bool(JOB_BOARD_PROMO_REGEX.search(combined))

    # Reject job-board newsletters & bulk hiring promos ("Team Unstop: Google is hiring!")
    if (is_job_board_blast or PROMOTIONAL_REGEX.search(combined)) and meet_url is None and not is_personal_interview:
        if not PNR_REGEX.search(combined) and not DUE_DATE_REGEX.search(combined) and "[attached document:" not in combined_lower:
            return {
                "is_important": False,
                "category": "promotional",
                "details": {"subject": subject},
            }

    # 1. Job Interview / Meeting
    interview_signals = is_personal_interview or (
        not is_job_board_blast
        and any(
            w in combined_lower
            for w in (
                "interview scheduled", "invitation to interview", "interview invitation",
                "technical interview", "hr interview", "interview schedule", "zoom interview",
                "round 1", "round 2", "take-home assignment",
            )
        )
    )
    meeting_signals = any(
        w in combined_lower
        for w in ("meeting scheduled", "calendar invitation", "scheduled a meeting", "video call")
    ) or (meet_url is not None and any(w in combined_lower for w in ("interview", "meet", "call", "discussion", "sync", "agenda", "zoom", "teams")))

    if interview_signals or meeting_signals:
        company = "Company"
        # Try extracting company from subject e.g. "Interview with Google" or "Google | Technical Interview"
        comp_m = re.search(r"(?:interview\s+(?:with|at)|invitation\s+from|hiring\s+team\s+at)\s+([A-Za-z0-9\s&]+?)(?=\s+for|\s+on|\s*[-|:]|$)", subject, re.I)
        if comp_m:
            company = comp_m.group(1).strip()
        elif "@" in sender:
            dom = sender.split("@")[-1].split(".")[0].capitalize()
            if dom not in ("Gmail", "Yahoo", "Outlook", "Hotmail", "Icloud"):
                company = dom

        # Extract date/time hints
        dt_m = re.search(
            r"(?:on|dated?|schedule[d]?\s+for|at|date:?)\s+([0-9]{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+(?:\s+[0-9]{2,4})?(?:\s+at\s+[0-9]{1,2}(?::[0-9]{2})?\s*(?:am|pm|ist|utc)?)?|[A-Za-z]+\s+[0-9]{1,2}(?:st|nd|rd|th)?,?(?:\s+[0-9]{2,4})?(?:\s+at\s+[0-9]{1,2}(?::[0-9]{2})?\s*(?:am|pm|ist|utc)?)?|[0-9]{1,2}[-/.][0-9]{1,2}[-/.][0-9]{2,4}(?:\s+[0-9]{1,2}:[0-9]{2}\s*(?:am|pm)?)?|[0-9]{1,2}(?::[0-9]{2})?\s*(?:am|pm|ist|utc))",
            body,
            re.I,
        )
        dt_str = dt_m.group(1).strip() if dt_m else "Check email details"

        return {
            "is_important": True,
            "category": "interview",
            "company": company,
            "role_or_title": subject.strip()[:100],
            "datetime_str": dt_str,
            "meet_link": meet_url or "Link in email",
            "interviewer": sender.strip()[:80],
            "details": {"meet_link": meet_url, "company": company, "subject": subject},
        }

    # 2. Ticket / Booking confirmation
    booking_signals = any(
        w in combined_lower
        for w in (
            "booking confirmed", "ticket confirmation", "e-ticket", "irctc", "boarding pass",
            "flight confirmed", "train ticket", "bus ticket", "movie ticket", "reservation confirmed"
        )
    )
    pnr_match = PNR_REGEX.search(combined)

    if booking_signals or pnr_match:
        pnr_val = pnr_match.group(1) if pnr_match else "Confirmed"
        carrier = "Travel Provider"
        for candidate in ("IRCTC", "IndiGo", "Air India", "SpiceJet", "MakeMyTrip", "EaseMyTrip", "Cleartrip", "RedBus", "BookMyShow", "Vistara", "Akasa"):
            if candidate.casefold() in combined_lower:
                carrier = candidate
                break

        # Route matching (e.g. DEL to BOM or Delhi -> Mumbai)
        route_m = re.search(r"([A-Za-z\s]+?)\s*(?:to|->|–|-)\s*([A-Za-z\s]+?)(?=\s+on|\s+dated|\s+flight|\s+train|\s*,|\.|$)", body, re.I)
        route_str = f"{route_m.group(1).strip()} ➔ {route_m.group(2).strip()}" if route_m else "Check email for route"

        return {
            "is_important": True,
            "category": "ticket_booking",
            "carrier": carrier,
            "pnr": pnr_val,
            "route": route_str,
            "datetime_str": "See booking details in mail",
            "details": {"pnr": pnr_val, "carrier": carrier, "subject": subject},
        }

    # 3. Credit Card / Bill Payment Due
    bill_signals = any(
        w in combined_lower
        for w in (
            "credit card statement", "total amount due", "payment due date", "bill statement",
            "electricity bill", "water bill", "broadband bill", "invoice amount", "minimum amount due",
            "bill payment reminder"
        )
    )
    due_m = DUE_DATE_REGEX.search(combined)
    amt_m = AMOUNT_REGEX.search(combined)

    if bill_signals or (due_m and amt_m):
        biller = "Bank / Utility"
        for candidate in ("HDFC", "SBI", "ICICI", "Axis Bank", "Kotak", "American Express", "Airtel", "Jio", "Tata Power", "Adani Electricity", "BESCOM", "Torrent Power"):
            if candidate.casefold() in combined_lower:
                biller = candidate
                break

        due_date_str = due_m.group(1).strip() if due_m else "Due Date in Email"
        amount_str = f"₹{amt_m.group(1)}" if amt_m else "See statement"

        return {
            "is_important": True,
            "category": "bill_payment",
            "biller": biller,
            "amount": amount_str,
            "due_date": due_date_str,
            "details": {"biller": biller, "amount": amount_str, "due_date": due_date_str},
        }

    # 4. Critical Delivery / OTP
    delivery_signals = any(
        w in combined_lower
        for w in ("out for delivery", "arriving today", "delivery partner", "package is arriving", "share otp with delivery")
    )
    otp_m = DELIVERY_OTP_REGEX.search(combined)

    if delivery_signals:
        service = "Delivery Service"
        for candidate in ("Amazon", "Flipkart", "Bluedart", "Delhivery", "Swiggy", "Zomato", "Blinkit", "Zepto"):
            if candidate.casefold() in combined_lower:
                service = candidate
                break

        otp_val = otp_m.group(1) if otp_m else None
        return {
            "is_important": True,
            "category": "delivery_urgent",
            "service": service,
            "otp": otp_val,
            "summary": subject.strip()[:100],
            "details": {"service": service, "otp": otp_val},
        }

    # 5. Attached document / PDF / ticket received
    if "[attached document:" in combined_lower or "[attached image:" in combined_lower or re.search(r"\b[\w.\-]+\.pdf\b", combined_lower):
        doc_name_m = re.search(r"\[attached document:\s*([^\]]+)\]", combined_lower)
        doc_name = doc_name_m.group(1).strip() if doc_name_m else "Document.pdf"
        if any(w in combined_lower for w in ("ticket", "train", "flight", "irctc", "pnr", "boarding", "station", "junction", "express")):
            pnr_val = pnr_match.group(1) if pnr_match else "See Attachment"
            return {
                "is_important": True,
                "category": "ticket_booking",
                "carrier": "IRCTC / Travel" if "irctc" in combined_lower or "train" in combined_lower else "Travel Provider",
                "pnr": pnr_val,
                "route": "Details in ticket attachment",
                "datetime_str": "See booking attachment",
                "document_title": doc_name,
                "details": {"document_title": doc_name, "subject": subject},
            }
        return {
            "is_important": True,
            "category": "document_received",
            "document_title": doc_name,
            "document_type": "PDF",
            "summary": f"Document received: {doc_name}",
            "details": {"document_title": doc_name, "subject": subject},
        }

    # 6. Subscription / Free Trial Watchdog
    sub_signals = any(
        w in combined_lower
        for w in (
            "free trial", "trial ending", "trial ends", "trial period", "subscription will renew",
            "subscription renewed", "auto-renewal", "membership renewal", "recurring charge",
            "subscription confirmation", "membership confirmed", "your subscription", "upcoming charge",
            "upcoming invoice", "next billing date"
        )
    )
    if sub_signals:
        service = "Subscription Service"
        for candidate in ("Netflix", "Spotify", "Amazon Prime", "Prime Video", "ChatGPT", "OpenAI", "Claude", "Anthropic", "Cursor", "Midjourney", "GitHub", "Canva", "Figma", "YouTube Premium", "iCloud", "Google One", "Adobe", "Notion", "Hotstar", "JioCinema", "SonyLIV", "Zee5", "Audible", "LinkedIn Premium"):
            if candidate.casefold() in combined_lower:
                service = candidate
                break
        if service == "Subscription Service" and "@" in sender:
            dom = sender.split("@")[-1].split(".")[0].capitalize()
            if dom not in ("Gmail", "Yahoo", "Outlook", "Hotmail", "Icloud", "Mail", "Email"):
                service = dom

        is_trial = any(w in combined_lower for w in ("trial", "free trial", "trial period", "trial ends"))
        amt_m = AMOUNT_REGEX.search(combined)
        amount_str = f"₹{amt_m.group(1)}" if amt_m else None
        due_m = DUE_DATE_REGEX.search(combined)
        renewal_date_str = due_m.group(1).strip() if due_m else "Check email for date"

        # Look for cancel / manage URL
        cancel_m = re.search(r'https?://[^\s<>"]+(?:cancel|manage|subscription|billing|account)[^\s<>"]*', combined, re.I)
        cancel_url = cancel_m.group(0) if cancel_m else None

        return {
            "is_important": True,
            "category": "subscription_watchdog",
            "service_name": service,
            "amount": amount_str,
            "billing_cycle": "monthly" if "month" in combined_lower else ("annual" if "year" in combined_lower or "annual" in combined_lower else "recurring"),
            "renewal_date": renewal_date_str,
            "is_trial": is_trial,
            "trial_expiry_date": renewal_date_str if is_trial else None,
            "cancel_url": cancel_url,
            "details": {"service": service, "amount": amount_str, "is_trial": is_trial, "renewal_date": renewal_date_str, "cancel_url": cancel_url},
        }

    # 7. Check if purely promotional
    if PROMOTIONAL_REGEX.search(combined):
        return {
            "is_important": False,
            "category": "promotional",
            "details": {"subject": subject},
        }

    # Default to not important for unknown generic emails to avoid hallucinations
    return {
        "is_important": False,
        "category": "other",
        "details": {"subject": subject},
    }


def _format_human_date(dt_str: Optional[str]) -> str:
    """Converts ISO and technical timestamps (e.g. 2026-09-03T22:00:00) into human-friendly dates."""
    if not dt_str:
        return "Check email for date & time"
    clean = str(dt_str).strip()
    if clean.lower().startswith("check") or clean.lower().startswith("see") or clean.lower().startswith("details"):
        return clean
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            d = datetime.strptime(clean[:19], fmt)
            if "T" in clean or ":" in clean:
                return d.strftime("%d %b %Y, %I:%M %p")
            return d.strftime("%d %b %Y")
        except Exception:
            pass
    return clean


def _format_amount(amt_str: Optional[str]) -> str:
    """Formats raw numbers like '599.0' or '14850.00' into clean rupee amounts like '₹599'."""
    if not amt_str:
        return ""
    clean = str(amt_str).strip()
    if clean.lower().startswith("see") or clean.lower().startswith("check"):
        return clean
    s = clean.replace("INR", "").replace("Rs.", "").replace("Rs", "").replace("₹", "").replace("$", "").strip()
    try:
        val = float(s.replace(",", ""))
        return f"₹{int(val):,}" if val.is_integer() else f"₹{val:,.2f}"
    except Exception:
        return f"₹{clean}" if not clean.startswith("₹") else clean



def _format_alert(data: Dict[str, Any]) -> Optional[str]:
    """Format structured alert message in clean, human-readable text without raw HTML tags."""
    if not data or not data.get("is_important"):
        return None

    category = data.get("category")

    if category == "interview":
        comp = data.get("company") or "Company"
        role = data.get("role_or_title") or "Meeting / Discussion"
        dt = _format_human_date(data.get("datetime_str"))
        link = data.get("meet_link") or "Link in email"
        sender = data.get("interviewer") or "Recruiter"
        return (
            f"💼 Interview / Meeting Scheduled!\n\n"
            f"🏢 Company: {comp}\n"
            f"📌 Role/Topic: {role}\n"
            f"📅 Date & Time: {dt}\n"
            f"🔗 Meeting Link: {link}\n"
            f"👤 From: {sender}\n\n"
            f"💡 Tip: Aap chahein toh 'Add this interview to calendar' bol kar calendar me schedule karwa sakte hain."
        )

    elif category == "ticket_booking":
        carrier = data.get("carrier") or "Travel Provider"
        pnr = data.get("pnr") or "Confirmed"
        route = data.get("route") or "Details in email"
        dt = _format_human_date(data.get("datetime_str"))
        seats = data.get("seats")
        passengers = data.get("passengers")
        raw_amt = data.get("amount")
        amount = _format_amount(raw_amt) if raw_amt else None
        summary = data.get("summary")

        lines = [
            f"🎫 Ticket / Booking Confirmed!\n",
            f"🚆 Provider: {carrier}",
            f"🔢 PNR: {pnr}",
            f"📍 Route: {route}",
            f"📅 Travel Date: {dt}",
        ]
        if passengers:
            lines.append(f"👥 Passengers: {passengers}")
        if seats:
            lines.append(f"💺 Seat/Berth: {seats}")
        if amount:
            lines.append(f"💰 Total Fare: {amount}")
        if summary and summary != route and len(summary) > 10:
            lines.append(f"\n📋 Details: {summary}")
        lines.append(f"\n💡 Booking confirm ho gayi hai! Agar travel reminder ya calendar entry lagani ho toh mujhe bata dein.")
        return "\n".join(lines)

    elif category == "document_received":
        doc_title = data.get("document_title") or data.get("role_or_title") or "Document / Attachment"
        doc_type = data.get("document_type") or "Document"
        summary = data.get("summary") or "Attached document received in email"
        return (
            f"📄 New Document Received!\n\n"
            f"📑 Title: {doc_title} ({doc_type})\n"
            f"📝 Summary: {summary}\n\n"
            f"💡 Aap is document ke baare me koi bhi sawaal mujhse pooch sakte hain!"
        )

    elif category == "bill_payment":
        biller = data.get("biller") or "Biller"
        raw_amt = data.get("amount")
        amount = _format_amount(raw_amt) if raw_amt else "See statement"
        due_date = _format_human_date(data.get("due_date"))
        return (
            f"💳 Bill Payment / Due Date Alert!\n\n"
            f"🏦 Bank/Biller: {biller}\n"
            f"💰 Total Amount Due: {amount}\n"
            f"⏳ Payment Due Date: {due_date}\n\n"
            f"⚠️ Late fees se bachne ke liye due date se pehle payment kar lein."
        )

    elif category == "delivery_urgent":
        service = data.get("service") or "Delivery"
        otp = data.get("otp")
        summary = data.get("summary") or "Package arriving today"
        otp_line = f"🔑 Delivery OTP/PIN: {otp}\n" if otp else ""
        return (
            f"📦 Urgent Delivery / Order Update!\n\n"
            f"🚚 Merchant: {service}\n"
            f"{otp_line}"
            f"📋 Status: {summary}\n"
        )

    elif category == "subscription_watchdog":
        service = data.get("service_name") or data.get("biller") or "Subscription"
        raw_amt = data.get("amount")
        amount = _format_amount(raw_amt) if raw_amt else ""
        date_str = _format_human_date(data.get("renewal_date") or data.get("due_date") or data.get("trial_expiry_date"))
        is_trial = data.get("is_trial", False)
        cancel_url = data.get("cancel_url")

        headline = "⏳ Free Trial Expiry Alert!" if is_trial else "💳 Subscription Renewal Watchdog!"
        lines = [
            f"{headline}\n",
            f"📱 Service: {service}",
        ]
        if amount:
            lines.append(f"💰 Amount: {amount}")
        lines.append(f"📅 {'Trial Ends' if is_trial else 'Renewal Date'}: {date_str}")
        if cancel_url:
            lines.append(f"🔗 Manage / Cancel: {cancel_url}")
        lines.append(f"\n💡 Agar aapko yeh continue nahi karna, toh time se pehle cancel kar lein taaki paise debit na hon.")
        return "\n".join(lines)

    return None



async def analyze_incoming_email(sender: str, subject: str, body: str) -> Dict[str, Any]:
    """
    Intelligently analyze an incoming email.
    Uses Groq LLM (if available) with strict JSON output schema, or deterministic heuristic fallback.
    Returns:
        {
            "is_important": bool,
            "category": str,
            "alert_text": str or None,
            "raw_data": dict
        }
    """
    sender = sender or ""
    subject = subject or ""
    body = body or ""

    # Fast-check if obviously promotional spam or routine system/security notice
    combined_sample = f"{sender} {subject} {body[:500]}".casefold()
    is_routine_security_alert = any(
        w in combined_sample
        for w in (
            "logged into your account", "new device logged in", "new device login",
            "security alert", "sign-in attempt", "new sign-in", "login alert",
            "successful login", "two-factor authentication", "verification code",
            "one-time password", "password reset", "reset your password",
            "a new device logged into"
        )
    )
    if is_routine_security_alert and not any(k in combined_sample for k in ("interview", "pnr", "booking confirmed", "due date", "out for delivery")):
        return {
            "is_important": False,
            "category": "system_notification",
            "alert_text": None,
            "raw_data": {"subject": subject},
        }
    # Reject bulk job-board promos ("Unstop: Google is hiring!", LinkedIn job alerts) before spending LLM tokens
    if JOB_BOARD_PROMO_REGEX.search(combined_sample) and not MEET_LINK_REGEX.search(body) and not PERSONAL_INTERVIEW_REGEX.search(combined_sample) and not PNR_REGEX.search(body) and not DUE_DATE_REGEX.search(body):
        return {
            "is_important": False,
            "category": "promotional",
            "alert_text": None,
            "raw_data": {"subject": subject},
        }
    has_critical_token = any(
        k in combined_sample
        for k in ("meet.google.com", "zoom.us", "teams.microsoft.com", "pnr", "booking confirmed", "due date", "statement", "out for delivery", "attached document", "ticket.pdf", "trial", "subscription", "recurring", "renewal")
    ) or bool(PERSONAL_INTERVIEW_REGEX.search(combined_sample))
    if not has_critical_token and any(p in combined_sample for p in ("unsubscribe", "flash sale", "newsletter", "50% off", "promo code")):
        return {
            "is_important": False,
            "category": "promotional",
            "alert_text": None,
            "raw_data": {"subject": subject},
        }

    # Attempt AI classification if GROQ_API_KEY is configured
    groq_key = os.getenv("GROQ_API_KEY")
    if groq_key:
        try:
            from llm import _chat_json

            system_prompt = (
                "You are an expert AI email intelligence assistant for a user's personal mailbox. "
                "Analyze the email and attached documents, and determine if it is HIGH IMPORTANCE and requires an instant user notification.\n\n"
                "Allowed categories:\n"
                "- 'interview': Personal job interview, HR screening, technical interview, or scheduled video call invitation specifically addressed to the user (with scheduled time or Google Meet/Zoom/Teams link). NEVER mark bulk job-board blasts or hiring newsletters (e.g. 'Google is hiring for full-time roles!', Unstop/Naukri/LinkedIn job alerts, 'Apply now', hackathons) as 'interview' — mark those 'promotional' with is_important=false.\n"
                "- 'ticket_booking': Flight, train (IRCTC / Indian Railways), bus, movie, or hotel booking confirmation with PNR, booking ID, train/flight number, route, travel date, passengers, seats, fare.\n"
                "- 'document_received': Any important attached file or document (PDF, agreement, resume, certificate, invoice, medical report, admission letter) that the user should know about.\n"
                "- 'bill_payment': Credit card statement, electricity bill, mobile recharge/utility bill with total amount due and due date.\n"
                "- 'subscription_watchdog': Free trial ending, subscription renewal notice, auto-renewal charge, SaaS/OTT recurring billing (Netflix, Spotify, AWS, Cursor, ChatGPT, Prime, etc.) with service name, amount, renewal/expiry date, is_trial flag, cancel link.\n"
                "- 'delivery_urgent': Order out for delivery today with a delivery OTP/PIN or urgent delivery status.\n"
                "- 'promotional': Sales, marketing, discounts, newsletters, social media digests, or routine device/security notifications (e.g. 'A new device logged into your account', 'Security alert', 'Login from new IP', 'Verify your email', 'Password reset'). Set is_important=false! Never alert routine device logins or system notices.\n\n"
                "Return JSON ONLY in this schema:\n"
                "{\n"
                '  "is_important": boolean,\n'
                '  "category": "interview" | "ticket_booking" | "document_received" | "bill_payment" | "subscription_watchdog" | "delivery_urgent" | "promotional",\n'
                '  "company": string or null,\n'
                '  "role_or_title": string or null,\n'
                '  "datetime_str": string or null,\n'
                '  "meet_link": string or null,\n'
                '  "interviewer": string or null,\n'
                '  "carrier": string or null,\n'
                '  "pnr": string or null,\n'
                '  "route": string or null,\n'
                '  "passengers": string or null,\n'
                '  "seats": string or null,\n'
                '  "amount": string or null,\n'
                '  "document_title": string or null,\n'
                '  "document_type": string or null,\n'
                '  "biller": string or null,\n'
                '  "due_date": string or null,\n'
                '  "service_name": string or null,\n'
                '  "is_trial": boolean or null,\n'
                '  "renewal_date": string or null,\n'
                '  "cancel_url": string or null,\n'
                '  "service": string or null,\n'
                '  "otp": string or null,\n'
                '  "summary": string or null\n'
                "}\n"
                "Do NOT hallucinate. Extract exact data from the text and attachments. Set is_important to false for marketing, advertisements, newsletters, or generic notifications."
            )

            email_content = f"From: {sender}\nSubject: {subject}\nBody:\n{body[:3500]}"
            llm_result = await _chat_json(system_prompt, email_content)

            if isinstance(llm_result, dict) and "is_important" in llm_result:
                # Also ensure meet link is caught from body if LLM missed it
                meet_match = MEET_LINK_REGEX.search(body)
                if meet_match and not llm_result.get("meet_link"):
                    llm_result["meet_link"] = meet_match.group(0)

                # Ensure PNR is caught if LLM missed it
                pnr_match = PNR_REGEX.search(body)
                if pnr_match and not llm_result.get("pnr"):
                    llm_result["pnr"] = pnr_match.group(1)

                is_imp = bool(llm_result.get("is_important"))
                cat = str(llm_result.get("category") or "").lower()
                if cat in ("ticket_booking", "interview", "bill_payment", "document_received", "delivery_urgent", "subscription_watchdog"):
                    is_imp = True
                elif cat == "promotional":
                    is_imp = False

                if "[attached document:" in body.lower() or ".pdf" in body.lower():
                    is_imp = True
                    if not cat or cat == "promotional":
                        llm_result["category"] = "document_received"

                llm_result["is_important"] = is_imp
                alert = _format_alert(llm_result) if is_imp else None
                return {
                    "is_important": is_imp,
                    "category": llm_result.get("category", "other"),
                    "alert_text": alert,
                    "raw_data": llm_result,
                }
        except Exception as llm_err:
            print("Email intelligence LLM analysis fallback to heuristic:", repr(llm_err))

    # Fallback to deterministic heuristic analyzer
    heur = _heuristic_analyze(sender, subject, body)
    alert = _format_alert(heur) if heur.get("is_important") else None
    return {
        "is_important": heur.get("is_important", False),
        "category": heur.get("category", "other"),
        "alert_text": alert,
        "raw_data": heur,
    }


async def analyze_incoming_emails_batch(emails: list[Dict[str, Any]], use_ai: bool = True) -> list[Dict[str, Any]]:
    """
    Analyze a batch of incoming emails concurrently using bounded ResourceProfile concurrency
    so `search_user_emails` avoids sequential N-call bottlenecks while honoring 512 MB caps.
    """
    if not emails:
        return []
    import asyncio as _asyncio
    from core.resource_profile import get_resource_profile

    sem = _asyncio.Semaphore(max(1, min(4, get_resource_profile().max_workers)))

    async def _one(em: Dict[str, Any]) -> Dict[str, Any]:
        async with sem:
            sender = str(em.get("sender") or "")
            subject = str(em.get("subject") or "")
            body = str(em.get("body") or "")
            if not use_ai:
                heur = _heuristic_analyze(sender, subject, body)
                return {
                    "is_important": heur.get("is_important", False),
                    "category": heur.get("category", "other"),
                    "alert_text": _format_alert(heur) if heur.get("is_important") else None,
                    "raw_data": heur,
                }
            return await analyze_incoming_email(sender, subject, body)

    return list(await _asyncio.gather(*[_one(e) for e in emails]))
