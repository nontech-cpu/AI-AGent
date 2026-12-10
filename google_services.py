"""Minimal Google API service layer for the assistant.
All write operations are called only after explicit user confirmation in main.py.
"""
import asyncio
import re
import base64
from datetime import datetime, date as d_date, timedelta
from email.message import EmailMessage
import httpx
import logging
import core.timeutil as timeutil
from db import engine, text, get_google_token
from google_auth import decrypt_token, refresh_access_token

logger = logging.getLogger("google_services")

from core.cache import BoundedTTLCache, BoundedSetCache

GOOGLE = 'https://www.googleapis.com'

_ACCESS_TOKEN_CACHE = BoundedTTLCache("google.access_token", maxsize=256, ttl=3000)
_CHAT_GMAIL_INSUFFICIENT_SCOPES = BoundedSetCache("google.gmail_insufficient_scopes", maxsize=1024, ttl=3600.0)
_CALENDAR_CACHE = BoundedTTLCache("google.calendar_events", maxsize=256, ttl=120)

def invalidate_calendar_cache(chat_id: int = None):
    """Invalidate in-memory Google Calendar event cache."""
    if chat_id is None:
        _CALENDAR_CACHE.clear()
    else:
        prefix = f"{chat_id}_"
        for k in list(_CALENDAR_CACHE.keys()):
            if str(k).startswith(prefix):
                _CALENDAR_CACHE.pop(k, None)

def clear_gmail_insufficient_scope_cache(chat_id: int):
    """Clear cached insufficient scope flag when user reconnects Google."""
    _CHAT_GMAIL_INSUFFICIENT_SCOPES.discard(int(chat_id))
    _ACCESS_TOKEN_CACHE.pop(int(chat_id), None)

async def access_token_for_chat(chat_id: int) -> tuple[str, str]:
    import time as _pytime
    now_ts = _pytime.time()
    cached = _ACCESS_TOKEN_CACHE.get(chat_id)
    if cached and (now_ts - cached["ts"] < 3000.0):
        return cached["access"], cached["email"]

    with engine.connect() as conn:
        row = conn.execute(text('SELECT id FROM users WHERE telegram_chat_id=:c'), {'c': chat_id}).first()
    if not row:
        raise RuntimeError('Assistant account not found. Finish setup first.')
    token = get_google_token(int(row[0]))
    if not token or not token.get('refresh_token_enc'):
        raise RuntimeError('Google is not connected yet. Ask me to connect Google first.')
    refreshed = await refresh_access_token(decrypt_token(token['refresh_token_enc']))
    access = refreshed.get('access_token') if refreshed else None
    if not access:
        raise RuntimeError('Google token refresh failed. Please reconnect Google.')
    email = token.get('email', '')
    _ACCESS_TOKEN_CACHE[chat_id] = {"ts": now_ts, "access": access, "email": email}
    return access, email


async def _request(method, url, access, **kwargs):
    headers = kwargs.pop('headers', {})
    headers['Authorization'] = f'Bearer {access}'
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.request(method, url, headers=headers, **kwargs)
    if response.is_error:
        raise RuntimeError(f'Google API returned {response.status_code}: {response.text[:400]}')
    return response.json() if response.content else {}

async def send_email(chat_id, to, subject, body):
    from core.email_verifier import verify_email
    val_to = await verify_email(to)
    if not val_to.is_valid:
        raise ValueError(val_to.error_message or f"Invalid recipient email: {to}")
    access, account = await access_token_for_chat(chat_id)
    msg = EmailMessage()
    msg['To'] = to
    msg['Subject'] = subject
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip('=')
    result = await _request('POST', f'{GOOGLE}/gmail/v1/users/me/messages/send', access, json={'raw': raw})
    return result.get('id', 'sent')

class GoogleDriveQuotaExceededError(RuntimeError):
    """Raised when Google Drive storage quota has been exceeded (HTTP 403/507)."""
    pass

class GoogleDriveFileNotFoundError(RuntimeError):
    """Raised when requested Google Drive file cannot be found."""
    pass

async def list_drive_folders(chat_id: int):
    access, _ = await access_token_for_chat(chat_id)
    data = await _request('GET', f'{GOOGLE}/drive/v3/files', access, params={
        'q': "mimeType='application/vnd.google-apps.folder' and trashed=false",
        'pageSize': 50, 'fields': 'files(id,name,mimeType)', 'orderBy': 'name'
    })
    return data.get('files', [])

