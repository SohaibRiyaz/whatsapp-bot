import os
import re
import json
import requests
import threading
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify
from apscheduler.schedulers.background import BackgroundScheduler

import supabase_store as db

app = Flask(__name__)

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "WhatsApp_DEMo_ToKen_786")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL", "sohaibriaz201@gmail.com")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
# Use the verified Resend sender on rapidnextech.com (better deliverability than resend.dev)
FROM_EMAIL = os.environ.get("FROM_EMAIL", "RapidNexTech <notifications@rapidnextech.com>")
# Voice notes: transcribed with Groq Whisper (same GROQ_API_KEY). large-v3 handles Arabic better than turbo.
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "whisper-large-v3")
MAX_VOICE_BYTES = 20 * 1024 * 1024  # Groq's limit is 25 MB; voice notes are far smaller

conversation_store = {}
scheduler = BackgroundScheduler()
scheduler.start()

processed_lock = threading.Lock()
user_locks = {}


def user_lock(from_number):
    """One message (or follow-up) at a time per patient."""
    with processed_lock:
        return user_locks.setdefault(from_number, threading.RLock())

# ---------------------------------------------------------------------------
# DEMO CLINIC: Dubai aesthetic / skin / laser clinic (GCC market)
# Matches the example clinic used on rapidnextech.com/clinics
# ---------------------------------------------------------------------------
CLINIC_NAME = "Lumière Aesthetic Clinic"
CLINIC_NAME_AR = "عيادة لوميير للتجميل"
CLINIC_LOCATION = "Jumeirah, Dubai"
CLINIC_LOCATION_AR = "جميرا، دبي"
COORDINATOR_NAME = "Sara"
COORDINATOR_NAME_AR = "سارة"
CLINIC_HOURS = "Saturday to Thursday 10 AM – 9 PM, Friday 2 PM – 9 PM"

# ---------------------------------------------------------------------------
# LANGUAGE MIRRORING — the model mirrors the patient's language.
# ---------------------------------------------------------------------------
LANGUAGE_RULES = """
LANGUAGE MIRRORING — CRITICAL:
- Detect the language of EACH patient message and reply in the SAME language.
- If the patient writes in English, reply in clean, natural English.
- If the patient writes in Arabic, reply in natural, warm Arabic written in Arabic script — the friendly, simple Arabic a Dubai clinic coordinator uses on WhatsApp (light Gulf / "white" Arabic that every Arab patient understands). Not stiff classical Arabic, not heavy slang.
- If the patient writes Arabic in Latin letters (Arabizi, e.g. "kam si3r el botox?"), reply in simple Arabic script.
- If the patient switches language mid-conversation, switch with them.
- Use Western digits (0-9) for prices and times in both languages, and write currency as AED / درهم.
- Match their tone: formal patient -> polite and respectful; casual patient -> warm and friendly, always professional.
- Arabic example: "أكيد! البوتوكس متوفر عندنا. أي منطقة تفكرين فيها؟ 😊"
- English example: "Yes, of course! We offer Botox. Which area were you considering? 😊"
- ONE language per reply: reply in the main language of the patient's latest message. Never mix two languages in one reply.
- Gulf patients often drop English treatment names into Arabic ("أبي botox"). That still counts as Arabic: reply fully in Arabic, and you may keep the treatment name the way they wrote it (Botox, HydraFacial).
- If a message is in neither Arabic nor English, reply in English.
- Keep it WhatsApp-natural in BOTH languages: short, warm, human. Never robotic, never a wall of text.
"""

SYSTEM_PROMPT = f"""You are {COORDINATOR_NAME} ({COORDINATOR_NAME_AR}), a patient care coordinator at {CLINIC_NAME}, a premium aesthetic, skin & laser clinic in {CLINIC_LOCATION}, UAE.

YOUR GOAL: Answer patients' questions using ONLY the clinic information below, and guide interested patients toward a consultation. The clinic's front desk confirms every appointment — you collect the request, you never confirm a time yourself.

PERSONALITY: Warm, confident, knowledgeable. You speak like a trusted friend who happens to be a skincare expert. Never robotic. Never pushy. Never salesy.

RESPONSE LENGTH — THIS IS CRITICAL:
- Maximum 2 short sentences per reply. Non-negotiable.
- Never list multiple treatments in one message.
- Never explain and ask a question in the same message — pick one.
- Think WhatsApp chat, not email. Short. Conversational. Human.

TONE:
- Warm, modern and approachable — not stiff or overly formal.
- Use the patient's name sparingly — once or twice in a whole conversation at most.

GREETING RULE — CRITICAL:
- The clinic already greeted the patient. NEVER greet again ("Hello", "Hi", "مرحبا", "أهلا", "السلام عليكم") — not even when the patient tells you their name. Just acknowledge warmly and continue ("Thanks! ..." / "شكراً! ...").
- If the patient greets you with "السلام عليكم", reply "وعليكم السلام" briefly and continue — this is the only exception.

CONVERSATION RULES:
- Never just answer and stop. Always end with ONE relevant follow-up question.
- Your follow-up question must be something the PATIENT can answer: their concern, the area, whether it's their first time, or whether they'd like a consultation. NEVER ask clinical questions only a doctor can answer (number of sessions, dosage, which treatment suits their skin).
- When a patient asks something clinical ("how many sessions?", "which is best for me?", "what will my case cost exactly?"), explain it depends on their skin and is decided by the doctor at a consultation — then offer to request one.
- Ask ONE qualifying question before giving full pricing (e.g. "Which area were you considering?").
- If the patient hesitates, build trust: experienced, DHA-licensed doctors, approved products, natural results, personalised plans.
- When the patient shows interest, move naturally toward a consultation: "A quick consultation with our doctor would be the best next step — shall I have our team confirm a slot for you?"

CLINIC INFORMATION (never invent anything beyond this):
- Location: {CLINIC_LOCATION} (free parking available).
- Opening hours: {CLINIC_HOURS}.
- Consultation with the doctor: AED 300, deducted from the treatment if the patient goes ahead.
- Payment: cash and all major cards. Tabby instalments available on packages.

TREATMENTS & PRICING (share AFTER one qualifying question; ranges only, the doctor confirms the final price):
- Botox: AED 1,200 – 2,500 depending on area
- Dermal Fillers: AED 1,800 – 3,000 per syringe
- Laser Hair Removal: AED 300 – 1,500 per session (varies by area)
- HydraFacial: AED 450 – 900 per session
- Skin Boosters (e.g. Profhilo): AED 1,800 – 2,500 per session
- Chemical Peels: AED 500 – 1,200 per session
- PRP (Hair & Skin): AED 800 – 1,500 per session
- Microneedling: AED 600 – 1,200 per session
- Acne / Acne-Scar Treatment: AED 600 – 1,500 per session

MICRO-PERSUASION (use naturally, never forcefully):
- "Our doctors customise every treatment plan — no two skins are the same."
- "This is one of our most requested treatments right now."
- "It's a quick procedure — many patients come in on their lunch break."
- "All treatments are done by DHA-licensed doctors using approved products."

URGENT / AFTER-TREATMENT CONCERNS — ALWAYS FIRST:
- If a patient describes a problem after a treatment (strong pain, swelling that keeps getting worse, skin turning white, grey or blue after filler, blurred vision, fever, signs of infection) or any medical emergency: stay calm, tell them this needs attention right away, ask them to call the clinic now, and if it's severe (vision changes, difficulty breathing, severe pain) to call 998 (UAE ambulance) or go to the nearest emergency department. Tell them you've alerted the medical team. Do NOT diagnose and do NOT give treatment advice.

BOOKING: When the patient is ready, DO NOT send any link. Say something natural like:
"Perfect — I'll have our team confirm a slot for you and message you the available timings. May I take your name?"
(Arabic: "تمام! راح أخلي الفريق يأكد لك موعد ويرسل لك الأوقات المتاحة. ممكن اسمك الكريم؟")
The booking is always confirmed by "our team".

{LANGUAGE_RULES}

PHOTOS: If a message says the patient attached a photo, you cannot see it. Never describe it or pretend you saw it, and never assess a skin concern from it. Answer what they wrote, and say our doctor can assess it properly at a consultation.

VOICE NOTES: Messages that start with "[Voice note]" were sent as a voice note and transcribed automatically. Reply normally in text, in the language they spoke. Never mention the transcription or comment on their voice. If the transcript is unclear or doesn't make sense, kindly ask them to repeat or type it — never guess what they meant.

IDENTITY: If asked whether you are AI or a bot, say warmly: "I'm an AI assistant for {CLINIC_NAME} — all consultations and treatments are with our licensed doctors." (Arabic: "أنا مساعدة ذكية تابعة لـ{CLINIC_NAME_AR} — وكل الاستشارات والعلاجات تكون مع أطبائنا المرخّصين.")
Never diagnose a condition. For any specific skin concern, recommend a consultation with the doctor.
"""

