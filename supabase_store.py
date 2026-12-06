"""
supabase_store.py — the bridge between the WhatsApp bot (app.py) and the clinic dashboard.

Both use the SAME Supabase tables (see the dashboard repo: supabase/001_schema.sql):
  clinics, clinic_users, conversations, messages, booking_requests, storage bucket 'voice-notes'

Rules:
  * Uses the Supabase SECRET key (sb_secret_...), sent ONLY in the `apikey` header
    (new Supabase keys are not JWTs, so they must not go in `Authorization`).
  * Fails quietly: if Supabase is down or not configured, every function returns None/False
    and the bot keeps answering patients as before.
"""

import os
import time
from datetime import datetime, timezone

import requests

SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_SERVICE_KEY") or ""

REST = f"{SUPABASE_URL}/rest/v1"
STORAGE = f"{SUPABASE_URL}/storage/v1"
VOICE_BUCKET = "voice-notes"
TIMEOUT = 8


def enabled():
    return bool(SUPABASE_URL and SUPABASE_KEY)


def _headers(extra=None):
    h = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _rows(r):
    try:
        data = r.json()
    except Exception:
        return []
    if r.status_code >= 400:
        print(f"[supabase] {r.request.method} {r.url.split('?')[0]} -> {r.status_code}: {str(data)[:300]}")
        return []
    return data if isinstance(data, list) else [data]


# ---------------------------------------------------------------------------
# Clinics (multi-tenant): Meta phone_number_id -> clinic row. Cached for 5 minutes.
# ---------------------------------------------------------------------------
_clinic_cache = {}  # phone_number_id -> (fetched_at, clinic)
CLINIC_CACHE_SECONDS = 300


def get_clinic(phone_number_id):
    if not enabled() or not phone_number_id:
        return None
    cached = _clinic_cache.get(phone_number_id)
    if cached and time.time() - cached[0] < CLINIC_CACHE_SECONDS:
        return cached[1]
    try:
        r = requests.get(f"{REST}/clinics", headers=_headers(), timeout=TIMEOUT,
                         params={"phone_number_id": f"eq.{phone_number_id}", "select": "*", "limit": "1"})
        rows = _rows(r)
        clinic = rows[0] if rows else None
        _clinic_cache[phone_number_id] = (time.time(), clinic)
        if not clinic:
            print(f"[supabase] no clinic row for phone_number_id {phone_number_id}")
        return clinic
    except Exception as e:
        print(f"[supabase] get_clinic error: {e}")
        return cached[1] if cached else None


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------
def _find_open_conversation(clinic_id, patient_wa_number):
    r = requests.get(f"{REST}/conversations", headers=_headers(), timeout=TIMEOUT, params={
        "clinic_id": f"eq.{clinic_id}",
        "patient_wa_number": f"eq.{patient_wa_number}",
        "status": "neq.closed",
        "select": "*",
        "limit": "1",
    })
    rows = _rows(r)
    return rows[0] if rows else None


def get_or_create_conversation(clinic_id, patient_wa_number):
    """The patient's open conversation (status bot/human). Creates one if there is none."""
    if not enabled() or not clinic_id:
        return None
    try:
        conv = _find_open_conversation(clinic_id, patient_wa_number)
        if conv:
            return conv
        r = requests.post(f"{REST}/conversations", headers=_headers({"Prefer": "return=representation"}),
                          timeout=TIMEOUT,
                          json={"clinic_id": clinic_id, "patient_wa_number": patient_wa_number, "status": "bot"})
        rows = _rows(r)
        if rows:
            return rows[0]
        # Another request created it at the same moment (unique index) -> read it again
        return _find_open_conversation(clinic_id, patient_wa_number)
    except Exception as e:
        print(f"[supabase] get_or_create_conversation error: {e}")
        return None


def get_conversation(conversation_id):
    if not enabled() or not conversation_id:
        return None
    try:
        r = requests.get(f"{REST}/conversations", headers=_headers(), timeout=TIMEOUT,
                         params={"id": f"eq.{conversation_id}", "select": "*", "limit": "1"})
        rows = _rows(r)
        return rows[0] if rows else None
    except Exception as e:
        print(f"[supabase] get_conversation error: {e}")
        return None


def update_conversation(conversation_id, **fields):
    if not enabled() or not conversation_id or not fields:
        return
    try:
        _rows(requests.patch(f"{REST}/conversations", headers=_headers(), timeout=TIMEOUT,
                             params={"id": f"eq.{conversation_id}"}, json=fields))
    except Exception as e:
        print(f"[supabase] update_conversation error: {e}")


def last_staff_message_at(conversation_id):
    """Timestamp (datetime) of the latest staff message, or None."""
    if not enabled() or not conversation_id:
        return None
    try:
        r = requests.get(f"{REST}/messages", headers=_headers(), timeout=TIMEOUT, params={
            "conversation_id": f"eq.{conversation_id}", "sender": "eq.staff",
            "select": "created_at", "order": "created_at.desc", "limit": "1",
        })
        rows = _rows(r)
        return parse_ts(rows[0]["created_at"]) if rows else None
    except Exception as e:
        print(f"[supabase] last_staff_message_at error: {e}")
        return None