async def get_or_create_drive_folder(chat_id: int, folder_name: str, parent_folder_id: str | None = None) -> str:
    """Finds existing folder by name or creates a new one in Google Drive. Returns folder_id."""
    if not folder_name or not folder_name.strip():
        return None
    folder_name = folder_name.strip()
    access, _ = await access_token_for_chat(chat_id)
    safe_name = folder_name.replace("'", "\'")
    query_parts = [
        "mimeType = 'application/vnd.google-apps.folder'",
        "trashed = false",
        f"name = '{safe_name}'"
    ]
    if parent_folder_id:
        query_parts.append(f"'{parent_folder_id}' in parents")

    q_str = " and ".join(query_parts)
    try:
        data = await _request('GET', f'{GOOGLE}/drive/v3/files', access, params={
            'q': q_str,
            'pageSize': 1,
            'fields': 'files(id, name)'
        })
        files = data.get('files', [])
        if files:
            return files[0]['id']
    except Exception as e:
        logger.warning(f"Error searching drive folder '{folder_name}': {e}")

    metadata = {
        'name': folder_name,
        'mimeType': 'application/vnd.google-apps.folder'
    }
    if parent_folder_id:
        metadata['parents'] = [parent_folder_id]

    created = await _request('POST', f'{GOOGLE}/drive/v3/files', access, json=metadata)
    return created.get('id')

async def upload_file_to_drive(
    chat_id: int,
    filename: str,
    content: str | None = None,
    file_bytes: bytes | None = None,
    mime_type: str | None = None,
    folder_name: str | None = None,
    folder_id: str | None = None
) -> dict:
    """
    Uploads a file or document to Google Drive.
    Supports creating or locating target folders, custom binary data, text notes,
    and handles Drive storage quota limits cleanly without hallucination.
    """
    if folder_name and not folder_id:
        folder_id = await get_or_create_drive_folder(chat_id, folder_name)

    access, _ = await access_token_for_chat(chat_id)
    metadata = {'name': filename}
    if folder_id:
        metadata['parents'] = [folder_id]

    if file_bytes is not None:
        data = file_bytes
    elif content is not None:
        data = content.encode('utf-8')
    else:
        data = b""

    if not mime_type:
        import mimetypes
        guessed_type, _ = mimetypes.guess_type(filename)
        mime_type = guessed_type or ('text/plain' if filename.endswith(('.txt', '.md', '.json', '.csv', '.py')) else 'application/octet-stream')

    import json as _json
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post(
            f'{GOOGLE}/upload/drive/v3/files?uploadType=multipart&fields=id,name,webViewLink,parents',
            headers={'Authorization': f'Bearer {access}'},
            files={
                'metadata': (None, _json.dumps(metadata), 'application/json; charset=UTF-8'),
                'file': (filename, data, mime_type),
            }
        )

    if response.is_error:
        err_text = response.text or ""
        if response.status_code in (403, 507) and any(k in err_text for k in ("storageQuotaExceeded", "quotaExceeded", "insufficientFilePermissions", "User storage quota exceeded")):
            raise GoogleDriveQuotaExceededError("The user's Google Drive storage quota has been exceeded.")
        raise RuntimeError(f'Google Drive returned {response.status_code}: {err_text[:400]}')

    res = response.json()
    if folder_id and "folder_id" not in res:
        res["folder_id"] = folder_id
    if folder_name and "folder_name" not in res:
        res["folder_name"] = folder_name
    return res

async def upload_text_file(chat_id: int, filename: str, content: str, folder_id: str | None = None) -> dict:
    """Backward-compatible wrapper for upload_file_to_drive."""
    return await upload_file_to_drive(chat_id, filename, content=content, folder_id=folder_id)

async def search_drive_files(
    chat_id: int,
    query: str | None = None,
    folder_name: str | None = None,
    mime_type: str | None = None,
    limit: int = 10
) -> list:
    """Searches and lists user files in Google Drive."""
    access, _ = await access_token_for_chat(chat_id)
    q_clauses = ["trashed = false"]
    if query:
        safe_q = query.replace("'", "\'")
        q_clauses.append(f"name contains '{safe_q}'")
    if folder_name:
        fid = await get_or_create_drive_folder(chat_id, folder_name)
        if fid:
            q_clauses.append(f"'{fid}' in parents")
    if mime_type:
        clean_m = mime_type.lower().strip()
        if clean_m in ("folder", "directory"):
            q_clauses.append("mimeType = 'application/vnd.google-apps.folder'")
        elif clean_m == "pdf":
            q_clauses.append("mimeType = 'application/pdf'")
        elif clean_m in ("document", "doc"):
            q_clauses.append("(mimeType = 'application/vnd.google-apps.document' or mimeType = 'application/pdf' or mimeType = 'text/plain')")
        elif clean_m in ("spreadsheet", "sheet"):
            q_clauses.append("(mimeType = 'application/vnd.google-apps.spreadsheet' or mimeType = 'text/csv')")
        else:
            q_clauses.append(f"mimeType = '{mime_type}'")

    q_str = " and ".join(q_clauses)
    params = {
        'q': q_str,
        'pageSize': min(limit or 10, 50),
        'fields': 'files(id, name, mimeType, size, modifiedTime, webViewLink)',
        'orderBy': 'modifiedTime desc'
    }
    data = await _request('GET', f'{GOOGLE}/drive/v3/files', access, params=params)
    return data.get('files', [])