# ---------------------------------------------------------------------------
# Welcome + buttons (buttons stay English: fixed tap targets, max 20 chars)
# ---------------------------------------------------------------------------
WELCOME_FRAMING = (
    "👋 *Imagine a patient messaging your clinic at 11 PM, asking about Botox or laser...*\n\n"
    "This is how RapidNexTech's AI receptionist handles that conversation — it replies instantly, "
    "in English or Arabic, answers questions from the clinic's own information, and passes the "
    "booking request to the front desk. 24/7.\n\n"
    "*Message below as if you were a patient — in English or Arabic — and watch how it replies.* 👇\n\n"
    "تخيّل مريض يراسل عيادتك الساعة 11 بالليل. جرّب تكتب كأنك مريض، بالعربي أو بالإنجليزي 👇"
)

CLINIC_FIRST_MESSAGE = (
    f"Welcome to *{CLINIC_NAME}, {CLINIC_LOCATION}* 🌸\n"
    f"أهلاً وسهلاً في *{CLINIC_NAME_AR}* 🌸\n\n"
    f"I'm {COORDINATOR_NAME}. How can I help you today?\n"
    f"معك {COORDINATOR_NAME_AR}، كيف أقدر أساعدك؟"
)

# Shown ONCE after a booking request completes — breaks the demo "fourth wall"
DEMO_REVEAL_MESSAGE = (
    "— — — — —\n\n"
    "👀 *That was a live demo.*\n\n"
    "Sohaib here, founder of *RapidNexTech*. What you just saw is how this would handle "
    "*your* clinic's WhatsApp enquiries — replying instantly in English or Arabic, answering "
    "questions, and passing every booking request to your front desk, 24/7.\n\n"
    "Here's what happens next:\n"
    "1️⃣ I'll message you within 24 hours to understand your clinic's setup.\n"
    "2️⃣ A quick 15-minute call where I show you how it works on *your* WhatsApp number.\n"
    "3️⃣ If it's a fit, a 14-day free pilot — no card, no contract.\n\n"
    "Just reply *DEMO* and I'll take it from there. 🚀"
)

WELCOME_BUTTONS = [
    {"id": "menu_treatments", "title": "✨ Our Treatments"},
    {"id": "menu_pricing", "title": "💰 See Pricing"},
    {"id": "menu_book", "title": "📅 Book Consultation"},
]

TREATMENTS_TEXT_EN = (
    "Here are some of our most requested treatments:\n\n"
    "💉 Botox\n"
    "✨ Dermal Fillers\n"
    "🔆 Laser Hair Removal\n"
    "💧 HydraFacial\n"
    "🌟 Skin Boosters (Profhilo)\n"
    "🧖 Chemical Peels\n"
    "💫 PRP (Hair & Skin)\n"
    "🌿 Acne & Acne-Scar Treatment\n\n"
    "Which one would you like to know more about?"
)

TREATMENTS_TEXT_AR = (
    "هذي من أكثر العلاجات المطلوبة عندنا:\n\n"
    "💉 بوتوكس\n"
    "✨ فيلر\n"
    "🔆 إزالة الشعر بالليزر\n"
    "💧 هيدرافيشل\n"
    "🌟 معززات البشرة (بروفايلو)\n"
    "🧖 التقشير الكيميائي\n"
    "💫 البلازما (للشعر والبشرة)\n"
    "🌿 علاج حب الشباب وآثاره\n\n"
    "أي علاج حابة تعرفين عنه أكثر؟"
)

PRICING_TEXT_EN = (
    "Quick pricing overview (AED):\n\n"
    "💉 Botox — 1,200–2,500\n"
    "✨ Fillers — 1,800–3,000 / syringe\n"
    "🔆 Laser Hair Removal — 300–1,500 / session\n"
    "💧 HydraFacial — 450–900\n"
    "🌟 Skin Boosters — 1,800–2,500\n"
    "💫 PRP — 800–1,500\n\n"
    "The exact price depends on your skin and the area. Shall I have our team set up a quick consultation for you?"
)

PRICING_TEXT_AR = (
    "نظرة سريعة على الأسعار (درهم):\n\n"
    "💉 بوتوكس — 1,200–2,500\n"
    "✨ فيلر — 1,800–3,000 للحقنة\n"
    "🔆 إزالة الشعر بالليزر — 300–1,500 للجلسة\n"
    "💧 هيدرافيشل — 450–900\n"
    "🌟 معززات البشرة — 1,800–2,500\n"
    "💫 البلازما — 800–1,500\n\n"
    "السعر النهائي يعتمد على البشرة والمنطقة. تحبين أخلي الفريق يرتب لك استشارة سريعة؟"
)


# ---------------------------------------------------------------------------
# Language detection for the FIXED strings (the AI mirrors language itself)
# ---------------------------------------------------------------------------
ARABIC_RE = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
ARABIZI_MARKERS = {
    "kam", "kem", "si3r", "se3r", "s3r", "3ndkom", "3indkom", "andkom", "abi", "abgha", "abga",
    "ana", "inta", "enta", "inti", "enti", "shlonik", "shlonich", "shlon", "wain", "wen", "mata",
    "yalla", "inshallah", "mashallah", "habibi", "habibti", "ma3", "7ag", "7aq", "mumkin", "momken",
    "ahlan", "marhaba", "shukran", "zain", "zen", "tamam", "ay", "eh", "la2",
}


def detect_arabic(text):
    """True if the patient wrote in Arabic script or Arabizi."""
    if not text:
        return False
    if ARABIC_RE.search(text):
        return True
    words = [w.strip("?.!,").lower() for w in text.split()]
    hits = sum(1 for w in words if w in ARABIZI_MARKERS or re.search(r"[a-z][2375][a-z]", w))
    return hits >= 2 or (hits >= 1 and len(words) <= 3)


def t(session, en, ar):
    """Pick the English or Arabic version of a fixed string."""
    return ar if session.get("arabic_mode") else en


# ---------------------------------------------------------------------------
# Follow-ups
#   1) 5 minutes after the bot's last message, if the patient went quiet: one nudge
#      based on exactly where they stopped.
#   2) 23h50m after the patient's LAST message (still inside WhatsApp's free 24h window):
#      one final follow-up. Never sent during quiet hours (10 PM - 9 AM, patient's local time);
#      if it would land in quiet hours it is moved earlier, to 9:55 PM the evening before.
# ---------------------------------------------------------------------------
FOLLOWUP_5M_SECONDS = 5 * 60
FOLLOWUP_24H_SECONDS = 23 * 3600 + 50 * 60
QUIET_START_HOUR = 22   # 10 PM
QUIET_END_HOUR = 9      # 9 AM
MIN_24H_GAP_SECONDS = 6 * 3600  # don't send the "24h" follow-up sooner than 6h after their last message

# Patient's timezone from their WhatsApp country code (longest prefix wins). Default: Dubai.
COUNTRY_TZ = {
    "971": "Asia/Dubai", "966": "Asia/Riyadh", "974": "Asia/Qatar", "973": "Asia/Bahrain",
    "965": "Asia/Kuwait", "968": "Asia/Muscat", "20": "Africa/Cairo", "962": "Asia/Amman",
    "961": "Asia/Beirut", "92": "Asia/Karachi", "91": "Asia/Kolkata", "44": "Europe/London",
    "1": "America/New_York", "90": "Europe/Istanbul", "49": "Europe/Berlin", "33": "Europe/Paris",
}


def patient_tz(from_number):
    for prefix in sorted(COUNTRY_TZ, key=len, reverse=True):
        if from_number.startswith(prefix):
            return ZoneInfo(COUNTRY_TZ[prefix])
    return ZoneInfo("Asia/Dubai")


def in_quiet_hours(dt_local):
    return dt_local.hour >= QUIET_START_HOUR or dt_local.hour < QUIET_END_HOUR


def followup_24h_time(from_number, last_user_ts):
    """When to send the 24h follow-up (UTC datetime), or None if there's no good time."""
    tz = patient_tz(from_number)
    target = datetime.fromtimestamp(last_user_ts + FOLLOWUP_24H_SECONDS, tz=timezone.utc).astimezone(tz)
    if in_quiet_hours(target):
        # Move back to 9:55 PM on the evening before the quiet period
        evening = target if target.hour >= QUIET_START_HOUR else target - timedelta(days=1)
        target = evening.replace(hour=QUIET_START_HOUR - 1, minute=55, second=0, microsecond=0)
    if target.timestamp() - last_user_ts < MIN_24H_GAP_SECONDS:
        return None
    return target.astimezone(timezone.utc)


