"""
Bounded, magic-byte-verified upload handling & private storage (`security/upload_guard.py`).
Prevents RAM exhaustion via Content-Length + streaming caps (HTTP 413),
rejects spoofed MIME types via magic bytes (HTTP 415), and isolates files outside /static.
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Iterable, Tuple

from fastapi import HTTPException, UploadFile

MAX_DOCUMENT_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMAGE_BYTES = 10 * 1024 * 1024     # 10 MB
MAX_VOICE_BYTES = 10 * 1024 * 1024     # 10 MB
_CHUNK_SIZE = 64 * 1024

PRIVATE_UPLOAD_DIR = Path(os.getenv("PRIVATE_UPLOAD_DIR", "private_uploads")).resolve()

_MIME_BY_TYPE = {
    "pdf": ("application/pdf", ".pdf"),
    "png": ("image/png", ".png"),
    "jpeg": ("image/jpeg", ".jpg"),
    "webp": ("image/webp", ".webp"),
    "ogg": ("audio/ogg", ".ogg"),
    "mp3": ("audio/mpeg", ".mp3"),
    "wav": ("audio/wav", ".wav"),
    "m4a": ("audio/mp4", ".m4a"),
    "flac": ("audio/flac", ".flac"),
    "txt": ("text/plain", ".txt"),
}

_DISALLOWED_BINARY_PREFIXES = (
    b"MZ",              # Windows PE/EXE
    b"\x7fELF",         # Linux ELF
    b"\xca\xfe\xba\xbe", # Mach-O / Java class
    b"PK\x03\x04",      # ZIP / OOXML not explicitly enabled for raw chat uploads
    b"<!DOCTYPE html",
    b"<html",
    b"<svg",
    b"<script",
)


def detect_magic_type(header: bytes, declared_filename: str = "") -> Tuple[str, str, str]:
    """
    Identifies true content type from file magic bytes (returns kind, mime, safe_ext).
    Raises HTTPException(415) for spoofed or disallowed executable/script content.
    """
    if not header:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    stripped = header.lstrip()
    low_head = stripped[:64].lower()
    for bad in _DISALLOWED_BINARY_PREFIXES:
        if low_head.startswith(bad.lower()) or header.startswith(bad):
            raise HTTPException(status_code=415, detail="Unsupported or unsafe file signature rejected.")

    if header.startswith(b"%PDF-"):
        mime, ext = _MIME_BY_TYPE["pdf"]
        return "pdf", mime, ext
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, ext = _MIME_BY_TYPE["png"]
        return "image", mime, ext
    if header.startswith(b"\xff\xd8\xff"):
        mime, ext = _MIME_BY_TYPE["jpeg"]
        return "image", mime, ext
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        mime, ext = _MIME_BY_TYPE["webp"]
        return "image", mime, ext
    if header.startswith(b"OggS"):
        mime, ext = _MIME_BY_TYPE["ogg"]
        return "audio", mime, ext
    if header.startswith(b"ID3") or header[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        mime, ext = _MIME_BY_TYPE["mp3"]
        return "audio", mime, ext
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        mime, ext = _MIME_BY_TYPE["wav"]
        return "audio", mime, ext
    if len(header) >= 12 and header[4:8] == b"ftyp":
        mime, ext = _MIME_BY_TYPE["m4a"]
        return "audio", mime, ext
    if header.startswith(b"fLaC"):
        mime, ext = _MIME_BY_TYPE["flac"]
        return "audio", mime, ext

    # Allow clean UTF-8 text documents only if filename looks textual and contains no NUL bytes
    ext_lower = Path(declared_filename or "").suffix.lower()
    if ext_lower in (".txt", ".md", ".csv", ".json") and b"\x00" not in header:
        try:
            header.decode("utf-8")
            return "text", "text/plain", ext_lower if ext_lower in (".txt", ".md", ".csv") else ".txt"
        except UnicodeDecodeError:
            pass

    raise HTTPException(status_code=415, detail="File signature does not match an allowed media/document type.")


async def read_bounded_upload(
    upload: UploadFile,
    *,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    allowed_kinds: Iterable[str] = ("pdf", "text"),
) -> Tuple[bytes, str, str, str]:
    """
    Streams an UploadFile with strict pre-RAM byte caps and magic-byte verification.
    Returns `(content_bytes, detected_kind, mime_type, safe_extension)`.
    """
    # Check declared Content-Length header if available (fast fail before allocation)
    size_attr = getattr(upload, "size", None)
    if isinstance(size_attr, int) and size_attr > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Uploaded file exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB).",
        )

    chunks = []
    total = 0
    while True:
        chunk = await upload.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB).",
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    kind, mime, safe_ext = detect_magic_type(raw_bytes[:4096], getattr(upload, "filename", "") or "")
    if kind not in set(allowed_kinds):
        raise HTTPException(status_code=415, detail=f"Unsupported upload type '{kind}' for this endpoint.")
    return raw_bytes, kind, mime, safe_ext


def validate_magic_bytes_for_bytes(
    data: bytes,
    *,
    max_bytes: int,
    allowed_kinds: Iterable[str],
    declared_filename: str = "",
) -> Tuple[str, str, str]:
    """Validates already-fetched raw bytes (e.g. Telegram media downloads)."""
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Media file exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB).",
        )
    kind, mime, safe_ext = detect_magic_type(data[:4096], declared_filename=declared_filename)
    if kind not in set(allowed_kinds):
        raise HTTPException(status_code=415, detail=f"Unsupported media signature '{kind}'.")
    return kind, mime, safe_ext


def allocate_private_upload_path(user_id: int | str, safe_ext: str) -> Path:
    """Builds a confined UUID4 path under PRIVATE_UPLOAD_DIR/user_<id>/."""
    clean_uid = re.sub(r"[^0-9A-Za-z_-]", "_", str(user_id or "anon"))
    clean_ext = re.sub(r"[^.0-9A-Za-z]", "", safe_ext or ".bin")
    if not clean_ext.startswith("."):
        clean_ext = f".{clean_ext}"
    user_dir = (PRIVATE_UPLOAD_DIR / f"user_{clean_uid}").resolve()
    if PRIVATE_UPLOAD_DIR not in user_dir.parents and user_dir != PRIVATE_UPLOAD_DIR:
        raise ValueError("Invalid upload storage target.")
    user_dir.mkdir(parents=True, exist_ok=True)
    return (user_dir / f"{uuid.uuid4().hex}{clean_ext}").resolve()


def safe_content_disposition(filename: str, inline: bool = False) -> str:
    """Generates a safe RFC 6266 Content-Disposition header stripped of CRLF/quotes/paths."""
    base = os.path.basename(filename or "download.bin")
    sanitized = re.sub(r'[\r\n"\\/;]+', "_", base).strip() or "download.bin"
    sanitized = re.sub(r"[^\w.\-() ]", "_", sanitized)[:120]
    disp = "inline" if inline else "attachment"
    return f'{disp}; filename="{sanitized}"'