async def read_drive_document(
    chat_id: int,
    file_id: str | None = None,
    filename: str | None = None,
    max_chars: int | None = None,
) -> dict:
    """
    Downloads or exports a document from Google Drive and extracts clean text content.
    Supports Google Docs, Google Sheets, Google Slides, PDFs (pypdf), DOCX, and text formats.
    """
    from core.resource_profile import get_resource_profile
    _prof_chars = int(get_resource_profile().tool_max_chars)
    max_chars = int(max_chars) if max_chars is not None else min(8000, max(_prof_chars, 2400))
    access, _ = await access_token_for_chat(chat_id)
    target_id = file_id
    meta = None

    if not target_id and filename:
        files = await search_drive_files(chat_id, query=filename, limit=1)
        if files:
            target_id = files[0]['id']
            meta = files[0]
        else:
            return {
                "ok": False,
                "error": f"File '{filename}' not found in Google Drive."
            }

    if not target_id:
        return {"ok": False, "error": "file_id or filename is required."}

    if not meta:
        meta = await _request('GET', f'{GOOGLE}/drive/v3/files/{target_id}', access, params={
            'fields': 'id, name, mimeType, size, webViewLink'
        })

    mime = meta.get('mimeType', '')
    doc_name = meta.get('name', 'document')
    text_content = ""

    # 1. Google Workspace files (must use /export endpoint)
    if mime == 'application/vnd.google-apps.document':
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f'{GOOGLE}/drive/v3/files/{target_id}/export?mimeType=text/plain',
                headers={'Authorization': f'Bearer {access}'}
            )
            if resp.is_error:
                return {"ok": False, "error": f"Failed to export Google Doc: {resp.status_code}"}
            text_content = resp.text

    elif mime == 'application/vnd.google-apps.spreadsheet':
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f'{GOOGLE}/drive/v3/files/{target_id}/export?mimeType=text/csv',
                headers={'Authorization': f'Bearer {access}'}
            )
            if resp.is_error:
                return {"ok": False, "error": f"Failed to export Google Sheet: {resp.status_code}"}
            text_content = resp.text

    elif mime == 'application/vnd.google-apps.presentation':
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f'{GOOGLE}/drive/v3/files/{target_id}/export?mimeType=text/plain',
                headers={'Authorization': f'Bearer {access}'}
            )
            if resp.is_error:
                return {"ok": False, "error": f"Failed to export Google Slides: {resp.status_code}"}
            text_content = resp.text

    # 2. Binary or raw files (use alt=media endpoint)
    else:
        async with httpx.AsyncClient(timeout=45) as client:
            resp = await client.get(
                f'{GOOGLE}/drive/v3/files/{target_id}?alt=media',
                headers={'Authorization': f'Bearer {access}'}
            )
            if resp.is_error:
                return {"ok": False, "error": f"Failed to download file from Google Drive: {resp.status_code}"}
            raw_bytes = resp.content

        # Extract text based on mime / extension
        if mime == 'application/pdf' or doc_name.lower().endswith('.pdf'):
            try:
                import io, pypdf
                reader = pypdf.PdfReader(io.BytesIO(raw_bytes))
                pages = [p.extract_text() or "" for p in reader.pages]
                text_content = "\n".join(p for p in pages if p.strip())
            except Exception as pe:
                text_content = f"[PDF Text Extraction Warning: {pe}]"

        elif mime == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' or doc_name.lower().endswith('.docx'):
            try:
                import io, zipfile, xml.etree.ElementTree as ET
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as z:
                    xml_content = z.read("word/document.xml")
                    tree = ET.fromstring(xml_content)
                    text_content = "".join(tree.itertext())
            except Exception as de:
                text_content = f"[DOCX Text Extraction Warning: {de}]"

        elif mime.startswith('text/') or doc_name.lower().endswith(('.txt', '.csv', '.json', '.md', '.py', '.html', '.js')):
            text_content = raw_bytes.decode('utf-8', errors='replace')
        else:
            text_content = f"[Binary file: {doc_name}, mimeType: {mime}, size: {meta.get('size')} bytes]"

    truncated = len(text_content) > max_chars
    return {
        "ok": True,
        "file_id": target_id,
        "name": doc_name,
        "mime_type": mime,
        "text": text_content[:max_chars],
        "total_chars": len(text_content),
        "truncated": truncated,
        "webViewLink": meta.get("webViewLink", "")
    }

_USER_TZ_CACHE = BoundedTTLCache("google.user_tz", maxsize=512, ttl=3600)