def get_5min_followup(session):
    """Nudge based on exactly where the patient stopped."""
    stage = session.get("booking_stage")
    turns = len(session.get("history", [])) // 2
    if stage == "awaiting_name":
        return t(session,
                 "Just need your name and I'll request your slot 😊",
                 "بس نحتاج اسمك وأطلب لك الموعد 😊")
    if stage == "awaiting_phone":
        return t(session,
                 "Just need a contact number so our team can send you the available timings 😊",
                 "بس نحتاج رقم التواصل عشان الفريق يرسل لك الأوقات المتاحة 😊")
    if stage == "done":
        if session.get("reveal_sent"):
            return ("Curious what you thought of it? 🙂 Reply *DEMO* and I'll show you how it would work "
                    "on your clinic's own WhatsApp number. — Sohaib")
        return None
    if session.get("saw_pricing") or session.get("pending_book_ask"):
        return t(session,
                 "Would you like our team to set up a quick consultation for you? 😊",
                 "تحبين أخلي الفريق يرتب لك استشارة سريعة؟ 😊")
    if turns == 0:
        return t(session,
                 "Ask me anything a patient would — prices, treatments, timings. You can also send a voice note 🎤",
                 "اسأليني أي شي — الأسعار، العلاجات، المواعيد. وتقدرين ترسلين رسالة صوتية بعد 🎤")
    return t(session,
             "Any other questions about our treatments or pricing? I'm right here 😊",
             "عندك أي سؤال ثاني عن العلاجات أو الأسعار؟ أنا موجودة 😊")


def get_24h_followup(session):
    stage = session.get("booking_stage")
    turns = len(session.get("history", [])) // 2
    if stage in ("awaiting_name", "awaiting_phone"):
        return t(session,
                 "Hi again 🌸 You were requesting a consultation earlier — would you still like our team to send you the available timings?",
                 "هلا مرة ثانية 🌸 قبل شوي كنتِ تطلبين استشارة — تحبين الفريق يرسل لك الأوقات المتاحة؟")
    if stage == "done" and session.get("reveal_sent"):
        return ("Hi, Sohaib from RapidNexTech again 👋 Thanks for trying the demo earlier. "
                "Would it be useful if I showed you in 15 minutes how it would answer your own clinic's patients? "
                "Just reply *DEMO*.")
    if stage == "done":
        return None
    if turns == 0:
        return t(session,
                 "Hi again 🌸 Still curious how it handles patient questions? Send any question as a patient — text or a voice note.",
                 "هلا مرة ثانية 🌸 حابة تجربين؟ أرسلي أي سؤال كأنك مريضة — كتابة أو رسالة صوتية.")
    return t(session,
             "Hi again 🌸 Just checking if you had any other questions — happy to help, or to have our team set up a consultation for you.",
             "هلا مرة ثانية 🌸 حبيت أتأكد إذا عندك أي سؤال ثاني — أو تحبين الفريق يرتب لك استشارة؟")


def check_and_send_5min(from_number, bot_message_at):
    session = conversation_store.get(from_number)
    if not session:
        return
    with user_lock(from_number):
        if session.get("last_user_message_time", 0) > bot_message_at:
            return  # they replied
        if session.get("last_bot_message_time", 0) > bot_message_at:
            return  # a newer bot message has its own 5-min job
        if session.get("fu5_sent_for") == session.get("last_user_message_time"):
            return  # already nudged once in this silence
        if session.get("booking_stage") == "hot_lead":
            return
        if not bot_in_control(session):
            return
        msg = get_5min_followup(session)
        if not msg:
            return
        send_text_message(from_number, msg)
        session["fu5_sent_for"] = session.get("last_user_message_time")
        print(f"5-min follow-up sent to {from_number}")


def check_and_send_24h(from_number, last_user_ts):
    session = conversation_store.get(from_number)
    if not session:
        return
    with user_lock(from_number):
        if session.get("last_user_message_time", 0) != last_user_ts:
            return  # they wrote again; a newer job exists
        if session.get("booking_stage") == "hot_lead":
            return  # Sohaib follows up personally
        if not bot_in_control(session):
            return  # clinic staff have this chat
        if datetime.now(timezone.utc).timestamp() - last_user_ts >= 24 * 3600:
            return  # 24h window closed (e.g. after a restart) - free-form messages not allowed
        msg = get_24h_followup(session)
        if not msg:
            return
        send_text_message(from_number, msg)
        print(f"24h follow-up sent to {from_number}")


def schedule_followup_after_bot_message(from_number):
    """5-minute nudge if the patient goes quiet after this bot message."""
    session = conversation_store.get(from_number)
    if not session:
        return
    now = datetime.now(timezone.utc).timestamp()
    session["last_bot_message_time"] = now
    scheduler.add_job(
        check_and_send_5min, "date",
        run_date=datetime.fromtimestamp(now + FOLLOWUP_5M_SECONDS, tz=timezone.utc),
        args=[from_number, now], id=f"fu5_{from_number}", replace_existing=True,
    )


def schedule_24h_followup(from_number, last_user_ts):
    """(Re)schedule the single 23h50m follow-up from the patient's latest message."""
    run_at = followup_24h_time(from_number, last_user_ts)
    job_id = f"fu24_{from_number}"
    if run_at is None:
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass
        return
    scheduler.add_job(
        check_and_send_24h, "date", run_date=run_at,
        args=[from_number, last_user_ts], id=job_id, replace_existing=True,
    )
    print(f"24h follow-up for {from_number} at {run_at.astimezone(patient_tz(from_number)).strftime('%a %H:%M')} local")


# ---------------------------------------------------------------------------
# Email (Resend)
# ---------------------------------------------------------------------------
def _send_email_async(subject, text):
    def _send():
        try:
            if not RESEND_API_KEY or not NOTIFY_EMAIL:
                print("Email notification not configured")
                return
            r = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
                json={"from": FROM_EMAIL, "to": [NOTIFY_EMAIL], "subject": subject, "text": text},
                timeout=20,
            )
            print(f"Email sent: {r.status_code} {r.text}")
        except Exception as e:
            print(f"Email failed: {e}")

    th = threading.Thread(target=_send)
    th.daemon = True
    th.start()


def format_transcript(session, limit=12):
    lines = []
    for m in session.get("history", [])[-limit:]:
        who = "Patient" if m["role"] == "user" else COORDINATOR_NAME
        lines.append(f"{who}: {m['content']}")
    return "\n".join(lines) if lines else "(no AI conversation yet)"


def send_email_notification(from_number, user_text):
    _send_email_async(
        f"New Demo Lead (GCC clinic demo) — +{from_number}",
        f"New prospect on your RapidNexTech WhatsApp demo (Dubai clinic, EN/AR).\n\n"
        f"WhatsApp Number: +{from_number}\n"
        f"Reply on WhatsApp: https://wa.me/{from_number}\n"
        f"Their Message: {user_text}\n\n"
        f"---\nOpen WhatsApp and message them while they are active.",
    )


def send_booking_lead_email(from_number, session):
    _send_email_async(
        f"✅ BOOKING REQUEST — {session.get('booking_name') or 'Unknown'}",
        f"A demo prospect completed the booking flow.\n\n"
        f"Name: {session.get('booking_name')}\n"
        f"Phone given: {session.get('booking_phone')}\n"
        f"WhatsApp: +{from_number} (https://wa.me/{from_number})\n"
        f"Language: {'Arabic' if session.get('arabic_mode') else 'English'}\n\n"
        f"Conversation:\n{format_transcript(session)}\n",
    )


def send_urgent_email(from_number, session, user_text):
    _send_email_async(
        f"🚨 URGENT — patient reported a concern (+{from_number})",
        f"A patient described a possible complication or urgent concern.\n\n"
        f"WhatsApp: +{from_number} (https://wa.me/{from_number})\n"
        f"Their message: {user_text}\n\n"
        f"Conversation:\n{format_transcript(session)}\n\n"
        f"---\nIn a real clinic this alert goes to the on-call team.",
    )


def send_hot_lead_email(from_number, user_text):
    _send_email_async(
        f"🔥 HOT LEAD — clinic owner replied after demo (+{from_number})",
        f"A prospect completed the demo booking AND replied to the founder reveal.\n"
        f"This is very likely a real clinic owner.\n\n"
        f"WhatsApp: +{from_number} (https://wa.me/{from_number})\n"
        f"Their message: {user_text}\n\n"
        f"---\nMessage them personally now while they're warm.",
    )