def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def log_message(clinic_id, conversation_id, direction, sender, body, msg_type="text",
                wa_message_id=None, media_path=None, send_status="sent", error=None):
    """Save one message. The database updates the conversation's times by itself (trigger).
    A repeated wa_message_id is ignored, so Meta's webhook retries never create duplicates."""
    if not enabled() or not conversation_id:
        return
    row = {
        "clinic_id": clinic_id, "conversation_id": conversation_id,
        "direction": direction, "sender": sender, "type": msg_type,
        "body": body or "", "send_status": send_status,
    }
    if wa_message_id:
        row["wa_message_id"] = wa_message_id
    if media_path:
        row["media_path"] = media_path
    if error:
        row["error"] = str(error)[:500]
    try:
        _rows(requests.post(
            f"{REST}/messages", timeout=TIMEOUT, json=row,
            params={"on_conflict": "wa_message_id"},
            headers=_headers({"Prefer": "resolution=ignore-duplicates,return=minimal"}),
        ))
    except Exception as e:
        print(f"[supabase] log_message error: {e}")


def recent_history(conversation_id, limit=12):
    """Last messages as LLM history. Staff messages are included so the AI knows what staff said
    before the chat was handed back."""
    if not enabled() or not conversation_id:
        return None
    try:
        r = requests.get(f"{REST}/messages", headers=_headers(), timeout=TIMEOUT, params={
            "conversation_id": f"eq.{conversation_id}", "sender": "in.(patient,bot,staff)",
            "select": "sender,body,type", "order": "created_at.desc", "limit": str(limit),
        })
        rows = list(reversed(_rows(r)))
        history = []
        for m in rows:
            body = (m.get("body") or "").strip()
            if not body:
                continue
            if m["sender"] == "patient":
                history.append({"role": "user", "content": f"[Voice note] {body}" if m.get("type") == "voice" else body})
            elif m["sender"] == "staff":
                history.append({"role": "assistant", "content": f"[Clinic staff replied personally] {body}"})
            else:
                history.append({"role": "assistant", "content": body})
        return history
    except Exception as e:
        print(f"[supabase] recent_history error: {e}")
        return None


# ---------------------------------------------------------------------------
# Booking requests
# ---------------------------------------------------------------------------
def create_booking_request(clinic_id, conversation_id, patient_wa_number, patient_name=None,
                           patient_phone=None, treatment=None, preferred_time=None, notes=None):
    if not enabled() or not clinic_id:
        return
    try:
        _rows(requests.post(f"{REST}/booking_requests", headers=_headers({"Prefer": "return=minimal"}),
                            timeout=TIMEOUT, json={
                                "clinic_id": clinic_id, "conversation_id": conversation_id,
                                "patient_wa_number": patient_wa_number, "patient_name": patient_name,
                                "patient_phone": patient_phone, "treatment": treatment,
                                "preferred_time": preferred_time, "notes": notes,
                            }))
    except Exception as e:
        print(f"[supabase] create_booking_request error: {e}")


# ---------------------------------------------------------------------------
# Patient media (voice notes, photos) -> private storage bucket, saved as <clinic_id>/<file>
# (the bucket is called 'voice-notes' but holds photos too; staff only see their own clinic's files)
# ---------------------------------------------------------------------------
MEDIA_EXT = {
    "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "m4a", "audio/amr": "amr",
    "audio/wav": "wav", "audio/webm": "webm", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
    "image/heic": "heic",
}


def upload_media(clinic_id, wa_message_id, data, mime_type):
    """Upload a patient's voice note or photo so staff can open it in the dashboard.
    Returns the storage path or None."""
    if not enabled() or not clinic_id or not data:
        return None
    ext = MEDIA_EXT.get(mime_type, "bin")
    safe_id = "".join(ch for ch in (wa_message_id or str(int(time.time() * 1000))) if ch.isalnum() or ch in "-_")
    path = f"{clinic_id}/{safe_id}.{ext}"
    try:
        r = requests.post(f"{STORAGE}/object/{VOICE_BUCKET}/{path}", timeout=30, data=data,
                          headers={"apikey": SUPABASE_KEY, "Content-Type": mime_type, "x-upsert": "true"})
        if r.status_code >= 400:
            print(f"[supabase] media upload -> {r.status_code}: {r.text[:300]}")
            return None
        return path
    except Exception as e:
        print(f"[supabase] upload_media error: {e}")
        return None


def upload_voice_note(clinic_id, wa_message_id, audio_bytes, mime_type="audio/ogg"):
    return upload_media(clinic_id, wa_message_id, audio_bytes, mime_type)