async def get_user_calendar_timezone(chat_id: int) -> str:
    """
    Dynamically fetches the user's primary Google Calendar timezone (e.g. America/New_York, Europe/London, Asia/Kolkata).
    Never hardcoded. Falls back to user profile timezone or Asia/Kolkata if not connected.
    """
    import time as _pytime
    now_ts = _pytime.time()
    cached = _USER_TZ_CACHE.get(chat_id)
    if cached and (now_ts < cached["exp"]):
        return cached["tz"]
    try:
        access, _ = await access_token_for_chat(chat_id)
        if access:
            # Query user's primary calendar metadata from Google Calendar API
            res = await _request('GET', f'{GOOGLE}/calendar/v3/calendars/primary', access)
            tz = res.get('timeZone')
            if tz and tz not in ("UTC", "Etc/UTC", "GMT", "Universal"):
                _USER_TZ_CACHE[chat_id] = {"tz": tz, "exp": now_ts + 86400}
                return tz
    except Exception as exc:
        logger.debug("get_user_calendar_timezone error: %s", exc)

    # Check database profile timezone or location state if Google returned unconfigured UTC
    try:
        import db
        saved_tz = db.get_user_timezone(chat_id)
        if saved_tz and saved_tz not in ("UTC", "Etc/UTC", "GMT", "Universal"):
            _USER_TZ_CACHE[chat_id] = {"tz": saved_tz, "exp": now_ts + 3600}
            return saved_tz
        loc = db.get_user_location_state(chat_id)
        if loc and loc.get("country", "").lower() in ("india", "in", ""):
            _USER_TZ_CACHE[chat_id] = {"tz": "Asia/Kolkata", "exp": now_ts + 3600}
            return "Asia/Kolkata"
    except Exception:
        pass

    _USER_TZ_CACHE[chat_id] = {"tz": "Asia/Kolkata", "exp": now_ts + 3600}
    return "Asia/Kolkata"

async def create_meeting(chat_id, title=None, start_iso=None, duration_minutes=30, attendees=None, **kwargs):
    meeting_title = title or kwargs.get("summary") or "Meeting"
    start_iso = start_iso or kwargs.get("start") or kwargs.get("start_time")
    duration_minutes = duration_minutes if duration_minutes is not None else kwargs.get("duration", 30)
    attendees = attendees if attendees is not None else kwargs.get("attendees", [])

    access, _ = await access_token_for_chat(chat_id)
    user_tz_str = await get_user_calendar_timezone(chat_id)
    try:
        from zoneinfo import ZoneInfo
        user_tz = ZoneInfo(user_tz_str)
    except Exception:
        from timing import IST
        user_tz = IST
        user_tz_str = "Asia/Kolkata"

    try:
        start = datetime.fromisoformat(start_iso)
    except Exception:
        from dateutil import parser as dt_parser
        start = dt_parser.parse(start_iso)

    if start.tzinfo is None:
        start = start.replace(tzinfo=user_tz)
    else:
        start = start.astimezone(user_tz)

    end = start + timedelta(minutes=int(duration_minutes))
    event = {
        'summary': meeting_title,
        'start': {'dateTime': start.isoformat(), 'timeZone': user_tz_str},
        'end': {'dateTime': end.isoformat(), 'timeZone': user_tz_str},
        'conferenceData': {'createRequest': {'requestId': __import__('secrets').token_urlsafe(12),
                                             'conferenceSolutionKey': {'type': 'hangoutsMeet'}}},
    }
    emails = attendees or []
    if emails:
        event['attendees'] = [{'email': e} for e in emails]
    try:
        result = await _request('POST', f'{GOOGLE}/calendar/v3/calendars/primary/events', access,
                                params={'conferenceDataVersion': 1, 'sendUpdates': 'all'}, json=event)
    except Exception as exc:
        # Fallback without conference data in case account doesn't support Google Meet auto-generation
        event.pop('conferenceData', None)
        result = await _request('POST', f'{GOOGLE}/calendar/v3/calendars/primary/events', access,
                                params={'sendUpdates': 'all'}, json=event)
    meet = (result.get('conferenceData') or {}).get('entryPoints') or []
    meet_url = next((x.get('uri') for x in meet if x.get('entryPointType') == 'video'), '')
    invalidate_calendar_cache(chat_id)
    try:
        from memory.store import record_action_event
        record_action_event(
            chat_id,
            action_type="create_meeting",
            summary=f"Created Google Calendar meeting '{result.get('summary') or title}'",
            details={"id": result.get('id'), "summary": result.get('summary') or title},
            source_type="calendar",
            source_id=f"cal_{result.get('id')}",
            importance=3
        )
    except Exception:
        pass
    return {
        'id': result.get('id'),
        'summary': result.get('summary', title),
        'start': result.get('start') or {'dateTime': start.isoformat()},
        'end': result.get('end') or {'dateTime': end.isoformat()},
        'htmlLink': result.get('htmlLink', ''),
        'meet_url': meet_url
    }


