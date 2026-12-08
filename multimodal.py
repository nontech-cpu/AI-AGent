import os
import io
import base64
import httpx
from dotenv import load_dotenv
from core.cache import BoundedTTLCache
from core.resource_profile import release_memory

load_dotenv()

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
VISION_MODEL = "qwen/qwen3.8-27b"

LAST_DOWNLOADED_PHOTOS = BoundedTTLCache("multimodal.photos", maxsize=64, ttl=3600)


async def download_telegram_file(file_id: str) -> tuple[bytes, str]:
    """
    Downloads a file from Telegram by file_id.
    Persists to static/uploads/telegram/ for local attachments and tools.
    Returns (file_bytes, local_file_path).
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in environment.")

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Step 1: get file path
        r = await client.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id},
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("ok") or "result" not in data:
            raise RuntimeError(f"Failed to getFile from Telegram: {data}")

        remote_file_path = data["result"]["file_path"]

        # Step 2: download bytes
        file_resp = await client.get(
            f"https://api.telegram.org/file/bot{token}/{remote_file_path}"
        )
        file_resp.raise_for_status()
        content = file_resp.content

        # Persist downloaded file to disk for forwarding / attachments / tools
        upload_dir = os.path.abspath(os.path.join("static", "uploads", "telegram"))
        os.makedirs(upload_dir, exist_ok=True)
        raw_name = os.path.basename(remote_file_path)
        safe_name = "".join(c for c in raw_name if c.isalnum() or c in "._-") or "file.bin"
        local_saved_path = os.path.join(upload_dir, f"{file_id}_{safe_name}")
        try:
            with open(local_saved_path, "wb") as f:
                f.write(content)
        except Exception as write_err:
            print(f"[multimodal] Warning: could not persist file to disk: {write_err}")
            local_saved_path = remote_file_path

        return content, local_saved_path


async def analyze_image_with_groq(image_bytes: bytes, caption: str = "") -> str:
    """
    Sends an image (as base64) to Vision LLM (Groq with seamless Gemini fallback).
    Extracts structured details (bills, due dates, meetings, notes, etc.).
    """
    groq_key = os.getenv("GROQ_API_KEY")
    gemini_key = os.getenv("GEMINI_API_KEY")
    if not groq_key and not gemini_key:
        raise RuntimeError("Neither GROQ_API_KEY nor GEMINI_API_KEY is available in environment.")

    # Guard against images smaller than 32x32 pixels (tracking pixels, icons)
    try:
        from PIL import Image
        with Image.open(io.BytesIO(image_bytes)) as img:
            if img.width < 32 or img.height < 32:
                return f"[Image skipped: small icon/spacer {img.width}x{img.height}]"
    except Exception:
        pass

    b64_image = base64.b64encode(image_bytes).decode("utf-8")

    prompt = (
        "You are SapticAI, a highly capable multimodal personal assistant. "
        "Analyze this image carefully and extract all actionable details.\n\n"
        "Guidelines:\n"
        "- If it is a Bill / Invoice / Receipt: extract the biller/company name, total amount, due date, "
        "and account/reference number.\n"
        "- If it is a Meeting / Ticket / Event invite: extract the title, date, start time, end time, organizer, and location.\n"
        "- If it is a Document / Letter / Form: extract the main subject, key dates, names, and action items.\n"
        "- If it contains general text or an object: describe and transcribe it accurately.\n"
        "- Be factual and concise. Do NOT invent dates or amounts not clearly visible."
    )

    if caption and caption.strip():
        prompt += f"\n\nUser added caption: \"{caption.strip()}\". Give special attention to what the user requested."

    payload = {
        "model": VISION_MODEL,
        "temperature": 0.1,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{b64_image}"
                        },
                    },
                ],
            }
        ],
    }

    last_err = None
    if groq_key:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    GROQ_API_URL,
                    headers={"Authorization": f"Bearer {groq_key}"},
                    json=payload,
                )
                if resp.status_code == 200:
                    res_json = resp.json()
                    analysis = res_json["choices"][0]["message"]["content"].strip()
                    return analysis
                err_text = resp.text[:300]
                print(f"[multimodal] Groq vision failed ({resp.status_code}): {err_text}")
                last_err = err_text
        except Exception as exc:
            print("[multimodal] Groq vision exception:", exc)
            last_err = str(exc)

    # Gemini Vision Fallback
    if gemini_key:
        try:
            gemini_payload = dict(payload)
            gemini_payload["model"] = "gemini-2.5-flash"
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    headers={"Authorization": f"Bearer {gemini_key}"},
                    json=gemini_payload,
                )
                if resp.status_code == 200:
                    res_json = resp.json()
                    analysis = res_json["choices"][0]["message"]["content"].strip()
                    return analysis
                print(f"[multimodal] Gemini vision fallback failed ({resp.status_code}): {resp.text[:300]}")
        except Exception as exc:
            print("[multimodal] Gemini vision fallback exception:", exc)

    raise RuntimeError(f"Vision analysis failed: {last_err or 'All vision providers exhausted'}")


def extract_text_from_pdf(pdf_bytes: bytes, max_pages: int = 10, max_chars: int = 24000) -> str:
    """
    Extracts text from PDF bytes in streaming page chunks using pypdf.
    Enforces page and ~6,000-token character bounds and reclaims temporary heap memory.
    """
    try:
        import pypdf
        with io.BytesIO(pdf_bytes) as stream:
            reader = pypdf.PdfReader(stream)
            num_pages = len(reader.pages)
            pages_to_read = min(num_pages, max_pages)

            extracted = []
            total_chars = 0
            truncated_by_chars = False
            for i in range(pages_to_read):
                text = reader.pages[i].extract_text()
                if text and text.strip():
                    chunk = f"--- Page {i+1} ---\n{text.strip()}"
                    if total_chars + len(chunk) > max_chars:
                        remain = max(0, max_chars - total_chars)
                        if remain > 120:
                            extracted.append(chunk[:remain] + "\n...[truncated]")
                        truncated_by_chars = True
                        break
                    extracted.append(chunk)
                    total_chars += len(chunk)

            if not extracted:
                return ""

            result = "\n\n".join(extracted)
            if truncated_by_chars:
                result += "\n\n[Note: Extracted PDF text capped at ~6,000 tokens for speed & memory safety.]"
            elif num_pages > max_pages:
                result += f"\n\n[Note: Document has {num_pages} pages; first {max_pages} pages extracted.]"
            return result
    except Exception as exc:
        print("[multimodal] PDF extraction error:", repr(exc))
        return ""
    finally:
        release_memory()


async def process_telegram_photo(file_id: str, caption: str = "") -> str:
    """
    Full pipeline for Telegram photo:
    Download -> Vision LLM -> Actionable text summary
    """
    img_bytes, local_path = await download_telegram_file(file_id)
    if local_path and os.path.exists(local_path):
        LAST_DOWNLOADED_PHOTOS[file_id] = local_path
    return await analyze_image_with_groq(img_bytes, caption)


async def process_telegram_document(
    file_id: str,
    file_name: str,
    mime_type: str,
    caption: str = "",
) -> dict:
    """
    Full pipeline for Telegram document (PDF, text, image, etc.):
    Download -> In-memory parse -> Actionable summary
    """
    file_bytes, local_path = await download_telegram_file(file_id)
    if not (isinstance(local_path, str) and os.path.exists(local_path)):
        upload_dir = os.path.abspath(os.path.join("static", "uploads", "telegram"))
        os.makedirs(upload_dir, exist_ok=True)
        safe_fname = "".join(c for c in (file_name or "doc.bin") if c.isalnum() or c in "._-") or "doc.bin"
        persisted_path = os.path.join(upload_dir, f"{file_id}_{safe_fname}")
        try:
            with open(persisted_path, "wb") as pf:
                pf.write(file_bytes)
            local_path = persisted_path
        except Exception as w_err:
            print("[multimodal] Could not persist document locally:", repr(w_err))

    lower_name = (file_name or "").lower()
    lower_mime = (mime_type or "").lower()

    # Case 1: PDF Document
    if "pdf" in lower_mime or lower_name.endswith(".pdf"):
        text = extract_text_from_pdf(file_bytes)
        del file_bytes
        release_memory()
        if not text:
            return {
                "file_name": file_name,
                "text": "",
                "file_path": local_path,
                "is_empty": True,
                "error": f"I received '{file_name}', but it seems to contain scanned images without selectable text."
            }
        return {
            "file_name": file_name,
            "text": text,
            "file_path": local_path,
            "is_empty": False,
            "error": None
        }

    # Case 2: Image sent as Document
    if lower_mime.startswith("image/") or any(
        lower_name.endswith(ext) for ext in [".jpg", ".jpeg", ".png", ".webp"]
    ):
        analysis = await analyze_image_with_groq(file_bytes, caption)
        del file_bytes
        release_memory()
        return {
            "file_name": file_name,
            "text": analysis,
            "file_path": local_path,
            "is_image": True,
            "is_empty": False,
            "error": None
        }

    # Case 3: Text / Code / CSV / JSON
    if (
        lower_mime.startswith("text/")
        or any(
            lower_name.endswith(ext)
            for ext in [".txt", ".csv", ".json", ".md", ".log", ".py", ".js"]
        )
    ):
        try:
            content = file_bytes.decode("utf-8")
        except UnicodeDecodeError:
            content = file_bytes.decode("latin-1", errors="replace")
        finally:
            del file_bytes
            release_memory()

        if len(content) > 12000:
            content = content[:12000] + "\n...[truncated]"

        return {
            "file_name": file_name,
            "text": content,
            "file_path": local_path,
            "is_empty": False,
            "error": None
        }

    # Fallback for unsupported formats
    return {
        "file_name": file_name,
        "text": "",
        "file_path": local_path,
        "is_empty": True,
        "error": f"Received file '{file_name}' ({mime_type or 'unknown format'}). I can read PDFs, text documents, and images."
    }


async def summarize_document_content(file_name: str, text: str, user_caption: str = "", user_lang: str = "en") -> str:
    """
    Produces a structured, executive summary of the document or answers the user caption.
    """
    groq_key = os.getenv("GROQ_API_KEY")
    model = os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b"
    if not groq_key:
        return f"📄 Received '{file_name}' ({len(text)} characters)."

    system = (
        "You are SapticAI, a highly intelligent personal assistant on Telegram. "
        "The user uploaded a document or report. "
        "Summarize this document clearly and usefully: "
        "- Give a crisp 1-line overview of the topic. "
        "- List 3-6 critical Key Takeaways / Important Points. "
        "- Highlight any important dates, deadlines, numbers, or action items clearly. "
        "- End with a friendly note letting the user know they can ask specific questions about this document. "
        "Write in natural, friendly language (Hindi/Hinglish if user prefers Hindi, else clear English). "
        "Format cleanly with bullet points and emojis. Return JSON: {\"summary\": \"...\"}"
    )

    user_prompt = f"Document Name: {file_name}\n\nDocument Content:\n{text[:18000]}"
    if user_caption:
        user_prompt += f"\n\nUser Request: {user_caption}"

    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                GROQ_API_URL,
                headers={"Authorization": f"Bearer {groq_key}"},
                json=payload,
            )
        if resp.status_code == 200:
            val = resp.json()["choices"][0]["message"]["content"]
            import json
            parsed = json.loads(val)
            summary = parsed.get("summary") or parsed.get("reply")
            if summary:
                return summary.strip()
    except Exception as exc:
        print("[multimodal] summarize_document_content error:", repr(exc))

    return f"📄 **{file_name}** received.\n\n{text[:600]}...\n\n(Aap is document ke baare me koi bhi sawal pooch sakte hain!)"


async def answer_document_query(file_name: str, text: str, user_query: str, chat_history: list = None, user_lang: str = "en") -> str:
    """
    Answers user questions directly from the document content using Groq LLM.
    """
    groq_key = os.getenv("GROQ_API_KEY")
    model = os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b"
    if not groq_key:
        return "I have the document, but the AI reasoning service is temporarily unavailable."

    system = (
        "You are SapticAI, an expert personal assistant on Telegram. "
        f"The user is asking a question about a document they previously sent: '{file_name}'. "
        "Read the document content below carefully and answer the user's question accurately, "
        "thoroughly, and directly. "
        "Respond in the EXACT same language and dialect as the user's question (Hindi, Hinglish, English, etc.). "
        "Do NOT invent details not supported by the document. "
        "Format with clear bullet points and emojis where helpful. "
        "Return JSON only: {\"answer\": \"...\"}"
    )

    messages = [{"role": "system", "content": system}]
    if chat_history:
        for turn in chat_history[-4:]:
            messages.append({"role": turn.get("role", "user"), "content": turn.get("text", "")})

    user_content = f"Document: '{file_name}'\nContent excerpt:\n{text[:18000]}\n\nUser Question: {user_query}"
    messages.append({"role": "user", "content": user_content})

    payload = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                GROQ_API_URL,
                headers={"Authorization": f"Bearer {groq_key}"},
                json=payload,
            )
        if resp.status_code == 200:
            val = resp.json()["choices"][0]["message"]["content"]
            import json
            parsed = json.loads(val)
            answer = parsed.get("answer") or parsed.get("reply")
            if answer:
                return answer.strip()
    except Exception as exc:
        print("[multimodal] answer_document_query error:", repr(exc))

    return "Maine document check kiya, lekin aapke sawal ka jawab nikaalne me dikkat aayi. Kripya apna sawal thoda aur detail me poochiye."
