"""
PeculiarAI Universal Multi-Tool Schema Metadata & Pre-Execution Policy (Step 9 / Part D)
Single source of truth for:
1. Tool risk level: 'read' | 'reversible_write' | 'external_or_irreversible'
2. Parameter metadata: required (bool), default (optional only), can_be_found_in (candidate context sources).
3. Evidence validation: plain string containment for grounded inputs.
"""
from typing import Dict, Any, Iterable, List, Optional, Tuple
import difflib
import re
import unicodedata
import logging

logger = logging.getLogger("tool_metadata")

TOOL_RISK_READ = "read"
TOOL_RISK_REVERSIBLE_WRITE = "reversible_write"
TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE = "external_or_irreversible"

# Master single-source-of-truth metadata catalog for all registered tools
TOOL_METADATA: Dict[str, Dict[str, Any]] = {
    # ----------------- Read Tools -----------------
    "search_memory": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "time_range": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "get_measurements": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "subject": {"required": False, "default": None, "can_be_found_in": ["user_message", "profile"]},
            "metric": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "date_from": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "date_to": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "limit": {"required": False, "default": 20, "can_be_found_in": []}
        }
    },
    "get_contact": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "name_or_alias": {"required": True, "default": None, "can_be_found_in": ["contacts", "user_message"]}
        }
    },
    "list_contacts": {
        "risk": TOOL_RISK_READ,
        "parameters": {}
    },
    "get_commitments": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "contact": {"required": False, "default": None, "can_be_found_in": ["contacts", "user_message"]}
        }
    },
    "list_reminders": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "date_str": {"required": False, "default": None, "can_be_found_in": ["user_message", "calendar"]}
        }
    },
    "get_schedule": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "target_date": {"required": False, "default": None, "can_be_found_in": ["user_message", "calendar"]}
        }
    },
    "check_availability": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "start_time": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "target_date": {"required": False, "default": None, "can_be_found_in": ["user_message", "calendar"]},
            "duration_minutes": {"required": False, "default": 60, "can_be_found_in": []},
            "activity_type": {"required": False, "default": "general", "can_be_found_in": []}
        }
    },
    "get_meet_link": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": False, "default": None, "can_be_found_in": ["calendar", "user_message"]}
        }
    },
    "search_user_emails": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "subject": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "to": {"required": False, "default": None, "can_be_found_in": ["contacts", "user_message"]},
            "folder": {"required": False, "default": "inbox", "can_be_found_in": []},
            "max_results": {"required": False, "default": 5, "can_be_found_in": []}
        }
    },
    "search_web": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "web_search": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "read_webpage": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "url": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "fetch_url": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "url": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "get_weather": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "city": {"required": False, "default": None, "can_be_found_in": ["memory", "profile", "user_message"]}
        }
    },
    "find_nearby_places": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "area": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "city": {"required": False, "default": None, "can_be_found_in": ["memory", "profile", "user_message"]}
        }
    },
    "save_expense": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "amount": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "category": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "get_movie_showtimes": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "city": {"required": False, "default": None, "can_be_found_in": ["memory", "profile", "user_message"]},
            "area": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "movie": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "convert_currency": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "amount": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "from_currency": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "to_currency": {"required": False, "default": "INR", "can_be_found_in": ["user_message"]}
        }
    },
    "get_market_price": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "item": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "currency": {"required": False, "default": "inr", "can_be_found_in": ["user_message"]}
        }
    },
    "execute_python_code": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "code": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "purpose": {"required": False, "default": "", "can_be_found_in": ["user_message"]}
        }
    },
    "calculate": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "expression": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "check_integrations_status": {
        "risk": TOOL_RISK_READ,
        "parameters": {}
    },
    "list_github_repos": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "username": {"required": False, "default": None, "can_be_found_in": ["profile", "user_message"]}
        }
    },
    "get_github_file": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "repo": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "path": {"required": False, "default": "README.md", "can_be_found_in": ["user_message"]},
            "username": {"required": False, "default": None, "can_be_found_in": ["profile", "user_message"]}
        }
    },
    "list_github_issues": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "repo": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "username": {"required": False, "default": None, "can_be_found_in": ["profile", "user_message"]}
        }
    },
    "list_notion_pages": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": False, "default": "", "can_be_found_in": ["user_message"]}
        }
    },
    "get_notion_page_content": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "page_id_or_title": {"required": True, "default": None, "can_be_found_in": ["notion", "user_message"]}
        }
    },

    # ----------------- Reversible Write Tools -----------------
    "process_brain_dump": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "raw_text": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "create_reminder": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "title": {"required": True, "default": None, "can_be_found_in": ["user_message", "memory"]},
            "due_date": {"required": True, "default": None, "can_be_found_in": ["user_message", "calendar"]},
            "due_time": {"required": True, "default": None, "can_be_found_in": ["user_message", "calendar"]},
            "recurrence": {"required": False, "default": "none", "can_be_found_in": ["user_message"]},
            "duration_minutes": {"required": False, "default": 30, "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "add_reminder": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "title": {"required": True, "default": None, "can_be_found_in": ["user_message", "memory"]},
            "due_date": {"required": True, "default": None, "can_be_found_in": ["user_message", "calendar"]},
            "due_time": {"required": True, "default": None, "can_be_found_in": ["user_message", "calendar"]},
            "recurrence": {"required": False, "default": "none", "can_be_found_in": ["user_message"]},
            "duration_minutes": {"required": False, "default": 30, "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "update_reminder": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "title": {"required": False, "default": None, "can_be_found_in": ["reminders", "user_message"]},
            "reminder_id": {"required": False, "default": None, "can_be_found_in": ["reminders"]},
            "due_date": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "due_time": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "duration_minutes": {"required": False, "default": None, "can_be_found_in": []},
            "scope": {"required": False, "default": "all", "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "restore_reminder": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "reminder_id": {"required": True, "default": None, "can_be_found_in": ["reminders"]}
        }
    },
    "save_contact": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "name": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "phone": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "email": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "role": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "aliases": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "notes": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "update_contact_commitment": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "contact_name": {"required": True, "default": None, "can_be_found_in": ["contacts", "user_message"]},
            "commitment": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "due_date": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "save_note_or_fact": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "text": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "category": {"required": False, "default": "fact", "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "manage_smart_list": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "action": {"required": True, "default": "add_items", "can_be_found_in": []},
            "list_name": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "items": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "category": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "create_packing_list": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "trip_title": {"required": True, "default": None, "can_be_found_in": ["user_message", "memory"]},
            "items": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "trip_date": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "set_user_timezone": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "timezone": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "set_user_language": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "language": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "set_user_preference": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "reply_language": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "tone": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "request_quote": {"required": False, "default": None, "can_be_found_in": []}
        }
    },

    # ----------------- External or Irreversible Tools -----------------
    "create_calendar_event": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": True, "default": None, "can_be_found_in": ["user_message", "reminders", "memory"]},
            "start_iso": {"required": False, "default": None, "can_be_found_in": ["user_message", "reminders", "calendar"]},
            "due_date": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "due_time": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "duration_minutes": {"required": False, "default": 30, "can_be_found_in": []},
            "recurrence": {"required": False, "default": "none", "can_be_found_in": ["user_message"]},
            "request_quote": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "schedule_event": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": True, "default": None, "can_be_found_in": ["user_message", "reminders", "memory"]},
            "start_iso": {"required": True, "default": None, "can_be_found_in": ["user_message", "reminders", "calendar"]},
            "duration_minutes": {"required": False, "default": 30, "can_be_found_in": []},
            "sync_calendar": {"required": False, "default": True, "can_be_found_in": []},
            "sync_telegram": {"required": False, "default": True, "can_be_found_in": []},
            "is_video_meeting": {"required": False, "default": False, "can_be_found_in": []},
            "attendees": {"required": False, "default": [], "can_be_found_in": ["contacts", "user_message"]}
        }
    },
    "create_meeting": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": False, "default": "Meeting", "can_be_found_in": ["user_message", "contacts", "calendar"]},
            "start_iso": {"required": True, "default": None, "can_be_found_in": ["user_message", "calendar"]},
            "duration_minutes": {"required": False, "default": 30, "can_be_found_in": []},
            "attendees": {"required": False, "default": [], "can_be_found_in": ["contacts", "user_message"]},
            "request_quote": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "update_meeting": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": False, "default": None, "can_be_found_in": ["calendar", "user_message"]},
            "event_id": {"required": False, "default": None, "can_be_found_in": ["calendar"]},
            "start_iso": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "duration_minutes": {"required": False, "default": None, "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "delete_meeting": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": False, "default": None, "can_be_found_in": ["calendar", "user_message"]},
            "event_id": {"required": False, "default": None, "can_be_found_in": ["calendar"]},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "delete_reminder": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": False, "default": None, "can_be_found_in": ["reminders", "user_message"]},
            "reminder_id": {"required": False, "default": None, "can_be_found_in": ["reminders"]},
            "target_ids": {"required": False, "default": None, "can_be_found_in": ["reminders"]},
            "scope": {"required": False, "default": "all", "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "send_email": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "to": {"required": True, "default": None, "can_be_found_in": ["contacts", "user_message"]},
            "subject": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "body": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "send_targeted_mention_message": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "message": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "attachments": {"required": False, "default": [], "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "link_user_phone_number": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "phone_number": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "unlink_user_phone_number": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "confirm": {"required": False, "default": True, "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "generate_payment_qr": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "amount": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "note": {"required": False, "default": "Payment", "can_be_found_in": ["user_message"]},
            "payer_handle": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "upi_id": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "settle_payment_request": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "ref_id": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "payer_handle": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "receipt_proof": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "set_user_upi_id": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "upi_id": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "list_payment_requests": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "status": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "limit": {"required": False, "default": 20, "can_be_found_in": []}
        }
    },
    "upload_to_drive": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "filename": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "content": {"required": False, "default": "", "can_be_found_in": ["user_message", "active_document"]},
            "folder_name": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "folder_id": {"required": False, "default": None, "can_be_found_in": []},
            "evidence": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "search_drive_files": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "query": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "folder_name": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "mime_type": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "limit": {"required": False, "default": 10, "can_be_found_in": []}
        }
    },
    "read_drive_document": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "file_id": {"required": False, "default": None, "can_be_found_in": ["drive"]},
            "filename": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "max_chars": {"required": False, "default": 8000, "can_be_found_in": []}
        }
    },
    "create_drive_folder": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "folder_name": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "parent_folder_name": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "log_expense": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "amount": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "merchant": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "category": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "date": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "payment_method": {"required": False, "default": "UPI", "can_be_found_in": ["user_message"]},
            "notes": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "get_expense_summary": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "category": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "timeframe": {"required": False, "default": "this_month", "can_be_found_in": ["user_message"]},
            "month": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "year": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "export_expenses_to_drive": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "folder_name": {"required": False, "default": "Expenses", "can_be_found_in": ["user_message"]},
            "timeframe": {"required": False, "default": "this_month", "can_be_found_in": ["user_message"]}
        }
    },
    "track_travel_booking": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "text": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "identifier": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "travel_type": {"required": False, "default": "train", "can_be_found_in": ["user_message"]},
            "service_name": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "origin": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "destination": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "departure_datetime": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "seat_info": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "get_travel_status": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "identifier": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "travel_type": {"required": False, "default": "train", "can_be_found_in": ["user_message"]}
        }
    },
    "create_notion_page": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "title": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "content": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "target_section": {"required": False, "default": None, "can_be_found_in": ["notion"]}
        }
    },
    "update_notion_page": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "page_title_or_id": {"required": False, "default": None, "can_be_found_in": ["notion", "user_message"]},
            "content": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "section_title": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "formatting": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "update_github_file": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "repo": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "path": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "content": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "commit_message": {"required": False, "default": "Update file via SapticAI", "can_be_found_in": []},
            "username": {"required": False, "default": None, "can_be_found_in": ["profile", "user_message"]}
        }
    },
    "request_master_privacy_wipe": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "confirm": {"required": False, "default": True, "can_be_found_in": []}
        }
    },
    "clear_chat_history": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "confirm": {"required": False, "default": True, "can_be_found_in": []}
        }
    },
    "resolve_pending_action": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "decision": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "corrected_request": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "ask_user": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "question": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "options": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "deep_research": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "topic": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "goal": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "generate_pdf": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "title": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "content": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "data_type": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "generate_excel": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "data_type": {"required": False, "default": "contacts", "can_be_found_in": ["user_message"]},
            "title": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "generate_file": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "format": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "title": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "content": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "data_type": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "get_memory_health_radar": {
        "risk": TOOL_RISK_READ,
        "parameters": {}
    },
    "validate_ticket_date": {
        "risk": TOOL_RISK_READ,
        "parameters": {
            "datetime_str": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "delete_note_or_fact": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "query": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "learn_user_correction": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "wrong_concept": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "correct_rule": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "category": {"required": False, "default": "user_feedback", "can_be_found_in": []}
        }
    },
    "manage_commitment": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "action": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "title": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "description": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "target_date": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "condition_type": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "condition_details": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "commitment_id": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "status": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "manage_relationship": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "action": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "name": {"required": False, "default": None, "can_be_found_in": ["user_message", "contacts"]},
            "relationship": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "phone": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "birthday": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "notes": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "manage_subscription": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "action": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "service_name": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "amount": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "billing_cycle": {"required": False, "default": "monthly", "can_be_found_in": ["user_message"]},
            "renewal_date": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "is_trial": {"required": False, "default": False, "can_be_found_in": []},
            "cancel_url": {"required": False, "default": None, "can_be_found_in": []}
        }
    },
    "delete_notion_page": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "page_id_or_title": {"required": True, "default": None, "can_be_found_in": ["user_message", "notion"]},
            "confirm": {"required": False, "default": False, "can_be_found_in": []}
        }
    },
    "connect_integration": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "service": {"required": True, "default": None, "can_be_found_in": ["user_message"]},
            "value": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "disconnect_integration": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "service": {"required": True, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "append_notion_page": {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {
            "page_id": {"required": True, "default": None, "can_be_found_in": ["notion"]},
            "title": {"required": False, "default": None, "can_be_found_in": ["user_message"]},
            "content": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    },
    "manage_invites": {
        "risk": TOOL_RISK_REVERSIBLE_WRITE,
        "parameters": {
            "action": {"required": True, "default": "get_link", "can_be_found_in": ["user_message"]},
            "code": {"required": False, "default": None, "can_be_found_in": ["user_message"]}
        }
    }
}


def normalize_string_for_containment(s: str) -> str:
    """Normalizes Unicode, whitespace, and case for plain string containment checks."""
    if not s:
        return ""
    norm = unicodedata.normalize("NFKC", str(s)).strip().lower()
    return re.sub(r"\s+", " ", norm)


_ACTION_FAMILY_MAP: Dict[str, str] = {
    "add": "write",
    "store": "write",
    "save": "write",
    "create": "write",
    "insert": "write",
    "record": "write",
    "log": "write",
    "set": "write",
    "make": "write",
    "put": "write",
    "new": "write",
    "post": "write",
    "update": "modify",
    "edit": "modify",
    "modify": "modify",
    "change": "modify",
    "reschedule": "modify",
    "rename": "modify",
    "delete": "remove",
    "remove": "remove",
    "erase": "remove",
    "clear": "remove",
    "purge": "remove",
    "unlink": "remove",
    "get": "read",
    "fetch": "read",
    "lookup": "read",
    "find": "read",
    "search": "read",
    "list": "read",
    "read": "read",
    "show": "read",
    "check": "read",
    "send": "send",
    "email": "send",
    "mail": "send",
    "notify": "send",
    "message": "send",
}


def _normalize_tool_tokens(name: str) -> Tuple[List[str], List[str]]:
    """Split a snake/camel tool name into lowercase normalized tokens and canonical stems."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or ""))
    raw_toks = [t.lower() for t in re.split(r"[^a-zA-Z0-9]+", spaced) if t]
    stems: List[str] = []
    for tok in raw_toks:
        stem = tok[:-1] if len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss") else tok
        stems.append(_ACTION_FAMILY_MAP.get(stem, stem))
    return raw_toks, stems


def suggest_registered_tools(
    requested_name: str,
    candidate_names: Optional[Iterable[str]] = None,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    """
    Dynamically rank closest valid registered tools from TOOL_METADATA for LLM self-correction.
    Zero hardcoded per-tool mappings: scores morphological stem overlap, action-family match,
    and sequence similarity across registered tool names.
    """
    req_raw, req_stems = _normalize_tool_tokens(requested_name)
    req_stem_set = set(req_stems)
    req_norm = "_".join(req_raw)
    pool = list(candidate_names) if candidate_names is not None else list(TOOL_METADATA.keys())
    scored: List[Tuple[float, str]] = []
    for cand in pool:
        if cand not in TOOL_METADATA:
            continue
        c_raw, c_stems = _normalize_tool_tokens(cand)
        c_stem_set = set(c_stems)
        overlap = len(req_stem_set & c_stem_set)
        non_verb_req = {t for t in req_raw if t not in _ACTION_FAMILY_MAP}
        non_verb_cand = {
            (t[:-1] if len(t) > 4 and t.endswith("s") and not t.endswith("ss") else t)
            for t in c_raw if t not in _ACTION_FAMILY_MAP
        }
        non_verb_req_stems = {
            (t[:-1] if len(t) > 4 and t.endswith("s") and not t.endswith("ss") else t)
            for t in non_verb_req
        }
        noun_overlap = len(non_verb_req_stems & non_verb_cand)
        seq_ratio = difflib.SequenceMatcher(None, req_norm, cand.lower()).ratio()
        score = (noun_overlap * 3.0) + (overlap * 1.5) + seq_ratio
        if noun_overlap > 0 or overlap >= 2 or seq_ratio >= 0.62:
            scored.append((score, cand))
    scored.sort(key=lambda item: (-item[0], item[1]))
    suggestions: List[Dict[str, Any]] = []
    for _, cand in scored[:max(1, int(limit or 3))]:
        p_meta = TOOL_METADATA[cand].get("parameters", {})
        req_params = [k for k, v in p_meta.items() if isinstance(v, dict) and v.get("required")]
        opt_params = [k for k, v in p_meta.items() if isinstance(v, dict) and not v.get("required")]
        suggestions.append({
            "name": cand,
            "required": req_params,
            "optional": opt_params[:6],
        })
    return suggestions


def get_tool_metadata(tool_name: str) -> Dict[str, Any]:
    """Return single-source-of-truth metadata; unlisted tools fail closed as high-risk."""
    meta = TOOL_METADATA.get(tool_name)
    if meta is not None:
        return meta
    logger.warning(f"Unlisted tool requested without metadata: {tool_name!r} (failing closed)")
    return {
        "risk": TOOL_RISK_EXTERNAL_OR_IRREVERSIBLE,
        "parameters": {},
        "unlisted": True,
    }


def validate_evidence(
    tool_name: str,
    arguments: Dict[str, Any],
    recent_user_messages: List[str],
    turn_evidence_context: Optional[str] = None
) -> Tuple[bool, List[str]]:
    """
    Plain string containment evidence validator (D3).
    Verifies that quotes claimed for required parameters exist in normalized recent user messages
    or turn evidence context.
    Returns: (is_valid: bool, unverified_fields: List[str])
    """
    meta = get_tool_metadata(tool_name)
    if meta.get("risk") == TOOL_RISK_READ:
        return True, []

    evidence_dict = arguments.get("evidence")
    if not evidence_dict or not isinstance(evidence_dict, dict):
        # If no evidence passed, allow schema defaults or check required fields
        return True, []

    normalized_corpus = " ".join([normalize_string_for_containment(m) for m in recent_user_messages])
    if turn_evidence_context:
        normalized_corpus += " " + normalize_string_for_containment(turn_evidence_context)

    unverified = []
    for field_name, ev in evidence_dict.items():
        if not isinstance(ev, dict):
            continue
        quote = ev.get("quote")
        source = ev.get("source", "user_message")
        if source in ("schema_default", "system"):
            continue
        if quote:
            norm_q = normalize_string_for_containment(quote)
            if norm_q and norm_q not in normalized_corpus:
                unverified.append(field_name)

    return (len(unverified) == 0, unverified)


def validate_tool_call_parameters(
    tool_name: str,
    arguments: Dict[str, Any],
    user_context: Optional[Dict[str, Any]] = None
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """
    Generic Pre-Execution Validator (D2).
    Checks that all required fields are present and non-empty.
    If an essential field is missing, returns needs_info with zero side effects.
    """
    # Bidirectional parameter alias normalization for backward compatibility
    if isinstance(arguments, dict):
        if tool_name == "find_nearby_places":
            if not arguments.get("query") and arguments.get("category"):
                arguments["query"] = arguments["category"]
            elif arguments.get("query") and not arguments.get("category"):
                arguments["category"] = arguments["query"]
        elif tool_name == "manage_smart_list" and not arguments.get("list_name") and arguments.get("name"):
            arguments["list_name"] = arguments["name"]
        elif tool_name == "get_market_price" and not arguments.get("item") and arguments.get("symbol"):
            arguments["item"] = arguments["symbol"]
        elif tool_name == "get_notion_page_content" and not arguments.get("page_id_or_title") and arguments.get("page_id"):
            arguments["page_id_or_title"] = arguments["page_id"]
        elif tool_name == "update_notion_page" and not arguments.get("page_title_or_id") and arguments.get("page_id"):
            arguments["page_title_or_id"] = arguments["page_id"]

    meta = get_tool_metadata(tool_name)
    if meta.get("unlisted"):
        suggestions = suggest_registered_tools(tool_name, limit=3)
        sug_names = [s["name"] for s in suggestions]
        hint = (
            f"Use one of these registered tools instead: {', '.join(sug_names)}."
            if sug_names
            else "Inspect the currently provided tool schemas and call only a registered tool."
        )
        return False, {
            "status": "error",
            "error": "unlisted_tool_blocked",
            "action": tool_name,
            "tool_name": tool_name,
            "message": f"Tool '{tool_name}' is not registered in TOOL_METADATA and cannot execute.",
            "suggested_tools": suggestions,
            "hint": hint,
            "retry_with_suggested_tool": bool(suggestions),
            "next_options": sug_names or ["ask_user"],
        }
    params_meta = meta.get("parameters", {})
    missing = []
    can_be_found = set()

    for param_name, p_info in params_meta.items():
        if p_info.get("required"):
            val = arguments.get(param_name)
            if val is None or (isinstance(val, str) and not val.strip()):
                missing.append(param_name)
                can_be_found.update(p_info.get("can_be_found_in", []))

    if missing:
        # Pre-execution validator intercepts before any side effect occurs!
        return False, {
            "status": "needs_info",
            "action": tool_name,
            "tool_name": tool_name,
            "missing": missing,
            "can_be_found_in": sorted(list(can_be_found)),
            "suggestions": [],
            "facts": {
                "reason": f"Required parameter(s) {missing} missing for {tool_name}."
            },
            "next_options": ["ask_user", "lookup_context"]
        }

    return True, None