async def create_calendar_event(
    chat_id,
    summary="Event",
    start_time=None,
    end_time=None,
    duration_minutes=30,
    description="",
    is_video_meeting=False,
    attendees=None,
    recurrence=None,
    **kwargs
):
    """
    Creates a standard Google Calendar event.
    Only includes Google Meet video conferencing if is_video_meeting=True.
    """
    event_title = summary or kwargs.get("title") or "Event"
    start_iso = start_time or kwargs.get("start") or kwargs.get("start_iso")
    if not start_iso:
        raise ValueError("Missing start_time for calendar event")

    access, _ = await access_token_for_chat(chat_id)
    user_tz_str = await get_user_calendar_timezone(chat_id)
    try:
        from zoneinfo import ZoneInfo
        user_tz = ZoneInfo(user_tz_str)
    except Exception:
        from timing import IST
        user_tz = IST
        user_tz_str = "Asia/Kolkata"

    try:
        start = datetime.fromisoformat(start_iso)
    except Exception:
        from dateutil import parser as dt_parser
        start = dt_parser.parse(start_iso)

    if start.tzinfo is None:
        start = start.replace(tzinfo=user_tz)
    else:
        start = start.astimezone(user_tz)

    if end_time:
        try:
            end = datetime.fromisoformat(end_time)
            if end.tzinfo is None:
                end = end.replace(tzinfo=user_tz)
            else:
                end = end.astimezone(user_tz)
        except Exception:
            end = start + timedelta(minutes=int(duration_minutes or 30))
    else:
        end = start + timedelta(minutes=int(duration_minutes or 30))

    event = {
        'summary': event_title,
        'description': description or "Created via PeculiarAI",
        'start': {'dateTime': start.isoformat(), 'timeZone': user_tz_str},
        'end': {'dateTime': end.isoformat(), 'timeZone': user_tz_str},
    }

    if recurrence:
        event['recurrence'] = recurrence if isinstance(recurrence, list) else [recurrence]

    if is_video_meeting:
        event['conferenceData'] = {
            'createRequest': {
                'requestId': __import__('secrets').token_urlsafe(12),
                'conferenceSolutionKey': {'type': 'hangoutsMeet'}
            }
        }

    emails = attendees or []
    if emails:
        event['attendees'] = [{'email': e} for e in emails]

    params = {'sendUpdates': 'all'}
    if is_video_meeting:
        params['conferenceDataVersion'] = 1

    try:
        result = await _request('POST', f'{GOOGLE}/calendar/v3/calendars/primary/events', access,
                                params=params, json=event)
    except Exception as exc:
        if is_video_meeting:
            event.pop('conferenceData', None)
            params.pop('conferenceDataVersion', None)
            result = await _request('POST', f'{GOOGLE}/calendar/v3/calendars/primary/events', access,
                                    params=params, json=event)
        else:
            raise exc

    meet = (result.get('conferenceData') or {}).get('entryPoints') or []
    meet_url = next((x.get('uri') for x in meet if x.get('entryPointType') == 'video'), '')
    invalidate_calendar_cache(chat_id)

    try:
        from memory.store import record_action_event
        record_action_event(
            chat_id,
            action_type="create_calendar_event",
            summary=f"Created Google Calendar event '{result.get('summary') or event_title}'",
            details={"id": result.get('id'), "summary": result.get('summary') or event_title},
            source_type="calendar",
            source_id=f"cal_{result.get('id')}",
            importance=3
        )
    except Exception:
        pass

    return {
        'id': result.get('id'),
        'summary': result.get('summary', event_title),
        'start': result.get('start') or {'dateTime': start.isoformat()},
        'end': result.get('end') or {'dateTime': end.isoformat()},
        'htmlLink': result.get('htmlLink', ''),
        'meet_url': meet_url
    }


async def list_calendar_events(chat_id, time_min_iso=None, time_max_iso=None, query=None, max_results=20):
    import time as _pytime
    now_ts = _pytime.time()
    cache_key = f"{chat_id}_{time_min_iso}_{time_max_iso}_{query}_{max_results}"
    cached = _CALENDAR_CACHE.get(cache_key)
    if cached and (now_ts < cached["exp"]):
        return cached["events"]

    access, _ = await access_token_for_chat(chat_id)
    params = {
        'singleEvents': 'true',
        'orderBy': 'startTime',
        'maxResults': max_results,
    }
    if time_min_iso:
        params['timeMin'] = time_min_iso
    if time_max_iso:
        params['timeMax'] = time_max_iso
    if query:
        params['q'] = query

    data = await _request('GET', f'{GOOGLE}/calendar/v3/calendars/primary/events', access, params=params)
    items = data.get('items', [])
    events = []
    for it in items:
        meet = (it.get('conferenceData') or {}).get('entryPoints') or []
        meet_url = next((x.get('uri') for x in meet if x.get('entryPointType') == 'video'), '')
        raw_atts = it.get('attendees') or []
        att_emails = [
            a.get('email') if isinstance(a, dict) else str(a)
            for a in raw_atts
            if (isinstance(a, dict) and a.get('email')) or (isinstance(a, str) and a.strip())
        ]
        summary_val = it.get('summary', '')
        ev_obj = {
            'id': it.get('id'),
            'title': summary_val,
            'summary': summary_val,
            'start': it.get('start', {}),
            'end': it.get('end', {}),
            'location': it.get('location', ''),
            'attendees': att_emails,
            'meet_link': meet_url,
            'meet_url': meet_url,
            'htmlLink': it.get('htmlLink', ''),
        }
        events.append(ev_obj)
    _CALENDAR_CACHE[cache_key] = {"exp": now_ts + 90.0, "events": events}
    return events