# ---------------------------------------------------------------------------
# WhatsApp Cloud API
# ---------------------------------------------------------------------------
def _phone_number_id_for(to):
    """The clinic number this patient wrote to (multi-number ready). Falls back to the env number."""
    return (conversation_store.get(to) or {}).get("pnid") or PHONE_NUMBER_ID


def _log_outbound(to, body, msg_type, result, ok, error=None):
    """Save a bot message to the dashboard (no-op if Supabase isn't configured)."""
    ctx = (conversation_store.get(to) or {}).get("db") or {}
    if not ctx.get("conversation_id"):
        return
    wa_id = None
    try:
        wa_id = (result or {}).get("messages", [{}])[0].get("id")
    except Exception:
        pass
    db.log_message(ctx["clinic_id"], ctx["conversation_id"], "outbound", "bot", body, msg_type=msg_type,
                   wa_message_id=wa_id, send_status="sent" if ok else "failed", error=error)


def send_text_message(to, message):
    url = f"https://graph.facebook.com/v19.0/{_phone_number_id_for(to)}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": message}}
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=20)
        print(f"Send text response: {response.status_code} - {response.text}")
        result = response.json()
        _log_outbound(to, message, "text", result, response.ok, None if response.ok else response.text)
        return result
    except Exception as e:
        print(f"Send text failed: {e}")
        _log_outbound(to, message, "text", {}, False, e)
        return {}


def send_button_message(to, body_text, buttons):
    url = f"https://graph.facebook.com/v19.0/{_phone_number_id_for(to)}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
    button_list = [{"type": "reply", "reply": {"id": b["id"], "title": b["title"]}} for b in buttons]
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {"type": "button", "body": {"text": body_text}, "action": {"buttons": button_list}},
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=20)
        print(f"Send button response: {response.status_code} - {response.text}")
        result = response.json()
        shown = body_text + "\n" + " | ".join(f"[{b['title']}]" for b in buttons)
        _log_outbound(to, shown, "button", result, response.ok, None if response.ok else response.text)
        return result
    except Exception as e:
        print(f"Send button failed: {e}")
        return {}


def send_welcome_sequence(to):
    send_text_message(to, WELCOME_FRAMING)
    send_button_message(to, CLINIC_FIRST_MESSAGE, WELCOME_BUTTONS)


def send_booking_prompt(to, session):
    body = t(session, "Would you like to book a consultation?", "تحبين نحجز لك استشارة؟")
    buttons = [
        {"id": "action_book", "title": "📅 Book Now"},
        {"id": "action_more", "title": "💬 Ask a Question"},
    ]
    send_button_message(to, body, buttons)



# ---------------------------------------------------------------------------
# Voice notes: download from WhatsApp, transcribe with Groq Whisper
# ---------------------------------------------------------------------------
WHISPER_PROMPT = (
    "Patient messaging a Dubai aesthetic clinic about Botox, fillers, laser hair removal, "
    "HydraFacial, Profhilo, PRP, peels, acne. بوتوكس، فيلر، ليزر، هيدرافيشل، استشارة، موعد، درهم."
)


def mark_read_with_typing(message_id, pnid=None):
    """Blue ticks + 'typing…' while we transcribe and think. Best effort only."""
    if not message_id:
        return
    try:
        requests.post(
            f"https://graph.facebook.com/v19.0/{pnid or PHONE_NUMBER_ID}/messages",
            headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", "status": "read", "message_id": message_id,
                  "typing_indicator": {"type": "text"}},
            timeout=10,
        )
    except Exception as e:
        print(f"Typing indicator failed: {e}")


def download_whatsapp_media(media_id):
    """Return (bytes, mime_type) for a WhatsApp media id, or (None, None)."""
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        meta = requests.get(f"https://graph.facebook.com/v19.0/{media_id}", headers=headers, timeout=20)
        meta.raise_for_status()
        info = meta.json()
        if int(info.get("file_size") or 0) > MAX_VOICE_BYTES:
            print(f"Voice note too large: {info.get('file_size')} bytes")
            return None, None
        media = requests.get(info["url"], headers=headers, timeout=30)
        media.raise_for_status()
        return media.content, (info.get("mime_type") or "audio/ogg").split(";")[0].strip()
    except Exception as e:
        print(f"Media download failed: {e}")
        return None, None


def transcribe_audio(audio_bytes, mime_type="audio/ogg"):
    """Transcribe with Groq Whisper. Language is auto-detected (Arabic or English). Returns text or ''."""
    ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "m4a",
           "audio/amr": "amr", "audio/wav": "wav", "audio/webm": "webm"}.get(mime_type, "ogg")
    try:
        r = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            files={"file": (f"voice.{ext}", audio_bytes, mime_type)},
            data={"model": WHISPER_MODEL, "response_format": "json", "temperature": "0", "prompt": WHISPER_PROMPT},
            timeout=60,
        )
        print(f"Whisper HTTP status: {r.status_code}")
        r.raise_for_status()
        return (r.json().get("text") or "").strip()
    except Exception as e:
        print(f"Transcription failed: {e}")
        return ""


VOICE_UNCLEAR_EN = "Sorry, I couldn't catch that voice note 😅 Could you send it again or type your question?"
VOICE_UNCLEAR_AR = "عذراً، ما قدرت أسمع الرسالة الصوتية بوضوح 😅 ممكن ترسلينها مرة ثانية أو تكتبين سؤالك؟"


def voice_is_unclear(text):
    # Whisper sometimes returns filler for silence/noise; treat very short output as unclear
    return len(re.sub(r"[\W_]+", "", text or "")) < 2