async def get_calendar_event(chat_id, event_id):
    access, _ = await access_token_for_chat(chat_id)
    return await _request('GET', f'{GOOGLE}/calendar/v3/calendars/primary/events/{event_id}', access)


async def find_calendar_event(chat_id, title_query=None, target_date=None, target_time=None):
    """
    Search authenticated user's calendar for an event matching title and/or date.
    Returns (matched_events, is_ambiguous).
    """
    user_tz_str = await get_user_calendar_timezone(chat_id)
    try:
        from zoneinfo import ZoneInfo
        u_tz = ZoneInfo(user_tz_str)
    except Exception:
        from timing import IST
        u_tz = IST
    now = timeutil.now(u_tz)
    if target_date:
        if isinstance(target_date, str):
            target_date = d_date.fromisoformat(target_date)
        time_min = datetime.combine(target_date - timedelta(days=1), datetime.min.time()).isoformat() + "Z"
        time_max = datetime.combine(target_date + timedelta(days=2), datetime.max.time()).isoformat() + "Z"
    else:
        time_min = (now - timedelta(days=7)).isoformat() + "Z"
        time_max = (now + timedelta(days=30)).isoformat() + "Z"

    events = await list_calendar_events(chat_id, time_min_iso=time_min, time_max_iso=time_max, query=title_query)
    if not events and title_query:
        events = await list_calendar_events(chat_id, time_min_iso=time_min, time_max_iso=time_max)

    if not events:
        return [], False

    matches = []
    norm_q = (title_query or '').strip().lower()
    for ev in events:
        summary = (ev.get('summary') or '').strip().lower()
        if not norm_q or norm_q in summary or summary in norm_q:
            matches.append(ev)

    if not matches and title_query:
        q_words = set(norm_q.split())
        for ev in events:
            ev_words = set((ev.get('summary') or '').lower().split())
            if q_words & ev_words:
                matches.append(ev)

    # If target_time is specified (e.g. '17:00' or 5 PM), match events occurring around that time
    if target_time:
        time_matches = []
        target_hour = None
        target_min = 0
        if isinstance(target_time, str):
            clean_t = target_time.strip().lower()
            if "pm" in clean_t or "am" in clean_t:
                # 5 pm or 5:00 pm
                is_pm = "pm" in clean_t
                digits = re.sub(r"[^\d:]", "", clean_t).split(":")
                try:
                    h = int(digits[0])
                    if is_pm and h < 12:
                        h += 12
                    elif not is_pm and h == 12:
                        h = 0
                    target_hour = h
                    if len(digits) > 1:
                        target_min = int(digits[1][:2])
                except ValueError:
                    pass
            else:
                parts = clean_t.split(":")
                try:
                    target_hour = int(parts[0])
                    if len(parts) > 1:
                        target_min = int(parts[1][:2])
                except ValueError:
                    pass
        elif hasattr(target_time, 'hour'):
            target_hour = target_time.hour
            target_min = target_time.minute

        if target_hour is not None:
            candidate_hours = {target_hour}
            if target_hour < 12:
                candidate_hours.add(target_hour + 12)
            elif target_hour >= 12:
                candidate_hours.add(target_hour - 12)
            pool = matches if matches else events
            for ev in pool:
                start_str = ev.get('start', {}).get('dateTime') or ev.get('start', {}).get('date')
                if start_str and "T" in start_str:
                    try:
                        clean_iso = start_str.replace("Z", "+00:00")
                        ev_dt = datetime.fromisoformat(clean_iso)
                        ev_local = ev_dt.astimezone(u_tz) if ev_dt.tzinfo else ev_dt
                        if ev_local.hour in candidate_hours and abs(ev_local.minute - target_min) <= 30:
                            time_matches.append(ev)
                    except Exception:
                        pass
            if time_matches:
                matches = time_matches

    is_ambiguous = len(matches) > 1
    return matches, is_ambiguous


async def update_meeting(chat_id, event_id, new_start_iso=None, duration_minutes=None, new_title=None, attendees=None):
    """
    Update an existing Google Calendar event by ID.
    Preserves Meet links, attendees, and descriptions unless explicitly modified.
    Verifies that the event ID has updated start/end time before returning success.
    """
    access, _ = await access_token_for_chat(chat_id)
    existing = await get_calendar_event(chat_id, event_id)
    if not existing:
        raise RuntimeError(f"Event with ID '{event_id}' not found.")

    patch_body = {}
    if new_title:
        patch_body['summary'] = new_title

    if new_start_iso:
        start_dt = datetime.fromisoformat(new_start_iso)
        if duration_minutes:
            dur = int(duration_minutes)
        else:
            exist_start = existing.get('start', {}).get('dateTime')
            exist_end = existing.get('end', {}).get('dateTime')
            if exist_start and exist_end:
                dur = int((datetime.fromisoformat(exist_end) - datetime.fromisoformat(exist_start)).total_seconds() / 60)
            else:
                dur = 30
        end_dt = start_dt + timedelta(minutes=dur)
        user_tz_str = await get_user_calendar_timezone(chat_id)
        patch_body['start'] = {'dateTime': start_dt.isoformat(), 'timeZone': user_tz_str}
        patch_body['end'] = {'dateTime': end_dt.isoformat(), 'timeZone': user_tz_str}

    if attendees is not None:
        patch_body['attendees'] = [{'email': e} for e in attendees]

    # Preserve existing conferenceData (Google Meet link)
    if 'conferenceData' in existing:
        patch_body['conferenceData'] = existing['conferenceData']

    result = await _request(
        'PATCH',
        f'{GOOGLE}/calendar/v3/calendars/primary/events/{event_id}',
        access,
        params={'conferenceDataVersion': 1, 'sendUpdates': 'all'},
        json=patch_body,
    )

    if result.get('id') != event_id:
        raise RuntimeError(f"Event ID mismatch after update: expected {event_id}, got {result.get('id')}")

    meet = (result.get('conferenceData') or {}).get('entryPoints') or []
    meet_url = next((x.get('uri') for x in meet if x.get('entryPointType') == 'video'), '')
    if not meet_url:
        old_meet = (existing.get('conferenceData') or {}).get('entryPoints') or []
        meet_url = next((x.get('uri') for x in old_meet if x.get('entryPointType') == 'video'), '')

    invalidate_calendar_cache(chat_id)
    try:
        import time as _t
        from memory.store import record_action_event
        record_action_event(
            chat_id,
            action_type="update_meeting",
            summary=f"Updated Google Calendar meeting '{result.get('summary') or event_id}'",
            details={"id": event_id, "summary": result.get('summary')},
            source_type="calendar",
            source_id=f"cal_{event_id}_update_{int(_t.time())}",
            importance=3
        )
    except Exception:
        pass
    return {
        'id': result.get('id'),
        'htmlLink': result.get('htmlLink'),
        'meet_url': meet_url,
        'summary': result.get('summary'),
        'start': result.get('start'),
        'end': result.get('end'),
    }


async def delete_calendar_event(chat_id, event_id):
    """
    Delete an existing Google Calendar event by ID after user confirmation.
    """
    access, _ = await access_token_for_chat(chat_id)
    await _request('DELETE', f'{GOOGLE}/calendar/v3/calendars/primary/events/{event_id}', access)
    invalidate_calendar_cache(chat_id)
    try:
        from memory.store import record_action_event
        record_action_event(
            chat_id,
            action_type="delete_meeting",
            summary=f"Deleted Google Calendar meeting '{event_id}'",
            details={"id": event_id},
            source_type="calendar",
            source_id=f"cal_{event_id}_delete",
            importance=2
        )
    except Exception:
        pass
    return {'id': event_id, 'status': 'deleted'}


def _extract_body_from_gmail_payload(payload: dict) -> str:
    """Extract plain text or cleaned HTML body from a Gmail message payload."""
    plain_text = ""
    html_text = ""

    def walk_parts(part):
        nonlocal plain_text, html_text
        mime_type = part.get("mimeType", "")
        body = part.get("body", {})
        data = body.get("data")
        if data:
            try:
                padding = "=" * ((4 - len(data) % 4) % 4)
                decoded = base64.urlsafe_b64decode(data + padding).decode("utf-8", errors="replace")
                if mime_type == "text/plain" and not plain_text:
                    plain_text = decoded
                elif mime_type == "text/html" and not html_text:
                    html_text = decoded
            except Exception:
                pass

        for sub_part in part.get("parts", []):
            walk_parts(sub_part)

    walk_parts(payload)
    from agent.tool_output_compactor import clean_email_text
    if plain_text:
        return clean_email_text(plain_text)
    if html_text:
        return clean_email_text(html_text)
    return ""