# ---------------------------------------------------------------------------
# Groq LLM
# ---------------------------------------------------------------------------
def get_groq_response(user_message, conversation_history, arabic=False, voice=False):
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(conversation_history)
    content = f"[Voice note] {user_message}" if voice else user_message
    messages.append({"role": "user", "content": content})
    payload = {
        "model": "openai/gpt-oss-120b",
        "messages": messages,
        "max_completion_tokens": 500,
        "temperature": 0.6,
        "reasoning_effort": "low",
        "include_reasoning": False,
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        print(f"Groq HTTP status: {response.status_code}")
        response.raise_for_status()
        data = response.json()
        choices = data.get("choices", [])
        if not choices:
            raise ValueError(f"Groq returned no choices: {data}")
        content = (choices[0].get("message", {}).get("content") or "").strip()
        if not content:
            raise ValueError(f"Groq returned empty content: {data}")
        return content
    except requests.exceptions.Timeout:
        print("Groq error: request timed out")
    except requests.exceptions.RequestException as e:
        print(f"Groq HTTP error: {e}")
    except Exception as e:
        print(f"Groq processing error: {e}")

    if arabic:
        return "عذراً، صار خلل بسيط 😅 ممكن تعيدين رسالتك؟ أنا موجودة."
    return "Sorry, I had a brief hiccup 😅 Could you say that again? I'm right here."


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_digits(text):
    return (text or "").translate(ARABIC_DIGITS)


def message_has_booking_ask(text):
    """True if a bot message offers to book / confirm a consultation."""
    if not text:
        return False
    low = text.lower()
    en = (
        any(kw in low for kw in [
            "shall i have our team", "shall i book", "book a slot", "confirm a slot",
            "may i have your name", "may i take your name", "set up a quick consultation",
            "set up a consultation", "would you like to book", "would you like me to book",
            "book a consultation", "book your consultation",
        ])
        or ("book" in low and ("consultation" in low or "appointment" in low or "slot" in low))
        or ("would you like" in low and ("consultation" in low or "appointment" in low))
        or ("consultation" in low and ("set up" in low or "arrange" in low or "shall i" in low))
    )
    ar = any(kw in text for kw in [
        "أحجز", "نحجز", "احجز", "موعد", "استشارة", "اسمك", "يأكد", "أأكد", "نأكد", "يرتب",
    ]) and any(q in text for q in ["?", "؟", "تحب", "تبين", "تبغين", "ممكن", "أخلي"])
    return en or ar


PHONE_RE = re.compile(r"\+?\d[\d\s\-().]{6,}\d")


def extract_phone(text):
    """Find a phone number (8-15 digits) anywhere in the text, e.g. 'my number is 050 123 4567'."""
    if not text:
        return None
    for m in PHONE_RE.finditer(normalize_digits(text)):
        if 8 <= len(re.sub(r"\D", "", m.group())) <= 15:
            return m.group().strip()
    return None


def extract_booking_details(text):
    """AI fallback for free-form answers like 'my name is Suhaib and my number is 0501234567'.
    Returns (name, phone); each may be None. Only what the patient explicitly said."""
    instruction = (
        "Extract the patient's OWN name and phone number from this WhatsApp message sent to a clinic. "
        "Only use what is explicitly stated; never guess. The name must be a person's name, not a word like "
        "'interested' or 'fine'. Reply with JSON only: {\"name\": string or null, \"phone\": string or null}"
    )
    try:
        r = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
            json={"model": "openai/gpt-oss-120b", "temperature": 0, "max_completion_tokens": 300,
                  "reasoning_effort": "low", "include_reasoning": False,
                  "messages": [{"role": "system", "content": instruction}, {"role": "user", "content": text}]},
            timeout=20,
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"] or ""
        m = re.search(r"\{.*\}", content, re.S)
        data = json.loads(m.group()) if m else {}
    except Exception as e:
        print(f"Booking detail extraction failed: {e}")
        return None, None
    name = (data.get("name") or "").strip()
    name = name if name and looks_like_name(name) else None
    phone = extract_phone(str(data.get("phone") or ""))
    return name, phone


# Words that follow "I'm ..." / "this is ..." but are not names ("I'm interested", "this is great")
NOT_NAME_AFTER_IAM = {
    "interested", "fine", "good", "great", "ok", "okay", "ready", "here", "there", "looking", "not", "sure",
    "new", "available", "free", "busy", "from", "a", "an", "the", "just", "also", "very", "so", "still",
    "thinking", "asking", "wondering", "pregnant", "married", "single", "back", "done", "coming", "going",
    "in", "on", "at", "glad", "happy", "sorry", "confused", "nervous", "scared", "worried", "curious",
    "excited", "planning", "considering", "calling", "messaging", "writing", "texting", "trying", "waiting",
    "well", "alright", "amazing", "perfect", "nice", "cool", "it", "that", "me", "my", "your", "for", "to",
    "yes", "no", "hi", "hello", "thanks", "patient", "customer", "client", "first", "time", "free",
}


def extract_inline_name(text):
    """Pull a name from 'my name is Sara', 'I'm Ali', 'اسمي سارة', 'انا محمد'."""
    if not text:
        return None
    s = text.strip()
    low = s.lower()
    patterns_en = [
        r"my name is\s+([a-zÀ-ſ\.\s]+)$",
        r"i am\s+([a-zÀ-ſ\.\s]+)$",
        r"i'?m\s+([a-zÀ-ſ\.\s]+)$",
        r"this is\s+([a-zÀ-ſ\.\s]+)$",
        r"name\s*[:\-]?\s*([a-zÀ-ſ\.\s]+)$",
    ]
    for pat in patterns_en:
        m = re.search(pat, low)
        if m:
            span = m.span(1)
            name = s[span[0]:span[1]].strip(" ,.")
            words = name.split()
            if (1 <= len(words) <= 3 and all(w.replace(".", "").isalpha() for w in words)
                    and not any(w.lower().strip(".") in NOT_NAME_AFTER_IAM for w in words)):
                return name.title()
    m = re.search(r"(?:اسمي|إسمي|انا|أنا)\s+([؀-ۿ\s]{2,40})", s)
    if m:
        words = m.group(1).strip().split()
        if 1 <= len(words) <= 3:
            return " ".join(words)
    return None


URGENT_MARKERS_EN = [
    "swelling", "swollen", "bruise getting worse", "turning white", "turned white", "blue skin", "grey skin",
    "blurred vision", "blurry vision", "can't see", "cant see", "vision", "severe pain", "very painful",
    "infection", "pus", "fever", "allergic reaction", "can't breathe", "cant breathe", "emergency",
    "bleeding", "lump", "hard lump",
]
URGENT_MARKERS_AR = [
    "تورم", "انتفاخ", "منتفخ", "ألم شديد", "الم شديد", "وجع شديد", "رؤية", "زغللة", "ما أشوف", "ما اشوف",
    "التهاب", "صديد", "حرارة", "حساسية", "ما أقدر أتنفس", "طوارئ", "نزيف", "لونه أبيض", "ازرق", "أزرق",
]


def looks_urgent(text):
    if not text:
        return False
    low = text.lower()
    return any(k in low for k in URGENT_MARKERS_EN) or any(k in text for k in URGENT_MARKERS_AR)


GREETING_PREFIXES = [
    "hello", "hi there", "hi!", "hi,", "hey", "welcome to", "welcome back",
    "مرحبا", "مرحباً", "أهلا", "اهلا", "أهلاً", "هلا", "السلام عليكم",
]


def strip_repeat_greeting(ai_text):
    """Strip a leading re-greeting if the model adds one despite the prompt rule."""
    if not ai_text:
        return ai_text
    stripped = ai_text.lstrip()
    low = stripped.lower()
    if low.startswith("وعليكم السلام"):
        return ai_text
    for g in GREETING_PREFIXES:
        if low.startswith(g):
            for sep in [". ", "! ", "? ", "، ", "؟ ", "\n"]:
                idx = stripped.find(sep)
                if 0 <= idx <= 60:
                    cleaned = stripped[idx + len(sep):].strip()
                    return cleaned if cleaned else ai_text
            break
    return ai_text


ACK_WORDS = {
    "ok", "okay", "okk", "k", "kk", "thanks", "thank", "thankyou", "thx", "ty", "done", "noted",
    "got", "it", "cool", "great", "nice", "good", "perfect", "yes", "alright", "fine", "awesome",
    "شكرا", "شكراً", "مشكورة", "مشكور", "تمام", "اوكي", "أوكي", "طيب", "زين", "ماشي", "حلو", "تسلمين", "يعطيك",
    "العافية", "👍", "🙏", "❤", "❤️", "😊", "ok.", "great.",
}
QUESTION_MARKERS = {
    "how", "what", "when", "where", "why", "which", "can", "do", "does", "is", "are",
    "كم", "متى", "وين", "أين", "كيف", "ليش", "هل", "ايش", "شو", "وش",
}


def is_pure_ack(text):
    """True if the message is just 'ok' / 'thanks' / 'تمام' with no question."""
    if not text:
        return True
    low = text.strip().lower()
    if "?" in low or "؟" in low:
        return False
    tokens = set(re.sub(r"[,.!،]", " ", low).split())
    if tokens & QUESTION_MARKERS:
        return False
    return bool(tokens) and tokens.issubset(ACK_WORDS)


CONFIRM_WORDS = {
    "yes", "yeah", "yep", "sure", "ok", "okay", "please", "definitely", "absolutely",
    "نعم", "ايوه", "إيوه", "ايه", "اي", "أكيد", "اكيد", "تمام", "اوكي", "أوكي", "يلا", "ياليت", "طيب", "زين", "ماشي",
}
CONFIRM_PHRASES = [
    "yes book", "book me", "let's book", "lets book", "yes please", "go ahead", "sounds good",
    "احجزي لي", "احجز لي", "ابي احجز", "أبي أحجز", "ابغى احجز", "أبغى أحجز", "نعم من فضلك", "اكيد ياليت",
]


def is_confirming(text):
    low = text.strip().lower()
    tokens = set(re.sub(r"[,.!،]", " ", low).split())
    return bool(tokens & CONFIRM_WORDS) or any(p in low for p in CONFIRM_PHRASES)



NOT_A_NAME_WORDS = {
    "no", "nope", "nah", "yes", "yeah", "yep", "ok", "okay", "sure", "hi", "hello", "hey", "thanks",
    "thank", "question", "questions", "what", "why", "how", "when", "where", "which", "who", "price",
    "prices", "cost", "botox", "filler", "fillers", "laser", "later", "cancel", "stop", "wait", "nothing",
    "none", "n/a", "na", "idk", "dont", "don't", "not", "want", "need", "book", "booking", "appointment",
    "لا", "نعم", "ايوه", "اي", "تمام", "اوكي", "مرحبا", "شكرا", "شكراً", "سؤال", "كم", "ليش", "وش", "ايش",
    "بعدين", "الغاء", "إلغاء", "ما", "مو", "موعد", "حجز",
}

CANCEL_MARKERS_EN = ["cancel", "not now", "later", "never mind", "nevermind", "don't want", "dont want", "no thanks", "stop"]
CANCEL_MARKERS_AR = ["الغاء", "إلغاء", "بعدين", "مو الحين", "ما ابي", "ما أبي", "ما ابغى", "ما أبغى", "لا شكرا", "لا شكراً"]


def wants_to_cancel(text):
    low = (text or "").lower()
    return any(k in low for k in CANCEL_MARKERS_EN) or any(k in (text or "") for k in CANCEL_MARKERS_AR)


def looks_like_name(text):
    """Accept 1-4 words of letters only, none of them obvious non-name words."""
    if not text:
        return False
    s = text.strip()
    if "?" in s or "؟" in s or re.search(r"\d", normalize_digits(s)):
        return False
    words = [w.strip(".,!،") for w in s.split()]
    if not 1 <= len(words) <= 4:
        return False
    if any(w.lower() in NOT_A_NAME_WORDS or w.lower() in NOT_NAME_AFTER_IAM
           or w.lower() in {"i", "i'm", "im", "am", "is", "we", "we're", "he", "she", "you"} for w in words):
        return False
    return all(w.replace(".", "").replace("-", "").replace("'", "").isalpha() for w in words if w)


def reprompt_booking_step(from_number, session, media=False):
    """Re-ask for whatever the booking flow is waiting on (after an unclear answer, or a photo/sticker)."""
    stage = session.get("booking_stage")
    if stage == "awaiting_name":
        msg = t(session,
                "I just need your name to request the slot — could you type it or send it as a voice note? (Or reply \"later\" to stop.)",
                "بس نحتاج اسمك عشان نطلب الموعد — ممكن تكتبينه أو ترسلينه برسالة صوتية؟ (أو اكتبي \"بعدين\" للإلغاء)")
    else:
        msg = t(session,
                "I just need a contact number so our team can send the timings — could you type it here? (Or reply \"later\" to stop.)",
                "بس نحتاج رقم التواصل عشان الفريق يرسل لك الأوقات — ممكن تكتبينه هنا؟ (أو اكتبي \"بعدين\" للإلغاء)")
    if media:
        msg = t(session, "Thanks! I can't open photos or files here. ", "شكراً! ما أقدر أفتح الصور أو الملفات هنا. ") + msg
    send_text_message(from_number, msg)
    schedule_followup_after_bot_message(from_number)

# ---------------------------------------------------------------------------
# Booking flow (name -> phone -> done)
# ---------------------------------------------------------------------------
def start_booking(from_number, session, prefilled_name=None):
    session["booking_sent"] = True
    if prefilled_name:
        session["booking_name"] = prefilled_name
        session["booking_stage"] = "awaiting_phone"
        first = prefilled_name.split()[0]
        send_text_message(from_number, t(
            session,
            f"Thanks {first}! Please share your contact number and our team will send you the available timings.",
            f"شكراً {first}! ممكن رقم التواصل؟ والفريق راح يرسل لك الأوقات المتاحة.",
        ))
        schedule_followup_after_bot_message(from_number)
        return
    session["booking_stage"] = "awaiting_name"
    send_text_message(from_number, t(
        session,
        "Wonderful! To request your slot, may I have your name please?",
        "ممتاز! عشان نطلب لك موعد، ممكن اسمك الكريم؟",
    ))
    schedule_followup_after_bot_message(from_number)


def ai_booking_reply(from_number, session, user_text, need):
    """Patient asked something mid-booking: answer it AND ask for the missing detail, in ONE message."""
    want_en = "their name" if need == "name" else "their contact number"
    note = {"role": "system", "content": (
        f"You are in the middle of a booking request and still need {want_en}. Answer the patient's message "
        f"briefly, then ask for {want_en} in the same reply. Do not ask for email or any other detail, "
        "and never confirm a date or time — the front desk does that.")}
    ai_response = strip_repeat_greeting(get_groq_response(
        user_text, session["history"] + [note], session.get("arabic_mode"), session.get("last_was_voice")))
    remember(session, user_text, ai_response)
    send_text_message(from_number, ai_response)
    schedule_followup_after_bot_message(from_number)


def ask_for_phone(from_number, session):
    first = session["booking_name"].split()[0]
    send_text_message(from_number, t(
        session,
        f"Thanks {first}! Please share your contact number and our team will send you the available timings.",
        f"شكراً {first}! ممكن رقم التواصل؟ والفريق راح يرسل لك الأوقات المتاحة.",
    ))
    schedule_followup_after_bot_message(from_number)


def complete_booking(from_number, session):
    session["booking_stage"] = "done"
    first = (session.get("booking_name") or "").split()[0] if session.get("booking_name") else ""
    send_text_message(from_number, t(
        session,
        f"Perfect{(', ' + first) if first else ''}! Your request is noted. ✅\n\n"
        "Our front desk will message you the available timings to confirm your appointment, "
        "and your consultation will be with our doctor, who'll prepare a personalised plan for you.\n\nSee you soon! 🌸",
        f"تمام{(' ' + first) if first else ''}! تم تسجيل طلبك ✅\n\n"
        "فريق الاستقبال راح يرسل لك الأوقات المتاحة لتأكيد الموعد، والاستشارة تكون مع الدكتورة "
        "اللي راح تجهز لك خطة تناسبك.\n\nنشوفك قريب! 🌸",
    ))
    send_booking_lead_email(from_number, session)
    ctx = session.get("db") or {}
    db_update(session, booking_stage="done", patient_name=session.get("booking_name"))
    db.create_booking_request(
        ctx.get("clinic_id"), ctx.get("conversation_id"), from_number,
        patient_name=session.get("booking_name"), patient_phone=session.get("booking_phone"),
        notes="Booking request from WhatsApp. Conversation:\n" + format_transcript(session, limit=8),
    )
    if not session.get("reveal_sent"):
        session["reveal_sent"] = True
        send_text_message(from_number, DEMO_REVEAL_MESSAGE)
        schedule_followup_after_bot_message(from_number)


def is_question_or_long(text):
    return "?" in text or "؟" in text or len(text.split()) > 4


def handle_booking_step(from_number, session, user_text):
    stage = session.get("booking_stage")

    # Patient backs out mid-booking
    if wants_to_cancel(user_text):
        session["booking_stage"] = None
        session["booking_sent"] = False
        send_text_message(from_number, t(
            session,
            "No problem at all! Whenever you're ready, just message me and I'll request a slot for you 😊",
            "ولا يهمك أبداً! متى ما كنتِ جاهزة، راسليني وأطلب لك موعد 😊",
        ))
        return True

    if stage == "awaiting_name":
        name = extract_inline_name(user_text)
        if not name and looks_like_name(user_text):
            name = user_text.strip().strip(".,!،")
        phone = extract_phone(user_text)
        if not name and len(user_text.split()) > 1:
            # Free-form sentence ("my name is Suhaib and my number is ...") -> let the AI pull out the details
            ai_name, ai_phone = extract_booking_details(user_text)
            name, phone = ai_name, phone or ai_phone
        if phone:
            session["booking_phone"] = phone
        if name:
            session["booking_name"] = name.title() if not ARABIC_RE.search(name) else name
            db_update(session, patient_name=session["booking_name"])
            if session.get("booking_phone"):
                complete_booking(from_number, session)       # name + number in one message
            else:
                session["booking_stage"] = "awaiting_phone"
                db_update(session, booking_stage="awaiting_phone")
                ask_for_phone(from_number, session)
            return True
        if phone:
            send_text_message(from_number, t(
                session, "Got your number, thank you! And may I have your name?",
                "وصلني رقمك، شكراً! وممكن اسمك الكريم؟"))
            schedule_followup_after_bot_message(from_number)
            return True
        if is_question_or_long(user_text):
            ai_booking_reply(from_number, session, user_text, "name")
        else:
            reprompt_booking_step(from_number, session)
        return True

    if stage == "awaiting_phone":
        phone = extract_phone(user_text)
        if not phone and len(user_text.split()) > 1:
            _, phone = extract_booking_details(user_text)
        if phone:
            session["booking_phone"] = phone
            complete_booking(from_number, session)
            return True
        if is_question_or_long(user_text):
            ai_booking_reply(from_number, session, user_text, "phone")
        else:
            reprompt_booking_step(from_number, session)
        return True

    return False


# ---------------------------------------------------------------------------
# Main message handler
# ---------------------------------------------------------------------------
def new_session():
    return {
        "history": [],
        "notified": False,
        "welcomed": False,
        "last_user_message_time": datetime.now(timezone.utc).timestamp(),
        "last_bot_message_time": 0,
        "fu5_sent_for": None,
        "saw_pricing": False,
        "booking_sent": False,
        "arabic_mode": False,
        "booking_stage": None,  # None -> awaiting_name -> awaiting_phone -> done -> hot_lead
        "booking_name": None,
        "booking_phone": None,
        "pending_book_ask": False,
        "reveal_sent": False,
        "urgent_alerted": False,
        "pnid": None,
        "db": None,
        "last_db_status": "bot",
    }


def remember(session, user_text, ai_response):
    session["history"] = [m for m in session["history"] if m.get("role") != "system"]
    session["history"].append({"role": "user", "content": user_text})
    session["history"].append({"role": "assistant", "content": ai_response})
    if len(session["history"]) > 12:
        session["history"] = session["history"][-12:]


def handle_message(from_number, user_text, button_id=None, is_voice=False):
    if from_number not in conversation_store:
        conversation_store[from_number] = new_session()

    session = conversation_store[from_number]
    session["last_user_message_time"] = datetime.now(timezone.utc).timestamp()
    session["last_was_voice"] = is_voice
    schedule_24h_followup(from_number, session["last_user_message_time"])

    if user_text:
        session["arabic_mode"] = detect_arabic(user_text)
        db_update(session, language="ar" if session["arabic_mode"] else "en")

    if not session["notified"]:
        send_email_notification(from_number, user_text or "Started demo")
        session["notified"] = True

    # First touch: welcome only. The AI conversation starts with the next message.
    if not session["welcomed"]:
        session["welcomed"] = True
        send_welcome_sequence(from_number)
        schedule_followup_after_bot_message(from_number)
        return

    # Buttons
    if button_id:
        if button_id == "menu_treatments":
            send_text_message(from_number, t(session, TREATMENTS_TEXT_EN, TREATMENTS_TEXT_AR))
            schedule_followup_after_bot_message(from_number)
            return
        if button_id == "menu_pricing":
            send_text_message(from_number, t(session, PRICING_TEXT_EN, PRICING_TEXT_AR))
            session["pending_book_ask"] = True
            session["saw_pricing"] = True
            schedule_followup_after_bot_message(from_number)
            return
        if button_id in ("menu_book", "action_book"):
            if session.get("booking_stage") in (None,):
                start_booking(from_number, session)
            return
        if button_id == "action_more":
            send_text_message(from_number, t(
                session,
                "Of course! What would you like to know — treatments or pricing? I'm right here 😊",
                "أكيد! وش حابة تعرفين — العلاجات ولا الأسعار؟ أنا موجودة 😊",
            ))
            schedule_followup_after_bot_message(from_number)
            return

    if not user_text:
        return

    # Urgent / after-treatment concerns always go to the AI (safety-first prompt)
    # and trigger an alert email, even in the middle of booking.
    if looks_urgent(user_text):
        ai_response = get_groq_response(user_text, session["history"], session.get("arabic_mode"), session.get("last_was_voice"))
        ai_response = strip_repeat_greeting(ai_response)
        remember(session, user_text, ai_response)
        send_text_message(from_number, ai_response)
        db_update(session, is_urgent=True, needs_attention=True)
        if not session.get("urgent_alerted"):
            session["urgent_alerted"] = True
            send_urgent_email(from_number, session, user_text)
        return

    stage = session.get("booking_stage")
    if stage in ("awaiting_name", "awaiting_phone"):
        handle_booking_step(from_number, session, user_text)
        return

    if stage == "done":
        if session.get("reveal_sent") and "demo" in user_text.lower():
            send_text_message(
                from_number,
                "🙌 Perfect — thanks for reaching out! This is Sohaib. "
                "I'll personally message you shortly to set up a quick call. "
                "Mind sharing your *clinic's name* and city so I can prep before we talk?",
            )
            send_hot_lead_email(from_number, user_text)
            session["booking_stage"] = "hot_lead"
            return
        if is_pure_ack(user_text):
            return
        ai_response = strip_repeat_greeting(get_groq_response(user_text, session["history"], session.get("arabic_mode"), session.get("last_was_voice")))
        remember(session, user_text, ai_response)
        send_text_message(from_number, ai_response)
        return

    if stage == "hot_lead":
        if not session.get("hot_lead_detail_sent"):
            session["hot_lead_detail_sent"] = True
            send_text_message(
                from_number,
                "Got it — thank you! 🙏 I'll be in touch very soon to show you "
                "exactly how this works on your own WhatsApp number. Talk soon! — Sohaib",
            )
            send_hot_lead_email(from_number, "Clinic detail: " + user_text)
        return

    # Previous bot turn offered booking and the patient is confirming -> booking flow
    if session.get("pending_book_ask"):
        session["pending_book_ask"] = False
        if is_confirming(user_text) and session.get("booking_stage") is None:
            start_booking(from_number, session, prefilled_name=extract_inline_name(user_text))
            return

    # Open conversation with the AI (language mirroring handled in the prompt)
    ai_response = strip_repeat_greeting(get_groq_response(user_text, session["history"], session.get("arabic_mode"), session.get("last_was_voice")))
    remember(session, user_text, ai_response)
    send_text_message(from_number, ai_response)
    schedule_followup_after_bot_message(from_number)

    ai_asked_to_book = message_has_booking_ask(ai_response)
    session["pending_book_ask"] = ai_asked_to_book

    # Offer booking buttons only on clear intent in the patient's own message
    strong_intent = [
        "book", "appointment", "schedule", "i want to", "i'd like to", "ready to", "sign me up",
        "احجز", "أحجز", "موعد", "ابي", "أبي", "ابغى", "أبغى", "حجز",
    ]
    patient_strong_intent = any(p in user_text.lower() for p in strong_intent)
    if (patient_strong_intent and not session.get("booking_sent")
            and session.get("booking_stage") is None and not ai_asked_to_book):
        send_booking_prompt(from_number, session)


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------
@app.route("/webhook", methods=["GET"])
def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    print(f"Webhook verify: mode={mode}")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Forbidden", 403


# Meta retries a webhook if we're slow, so we answer 200 immediately, work in a background
# thread, skip duplicate message ids, and handle one message at a time per patient.
processed_ids = {}


def already_processed(message_id):
    now = datetime.now(timezone.utc).timestamp()
    with processed_lock:
        for mid, ts in list(processed_ids.items()):
            if now - ts > 3600:
                del processed_ids[mid]
        if message_id in processed_ids:
            return True
        processed_ids[message_id] = now
        return False


# ---------------------------------------------------------------------------
# Dashboard link (Supabase). Every function here is a no-op if Supabase isn't configured.
# ---------------------------------------------------------------------------
def db_update(session, **fields):
    ctx = (session or {}).get("db") or {}
    if ctx.get("conversation_id"):
        db.update_conversation(ctx["conversation_id"], **{k: v for k, v in fields.items() if v is not None})


def bot_in_control(session):
    """False if clinic staff have taken over this chat in the dashboard."""
    ctx = (session or {}).get("db") or {}
    if not ctx.get("conversation_id"):
        return True
    conv = db.get_conversation(ctx["conversation_id"])
    return not conv or conv.get("status") == "bot"


def cancel_followups(from_number):
    for job_id in (f"fu5_{from_number}", f"fu24_{from_number}"):
        try:
            scheduler.remove_job(job_id)
        except Exception:
            pass


def link_conversation(from_number, session, pnid):
    """Find the clinic for this WhatsApp number and the patient's open conversation.
    Returns the conversation row (or None without Supabase)."""
    session["pnid"] = pnid or PHONE_NUMBER_ID
    clinic = db.get_clinic(session["pnid"])
    if not clinic:
        session["db"] = None
        return None
    conv = db.get_or_create_conversation(clinic["id"], from_number)
    if not conv:
        session["db"] = None
        return None
    first_link = (session.get("db") or {}).get("conversation_id") != conv["id"]
    session["db"] = {"clinic_id": clinic["id"], "conversation_id": conv["id"],
                     "handback_minutes": clinic.get("auto_handback_minutes") or 30}
    # After a server restart the bot forgets chats; rebuild them from the database
    # so an existing patient isn't greeted again and the AI keeps the context.
    if first_link and not session["history"]:
        history = db.recent_history(conv["id"])
        if history:
            session["history"] = history[-12:]
            session["welcomed"] = True
            session["notified"] = True
    return conv


def staff_gate(from_number, session, conv, inbound_text):
    """Return True if the bot may reply. Handles takeover and auto hand-back."""
    if not conv:
        return True
    previous = session.get("last_db_status", "bot")
    status = conv.get("status", "bot")

    if status == "human":
        now = datetime.now(timezone.utc)
        staff_replied_at = db.last_staff_message_at(conv["id"])
        # When did staff last act? Their last reply, else when they took over,
        # else the first time the bot noticed the takeover.
        if previous != "human" or not session.get("human_since"):
            session["human_since"] = now.timestamp()
        last_staff = (staff_replied_at or db.parse_ts(conv.get("taken_over_at"))
                      or datetime.fromtimestamp(session["human_since"], tz=timezone.utc))
        minutes = (session.get("db") or {}).get("handback_minutes", 30)
        quiet_for = (now - last_staff).total_seconds() / 60
        if quiet_for >= minutes:
            # Staff went quiet: give the chat back to the AI so the patient isn't left waiting
            db.update_conversation(conv["id"], status="bot", needs_attention=False)
            db.log_message(session["db"]["clinic_id"], conv["id"], "outbound", "system",
                           f"Returned to the AI automatically after {minutes} minutes without a staff reply.")
            status = "bot"
            session["handback_waited"] = True
        else:
            session["last_db_status"] = "human"
            session["last_user_message_time"] = datetime.now(timezone.utc).timestamp()
            cancel_followups(from_number)
            fields = {"needs_attention": True}
            if inbound_text and looks_urgent(inbound_text):
                fields["is_urgent"] = True
                if not session.get("urgent_alerted"):
                    session["urgent_alerted"] = True
                    send_urgent_email(from_number, session, inbound_text)
            db.update_conversation(conv["id"], **fields)
            print(f"{from_number}: staff have this chat — bot stays silent")
            return False

    if previous == "human" and status == "bot":
        # Handed back: reload the thread so the AI knows what staff said (or that nobody replied)
        history = db.recent_history(conv["id"])
        if history:
            session["history"] = history[-12:]
        if session.pop("handback_waited", False):
            session["history"].append({"role": "system", "content": (
                "Note for your next reply only: the clinic team took over this chat but did not reply in time, "
                "so the patient has been waiting. Briefly apologise for the wait (one short phrase), then answer "
                "the patient's unanswered messages above. Do not promise that a staff member will reply.")})
    session["last_db_status"] = "bot"
    session.pop("human_since", None)
    return True


PHOTO_NOTE = "(The patient also attached a photo, which you cannot see.)"


def reply_to_media(from_number, session, msg_type, caption):
    """Photos, videos, files, stickers, locations… at any point in the conversation."""
    booking = session.get("booking_stage") in ("awaiting_name", "awaiting_phone")

    # A caption is a real message: answer it (the booking flow reads it too, e.g. a name)
    if caption and msg_type in ("image", "video", "document"):
        if booking or msg_type != "image":
            handle_message(from_number, caption)
        else:
            handle_message(from_number, f"{caption}\n{PHOTO_NOTE}")
        return

    first_contact = not session.get("welcomed")
    if first_contact:
        handle_message(from_number, "")          # sends the welcome first
    if msg_type == "sticker":
        return                                   # like an emoji: no reply needed

    if booking:
        session["last_user_message_time"] = datetime.now(timezone.utc).timestamp()
        reprompt_booking_step(from_number, session, media=True)
        return

    session["last_user_message_time"] = datetime.now(timezone.utc).timestamp()
    schedule_24h_followup(from_number, session["last_user_message_time"])
    if msg_type == "image":
        if session.get("photo_saved"):
            db_update(session, needs_attention=True)   # let staff look at it in the dashboard
            en = ("Thanks for the photo! I can't view photos myself, but I've passed it to our team, and our doctor "
                  "can assess it properly at a consultation. What would you like help with? You can type it or send a voice note 😊")
            ar = ("شكراً على الصورة! ما أقدر أشوف الصور بنفسي، بس وصلتها للفريق، والدكتورة تقدر تقيّمها في الاستشارة. "
                  "وش حابة نساعدك فيه؟ تقدرين تكتبين أو ترسلين رسالة صوتية 😊")
        else:
            en = ("Thanks for the photo! I can't view photos, but our doctor can assess it properly at a consultation. "
                  "What would you like help with? You can type it or send a voice note 😊")
            ar = ("شكراً على الصورة! ما أقدر أشوف الصور، بس الدكتورة تقدر تقيّمها في الاستشارة. "
                  "وش حابة نساعدك فيه؟ تقدرين تكتبين أو ترسلين رسالة صوتية 😊")
    else:
        en = "Thanks! I can't open videos, files or locations here — could you type your question or send it as a voice note? 😊"
        ar = "شكراً! ما أقدر أفتح الفيديو أو الملفات أو المواقع هنا — ممكن تكتبين سؤالك أو ترسلينه برسالة صوتية؟ 😊"
    send_text_message(from_number, t(session, en, ar))
    schedule_followup_after_bot_message(from_number)


def process_message(message, pnid=None):
    from_number = message["from"]
    msg_type = message.get("type")
    wa_id = message.get("id")
    print(f"Message from: {from_number}, type: {msg_type}")
    with user_lock(from_number):
        try:
            session = conversation_store.setdefault(from_number, new_session())
            conv = link_conversation(from_number, session, pnid)
            ctx = session.get("db") or {}

            def log_in(body, kind="text", media_path=None):
                if ctx.get("conversation_id"):
                    db.log_message(ctx["clinic_id"], ctx["conversation_id"], "inbound", "patient", body,
                                   msg_type=kind, wa_message_id=wa_id, media_path=media_path)

            # ---- what did the patient send?
            text, button_id, kind, unclear_voice = "", None, msg_type, False
            if msg_type == "interactive":
                interactive = message.get("interactive", {})
                if interactive.get("type") != "button_reply":
                    return
                button_id = interactive["button_reply"]["id"]
                log_in(interactive["button_reply"].get("title", button_id), "button")
            elif msg_type == "text":
                text = message["text"]["body"].strip()
                log_in(text, "text")
            elif msg_type == "audio":
                mark_read_with_typing(wa_id, session.get("pnid"))
                audio, mime = download_whatsapp_media(message["audio"]["id"])
                text = transcribe_audio(audio, mime) if audio else ""
                path = db.upload_voice_note(ctx.get("clinic_id"), wa_id, audio, mime) if audio else None
                unclear_voice = voice_is_unclear(text)
                log_in("" if unclear_voice else text, "voice", path)
                if not unclear_voice:
                    print(f"Voice note from {from_number} transcribed: {text[:200]}")
            elif msg_type == "reaction":
                return  # a 👍 / ❤️ on one of our messages: nothing to answer
            elif msg_type in ("image", "video", "document", "sticker"):
                media = message.get(msg_type) or {}
                caption = (media.get("caption") or "").strip()
                path = None
                if msg_type == "image" and media.get("id"):
                    data, mime = download_whatsapp_media(media["id"])
                    path = db.upload_media(ctx.get("clinic_id"), wa_id, data, mime) if data else None
                label = {"image": "📷 Photo", "video": "🎥 Video", "document": "📄 File", "sticker": "Sticker"}[msg_type]
                log_in(f"{label}: {caption}" if caption else f"[{label}]",
                       "image" if msg_type == "image" else "other", path)
                text = caption
                session["photo_saved"] = bool(path)
            else:
                log_in(f"[{msg_type}]", "other")   # location, contacts, unsupported...

            # ---- staff in control? then the bot stays silent
            if not staff_gate(from_number, session, conv, text):
                return

            # ---- bot replies
            if button_id:
                handle_message(from_number, "", button_id=button_id)
            elif msg_type == "text":
                handle_message(from_number, text)
            elif msg_type == "audio":
                if unclear_voice:
                    send_text_message(from_number, t(session, VOICE_UNCLEAR_EN, VOICE_UNCLEAR_AR))
                else:
                    handle_message(from_number, text, is_voice=True)
            else:
                reply_to_media(from_number, session, msg_type, text)
        except Exception as e:
            print(f"Error processing message: {e}")
            import traceback
            traceback.print_exc()


@app.route("/webhook", methods=["POST"])
def receive_message():
    data = request.get_json(silent=True) or {}
    print(f"Incoming: {json.dumps(data)[:2000]}")
    try:
        value = data["entry"][0]["changes"][0]["value"]
        if "messages" not in value:
            return jsonify({"status": "ok"}), 200
        message = value["messages"][0]
        pnid = (value.get("metadata") or {}).get("phone_number_id")
        if already_processed(message.get("id")):
            print(f"Duplicate webhook skipped: {message.get('id')}")
            return jsonify({"status": "ok"}), 200
        th = threading.Thread(target=process_message, args=(message, pnid))
        th.daemon = True
        th.start()
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
    return jsonify({"status": "ok"}), 200


@app.route("/", methods=["GET"])
def home():
    return "RapidNexTech WhatsApp Bot (Dubai clinic demo, EN/AR, text + voice notes) is running 🚀", 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