async def fetch_user_inbox_messages(
    chat_id: int,
    max_results: int = 5,
    query: str = "is:unread",
    skip_ids_checker=None,
) -> list[dict]:
    """Fetch recent messages from the user's connected Gmail inbox."""
    if int(chat_id) in _CHAT_GMAIL_INSUFFICIENT_SCOPES:
        return []

    try:
        access, account = await access_token_for_chat(chat_id)
    except Exception as exc:
        return []

    try:
        data = await _request(
            'GET',
            f'{GOOGLE}/gmail/v1/users/me/messages',
            access,
            params={'q': query, 'maxResults': max_results}
        )
    except Exception as exc:
        err_str = str(exc).lower()
        if "insufficient" in err_str or "permission" in err_str or "403" in err_str:
            _CHAT_GMAIL_INSUFFICIENT_SCOPES.add(int(chat_id))
            print(f"[INFO] Chat {chat_id} Google account lacks Gmail read scopes. Skipping background polling until reconnected.")
        else:
            print(f"fetch_user_inbox_messages list failed for chat {chat_id}:", repr(exc))
        return []

    msg_stubs = data.get('messages', [])
    skip_ids: set[str] = set()
    if skip_ids_checker and msg_stubs:
        try:
            candidate_ids = [s.get('id') for s in msg_stubs if s.get('id')]
            if candidate_ids:
                res_skip = skip_ids_checker(candidate_ids)
                if asyncio.iscoroutine(res_skip):
                    res_skip = await res_skip
                if res_skip:
                    skip_ids = set(res_skip)
        except Exception:
            skip_ids = set()

    messages = []
    for stub in msg_stubs:
        m_id = stub.get('id')
        if not m_id or m_id in skip_ids:
            continue
        try:
            full = await _request(
                'GET',
                f'{GOOGLE}/gmail/v1/users/me/messages/{m_id}',
                access,
                params={'format': 'full'}
            )
            payload = full.get('payload', {})
            headers = {h.get('name', '').lower(): h.get('value', '') for h in payload.get('headers', [])}
            subject = headers.get('subject', '')
            sender = headers.get('from', '')
            date_str = headers.get('date', '')
            to_str = headers.get('to', '')
            snippet = full.get('snippet', '')
            body = _extract_body_from_gmail_payload(payload) or snippet

            # Check for attachments (PDFs, images, tickets, invoices)
            attachment_texts = []

            async def extract_attachments(part):
                fn = part.get('filename')
                att_id = part.get('body', {}).get('attachmentId')
                if fn and att_id:
                    try:
                        att_res = await _request(
                            'GET',
                            f'{GOOGLE}/gmail/v1/users/me/messages/{m_id}/attachments/{att_id}',
                            access
                        )
                        att_b64 = att_res.get('data', '')
                        if att_b64:
                            pad = '=' * ((4 - len(att_b64) % 4) % 4)
                            att_bytes = base64.urlsafe_b64decode(att_b64 + pad)
                            lower_fn = fn.lower()
                            if lower_fn.endswith('.pdf'):
                                from multimodal import extract_text_from_pdf
                                txt = extract_text_from_pdf(att_bytes)
                                if txt:
                                    attachment_texts.append(f"[Attached Document: {fn}]\n{txt}")
                            elif any(lower_fn.endswith(ext) for ext in ('.jpg', '.jpeg', '.png', '.webp')):
                                # Skip tiny email tracking pixels, spacers, logos, and UI icons (< 4KB or common icon names) to protect vision quotas
                                is_tiny_or_icon = len(att_bytes) < 4096 or any(k in lower_fn for k in ("icon", "logo", "pixel", "spacer", "badge", "button", "arrow", "triangle", "footer", "header", "social"))
                                if not is_tiny_or_icon:
                                    from multimodal import analyze_image_with_groq
                                    img_txt = await analyze_image_with_groq(att_bytes, caption=f"Email attachment {fn}")
                                    if img_txt:
                                        attachment_texts.append(f"[Attached Image: {fn}]\n{img_txt}")
                    except Exception as att_err:
                        print(f"Error fetching attachment {fn} in message {m_id}:", att_err)

                for sub in part.get('parts', []):
                    await extract_attachments(sub)

            await extract_attachments(payload)
            if attachment_texts:
                att_combined = "\n\n".join(attachment_texts)
                body = f"{body}\n\n{att_combined}".strip() if body else att_combined

            messages.append({
                'id': m_id,
                'thread_id': full.get('threadId'),
                'subject': subject,
                'sender': sender,
                'date': date_str,
                'to': to_str,
                'snippet': snippet,
                'body': body[:6000],
                'internal_date_ms': int(full.get('internalDate') or 0),
            })
        except Exception as exc:
            print(f"fetch_user_inbox_messages get message {m_id} failed:", repr(exc))
            continue

    return messages


