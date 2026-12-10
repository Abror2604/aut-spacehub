import csv
import io
import os
import secrets
import time
import threading
import uuid
from datetime import datetime
from typing import Dict, List, Optional
import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from .auth import get_current_user, require_admin, require_club_leader
from .availability import is_new_year_closed, FALL_CLASSES_END_DATE, check_capacity_available, compute_peak_occupancy, compute_room_availability, get_room_blocking_events, is_interval_free, to_mins
from .config import (
    APP_TIMEZONE,
    MAX_CLUB_RESERVATION_MINUTES,
    MAX_STUDENT_RESERVATION_MINUTES,
    MIN_RESERVATION_MINUTES,
    TIMEZONE_NAME,
)
from .database import get_connection, init_db, now_tashkent_iso, transaction
from .schemas import (
    AdminClubLeaderApprove,
    AdminEventReview,
    AdminRoomBlockCreate,
    AdminRoomCapacityUpdate,
    AdminRoomCreate,
    AdminSettingsUpdate,
    AdminRoomPermissionUpdate,
    AdminScheduleCreate,
    AdminSessionCreate,
    ClubEventCreate,
    ClubEventUpdate,
    SessionJoinRequest,
    StudentReservationCreate,
    UserPrivacyUpdate,
    ClubLeaderSelfCreateClub,
    AdminWhitelistAdd,
    UserStudyProfileUpdate,
)

from .config import ALLOWED_ORIGINS

app = FastAPI(title="AUT SpaceHub API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Telegram-Init-Data", "X-Admin-Token", "X-Demo-Telegram-Id"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=()")
    return response


def _live_bot_token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _live_app_url() -> str:
    url = (
        os.getenv("MINI_APP_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or "https://aut-spacehub.onrender.com"
    ).strip().rstrip("/")
    return url


def _tg_api_call(method: str, payload: dict):
    token = _live_bot_token()
    if not token:
        return None
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload,
            timeout=6.0,
        )
        return resp.json() if resp.status_code == 200 else None
    except Exception:
        return None


def _tg_send_document(chat_id: int, filename: str, content_bytes: bytes, mime_type: str, caption: str = "") -> bool:
    token = _live_bot_token()
    if not token or not chat_id:
        return False
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": str(int(chat_id)), "caption": caption},
            files={"document": (filename, content_bytes, mime_type)},
            timeout=15.0,
        )
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception:
        return False


def _send_telegram_message_async(chat_id: int, text: str, include_open_btn: bool = True):
    token = _live_bot_token()
    if not token or not chat_id:
        return
    payload = {
        "chat_id": int(chat_id),
        "text": text,
        "parse_mode": "HTML",
    }
    if include_open_btn:
        app_url = _live_app_url()
        if app_url.startswith("https://"):
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "🏫 Open AUT SpaceHub", "web_app": {"url": app_url}}]
                ]
            }
    threading.Thread(target=_tg_api_call, args=("sendMessage", payload), daemon=True).start()


def _send_extension_reminder_async(chat_id: int, res_id: int, room_name: str, end_time: str, max_hours: int):
    token = _live_bot_token()
    if not token or not chat_id:
        return
    payload = {
        "chat_id": int(chat_id),
        "text": (
            f"⏰ <b>15-Minute Reminder</b>\n\n"
            f"Your booking in <b>{room_name}</b> ends at <b>{end_time}</b>.\n"
            f"Tap below to extend for up to <b>+{max_hours}h</b> (if seats are free), "
            f"otherwise your seat will automatically become free at {end_time}."
        ),
        "parse_mode": "HTML",
        "reply_markup": {
            "inline_keyboard": [
                [{"text": f"🔄 Extend Booking (+{max_hours}h)", "callback_data": f"ext_{res_id}"}]
            ]
        },
    }
    threading.Thread(target=_tg_api_call, args=("sendMessage", payload), daemon=True).start()


def _register_telegram_webhook():
    token = _live_bot_token()
    app_url = _live_app_url()
    if not token or not app_url.startswith("https://"):
        return
    _tg_api_call("setWebhook", {"url": f"{app_url}/telegram/webhook", "drop_pending_updates": False})
    _tg_api_call(
        "setMyCommands",
        {
            "commands": [
                {"command": "start", "description": "Open AUT SpaceHub"},
                {"command": "rooms", "description": "Check free rooms right now"},
                {"command": "bookings", "description": "View your active bookings"},
                {"command": "help", "description": "How to use AUT SpaceHub"},
            ]
        },
    )


@app.on_event("startup")
def on_startup():
    conn = init_db(seed=True)
    for alter_sql in (
        "ALTER TABLE room_reservations ADD COLUMN checked_in_at TEXT",
        "ALTER TABLE room_reservations ADD COLUMN is_exclusive INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            conn.execute(alter_sql)
        except Exception:
            pass
    try:
        conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES ('max_group_seats', '6')")
    except Exception:
        pass
    conn.close()
    if _live_bot_token() and _live_app_url().startswith("https://"):
        threading.Thread(target=_register_telegram_webhook, daemon=True).start()
    if os.getenv("DISABLE_EXPIRY_LOOP", "false").lower() != "true":
        threading.Thread(target=_campus_hours_expiry_loop, daemon=True).start()


def _queue_notification(conn, user_id: int, event_key: str, notif_type: str, title: str, message: str):
    cur = conn.execute(
        """INSERT OR IGNORE INTO notifications (user_id, event_key, notif_type, title, message, is_sent, created_at)
           VALUES (?, ?, ?, ?, ?, 0, ?)""",
        (user_id, event_key, notif_type, title, message, now_tashkent_iso()),
    )
    if cur.rowcount and _live_bot_token():
        u = conn.execute("SELECT telegram_id FROM users WHERE id = ?", (user_id,)).fetchone()
        if u and u["telegram_id"]:
            _send_telegram_message_async(
                u["telegram_id"],
                f"<b>{title}</b>\n{message}",
                include_open_btn=True,
            )


def _log_admin(conn, admin_user_id: int, action_type: str, target_entity: str, target_id: str, details: str = ""):
    conn.execute(
        """INSERT INTO admin_actions (admin_user_id, action_type, target_entity, target_id, details, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (admin_user_id, action_type, target_entity, str(target_id), details, now_tashkent_iso()),
    )


def _get_setting(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM platform_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _default_tashkent_date_time():
    now = datetime.now(APP_TIMEZONE)
    return now.date().isoformat(), now.strftime("%H:%M")


def compute_check_in_deadline(res_date: str, start_time: str, end_time: str, grace_minutes: int = 15) -> str:
    """Calculate check-in deadline in Asia/Tashkent, capped at end_time for short reservations."""
    s_m = to_mins(start_time)
    e_m = to_mins(end_time)
    d_m = min(s_m + max(1, int(grace_minutes)), e_m)
    hh, mm = d_m // 60, d_m % 60
    return f"{res_date}T{hh:02d}:{mm:02d}:00+05:00"


def sweep_expired_reservations(conn, now_iso_override: Optional[str] = None) -> int:
    """
    Idempotent DB-backed auto-cancellation for missed check-ins (no-show) + completion of finished checked-in bookings.
    Survives server restarts because every reservation stores its persistent check_in_deadline in the DB.
    """
    now_iso = now_iso_override or now_tashkent_iso()
    today_str = now_iso[:10]
    now_hhmm = now_iso[11:16]
    expired_count = 0

    with transaction(conn):
        overdue = conn.execute(
            """SELECT rr.id, rr.user_id, rr.room_id, rr.booking_code, rr.reservation_date, rr.start_time, rr.end_time, r.name AS room_name
               FROM room_reservations rr JOIN rooms r ON r.id = rr.room_id
               WHERE rr.status = 'confirmed'
                 AND rr.checked_in_at IS NULL
                 AND rr.check_in_deadline IS NOT NULL
                 AND rr.check_in_deadline <= ?""",
            (now_iso,),
        ).fetchall()

        for row in overdue:
            cur = conn.execute(
                """UPDATE room_reservations
                   SET status = 'no_show', cancelled_at = ?, cancellation_reason = 'Missed check-in deadline (no-show)', updated_at = ?
                   WHERE id = ? AND status = 'confirmed' AND checked_in_at IS NULL""",
                (now_iso, now_iso, row["id"]),
            )
            if cur.rowcount:
                expired_count += 1
                _queue_notification(
                    conn,
                    row["user_id"],
                    f"res_noshow_{row['id']}",
                    "booking_no_show",
                    "Reservation Auto-Cancelled (No-Show)",
                    f"Your booking {row['booking_code']} in {row['room_name']} ({row['reservation_date']} {row['start_time']}–{row['end_time']}) was released because check-in was missed.",
                )

        # Transition ALL finished active bookings to 'completed' so seats immediately show as Free
        conn.execute(
            """UPDATE room_reservations
               SET status = 'completed', updated_at = ?
               WHERE status IN ('confirmed', 'checked_in')
                 AND (reservation_date < ? OR (reservation_date = ? AND end_time <= ?))""",
            (now_iso, today_str, today_str, now_hhmm),
        )

        # Send 15-minute expiry reminder with 1-tap Extend button in Telegram
        max_hrs = int(_get_setting(conn, "max_booking_hours", "2"))
        now_m = to_mins(now_hhmm)
        expiring_rows = conn.execute(
            """SELECT rr.id, rr.user_id, rr.end_time, r.name AS room_name, u.telegram_id
               FROM room_reservations rr
               JOIN rooms r ON r.id = rr.room_id
               JOIN users u ON u.id = rr.user_id
               WHERE rr.reservation_date = ?
                 AND rr.status IN ('confirmed', 'checked_in')
                 AND COALESCE(rr.expiry_reminder_sent, 0) = 0""",
            (today_str,),
        ).fetchall()
        reminders_to_send = []
        for er in expiring_rows:
            rem_mins = to_mins(er["end_time"]) - now_m
            if 0 < rem_mins <= 15:
                conn.execute("UPDATE room_reservations SET expiry_reminder_sent = 1 WHERE id = ?", (er["id"],))
                _queue_notification(
                    conn,
                    er["user_id"],
                    f"res_exp15_{er['id']}_{er['end_time']}",
                    "booking_expiring_soon",
                    "Booking Ending in 15 Minutes",
                    f"Your booking in {er['room_name']} ends at {er['end_time']}. Extend now or your seat will auto-release.",
                )
                if er["telegram_id"] and str(er["telegram_id"]).isdigit():
                    reminders_to_send.append((int(er["telegram_id"]), er["id"], er["room_name"], er["end_time"], max_hrs))
    for chat_id_r, rid_r, rname_r, et_r, mh_r in reminders_to_send:
        _send_extension_reminder_async(chat_id_r, rid_r, rname_r, et_r, mh_r)
    return expired_count



def _thanksgiving_date_str(year: int) -> str:
    """Return YYYY-MM-DD for U.S. Thanksgiving (4th Thursday of November)."""
    from datetime import date
    nov1 = date(year, 11, 1)
    # Thursday is weekday() == 3
    days_to_first_thu = (3 - nov1.weekday()) % 7
    day = 1 + days_to_first_thu + 21
    return f"{year:04d}-11-{day:02d}"


def get_holiday_calendar(conn, year: int) -> List[Dict]:
    ramadan_dt = _get_setting(conn, "ramadan_hayit_date", "2027-03-10")
    kurban_dt = _get_setting(conn, "kurban_hayit_date", "2027-05-17")
    return [
        {
            "key": "new_year", "name": "New Year's Day (Yangi Yil)", "region": "UZ & US",
            "date": f"{year:04d}-01-01",
            "message": "🎉 <b>Happy New Year!</b>\n\nWishing all AUT students, faculty, and staff a bright, healthy, and successful year ahead! ✨\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "defenders_day", "name": "Defenders of the Motherland Day", "region": "Uzbekistan",
            "date": f"{year:04d}-01-14",
            "message": "🇺🇿 <b>Happy Defenders of the Motherland Day!</b>\n\nWarm wishes of peace, strength, and pride to all defenders and everyone at AUT!\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "valentines_day", "name": "Valentine's Day", "region": "US & Global",
            "date": f"{year:04d}-02-14",
            "message": "❤️ <b>Happy Valentine's Day!</b>\n\nWishing you warmth, kindness, and great moments with friends and loved ones today!\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "womens_day", "name": "International Women's Day", "region": "Uzbekistan & Global",
            "date": f"{year:04d}-03-08",
            "message": "🌷 <b>Happy International Women's Day!</b>\n\nCelebrating the inspiring women students, professors, and staff across AUT. Wishing you joy and success! 💐\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "ramadan_hayit", "name": "Ramadan Hayit (Eid al-Fitr)", "region": "Uzbekistan",
            "date": ramadan_dt,
            "message": "🌙 <b>Ramadan Hayit Mubarak!</b>\n\nWishing peace, happiness, and abundant blessings to you and your loved ones.\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "navruz", "name": "Navruz", "region": "Uzbekistan",
            "date": f"{year:04d}-03-21",
            "message": "🌸 <b>Happy Navruz! (Navro'z Muborak!)</b>\n\nMay this spring bring fresh energy, renewal, prosperity, and joy to the entire AUT community! 🌿\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "remembrance_day", "name": "Day of Remembrance and Honor", "region": "Uzbekistan",
            "date": f"{year:04d}-05-09",
            "message": "🕊️ <b>Day of Remembrance and Honor</b>\n\nHonoring the courage, sacrifice, and legacy of past generations with gratitude and respect.\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "kurban_hayit", "name": "Kurban Hayit (Eid al-Adha)", "region": "Uzbekistan",
            "date": kurban_dt,
            "message": "🌙 <b>Kurban Hayit Mubarak!</b>\n\nWishing you, your family, and friends peace, harmony, and joyful celebrations.\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "us_independence", "name": "U.S. Independence Day (4th of July)", "region": "USA",
            "date": f"{year:04d}-07-04",
            "message": "🇺🇸 <b>Happy 4th of July!</b>\n\nWarm Independence Day wishes from the American University of Technology community! 🎆\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "uz_independence", "name": "Independence Day of Uzbekistan", "region": "Uzbekistan",
            "date": f"{year:04d}-09-01",
            "message": "🇺🇿 <b>Happy Independence Day of Uzbekistan! (Mustaqillik Kuni Muborak!)</b>\n\nWishing our country continued peace, progress, and prosperity! ✨\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "teachers_day", "name": "Teachers' and Mentors' Day", "region": "Uzbekistan",
            "date": f"{year:04d}-10-01",
            "message": "🎓 <b>Happy Teachers' and Mentors' Day!</b>\n\nThank you to every professor and mentor at AUT for guiding, inspiring, and shaping our future! 🌟\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "halloween", "name": "Halloween", "region": "USA",
            "date": f"{year:04d}-10-31",
            "message": "🎃 <b>Happy Halloween!</b>\n\nHave a fun, spooky, and creative day around campus — don't forget to book your study room! 👻\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "students_day", "name": "International Students' Day", "region": "Global & Campus",
            "date": f"{year:04d}-11-17",
            "message": "🎒 <b>Happy International Students' Day!</b>\n\nCelebrating every AUT student working hard toward big dreams — keep shining! 🚀\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "thanksgiving", "name": "Thanksgiving Day", "region": "USA",
            "date": _thanksgiving_date_str(year),
            "message": "🦃 <b>Happy Thanksgiving!</b>\n\nWishing the AUT community a warm day filled with gratitude, good company, and rest! 🍂\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "constitution_day", "name": "Constitution Day of Uzbekistan", "region": "Uzbekistan",
            "date": f"{year:04d}-12-08",
            "message": "🇺🇿 <b>Happy Constitution Day of Uzbekistan!</b>\n\nWishing everyone at AUT peace, justice, and continued success! ✨\n— <i>AUT SpaceHub</i>",
        },
        {
            "key": "christmas", "name": "Christmas Day", "region": "USA & Global",
            "date": f"{year:04d}-12-25",
            "message": "🎄 <b>Merry Christmas!</b>\n\nWishing warmth, peace, and joyful holidays to everyone celebrating across the AUT community! ✨\n— <i>AUT SpaceHub</i>",
        },
    ]


def get_upcoming_holiday_calendar(conn, today_str: str) -> List[Dict]:
    """Return every holiday with its NEXT upcoming date (rolling past dates to next year), sorted chronologically."""
    year = int(today_str[:4])
    this_yr = {h["key"]: h for h in get_holiday_calendar(conn, year)}
    next_yr = {h["key"]: h for h in get_holiday_calendar(conn, year + 1)}
    upcoming = []
    for key, h in this_yr.items():
        if h["date"] < today_str and next_yr[key]["date"] >= today_str:
            upcoming.append(next_yr[key])
        else:
            upcoming.append(h)
    upcoming.sort(key=lambda x: x["date"])
    return upcoming


def _broadcast_holiday_to_users(conn, holiday: Dict, broadcast_year: int) -> int:
    rows = conn.execute("SELECT DISTINCT telegram_id FROM users WHERE telegram_id IS NOT NULL").fetchall()
    chat_ids = [int(r["telegram_id"]) for r in rows if str(r["telegram_id"]).isdigit()]
    sent_cnt = 0
    for cid in chat_ids:
        msg_payload = {
            "chat_id": cid,
            "text": holiday["message"],
            "parse_mode": "HTML",
        }
        if holiday.get("reply_markup"):
            msg_payload["reply_markup"] = holiday["reply_markup"]
        res = _tg_api_call("sendMessage", msg_payload)
        if res and res.get("ok"):
            sent_cnt += 1
        time.sleep(0.05)
    with transaction(conn):
        conn.execute(
            """INSERT INTO holiday_broadcast_log (holiday_key, broadcast_year, sent_count, sent_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(holiday_key, broadcast_year) DO UPDATE SET sent_count = excluded.sent_count, sent_at = excluded.sent_at""",
            (holiday["key"], broadcast_year, sent_cnt, now_tashkent_iso()),
        )
    return sent_cnt


def check_and_send_holiday_greetings(conn, now_iso_override: Optional[str] = None) -> int:
    """Automatically sends warm holiday greetings in Telegram between 09:00 and 12:00 Tashkent, once per holiday/year."""
    now_iso = now_iso_override or now_tashkent_iso()
    today_str = now_iso[:10]
    now_hhmm = now_iso[11:16]
    mins = to_mins(now_hhmm)
    # Only auto-broadcast in the morning window (09:00-12:00) so late-night deploys never disturb students
    if not (9 * 60 <= mins <= 12 * 60):
        return 0
    year = int(today_str[:4])
    holidays = get_holiday_calendar(conn, year)
    total_sent = 0
    for h in holidays:
        if h["date"] != today_str:
            continue
        already = conn.execute(
            "SELECT id FROM holiday_broadcast_log WHERE holiday_key = ? AND broadcast_year = ?",
            (h["key"], year),
        ).fetchone()
        if already:
            continue
        total_sent += _broadcast_holiday_to_users(conn, h, year)
    # One-time scheduled support & share note: Wednesday, Dec 9, 2026 at 09:30 AM Tashkent
    if today_str == "2026-12-09" and mins >= 9 * 60 + 30:
        promo_key = "support_share_2026_12_09"
        already_promo = conn.execute(
            "SELECT id FROM holiday_broadcast_log WHERE holiday_key = ? AND broadcast_year = 2026",
            (promo_key,),
        ).fetchone()
        if not already_promo:
            promo = {
                "key": promo_key,
                "message": (
                    "👋 <b>Hi from AUT SpaceHub!</b>\n\n"
                    "Thanks for trying out <b>@aut_spacehub_bot</b> to check free classrooms and your daily class rooms at AUT!\n\n"
                    "We're getting ready to make it official across campus — if you find it useful, sharing "
                    "<b>@aut_spacehub_bot</b> with your classmates and AUT group chats would be a huge support for us. 🙌\n\n"
                    "— <i>AUT SpaceHub Team</i>"
                ),
                "reply_markup": {
                    "inline_keyboard": [
                        [{
                            "text": "📤 Share @aut_spacehub_bot with AUT Friends",
                            "url": "https://t.me/share/url?url=https%3A%2F%2Ft.me%2Faut_spacehub_bot&text=Check%20out%20AUT%20SpaceHub%20%E2%80%94%20find%20free%20study%20rooms%20and%20your%20class%20rooms%20at%20AUT!",
                        }]
                    ]
                },
            }
            total_sent += _broadcast_holiday_to_users(conn, promo, 2026)
    return total_sent


def _campus_hours_expiry_loop():
    """Runs every 60s ONLY during campus hours (08:00-21:15 Tashkent) so Neon Free sleeps overnight."""
    while True:
        time.sleep(60)
        try:
            _, hhmm = _default_tashkent_date_time()
            mins = to_mins(hhmm)
            if 8 * 60 <= mins <= 21 * 60 + 15:
                c = get_connection()
                try:
                    sweep_expired_reservations(c)
                    check_and_send_holiday_greetings(c)
                finally:
                    c.close()
        except Exception:
            pass


def _perform_room_qr_checkin(conn, user: Dict, qr_token: str, now_iso_override: Optional[str] = None) -> Dict:
    """Validates a physical room QR token against the student's eligible reservation."""
    sweep_expired_reservations(conn, now_iso_override=now_iso_override)
    room = conn.execute("SELECT * FROM rooms WHERE qr_token = ? AND is_active = 1", (qr_token,)).fetchone()
    if not room:
        return {"ok": False, "code": 404, "message": "Invalid or expired room QR code."}

    now_iso = now_iso_override or now_tashkent_iso()
    today_str = now_iso[:10]
    now_m = to_mins(now_iso[11:16])

    # Check if already checked in to this room right now
    already = conn.execute(
        """SELECT id, booking_code, start_time, end_time FROM room_reservations
           WHERE user_id = ? AND room_id = ? AND reservation_date = ? AND status = 'checked_in'""",
        (user["id"], room["id"], today_str),
    ).fetchall()
    for a in already:
        if to_mins(a["start_time"]) - 15 <= now_m < to_mins(a["end_time"]):
            return {
                "ok": False,
                "code": 409,
                "message": f"You already checked in to {room['name']} ({a['start_time']}–{a['end_time']}, Code: {a['booking_code']}).",
            }

    # Find eligible confirmed reservation for THIS room today
    rows = conn.execute(
        """SELECT * FROM room_reservations
           WHERE user_id = ? AND room_id = ? AND reservation_date = ? AND status = 'confirmed'
           ORDER BY start_time""",
        (user["id"], room["id"], today_str),
    ).fetchall()

    for r in rows:
        s_m = to_mins(r["start_time"])
        e_m = to_mins(r["end_time"])
        deadline_iso = r["check_in_deadline"] or compute_check_in_deadline(today_str, r["start_time"], r["end_time"], 15)
        if now_m < s_m - 15:
            open_m = max(0, s_m - 15)
            return {
                "ok": False,
                "code": 400,
                "message": f"Too early to check in for {room['name']} ({r['start_time']}–{r['end_time']}). Check-in opens at {open_m // 60:02d}:{open_m % 60:02d}.",
            }
        if now_iso <= deadline_iso and now_m < e_m:
            with transaction(conn):
                cur = conn.execute(
                    """UPDATE room_reservations
                       SET status = 'checked_in', checked_in_at = ?, updated_at = ?
                       WHERE id = ? AND status = 'confirmed'""",
                    (now_iso, now_iso, r["id"]),
                )
                if not cur.rowcount:
                    return {"ok": False, "code": 409, "message": "Reservation already checked in or cancelled."}
                _queue_notification(
                    conn,
                    user["id"],
                    f"res_qr_checkin_{r['id']}",
                    "booking_checked_in",
                    "QR Check-In Confirmed",
                    f"Checked in to {room['name']} ({today_str} {r['start_time']}–{r['end_time']}). Code: {r['booking_code']}",
                )
            return {
                "ok": True,
                "code": 200,
                "reservation_id": r["id"],
                "room_id": room["id"],
                "room_name": room["name"],
                "message": f"✅ Checked in to {room['name']} ({r['start_time']}–{r['end_time']})! Enjoy your study session.",
            }

    # Check if student has a confirmed booking in a DIFFERENT room today to give helpful guidance
    other = conn.execute(
        """SELECT room_id, start_time, end_time FROM room_reservations
           WHERE user_id = ? AND reservation_date = ? AND status = 'confirmed' ORDER BY start_time LIMIT 1""",
        (user["id"], today_str),
    ).fetchone()
    if other:
        return {
            "ok": False,
            "code": 400,
            "message": f"Wrong room QR! Your booking today is in Room {other['room_id']} ({other['start_time']}–{other['end_time']}), not {room['name']}.",
        }

    return {"ok": False, "code": 404, "message": f"No active reservation found for you in {room['name']} right now."}



# ---------------------------------------------------------------------------
# STATIC MINI APP & ADMIN PANEL ROUTES
# ---------------------------------------------------------------------------
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


@app.get("/", response_class=HTMLResponse)
def serve_mini_app():
    path = os.path.join(BASE_DIR, "frontend", "index.html")
    if os.path.exists(path):
        return FileResponse(path, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    return HTMLResponse("<h1>AUT SpaceHub API Running</h1>")


@app.get("/admin", response_class=HTMLResponse)
def serve_admin_panel():
    path = os.path.join(BASE_DIR, "admin", "index.html")
    if os.path.exists(path):
        return FileResponse(path, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    return HTMLResponse("<h1>AUT SpaceHub Admin Panel</h1>")


# ---------------------------------------------------------------------------
# HEALTH & CURRENT USER PROFILE
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"status": "ok", "timezone": TIMEZONE_NAME, "service": "AUT SpaceHub"}


@app.get("/api/me")
def get_me(user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        notifs = [
            dict(n)
            for n in conn.execute(
                "SELECT id, notif_type, title, message, created_at FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                (user["id"],),
            ).fetchall()
        ]
        demo_mode = _get_setting(conn, "demo_mode", "true") == "true"
        schedule_term = _get_setting(conn, "schedule_term", "AUT Fall 2026 (Demonstration Data)")
        return {
            "user": user,
            "demo_mode": demo_mode,
            "schedule_term": schedule_term,
            "timezone": TIMEZONE_NAME,
            "notifications": notifs,
            "is_new_year_closed": is_new_year_closed(now_tashkent_iso()[:10]),
            "cohort_catalog": COHORT_CATALOG,
            "my_classes": [
                dict(c)
                for c in (
                    conn.execute(
                        """SELECT cs.room_id, r.name AS room_name, r.floor, cs.day_of_week,
                                  cs.start_time, cs.end_time, cs.course_title, cs.instructor
                           FROM classroom_schedules cs
                           JOIN rooms r ON r.id = cs.room_id
                           WHERE cs.course_title LIKE ?
                           ORDER BY CASE cs.day_of_week
                             WHEN 'Monday' THEN 1 WHEN 'Tuesday' THEN 2 WHEN 'Wednesday' THEN 3
                             WHEN 'Thursday' THEN 4 WHEN 'Friday' THEN 5 ELSE 6 END, cs.start_time""",
                        (f"%({user.get('study_cohort')})%",),
                    ).fetchall()
                    if user.get("study_cohort") and now_tashkent_iso()[:10] <= FALL_CLASSES_END_DATE
                    else []
                )
            ],
            "max_group_seats": int(_get_setting(conn, "max_group_seats", "6")),
            "max_booking_hours": int(_get_setting(conn, "max_booking_hours", "2")),
            "weekend_open_time": _get_setting(conn, "weekend_open_time", "08:00"),
            "weekend_close_time": _get_setting(conn, "weekend_close_time", "21:00"),
            "check_in_grace_minutes": int(_get_setting(conn, "check_in_grace_minutes", "15")),
            "sessions": [dict(s) for s in conn.execute("SELECT s.*, r.name AS room_name FROM study_sessions s JOIN rooms r ON s.room_id=r.id WHERE s.status='active' ORDER BY s.session_date, s.start_time").fetchall()],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------


@app.patch("/api/me/privacy")
def update_my_privacy(payload: UserPrivacyUpdate, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with transaction(conn):
            val = 1 if payload.show_name_in_occupancy else 0
            conn.execute("UPDATE users SET show_name_in_occupancy = ? WHERE id = ?", (val, user["id"]))
            return {"show_name_in_occupancy": bool(val)}
    finally:
        conn.close()


COHORT_CATALOG = [
    {"year": "1st Year (2026 Intake)", "cohorts": ["Sec 1", "Sec 2", "Sec 3", "Sec 4", "Sec 5", "Sec 7", "Sec 8", "Sec 10", "Sec 11"]},
    {"year": "2nd Year (2025 Intake)", "cohorts": ["Int. Trade", "BA Sec A", "BA Sec B", "Bus & Tech", "Tourism", "CS 2025", "SE 2025", "Data Sci", "Ind. Eng"]},
    {"year": "3rd Year (2024 Intake)", "cohorts": ["Int. Trade 2024", "SE 2024"]},
    {"year": "Master's (Graduate)", "cohorts": ["M.S. SE"]},
]


@app.patch("/api/me/study-profile")
def update_my_study_profile(payload: UserStudyProfileUpdate, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with transaction(conn):
            yr = payload.study_year.strip()
            coh = payload.study_cohort.strip()
            conn.execute(
                "UPDATE users SET study_year = ?, study_cohort = ? WHERE id = ?",
                (yr, coh, user["id"]),
            )
            return {"study_year": yr, "study_cohort": coh}
    finally:
        conn.close()

# STUDENT: ROOMS & AUTHORITATIVE AVAILABILITY
# ---------------------------------------------------------------------------
@app.get("/api/rooms")
def list_rooms(
    date: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    time: Optional[str] = Query(default=None, description="HH:MM in Asia/Tashkent"),
    available_now: bool = Query(default=False),
    min_duration_minutes: int = Query(default=0, ge=0),
    min_capacity: int = Query(default=0, ge=0),
    floor: Optional[int] = Query(default=None),
    building: Optional[str] = Query(default=None),
    include_club_only: bool = Query(default=False),
    user: Dict = Depends(get_current_user),
):
    d_str, t_str = _default_tashkent_date_time()
    target_date = date or d_str
    check_time = time or t_str

    conn = get_connection()
    try:
        sweep_expired_reservations(conn)
        rows = conn.execute(
            """SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes, p.notes AS perm_notes
               FROM rooms r JOIN room_permissions p ON r.id = p.room_id
               WHERE r.is_active = 1 ORDER BY r.floor, r.id"""
        ).fetchall()

        results = []
        for r in rows:
            # Ordinary students do not book club_only rooms; show only student_only & shared unless requested
            if not include_club_only and r["access_mode"] == "club_only":
                continue
            if min_capacity and r["capacity"] < min_capacity:
                continue
            if floor is not None and r["floor"] != floor:
                continue
            if building and building.lower() not in r["building"].lower():
                continue

            avail = compute_room_availability(conn, r, r, target_date, check_time)
            avail["student_bookable"] = r["access_mode"] in ("student_only", "shared")
            avail["club_bookable"] = r["access_mode"] in ("club_only", "shared")

            if available_now and avail["status"] not in ("available", "closing_soon"):
                continue
            if min_duration_minutes > 0 and avail["remaining_minutes"] < min_duration_minutes:
                continue
            results.append(avail)

        return {
            "date": target_date,
            "checked_at": check_time,
            "timezone": TIMEZONE_NAME,
            "count": len(results),
            "rooms": results,
        }
    finally:
        conn.close()


@app.get("/api/rooms/{room_id}/availability")
def get_room_detail(
    room_id: str,
    date: Optional[str] = Query(default=None),
    time: Optional[str] = Query(default=None),
    user: Dict = Depends(get_current_user),
):
    d_str, t_str = _default_tashkent_date_time()
    target_date = date or d_str
    check_time = time or t_str

    conn = get_connection()
    try:
        r = conn.execute(
            """SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes, p.notes AS perm_notes
               FROM rooms r JOIN room_permissions p ON r.id = p.room_id
               WHERE r.id = ?""",
            (room_id,),
        ).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Room not found.")
        avail = compute_room_availability(conn, r, r, target_date, check_time)
        avail["student_bookable"] = r["access_mode"] in ("student_only", "shared")
        avail["club_bookable"] = r["access_mode"] in ("club_only", "shared")
        return avail
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# STUDENT: MAKE & CANCEL ROOM RESERVATION (WITH CONCURRENCY LOCK)
# ---------------------------------------------------------------------------
@app.post("/api/reservations", status_code=201)
def create_student_reservation(payload: StudentReservationCreate, user: Dict = Depends(get_current_user)):
    dur = to_mins(payload.end_time) - to_mins(payload.start_time)
    if dur < MIN_RESERVATION_MINUTES:
        raise HTTPException(status_code=400, detail=f"Minimum reservation duration is {MIN_RESERVATION_MINUTES} minutes.")
    if dur > MAX_STUDENT_RESERVATION_MINUTES:
        raise HTTPException(status_code=400, detail=f"Maximum student reservation is {MAX_STUDENT_RESERVATION_MINUTES} minutes.")

    conn = get_connection()
    try:
        with transaction(conn):
            r = conn.execute(
                """SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes
                   FROM rooms r JOIN room_permissions p ON r.id = p.room_id
                   WHERE r.id = ? AND r.is_active = 1""",
                (payload.room_id,),
            ).fetchone()
            if not r:
                raise HTTPException(status_code=404, detail="Room not found.")
            if r["access_mode"] not in ("student_only", "shared"):
                raise HTTPException(
                    status_code=403,
                    detail=f"Room {r['name']} is designated as '{r['access_mode']}' and cannot be reserved for ordinary student study.",
                )
            max_hours = int(_get_setting(conn, "max_booking_hours", "2"))
            if dur > max_hours * 60:
                raise HTTPException(
                    status_code=400,
                    detail=f"Bookings are limited to {max_hours} hours at a time. You will get a 15-minute reminder to extend if seats remain free.",
                )
            max_group = int(_get_setting(conn, "max_group_seats", "6"))
            if payload.expected_attendees > max_group:
                raise HTTPException(
                    status_code=400,
                    detail=f"Group bookings are limited to {max_group} seats per reservation (configurable by Admin).",
                )
            if payload.expected_attendees > r["capacity"]:
                raise HTTPException(status_code=400, detail=f"Requested seats exceed room capacity ({r['capacity']}).")

            req_s = to_mins(payload.start_time)
            req_e = to_mins(payload.end_time)
            own_active = conn.execute(
                """SELECT room_id, start_time, end_time FROM room_reservations
                   WHERE user_id = ? AND reservation_date = ? AND status IN ('confirmed', 'checked_in', 'pending_approval')""",
                (user["id"], payload.reservation_date),
            ).fetchall()
            for o in own_active:
                if to_mins(o["start_time"]) < req_e and to_mins(o["end_time"]) > req_s:
                    raise HTTPException(
                        status_code=409,
                        detail=f"You already have an overlapping reservation in Room {o['room_id']} ({o['start_time']}–{o['end_time']}).",
                    )

            ok, reason, remaining_before = check_capacity_available(
                conn,
                r,
                r,
                payload.reservation_date,
                payload.start_time,
                payload.end_time,
                requested_seats=payload.expected_attendees,
                is_exclusive=False,
            )
            if not ok:
                raise HTTPException(status_code=409, detail=reason)

            ts = now_tashkent_iso()
            grace_min = int(_get_setting(conn, "check_in_grace_minutes", "15"))
            deadline_iso = compute_check_in_deadline(payload.reservation_date, payload.start_time, payload.end_time, grace_min)
            deadline_hhmm = deadline_iso[11:16]
            code = "AUT-" + uuid.uuid4().hex[:6].upper()
            cur = conn.execute(
                """INSERT INTO room_reservations
                   (booking_code, room_id, user_id, reservation_type, reservation_date, start_time, end_time,
                    purpose, expected_attendees, is_exclusive, status, check_in_deadline, created_at, updated_at)
                   VALUES (?, ?, ?, 'student_study', ?, ?, ?, ?, ?, 0, 'confirmed', ?, ?, ?)""",
                (
                    code,
                    r["id"],
                    user["id"],
                    payload.reservation_date,
                    payload.start_time,
                    payload.end_time,
                    payload.purpose,
                    payload.expected_attendees,
                    deadline_iso,
                    ts,
                    ts,
                ),
            )
            res_id = cur.lastrowid
            seats_txt = f"{payload.expected_attendees} seat{'s' if payload.expected_attendees != 1 else ''}"
            _queue_notification(
                conn,
                user["id"],
                f"res_confirm_{res_id}",
                "booking_confirmed",
                "Room Reservation Confirmed",
                f"{r['name']} ({seats_txt}) booked on {payload.reservation_date} ({payload.start_time}–{payload.end_time}). Code: {code}. Scan the room QR or check in by {deadline_hhmm} to keep your seat.",
            )
            return {
                "id": res_id,
                "booking_code": code,
                "room_id": r["id"],
                "room_name": r["name"],
                "reservation_date": payload.reservation_date,
                "start_time": payload.start_time,
                "end_time": payload.end_time,
                "seats_reserved": payload.expected_attendees,
                "room_capacity": int(r["capacity"]),
                "seats_remaining": max(0, remaining_before - payload.expected_attendees),
                "check_in_deadline": deadline_iso,
                "status": "confirmed",
            }
    finally:
        conn.close()


def _extend_reservation_in_db(conn, res_id: int, user_id: int) -> Dict:
    from .availability import get_effective_hours, check_capacity_available, to_hhmm
    with transaction(conn):
        rr = conn.execute(
            """SELECT rr.*, r.name AS room_name, r.capacity AS room_capacity, r.is_active AS room_active,
                      p.access_mode, p.open_time, p.close_time, p.buffer_minutes
               FROM room_reservations rr
               JOIN rooms r ON r.id = rr.room_id
               JOIN room_permissions p ON p.room_id = rr.room_id
               WHERE rr.id = ? AND rr.user_id = ?""",
            (res_id, user_id),
        ).fetchone()
        if not rr:
            return {"ok": False, "status_code": 404, "message": "Booking not found."}
        if rr["status"] not in ("confirmed", "checked_in"):
            return {"ok": False, "status_code": 400, "message": f"Cannot extend booking with status '{rr['status']}'."}
        max_hours = int(_get_setting(conn, "max_booking_hours", "2"))
        _, close_min = get_effective_hours(conn, rr, rr["reservation_date"])
        cur_end = to_mins(rr["end_time"])
        if cur_end >= close_min:
            return {"ok": False, "status_code": 409, "message": f"{rr['room_name']} closes at {to_hhmm(close_min)} — cannot extend further."}
        chosen_end = None
        for add_m in (max_hours * 60, 60, 30):
            cand = min(cur_end + add_m, close_min)
            if cand <= cur_end:
                continue
            ok, reason, _ = check_capacity_available(
                conn,
                {"id": rr["room_id"], "name": rr["room_name"], "capacity": rr["room_capacity"], "is_active": rr["room_active"]},
                rr,
                rr["reservation_date"],
                rr["end_time"],
                to_hhmm(cand),
                requested_seats=int(rr["expected_attendees"] or 1),
                is_exclusive=bool(rr["is_exclusive"]),
            )
            if ok:
                chosen_end = to_hhmm(cand)
                break
        if not chosen_end:
            return {"ok": False, "status_code": 409, "message": f"Cannot extend — {rr['room_name']} has a class or is full after {rr['end_time']}."}
        ts = now_tashkent_iso()
        conn.execute(
            "UPDATE room_reservations SET end_time = ?, expiry_reminder_sent = 0, updated_at = ? WHERE id = ?",
            (chosen_end, ts, res_id),
        )
        return {
            "ok": True,
            "status_code": 200,
            "reservation_id": res_id,
            "new_end_time": chosen_end,
            "message": f"✅ Extended! Your booking in {rr['room_name']} is now active until {chosen_end}.",
        }


@app.post("/api/reservations/{reservation_id}/extend")
def extend_student_reservation(reservation_id: int, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        res = _extend_reservation_in_db(conn, reservation_id, user["id"])
        if not res["ok"]:
            raise HTTPException(status_code=res["status_code"], detail=res["message"])
        return res
    finally:
        conn.close()


@app.post("/api/reservations/{reservation_id}/cancel")
def cancel_reservation(reservation_id: int, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with transaction(conn):
            row = conn.execute("SELECT * FROM room_reservations WHERE id = ?", (reservation_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Reservation not found.")
            if row["user_id"] != user["id"] and not user["is_admin"]:
                raise HTTPException(status_code=403, detail="You cannot cancel another user's booking.")
            if row["status"] == "cancelled":
                raise HTTPException(status_code=400, detail="Reservation is already cancelled.")

            ts = now_tashkent_iso()
            conn.execute("UPDATE room_reservations SET status = 'cancelled', cancelled_at = ?, cancellation_reason = 'Cancelled by user', updated_at = ? WHERE id = ?", (ts, ts, reservation_id))
            _queue_notification(
                conn,
                row["user_id"],
                f"res_cancel_{reservation_id}",
                "booking_cancelled",
                "Reservation Cancelled",
                f"Booking {row['booking_code']} (Room {row['room_id']}, {row['reservation_date']} {row['start_time']}–{row['end_time']}) was cancelled.",
            )
            return {"id": reservation_id, "status": "cancelled"}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# SESSIONS (QUIET STUDY, COLLABORATION & PUBLISHED CLUB EVENTS)
# ---------------------------------------------------------------------------
def _compute_check_in_status(res_date: str, start_time: str, end_time: str, checked_in_at: Optional[str]) -> str:
    if checked_in_at:
        return "checked_in"
    today_str, now_time = _default_tashkent_date_time()
    if res_date > today_str:
        return "upcoming"
    if res_date < today_str:
        return "missed"
    now_m = to_mins(now_time)
    start_m = to_mins(start_time)
    end_m = to_mins(end_time)
    if now_m < start_m - 15:
        return "upcoming"
    if now_m <= start_m + 15:
        return "open"
    if now_m < end_m:
        return "overdue"
    return "missed"


@app.post("/api/reservations/{reservation_id}/check-in")
def check_in_reservation(reservation_id: int, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with transaction(conn):
            row = conn.execute(
                """SELECT rr.*, r.name AS room_name
                   FROM room_reservations rr JOIN rooms r ON r.id = rr.room_id
                   WHERE rr.id = ?""",
                (reservation_id,),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Reservation not found.")
            if row["user_id"] != user["id"] and not user["is_admin"]:
                raise HTTPException(status_code=403, detail="You can only check in to your own reservation.")
            if row["status"] != "confirmed":
                raise HTTPException(status_code=400, detail="Only confirmed reservations can be checked in.")
            if row["checked_in_at"]:
                return {
                    "id": reservation_id,
                    "checked_in_at": row["checked_in_at"],
                    "check_in_status": "checked_in",
                    "message": "Already checked in.",
                }
            today_str, now_time = _default_tashkent_date_time()
            now_m = to_mins(now_time)
            start_m = to_mins(row["start_time"])
            end_m = to_mins(row["end_time"])
            if row["reservation_date"] > today_str or (row["reservation_date"] == today_str and now_m < start_m - 15):
                open_m = max(0, start_m - 15)
                open_str = f"{open_m // 60:02d}:{open_m % 60:02d}"
                raise HTTPException(
                    status_code=400,
                    detail=f"Check-in opens 15 minutes before start ({row['reservation_date']} at {open_str} Tashkent time).",
                )
            if row["reservation_date"] < today_str or (row["reservation_date"] == today_str and now_m >= end_m):
                raise HTTPException(status_code=400, detail="This reservation window has already ended.")
            ts = now_tashkent_iso()
            conn.execute("UPDATE room_reservations SET status = 'checked_in', checked_in_at = ?, updated_at = ? WHERE id = ?", (ts, ts, reservation_id))
            _queue_notification(
                conn,
                user["id"],
                f"res_checkin_{reservation_id}",
                "booking_checked_in",
                "Room Check-In Confirmed",
                f"Checked in to {row['room_name']} ({row['reservation_date']} {row['start_time']}–{row['end_time']}). Code: {row['booking_code']}",
            )
            return {
                "id": reservation_id,
                "checked_in_at": ts,
                "check_in_status": "checked_in",
                "room_name": row["room_name"],
            }
    finally:
        conn.close()


@app.get("/api/sessions")
def list_sessions(
    session_type: Optional[str] = Query(default=None),
    date: Optional[str] = Query(default=None),
    user: Dict = Depends(get_current_user),
):
    conn = get_connection()
    try:
        sql = """SELECT s.*, r.name AS room_name, r.floor
                 FROM study_sessions s JOIN rooms r ON s.room_id = r.id
                 WHERE s.status = 'active' AND s.is_public = 1 AND s.session_date >= ?"""
        params: List = [_default_tashkent_date_time()[0]]
        if session_type and session_type in ("quiet", "collaboration", "club_event"):
            sql += " AND s.session_type = ?"
            params.append(session_type)
        if date:
            sql += " AND s.session_date = ?"
            params.append(date)
        sql += " ORDER BY s.session_date, s.start_time"

        out = []
        for s in conn.execute(sql, params).fetchall():
            agg = conn.execute(
                """SELECT COALESCE(SUM(group_size), 0) AS seats, COUNT(*) AS groups
                   FROM session_registrations WHERE session_id = ? AND status = 'confirmed'""",
                (s["id"],),
            ).fetchone()
            my_reg = conn.execute(
                "SELECT id, group_size FROM session_registrations WHERE session_id = ? AND user_id = ? AND status = 'confirmed'",
                (s["id"], user["id"]),
            ).fetchone()
            seats_taken = agg["seats"]
            groups_taken = agg["groups"]
            seats_left = max(0, s["max_capacity"] - seats_taken)
            groups_left = max(0, s["max_groups"] - groups_taken) if s["max_groups"] else None
            is_full = seats_left < s["min_group_size"] or (groups_left is not None and groups_left == 0)

            out.append({
                "id": s["id"],
                "session_code": s["session_code"],
                "session_type": s["session_type"],
                "title": s["title"],
                "description": s["description"],
                "room_id": s["room_id"],
                "room_name": s["room_name"],
                "floor": s["floor"],
                "session_date": s["session_date"],
                "start_time": s["start_time"],
                "end_time": s["end_time"],
                "max_capacity": s["max_capacity"],
                "min_group_size": s["min_group_size"],
                "max_groups": s["max_groups"],
                "seats_taken": seats_taken,
                "seats_available": seats_left,
                "groups_available": groups_left,
                "is_full": is_full,
                "user_registered": my_reg is not None,
                "user_registration_id": my_reg["id"] if my_reg else None,
            })
        return {"sessions": out}
    finally:
        conn.close()


@app.post("/api/sessions/{session_id}/join", status_code=201)
def join_session(session_id: int, payload: SessionJoinRequest, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with transaction(conn):
            s = conn.execute("SELECT * FROM study_sessions WHERE id = ? AND status = 'active'", (session_id,)).fetchone()
            if not s:
                raise HTTPException(status_code=404, detail="Study session not found.")
            if not s["is_public"]:
                raise HTTPException(status_code=403, detail="This event is private to club members.")

            dup = conn.execute(
                "SELECT id FROM session_registrations WHERE session_id = ? AND user_id = ? AND status = 'confirmed'",
                (session_id, user["id"]),
            ).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail="You are already registered for this session.")

            if payload.group_size < s["min_group_size"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"This session requires at least {s['min_group_size']} students per group.",
                )

            agg = conn.execute(
                """SELECT COALESCE(SUM(group_size), 0) AS seats, COUNT(*) AS groups
                   FROM session_registrations WHERE session_id = ? AND status = 'confirmed'""",
                (session_id,),
            ).fetchone()
            if agg["seats"] + payload.group_size > s["max_capacity"]:
                raise HTTPException(status_code=409, detail="Session is full or does not have enough seats remaining.")
            if s["max_groups"] is not None and agg["groups"] + 1 > s["max_groups"]:
                raise HTTPException(status_code=409, detail="No group slots remaining in this collaboration session.")

            ts = now_tashkent_iso()
            cur = conn.execute(
                """INSERT INTO session_registrations (session_id, user_id, group_size, notes, status, created_at)
                   VALUES (?, ?, ?, ?, 'confirmed', ?)""",
                (session_id, user["id"], payload.group_size, payload.notes, ts),
            )
            reg_id = cur.lastrowid
            _queue_notification(
                conn,
                user["id"],
                f"sess_join_{reg_id}",
                "session_joined",
                "Session Registration Confirmed",
                f"Joined '{s['title']}' in Room {s['room_id']} on {s['session_date']} ({s['start_time']}–{s['end_time']}).",
            )
            return {"registration_id": reg_id, "session_id": session_id, "group_size": payload.group_size, "status": "confirmed"}
    finally:
        conn.close()


@app.post("/api/sessions/{session_id}/leave")
def leave_session(session_id: int, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with transaction(conn):
            reg = conn.execute(
                "SELECT * FROM session_registrations WHERE session_id = ? AND user_id = ? AND status = 'confirmed'",
                (session_id, user["id"]),
            ).fetchone()
            if not reg:
                raise HTTPException(status_code=404, detail="Active registration not found.")
            conn.execute("UPDATE session_registrations SET status = 'cancelled' WHERE id = ?", (reg["id"],))
            return {"registration_id": reg["id"], "status": "cancelled"}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# MY BOOKINGS (UPCOMING, PAST, CANCELLED)
# ---------------------------------------------------------------------------
@app.get("/api/my-bookings")
def my_bookings(user: Dict = Depends(get_current_user)):
    today_str, _ = _default_tashkent_date_time()
    conn = get_connection()
    try:
        room_res = [
            dict(r)
            for r in conn.execute(
                """SELECT rr.*, r.name AS room_name FROM room_reservations rr
                   JOIN rooms r ON rr.room_id = r.id
                   WHERE rr.user_id = ? ORDER BY rr.reservation_date DESC, rr.start_time DESC""",
                (user["id"],),
            ).fetchall()
        ]
        sess_regs = [
            dict(r)
            for r in conn.execute(
                """SELECT sr.id AS registration_id, sr.group_size, sr.status AS registration_status,
                          s.id AS session_id, s.session_code, s.session_type, s.title, s.room_id,
                          r.name AS room_name, s.session_date, s.start_time, s.end_time
                   FROM session_registrations sr
                   JOIN study_sessions s ON sr.session_id = s.id
                   JOIN rooms r ON s.room_id = r.id
                   WHERE sr.user_id = ? ORDER BY s.session_date DESC, s.start_time DESC""",
                (user["id"],),
            ).fetchall()
        ]

        upcoming, past, cancelled = [], [], []
        for rr in room_res:
            item = {
                "kind": "room_reservation",
                "id": rr["id"],
                "code": rr["booking_code"],
                "title": rr["purpose"] or f"{rr['room_name']} Study Booking",
                "room_id": rr["room_id"],
                "room_name": rr["room_name"],
                "date": rr["reservation_date"],
                "start_time": rr["start_time"],
                "end_time": rr["end_time"],
                "status": rr["status"],
                "reservation_type": rr["reservation_type"],
                "checked_in_at": rr.get("checked_in_at"),
                "check_in_status": _compute_check_in_status(
                    rr["reservation_date"], rr["start_time"], rr["end_time"], rr.get("checked_in_at")
                ) if rr["status"] == "confirmed" else rr["status"],
            }
            if rr["status"] in ("cancelled", "rejected", "no_show"):
                cancelled.append(item)
            elif rr["status"] == "completed" or rr["reservation_date"] < today_str:
                past.append(item)
            else:
                upcoming.append(item)

        for sr in sess_regs:
            item = {
                "kind": "session_registration",
                "id": sr["session_id"],
                "registration_id": sr["registration_id"],
                "code": sr["session_code"],
                "title": sr["title"],
                "session_type": sr["session_type"],
                "group_size": sr["group_size"],
                "room_id": sr["room_id"],
                "room_name": sr["room_name"],
                "date": sr["session_date"],
                "start_time": sr["start_time"],
                "end_time": sr["end_time"],
                "status": sr["registration_status"],
            }
            if sr["registration_status"] == "cancelled":
                cancelled.append(item)
            elif sr["session_date"] < today_str:
                past.append(item)
            else:
                upcoming.append(item)

        return {"upcoming": upcoming, "past": past, "cancelled": cancelled}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DEDICATED CLUB PORTAL (APPROVED CLUB LEADERS ONLY)
# ---------------------------------------------------------------------------
@app.get("/api/club/dashboard")
def club_dashboard(user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    club_ids = [c["id"] for c in user["approved_clubs"]]
    conn = get_connection()
    try:
        events = []
        if club_ids:
            placeholders = ",".join("?" for _ in club_ids)
            events = [
                dict(e)
                for e in conn.execute(
                    f"""SELECT ce.*, c.name AS club_name, r.name AS room_name,
                               (SELECT COALESCE(SUM(sr.group_size), 0)
                                FROM study_sessions ss
                                JOIN session_registrations sr ON sr.session_id = ss.id AND sr.status = 'confirmed'
                                WHERE ss.club_event_id = ce.id) AS registered_count
                        FROM club_events ce
                        JOIN clubs c ON ce.club_id = c.id
                        JOIN rooms r ON ce.room_id = r.id
                        WHERE ce.club_id IN ({placeholders})
                        ORDER BY ce.event_date, ce.start_time""",
                    club_ids,
                ).fetchall()
            ]
        my_sessions = [
            dict(s)
            for s in conn.execute(
                """SELECT s.*, r.name AS room_name
                   FROM study_sessions s
                   JOIN rooms r ON r.id = s.room_id
                   WHERE s.created_by = ? AND s.status = 'active' AND s.club_event_id IS NULL
                   ORDER BY s.session_date, s.start_time""",
                (user["id"],),
            ).fetchall()
        ]
        return {
            "clubs": user["approved_clubs"],
            "events": events,
            "sessions": my_sessions,
            "pending_count": sum(1 for e in events if e["status"] == "pending_approval"),
            "confirmed_count": sum(1 for e in events if e["status"] == "confirmed"),
        }
    finally:
        conn.close()


@app.post("/api/club/register-club", status_code=201)
def club_leader_register_club(payload: ClubLeaderSelfCreateClub, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    name = payload.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Club name must be at least 2 characters.")
    conn = get_connection()
    try:
        with transaction(conn):
            ts = now_tashkent_iso()
            existing = conn.execute("SELECT id, name, category FROM clubs WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
            if existing:
                club_id = existing["id"]
                club_name = existing["name"]
                club_cat = existing["category"]
            else:
                cur = conn.execute(
                    "INSERT INTO clubs (name, description, category, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
                    (name, payload.description.strip(), payload.category.strip() or "Student Club", ts),
                )
                club_id = cur.lastrowid
                club_name = name
                club_cat = payload.category.strip() or "Student Club"
            conn.execute(
                """INSERT INTO club_leaders (user_id, club_id, status, approved_by, approved_at)
                   VALUES (?, ?, 'approved', ?, ?)
                   ON CONFLICT(user_id, club_id) DO UPDATE SET status='approved', approved_at=excluded.approved_at""",
                (user["id"], club_id, user["id"], ts),
            )
            conn.execute(
                "INSERT OR IGNORE INTO user_roles (user_id, role, granted_by, granted_at) VALUES (?, 'club_leader', ?, ?)",
                (user["id"], user["id"], ts),
            )
            _log_admin(conn, user["id"], "club_leader_register_club", "club", str(club_id), f"{club_name} by @{user.get('username') or user['full_name']}")
            return {"id": club_id, "name": club_name, "category": club_cat}
    finally:
        conn.close()


@app.post("/api/club/sessions", status_code=201)
def club_leader_create_session(payload: AdminSessionCreate, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    if to_mins(payload.end_time) <= to_mins(payload.start_time):
        raise HTTPException(status_code=400, detail="End time must be after start time.")
    conn = get_connection()
    try:
        with transaction(conn):
            room = conn.execute("SELECT id, name, capacity FROM rooms WHERE id = ?", (payload.room_id,)).fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Room not found.")
            ts = now_tashkent_iso()
            prefix = "QS-" if payload.session_type == "quiet" else "CS-"
            code = prefix + uuid.uuid4().hex[:5].upper()
            min_grp = 3 if payload.session_type == "collaboration" else 1
            max_cap = min(payload.max_capacity, int(room["capacity"]))
            cur = conn.execute(
                """INSERT INTO study_sessions
                   (session_code, session_type, title, description, room_id, session_date, start_time, end_time,
                    max_capacity, min_group_size, max_groups, club_event_id, is_public, status, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1, 'active', ?, ?)""",
                (code, payload.session_type, payload.title.strip(), payload.description.strip(), payload.room_id,
                 payload.session_date, payload.start_time, payload.end_time, max_cap, min_grp, payload.max_groups, user["id"], ts),
            )
            _log_admin(conn, user["id"], "club_create_session", "session", str(cur.lastrowid), f"{payload.title} by @{user.get('username') or user['full_name']}")
            return {"session_id": cur.lastrowid, "session_code": code, "status": "active"}
    finally:
        conn.close()


@app.delete("/api/club/sessions/{session_id}")
def club_leader_delete_session(session_id: int, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    conn = get_connection()
    try:
        with transaction(conn):
            s = conn.execute("SELECT id, title, created_by FROM study_sessions WHERE id = ?", (session_id,)).fetchone()
            if not s:
                raise HTTPException(status_code=404, detail="Session not found.")
            if not user.get("is_admin") and s["created_by"] != user["id"]:
                raise HTTPException(status_code=403, detail="You can only delete sessions you created.")
            conn.execute("UPDATE study_sessions SET status = 'cancelled' WHERE id = ?", (session_id,))
            conn.execute("UPDATE session_registrations SET status = 'cancelled' WHERE session_id = ? AND status = 'confirmed'", (session_id,))
            return {"session_id": session_id, "status": "deleted"}
    finally:
        conn.close()


@app.get("/api/club/rooms/search")
def search_club_rooms(
    event_date: str = Query(...),
    start_time: str = Query(...),
    end_time: str = Query(...),
    expected_participants: int = Query(default=10, ge=1),
    floor: Optional[int] = Query(default=None),
    user: Dict = Depends(get_current_user),
):
    require_club_leader(user)
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes
               FROM rooms r JOIN room_permissions p ON r.id = p.room_id
               WHERE r.is_active = 1 AND p.access_mode IN ('club_only', 'shared')
               ORDER BY CASE p.access_mode WHEN 'club_only' THEN 0 ELSE 1 END, r.capacity"""
        ).fetchall()

        eligible = []
        for r in rows:
            if r["capacity"] < expected_participants:
                continue
            if floor is not None and r["floor"] != floor:
                continue
            ok, _, _ = check_capacity_available(conn, r, r, event_date, start_time, end_time, requested_seats=expected_participants)
            if ok:
                eligible.append({
                    "room_id": r["id"],
                    "name": r["name"],
                    "building": r["building"],
                    "floor": r["floor"],
                    "room_type": r["room_type"],
                    "capacity": r["capacity"],
                    "access_mode": r["access_mode"],
                    "amenities": [a.strip() for a in r["amenities"].split(",") if a.strip()],
                })
        return {
            "event_date": event_date,
            "start_time": start_time,
            "end_time": end_time,
            "eligible_rooms": eligible,
        }
    finally:
        conn.close()


@app.post("/api/club/events", status_code=201)
def create_club_event(payload: ClubEventCreate, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    if payload.club_id not in [c["id"] for c in user["approved_clubs"]]:
        raise HTTPException(status_code=403, detail="You are not an approved leader for this club.")

    dur = to_mins(payload.end_time) - to_mins(payload.start_time)
    if dur < MIN_RESERVATION_MINUTES or dur > MAX_CLUB_RESERVATION_MINUTES:
        raise HTTPException(
            status_code=400,
            detail=f"Club events must be between {MIN_RESERVATION_MINUTES} and {MAX_CLUB_RESERVATION_MINUTES} minutes.",
        )

    conn = get_connection()
    try:
        with transaction(conn):
            r = conn.execute(
                """SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes
                   FROM rooms r JOIN room_permissions p ON r.id = p.room_id
                   WHERE r.id = ? AND r.is_active = 1""",
                (payload.room_id,),
            ).fetchone()
            if not r:
                raise HTTPException(status_code=404, detail="Room not found.")
            if r["access_mode"] not in ("club_only", "shared"):
                raise HTTPException(
                    status_code=403,
                    detail=f"Room {r['name']} is '{r['access_mode']}' and not eligible for club bookings.",
                )
            if payload.expected_participants > r["capacity"]:
                raise HTTPException(status_code=400, detail=f"Expected participants exceed room capacity ({r['capacity']}).")

            ok, reason, _ = check_capacity_available(
                conn,
                r,
                r,
                payload.event_date,
                payload.start_time,
                payload.end_time,
                requested_seats=payload.expected_participants,
                is_exclusive=bool(payload.is_exclusive),
            )
            if not ok:
                raise HTTPException(status_code=409, detail=reason)

            auto_approve = _get_setting(conn, "club_auto_approve", "false") == "true"
            status = "confirmed" if auto_approve else "pending_approval"
            ts = now_tashkent_iso()
            code = "CLB-" + uuid.uuid4().hex[:6].upper()

            cur_res = conn.execute(
                """INSERT INTO room_reservations
                   (booking_code, room_id, user_id, reservation_type, reservation_date, start_time, end_time,
                    purpose, expected_attendees, is_exclusive, status, created_at, updated_at)
                   VALUES (?, ?, ?, 'club_event', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    code,
                    r["id"],
                    user["id"],
                    payload.event_date,
                    payload.start_time,
                    payload.end_time,
                    payload.title,
                    payload.expected_participants,
                    1 if payload.is_exclusive else 0,
                    status,
                    ts,
                    ts,
                ),
            )
            res_id = cur_res.lastrowid
            cur_ev = conn.execute(
                """INSERT INTO club_events
                   (club_id, leader_user_id, reservation_id, title, description, category, event_date,
                    start_time, end_time, room_id, expected_participants, is_open_to_all, is_published,
                    status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                (
                    payload.club_id,
                    user["id"],
                    res_id,
                    payload.title,
                    payload.description,
                    payload.category,
                    payload.event_date,
                    payload.start_time,
                    payload.end_time,
                    r["id"],
                    payload.expected_participants,
                    1 if payload.is_open_to_all else 0,
                    status,
                    ts,
                    ts,
                ),
            )
            ev_id = cur_ev.lastrowid
            _queue_notification(
                conn,
                user["id"],
                f"club_ev_create_{ev_id}",
                "club_event_created",
                "Club Event Request Submitted" if status == "pending_approval" else "Club Event Confirmed",
                f"'{payload.title}' in {r['name']} ({payload.event_date} {payload.start_time}–{payload.end_time}) is {status.replace('_', ' ')}.",
            )
            return {"event_id": ev_id, "reservation_id": res_id, "booking_code": code, "status": status}
    finally:
        conn.close()


@app.patch("/api/club/events/{event_id}")
def update_club_event(event_id: int, payload: ClubEventUpdate, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    conn = get_connection()
    try:
        with transaction(conn):
            ev = conn.execute("SELECT * FROM club_events WHERE id = ?", (event_id,)).fetchone()
            if not ev:
                raise HTTPException(status_code=404, detail="Club event not found.")
            if ev["club_id"] not in [c["id"] for c in user["approved_clubs"]]:
                raise HTTPException(status_code=403, detail="Not authorized for this club event.")
            if ev["status"] in ("cancelled", "rejected"):
                raise HTTPException(status_code=400, detail="Cannot modify a cancelled or rejected event.")

            title = payload.title or ev["title"]
            desc = payload.description or ev["description"]
            cat = payload.category or ev["category"]
            exp = payload.expected_participants or ev["expected_participants"]
            is_open = ev["is_open_to_all"] if payload.is_open_to_all is None else (1 if payload.is_open_to_all else 0)
            ts = now_tashkent_iso()

            conn.execute(
                """UPDATE club_events SET title=?, description=?, category=?, expected_participants=?, is_open_to_all=?, updated_at=?
                   WHERE id=?""",
                (title, desc, cat, exp, is_open, ts, event_id),
            )
            conn.execute(
                "UPDATE study_sessions SET title=?, description=?, max_capacity=?, is_public=? WHERE club_event_id=?",
                (title, desc, exp, is_open, event_id),
            )
            return {"event_id": event_id, "title": title, "status": ev["status"]}
    finally:
        conn.close()


@app.post("/api/club/events/{event_id}/publish")
def publish_club_event(event_id: int, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    conn = get_connection()
    try:
        with transaction(conn):
            ev = conn.execute("SELECT * FROM club_events WHERE id = ?", (event_id,)).fetchone()
            if not ev:
                raise HTTPException(status_code=404, detail="Club event not found.")
            if ev["club_id"] not in [c["id"] for c in user["approved_clubs"]]:
                raise HTTPException(status_code=403, detail="Not authorized for this club event.")
            if ev["status"] != "confirmed":
                raise HTTPException(status_code=400, detail="Only confirmed club events can be published to Sessions.")
            if not ev["is_open_to_all"]:
                raise HTTPException(status_code=400, detail="Private club events cannot be published publicly.")

            ts = now_tashkent_iso()
            conn.execute("UPDATE club_events SET is_published = 1, updated_at = ? WHERE id = ?", (ts, event_id))
            existing = conn.execute("SELECT id FROM study_sessions WHERE club_event_id = ?", (event_id,)).fetchone()
            if existing:
                sess_id = existing["id"]
                conn.execute("UPDATE study_sessions SET status = 'active', is_public = 1 WHERE id = ?", (sess_id,))
            else:
                code = "CE-" + uuid.uuid4().hex[:5].upper()
                cur = conn.execute(
                    """INSERT INTO study_sessions
                       (session_code, session_type, title, description, room_id, session_date, start_time, end_time,
                        max_capacity, min_group_size, max_groups, club_event_id, is_public, status, created_by, created_at)
                       VALUES (?, 'club_event', ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, 1, 'active', ?, ?)""",
                    (
                        code,
                        ev["title"],
                        ev["description"],
                        ev["room_id"],
                        ev["event_date"],
                        ev["start_time"],
                        ev["end_time"],
                        ev["expected_participants"],
                        event_id,
                        user["id"],
                        ts,
                    ),
                )
                sess_id = cur.lastrowid
            return {"event_id": event_id, "session_id": sess_id, "is_published": True}
    finally:
        conn.close()


@app.post("/api/club/events/{event_id}/cancel")
def cancel_club_event(event_id: int, user: Dict = Depends(get_current_user)):
    require_club_leader(user)
    conn = get_connection()
    try:
        with transaction(conn):
            ev = conn.execute("SELECT * FROM club_events WHERE id = ?", (event_id,)).fetchone()
            if not ev:
                raise HTTPException(status_code=404, detail="Club event not found.")
            if ev["club_id"] not in [c["id"] for c in user["approved_clubs"]]:
                raise HTTPException(status_code=403, detail="Not authorized for this club event.")

            ts = now_tashkent_iso()
            conn.execute("UPDATE club_events SET status = 'cancelled', is_published = 0, updated_at = ? WHERE id = ?", (ts, event_id))
            if ev["reservation_id"]:
                conn.execute("UPDATE room_reservations SET status = 'cancelled', updated_at = ? WHERE id = ?", (ts, ev["reservation_id"]))
            conn.execute("UPDATE study_sessions SET status = 'cancelled' WHERE club_event_id = ?", (event_id,))
            return {"event_id": event_id, "status": "cancelled"}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# ADMINISTRATOR ENDPOINTS (STRICT BACKEND RBAC)
# ---------------------------------------------------------------------------
@app.get("/api/admin/overview")
def admin_overview(user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        rooms = [dict(r) for r in conn.execute("SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes FROM rooms r JOIN room_permissions p ON r.id=p.room_id ORDER BY r.floor, r.id").fetchall()]
        clubs = [dict(c) for c in conn.execute("SELECT * FROM clubs ORDER BY id").fetchall()]
        users = [dict(u) for u in conn.execute("SELECT * FROM users ORDER BY id").fetchall()]
        pending_events = [
            dict(e)
            for e in conn.execute(
                """SELECT ce.*, c.name AS club_name, u.full_name AS creator_name, u.username AS creator_username
                   FROM club_events ce
                   JOIN clubs c ON ce.club_id = c.id
                   LEFT JOIN users u ON u.id = ce.leader_user_id
                   ORDER BY ce.id DESC"""
            ).fetchall()
        ]
        reservations = [dict(r) for r in conn.execute("SELECT rr.*, u.full_name FROM room_reservations rr JOIN users u ON rr.user_id=u.id ORDER BY rr.id DESC LIMIT 50").fetchall()]
        audit = [dict(a) for a in conn.execute("SELECT * FROM admin_actions ORDER BY id DESC LIMIT 30").fetchall()]
        wl_rows = conn.execute("SELECT id, username, created_at FROM club_leader_whitelist ORDER BY username").fetchall()
        users_by_un = {(u.get("username") or "").strip().lstrip("@").lower(): u for u in users if u.get("username")}
        leader_clubs_rows = conn.execute(
            """SELECT cl.user_id, c.name AS club_name
               FROM club_leaders cl JOIN clubs c ON c.id = cl.club_id
               WHERE cl.status = 'approved'"""
        ).fetchall()
        clubs_by_uid = {}
        for lc in leader_clubs_rows:
            clubs_by_uid.setdefault(lc["user_id"], []).append(lc["club_name"])
        whitelist_enriched = []
        for w in wl_rows:
            un = (w["username"] or "").strip().lstrip("@").lower()
            u_match = users_by_un.get(un)
            whitelist_enriched.append({
                "id": w["id"],
                "username": un,
                "joined": bool(u_match),
                "full_name": u_match["full_name"] if u_match else "",
                "clubs": clubs_by_uid.get(u_match["id"], []) if u_match else [],
                "created_at": w["created_at"],
            })
        return {
            "rooms": rooms,
            "clubs": clubs,
            "users": users,
            "club_events": pending_events,
            "club_leader_whitelist": whitelist_enriched,
            "reservations": reservations,
            "audit_log": audit,
            "club_auto_approve": _get_setting(conn, "club_auto_approve", "false") == "true",
            "max_group_seats": int(_get_setting(conn, "max_group_seats", "6")),
            "max_booking_hours": int(_get_setting(conn, "max_booking_hours", "2")),
            "weekend_open_time": _get_setting(conn, "weekend_open_time", "08:00"),
            "weekend_close_time": _get_setting(conn, "weekend_close_time", "21:00"),
            "holidays": [
                {
                    **h,
                    "sent": bool(conn.execute("SELECT 1 FROM holiday_broadcast_log WHERE holiday_key = ? AND broadcast_year = ?", (h["key"], int(h["date"][:4]))).fetchone()),
                }
                for h in get_upcoming_holiday_calendar(conn, now_tashkent_iso()[:10])
            ],
            "check_in_grace_minutes": int(_get_setting(conn, "check_in_grace_minutes", "15")),
            "sessions": [
                dict(s)
                for s in conn.execute(
                    """SELECT s.*, r.name AS room_name, u.full_name AS creator_name, u.username AS creator_username
                       FROM study_sessions s
                       JOIN rooms r ON s.room_id = r.id
                       LEFT JOIN users u ON u.id = s.created_by
                       WHERE s.status = 'active'
                       ORDER BY s.session_date, s.start_time"""
                ).fetchall()
            ],
        }
    finally:
        conn.close()


@app.post("/api/admin/rooms", status_code=201)
def admin_add_room(payload: AdminRoomCreate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO rooms (id, name, building, floor, room_type, capacity, amenities) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (payload.id, payload.name, payload.building, payload.floor, payload.room_type, payload.capacity, payload.amenities),
            )
            conn.execute(
                "INSERT INTO room_permissions (room_id, access_mode, open_time, close_time, buffer_minutes) VALUES (?, ?, ?, ?, ?)",
                (payload.id, payload.access_mode, payload.open_time, payload.close_time, payload.buffer_minutes),
            )
            _log_admin(conn, user["id"], "add_room", "room", payload.id, f"access_mode={payload.access_mode}")
            return {"room_id": payload.id, "status": "created"}
    finally:
        conn.close()




@app.patch("/api/admin/rooms/{room_id}/capacity")
def admin_update_room_capacity(room_id: str, payload: AdminRoomCapacityUpdate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            r = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not r:
                raise HTTPException(status_code=404, detail="Room not found.")
            old_cap = int(r["capacity"])
            new_cap = int(payload.capacity)
            today_str, _ = _default_tashkent_date_time()

            if new_cap < old_cap:
                dates_rows = conn.execute(
                    """SELECT DISTINCT reservation_date AS d FROM room_reservations
                       WHERE room_id = ? AND reservation_date >= ? AND status IN ('confirmed', 'checked_in', 'pending_approval')
                       UNION
                       SELECT DISTINCT session_date AS d FROM study_sessions
                       WHERE room_id = ? AND session_date >= ? AND status = 'active'""",
                    (room_id, today_str, room_id, today_str),
                ).fetchall()
                for dr in dates_rows:
                    d = dr["d"]
                    blocks = [b for b in get_room_blocking_events(conn, room_id, d) if not b.get("exclusive")]
                    if blocks:
                        peak, _, _ = compute_peak_occupancy(blocks, old_cap, 0, 24 * 60, 0)
                        if peak > new_cap:
                            raise HTTPException(
                                status_code=409,
                                detail=f"Cannot reduce {r['name']} capacity to {new_cap}: {peak} committed seat(s) are already booked on {d}. Resolve or cancel conflicting reservations first.",
                            )

            conn.execute("UPDATE rooms SET capacity = ? WHERE id = ?", (new_cap, room_id))
            _log_admin(conn, user["id"], "update_room_capacity", "room", room_id, f"{old_cap} -> {new_cap}")
            return {"room_id": room_id, "old_capacity": old_cap, "capacity": new_cap}
    finally:
        conn.close()


@app.patch("/api/admin/settings")
def admin_update_settings(payload: AdminSettingsUpdate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            updated = {}
            if payload.max_group_seats is not None:
                conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES ('max_group_seats', ?)", (str(payload.max_group_seats),))
                conn.execute("UPDATE platform_settings SET value = ? WHERE key = 'max_group_seats'", (str(payload.max_group_seats),))
                _log_admin(conn, user["id"], "update_setting", "platform_settings", "max_group_seats", str(payload.max_group_seats))
                updated["max_group_seats"] = payload.max_group_seats
            if payload.check_in_grace_minutes is not None:
                conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES ('check_in_grace_minutes', ?)", (str(payload.check_in_grace_minutes),))
                conn.execute("UPDATE platform_settings SET value = ? WHERE key = 'check_in_grace_minutes'", (str(payload.check_in_grace_minutes),))
                _log_admin(conn, user["id"], "update_setting", "platform_settings", "check_in_grace_minutes", str(payload.check_in_grace_minutes))
                updated["check_in_grace_minutes"] = payload.check_in_grace_minutes
            if payload.max_booking_hours is not None:
                conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES ('max_booking_hours', ?)", (str(payload.max_booking_hours),))
                conn.execute("UPDATE platform_settings SET value = ? WHERE key = 'max_booking_hours'", (str(payload.max_booking_hours),))
                _log_admin(conn, user["id"], "update_setting", "platform_settings", "max_booking_hours", str(payload.max_booking_hours))
                updated["max_booking_hours"] = payload.max_booking_hours
            if payload.weekend_open_time is not None:
                conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES ('weekend_open_time', ?)", (payload.weekend_open_time,))
                conn.execute("UPDATE platform_settings SET value = ? WHERE key = 'weekend_open_time'", (payload.weekend_open_time,))
                _log_admin(conn, user["id"], "update_setting", "platform_settings", "weekend_open_time", payload.weekend_open_time)
                updated["weekend_open_time"] = payload.weekend_open_time
            if payload.weekend_close_time is not None:
                conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES ('weekend_close_time', ?)", (payload.weekend_close_time,))
                conn.execute("UPDATE platform_settings SET value = ? WHERE key = 'weekend_close_time'", (payload.weekend_close_time,))
                _log_admin(conn, user["id"], "update_setting", "platform_settings", "weekend_close_time", payload.weekend_close_time)
                updated["weekend_close_time"] = payload.weekend_close_time
            return {"updated": updated}
    finally:
        conn.close()


@app.patch("/api/admin/rooms/{room_id}/permissions")
def admin_update_room_permissions(room_id: str, payload: AdminRoomPermissionUpdate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    if payload.access_mode not in ("student_only", "club_only", "shared", "unavailable"):
        raise HTTPException(status_code=400, detail="Invalid access_mode.")
    conn = get_connection()
    try:
        with transaction(conn):
            cur = conn.execute("SELECT * FROM room_permissions WHERE room_id = ?", (room_id,)).fetchone()
            if not cur:
                raise HTTPException(status_code=404, detail="Room not found.")
            conn.execute(
                """UPDATE room_permissions SET access_mode=?, open_time=?, close_time=?, buffer_minutes=?, notes=?
                   WHERE room_id=?""",
                (
                    payload.access_mode,
                    payload.open_time or cur["open_time"],
                    payload.close_time or cur["close_time"],
                    cur["buffer_minutes"] if payload.buffer_minutes is None else payload.buffer_minutes,
                    cur["notes"] if payload.notes is None else payload.notes,
                    room_id,
                ),
            )
            _log_admin(conn, user["id"], "update_room_permissions", "room", room_id, f"access_mode={payload.access_mode}")
            return {"room_id": room_id, "access_mode": payload.access_mode}
    finally:
        conn.close()


@app.post("/api/admin/schedules", status_code=201)
def admin_add_schedule(payload: AdminScheduleCreate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            cur = conn.execute(
                """INSERT INTO classroom_schedules (room_id, day_of_week, start_time, end_time, course_title, instructor, is_demo)
                   VALUES (?, ?, ?, ?, ?, ?, 1)""",
                (payload.room_id, payload.day_of_week, payload.start_time, payload.end_time, payload.course_title, payload.instructor),
            )
            _log_admin(conn, user["id"], "add_schedule", "classroom_schedule", str(cur.lastrowid), f"{payload.room_id} {payload.day_of_week} {payload.start_time}-{payload.end_time}")
            return {"schedule_id": cur.lastrowid, "status": "created"}
    finally:
        conn.close()


@app.post("/api/admin/rooms/block", status_code=201)
def admin_block_room(payload: AdminRoomBlockCreate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            ts = now_tashkent_iso()
            cur = conn.execute(
                """INSERT INTO schedule_exceptions (room_id, exception_date, start_time, end_time, reason, exception_type, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (payload.room_id, payload.exception_date, payload.start_time, payload.end_time, payload.reason, payload.exception_type, user["id"], ts),
            )
            _log_admin(conn, user["id"], "block_room", "room", payload.room_id, f"{payload.exception_date} {payload.start_time}-{payload.end_time}: {payload.reason}")
            return {"exception_id": cur.lastrowid, "status": "blocked"}
    finally:
        conn.close()


@app.post("/api/admin/club-leaders/approve")
def admin_approve_club_leader(payload: AdminClubLeaderApprove, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            ts = now_tashkent_iso()
            status = "approved" if payload.action == "approve" else "revoked"
            conn.execute(
                """INSERT INTO club_leaders (user_id, club_id, status, approved_by, approved_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(user_id, club_id) DO UPDATE SET status=excluded.status, approved_by=excluded.approved_by, approved_at=excluded.approved_at""",
                (payload.user_id, payload.club_id, status, user["id"], ts),
            )
            if status == "approved":
                conn.execute(
                    "INSERT OR IGNORE INTO user_roles (user_id, role, granted_by, granted_at) VALUES (?, 'club_leader', ?, ?)",
                    (payload.user_id, user["id"], ts),
                )
            else:
                remaining = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM club_leaders WHERE user_id = ? AND status = 'approved'",
                    (payload.user_id,),
                ).fetchone()["cnt"]
                if remaining == 0:
                    conn.execute("DELETE FROM user_roles WHERE user_id = ? AND role = 'club_leader'", (payload.user_id,))

            _queue_notification(
                conn,
                payload.user_id,
                f"leader_{payload.user_id}_{payload.club_id}_{status}_{ts}",
                "club_leader_status",
                "Club Leader Status Updated",
                f"Your club leader access for club #{payload.club_id} has been {status}.",
            )
            _log_admin(conn, user["id"], f"{status}_club_leader", "user", str(payload.user_id), f"club_id={payload.club_id}")
            return {"user_id": payload.user_id, "club_id": payload.club_id, "status": status}
    finally:
        conn.close()


@app.post("/api/admin/club-leaders/whitelist", status_code=201)
def admin_add_club_leader_whitelist(payload: AdminWhitelistAdd, user: Dict = Depends(get_current_user)):
    require_admin(user)
    clean_un = payload.username.strip().lstrip("@").lower()
    if len(clean_un) < 2:
        raise HTTPException(status_code=400, detail="Enter a valid Telegram username.")
    conn = get_connection()
    try:
        with transaction(conn):
            ts = now_tashkent_iso()
            conn.execute(
                "INSERT OR IGNORE INTO club_leader_whitelist (username, added_by, created_at) VALUES (?, ?, ?)",
                (clean_un, user["id"], ts),
            )
            u_match = conn.execute("SELECT id FROM users WHERE LOWER(username) = ?", (clean_un,)).fetchone()
            if u_match:
                conn.execute(
                    "INSERT OR IGNORE INTO user_roles (user_id, role, granted_by, granted_at) VALUES (?, 'club_leader', ?, ?)",
                    (u_match["id"], user["id"], ts),
                )
            _log_admin(conn, user["id"], "add_club_leader_whitelist", "user", clean_un, f"Added @{clean_un}")
            return {"username": clean_un, "status": "added"}
    finally:
        conn.close()


@app.delete("/api/admin/club-leaders/whitelist/{username}")
def admin_remove_club_leader_whitelist(username: str, user: Dict = Depends(get_current_user)):
    require_admin(user)
    clean_un = username.strip().lstrip("@").lower()
    conn = get_connection()
    try:
        with transaction(conn):
            conn.execute("DELETE FROM club_leader_whitelist WHERE LOWER(username) = ?", (clean_un,))
            u_match = conn.execute("SELECT id FROM users WHERE LOWER(username) = ?", (clean_un,)).fetchone()
            if u_match:
                is_adm = conn.execute("SELECT 1 FROM user_roles WHERE user_id = ? AND role = 'admin'", (u_match["id"],)).fetchone()
                if not is_adm:
                    conn.execute("DELETE FROM user_roles WHERE user_id = ? AND role = 'club_leader'", (u_match["id"],))
                    conn.execute("UPDATE club_leaders SET status = 'revoked' WHERE user_id = ?", (u_match["id"],))
            _log_admin(conn, user["id"], "remove_club_leader_whitelist", "user", clean_un, f"Removed @{clean_un}")
            return {"username": clean_un, "status": "removed"}
    finally:
        conn.close()


@app.post("/api/admin/events/{event_id}/review")
def admin_review_club_event(event_id: int, payload: AdminEventReview, user: Dict = Depends(get_current_user)):
    require_admin(user)
    if payload.decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="Decision must be 'approve' or 'reject'.")
    conn = get_connection()
    try:
        with transaction(conn):
            ev = conn.execute("SELECT * FROM club_events WHERE id = ?", (event_id,)).fetchone()
            if not ev:
                raise HTTPException(status_code=404, detail="Club event not found.")
            new_status = "confirmed" if payload.decision == "approve" else "rejected"
            ts = now_tashkent_iso()
            conn.execute("UPDATE club_events SET status = ?, updated_at = ? WHERE id = ?", (new_status, ts, event_id))
            if ev["reservation_id"]:
                conn.execute("UPDATE room_reservations SET status = ?, updated_at = ? WHERE id = ?", (new_status, ts, ev["reservation_id"]))
            _queue_notification(
                conn,
                ev["leader_user_id"],
                f"ev_review_{event_id}_{new_status}",
                "club_event_reviewed",
                f"Club Event {new_status.title()}",
                f"Your club event '{ev['title']}' in Room {ev['room_id']} was {new_status}. {payload.note}".strip(),
            )
            _log_admin(conn, user["id"], f"{payload.decision}_club_event", "club_event", str(event_id), payload.note)
            return {"event_id": event_id, "status": new_status}
    finally:
        conn.close()


@app.post("/api/admin/sessions", status_code=201)
def admin_create_session(payload: AdminSessionCreate, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            ts = now_tashkent_iso()
            prefix = "QS-" if payload.session_type == "quiet" else "CS-"
            code = prefix + uuid.uuid4().hex[:5].upper()
            cur = conn.execute(
                """INSERT INTO study_sessions
                   (session_code, session_type, title, description, room_id, session_date, start_time, end_time,
                    max_capacity, min_group_size, max_groups, club_event_id, is_public, status, created_by, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1, 'active', ?, ?)""",
                (
                    code,
                    payload.session_type,
                    payload.title,
                    payload.description,
                    payload.room_id,
                    payload.session_date,
                    payload.start_time,
                    payload.end_time,
                    payload.max_capacity,
                    payload.min_group_size,
                    payload.max_groups,
                    user["id"],
                    ts,
                ),
            )
            _log_admin(conn, user["id"], "create_session", "study_session", str(cur.lastrowid), code)
            return {"session_id": cur.lastrowid, "session_code": code}
    finally:
        conn.close()


# ---------------------------------------------------------------------------


@app.post("/api/qr/check-in/{qr_token}")
def api_qr_check_in(qr_token: str, user: Dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        res = _perform_room_qr_checkin(conn, user, qr_token)
        if not res["ok"]:
            raise HTTPException(status_code=res["code"], detail=res["message"])
        return res
    finally:
        conn.close()


@app.get("/api/admin/qr-codes")
def admin_list_qr_codes(user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        bot_username = os.getenv("TELEGRAM_BOT_USERNAME", "aut_spacehub_bot").lstrip("@")
        rows = conn.execute("SELECT id, name, floor, capacity, qr_token FROM rooms WHERE is_active = 1 ORDER BY floor, id").fetchall()
        return {
            "rooms": [
                {
                    "room_id": r["id"],
                    "name": r["name"],
                    "floor": r["floor"],
                    "capacity": r["capacity"],
                    "qr_token": r["qr_token"],
                    "qr_url": f"https://t.me/{bot_username}?start=ci_{r['qr_token']}",
                }
                for r in rows
            ]
        }
    finally:
        conn.close()


@app.post("/api/admin/rooms/{room_id}/rotate-qr")
def admin_rotate_room_qr(room_id: str, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            r = conn.execute("SELECT id, name FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not r:
                raise HTTPException(status_code=404, detail="Room not found.")
            new_tok = f"rm{room_id}_{secrets.token_urlsafe(8).replace('-', '').replace('_', '')[:10]}"
            conn.execute("UPDATE rooms SET qr_token = ? WHERE id = ?", (new_tok, room_id))
            _log_admin(conn, user["id"], "rotate_qr_token", "room", room_id, "Regenerated doorway QR token")
            bot_username = os.getenv("TELEGRAM_BOT_USERNAME", "aut_spacehub_bot").lstrip("@")
            return {"room_id": room_id, "qr_token": new_tok, "qr_url": f"https://t.me/{bot_username}?start=ci_{new_tok}"}
    finally:
        conn.close()


@app.delete("/api/admin/sessions/{session_id}")
def admin_delete_session(session_id: int, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        with transaction(conn):
            s = conn.execute("SELECT id, title FROM study_sessions WHERE id = ?", (session_id,)).fetchone()
            if not s:
                raise HTTPException(status_code=404, detail="Session not found.")
            conn.execute("UPDATE study_sessions SET status = 'cancelled' WHERE id = ?", (session_id,))
            _log_admin(conn, user["id"], "cancel_session", "study_session", str(session_id), s["title"])
            return {"session_id": session_id, "status": "cancelled"}
    finally:
        conn.close()



@app.get("/api/admin/analytics")
def admin_analytics(
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    room_id: Optional[str] = Query(default=None),
    user: Dict = Depends(get_current_user),
):
    require_admin(user)
    conn = get_connection()
    try:
        sweep_expired_reservations(conn)
        sql = "SELECT rr.*, r.name AS room_name, r.capacity AS room_capacity, r.room_type FROM room_reservations rr JOIN rooms r ON r.id = rr.room_id WHERE 1=1"
        params: List = []
        if start_date:
            sql += " AND rr.reservation_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND rr.reservation_date <= ?"
            params.append(end_date)
        if room_id:
            sql += " AND rr.room_id = ?"
            params.append(room_id)

        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        total_res = len(rows)
        unique_students = len({r["user_id"] for r in rows})
        total_seats = sum(int(r["expected_attendees"] or 1) for r in rows)
        checked_in = sum(1 for r in rows if r["status"] in ("checked_in", "completed") or r.get("checked_in_at"))
        cancelled = sum(1 for r in rows if r["status"] == "cancelled")
        no_shows = sum(1 for r in rows if r["status"] == "no_show")
        seats_reclaimed = sum(int(r["expected_attendees"] or 1) for r in rows if r["status"] == "no_show")
        avg_seats = round(total_seats / total_res, 2) if total_res else 0.0
        checkin_rate = round((checked_in / total_res) * 100, 1) if total_res else 0.0
        noshow_rate = round((no_shows / total_res) * 100, 1) if total_res else 0.0
        cancel_rate = round((cancelled / total_res) * 100, 1) if total_res else 0.0

        # Room breakdown
        all_rooms = [dict(r) for r in conn.execute("SELECT id, name, floor, room_type, capacity FROM rooms WHERE is_active = 1 ORDER BY floor, id").fetchall()]
        room_stats = {}
        for rm in all_rooms:
            room_stats[rm["id"]] = {
                "room_id": rm["id"],
                "name": rm["name"],
                "capacity": int(rm["capacity"]),
                "room_type": rm["room_type"],
                "bookings": 0,
                "seats_booked": 0,
                "checked_in": 0,
                "no_shows": 0,
            }
        peak_hours = {f"{h:02d}:00": 0 for h in range(8, 21)}
        weekday_counts = {"Monday": 0, "Tuesday": 0, "Wednesday": 0, "Thursday": 0, "Friday": 0, "Saturday": 0, "Sunday": 0}

        from .availability import weekday_name
        for r in rows:
            st = room_stats.get(r["room_id"])
            seats = int(r["expected_attendees"] or 1)
            if st:
                st["bookings"] += 1
                st["seats_booked"] += seats
                if r["status"] in ("checked_in", "completed") or r.get("checked_in_at"):
                    st["checked_in"] += 1
                if r["status"] == "no_show":
                    st["no_shows"] += 1
            s_h = to_mins(r["start_time"]) // 60
            e_h = max(s_h + 1, (to_mins(r["end_time"]) + 59) // 60)
            for h in range(max(8, s_h), min(21, e_h)):
                peak_hours[f"{h:02d}:00"] += seats
            try:
                dow = weekday_name(r["reservation_date"])
                if dow in weekday_counts:
                    weekday_counts[dow] += seats
            except Exception:
                pass

        room_list = sorted(room_stats.values(), key=lambda x: (-x["seats_booked"], x["room_id"]))
        club_events_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM club_events").fetchone()["cnt"]
        session_regs_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM session_registrations WHERE status = 'confirmed'").fetchone()["cnt"]
        total_users = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]

        return {
            "filters": {"start_date": start_date, "end_date": end_date, "room_id": room_id},
            "kpis": {
                "total_reservations": total_res,
                "unique_booking_students": unique_students,
                "total_registered_users": total_users,
                "total_seats_booked": total_seats,
                "avg_seats_per_booking": avg_seats,
                "checked_in_count": checked_in,
                "checkin_rate_pct": checkin_rate,
                "cancelled_count": cancelled,
                "cancel_rate_pct": cancel_rate,
                "no_show_count": no_shows,
                "no_show_rate_pct": noshow_rate,
                "seats_reclaimed_by_qr": seats_reclaimed,
                "club_events_count": club_events_cnt,
                "session_registrations_count": session_regs_cnt,
            },
            "rooms": room_list,
            "peak_hours": [{"hour": k, "seats": v} for k, v in peak_hours.items()],
            "weekdays": [{"day": k, "seats": v} for k, v in weekday_counts.items()],
        }
    finally:
        conn.close()


@app.post("/api/admin/holidays/{holiday_key}/preview")
def admin_preview_holiday(holiday_key: str, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        year = int(now_tashkent_iso()[:4])
        h = next((x for x in get_holiday_calendar(conn, year) if x["key"] == holiday_key), None)
        if not h:
            raise HTTPException(status_code=404, detail="Holiday not found.")
        chat_id = user.get("telegram_id")
        if not chat_id or not str(chat_id).isdigit():
            raise HTTPException(status_code=400, detail="Open Admin from Telegram to receive preview.")
        ok = _tg_api_call("sendMessage", {
            "chat_id": int(chat_id),
            "text": f"[PREVIEW]\n\n{h['message']}",
            "parse_mode": "HTML",
        })
        if not ok or not ok.get("ok"):
            raise HTTPException(status_code=502, detail="Could not send preview message to Telegram.")
        return {"ok": True, "holiday": h["name"]}
    finally:
        conn.close()


@app.post("/api/admin/holidays/{holiday_key}/broadcast")
def admin_broadcast_holiday_now(holiday_key: str, user: Dict = Depends(get_current_user)):
    require_admin(user)
    conn = get_connection()
    try:
        year = int(now_tashkent_iso()[:4])
        h = next((x for x in get_holiday_calendar(conn, year) if x["key"] == holiday_key), None)
        if not h:
            raise HTTPException(status_code=404, detail="Holiday not found.")
        cnt = _broadcast_holiday_to_users(conn, h, year)
        _log_admin(conn, user["id"], "broadcast_holiday", "holiday", holiday_key, f"sent={cnt}")
        return {"ok": True, "holiday": h["name"], "sent_count": cnt}
    finally:
        conn.close()


@app.get("/api/admin/export.csv")
def admin_export_csv(
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    deliver: Optional[str] = Query(default=None),
    user: Dict = Depends(get_current_user),
):
    require_admin(user)
    conn = get_connection()
    try:
        sweep_expired_reservations(conn)
        sql = """SELECT rr.booking_code, rr.room_id, r.name AS room_name, r.capacity AS room_capacity,
                        r.room_type, rr.reservation_type, rr.reservation_date, rr.start_time, rr.end_time,
                        rr.expected_attendees, rr.status, rr.checked_in_at, rr.cancelled_at,
                        rr.cancellation_reason, rr.created_at
                 FROM room_reservations rr JOIN rooms r ON r.id = rr.room_id WHERE 1=1"""
        params: List = []
        if start_date:
            sql += " AND rr.reservation_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND rr.reservation_date <= ?"
            params.append(end_date)
        sql += " ORDER BY rr.reservation_date DESC, rr.start_time DESC"

        rows = conn.execute(sql, params).fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Booking Code", "Room ID", "Room Name", "Room Capacity", "Room Type",
            "Booking Type", "Date", "Start", "End", "Seats Reserved",
            "Status", "Checked In At", "Cancelled At", "Cancellation Reason", "Created At"
        ])
        for r in rows:
            writer.writerow([
                r["booking_code"], r["room_id"], r["room_name"], r["room_capacity"], r["room_type"],
                r["reservation_type"], r["reservation_date"], r["start_time"], r["end_time"],
                r["expected_attendees"], r["status"], r["checked_in_at"] or "", r["cancelled_at"] or "",
                r["cancellation_reason"] or "", r["created_at"]
            ])
        csv_text = buf.getvalue()
        if deliver == "telegram":
            fname = f"aut_spacehub_analytics_{now_tashkent_iso()[:10]}.csv"
            rng = f"{start_date or 'All'} to {end_date or 'All'}"
            ok = _tg_send_document(
                int(user["telegram_id"]),
                fname,
                csv_text.encode("utf-8-sig"),
                "text/csv",
                f"📊 AUT SpaceHub Analytics Report ({rng})",
            )
            if not ok:
                raise HTTPException(status_code=502, detail="Could not send CSV to Telegram chat.")
            return {"ok": True, "delivered": "telegram", "filename": fname}
        return Response(
            content=csv_text.encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=aut_spacehub_analytics_report.csv"},
        )
    finally:
        conn.close()


@app.get("/api/admin/backup.json")
def admin_download_backup(
    deliver: Optional[str] = Query(default=None),
    user: Dict = Depends(get_current_user),
):
    require_admin(user)
    conn = get_connection()
    try:
        tables = [
            "users", "user_roles", "clubs", "club_leaders", "rooms", "room_permissions",
            "classroom_schedules", "schedule_exceptions", "room_reservations",
            "study_sessions", "club_events", "session_registrations",
            "notifications", "admin_actions", "platform_settings",
        ]
        dump = {"exported_at": now_tashkent_iso(), "service": "AUT SpaceHub", "tables": {}}
        for tbl in tables:
            dump["tables"][tbl] = [dict(r) for r in conn.execute(f"SELECT * FROM {tbl}").fetchall()]
        import json
        json_text = json.dumps(dump, indent=2, ensure_ascii=False)
        if deliver == "telegram":
            fname = f"aut_spacehub_backup_{now_tashkent_iso()[:10]}.json"
            ok = _tg_send_document(
                int(user["telegram_id"]),
                fname,
                json_text.encode("utf-8"),
                "application/json",
                f"💾 AUT SpaceHub Full Database Backup ({now_tashkent_iso()[:10]})",
            )
            if not ok:
                raise HTTPException(status_code=502, detail="Could not send backup to Telegram chat.")
            return {"ok": True, "delivered": "telegram", "filename": fname}
        return Response(
            content=json_text,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=aut_spacehub_full_backup.json"},
        )
    finally:
        conn.close()

# TELEGRAM BOT WEBHOOK (LIVE /start, /rooms, /bookings, /help)
# ---------------------------------------------------------------------------
@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    try:
        update = await request.json()
    except Exception:
        return {"ok": True}

    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = (cb.get("data") or "").strip()
        cb_from = cb.get("from") or {}
        cb_msg = cb.get("message") or {}
        cb_chat_id = (cb_msg.get("chat") or {}).get("id")
        cb_tg_id = cb_from.get("id")
        if cb_data.startswith("ext_") and cb_tg_id:
            try:
                res_id = int(cb_data[4:])
            except ValueError:
                res_id = 0
            if res_id > 0:
                conn_cb = get_connection()
                try:
                    from .auth import resolve_user_from_db
                    fn = f"{cb_from.get('first_name', '')} {cb_from.get('last_name', '')}".strip() or "AUT Student"
                    u = resolve_user_from_db(conn_cb, str(cb_tg_id), fn, cb_from.get("username", ""))
                    out = _extend_reservation_in_db(conn_cb, res_id, u["id"])
                    if cb_id:
                        _tg_api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": out["message"][:180], "show_alert": not out["ok"]})
                    if cb_chat_id:
                        _send_telegram_message_async(cb_chat_id, out["message"], include_open_btn=True)
                finally:
                    conn_cb.close()
        return {"ok": True}

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return {"ok": True}

    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    tg_id = from_user.get("id")
    first_name = (from_user.get("first_name") or "Student").strip()
    text = (msg.get("text") or "").strip()

    if not chat_id:
        return {"ok": True}

    cmd = text.split()[0].lower().split("@")[0] if text.startswith("/") else ""

    # Register/update user activity on ANY bot interaction
    if tg_id:
        conn_u = get_connection()
        try:
            from .auth import resolve_user_from_db
            fn = f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip() or "AUT Student"
            u_rec = resolve_user_from_db(
                conn_u,
                str(tg_id),
                fn,
                from_user.get("username", ""),
                from_user.get("language_code", ""),
                bool(from_user.get("is_premium", False)),
                "",
            )
            # Handle shared phone contact from "Share My Contact" button
            contact = msg.get("contact")
            if contact and contact.get("phone_number"):
                # Only accept user's own contact to prevent spoofing
                if str(contact.get("user_id", tg_id)) == str(tg_id):
                    phone = str(contact["phone_number"]).strip()
                    with transaction(conn_u):
                        conn_u.execute("UPDATE users SET phone_number = ?, last_active_at = ? WHERE id = ?", (phone, now_tashkent_iso(), u_rec["id"]))
                    # Remove reply keyboard and send SpaceHub launch button
                    _tg_api_call("sendMessage", {
                        "chat_id": int(chat_id),
                        "text": f"✅ Thank you, {first_name}! Your contact ({phone}) is registered with AUT SpaceHub.",
                        "reply_markup": {"remove_keyboard": True},
                    })
                    _send_telegram_message_async(chat_id, "Tap below to open <b>AUT SpaceHub</b> and book a study seat:", include_open_btn=True)
                    return {"ok": True}
        finally:
            conn_u.close()

    if cmd == "/start":
        parts = text.split(maxsplit=1)
        start_arg = parts[1].strip() if len(parts) > 1 else ""
        if start_arg.startswith("ci_") and tg_id:
            qr_tok = start_arg[3:].strip()
            conn = get_connection()
            try:
                from .auth import resolve_user_from_db
                full_name = f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip() or "AUT Student"
                u = resolve_user_from_db(conn, str(tg_id), full_name, from_user.get("username", ""))
                res = _perform_room_qr_checkin(conn, u, qr_tok)
                _send_telegram_message_async(chat_id, res["message"], include_open_btn=True)
            finally:
                conn.close()
            return {"ok": True}
        ny_prefix = (
            "🎉 <b>Happy New Year from AUT SpaceHub!</b>\n"
            "Campus &amp; study rooms are closed <b>Dec 30 – Jan 2</b> and reopen normally on <b>January 3</b>.\n\n"
            if is_new_year_closed(now_tashkent_iso()[:10])
            else ""
        )
        reply = (
            ny_prefix
            + f"👋 <b>Welcome to AUT SpaceHub, {first_name}!</b>\n\n"
            "Find live free classrooms at <b>AUT Beshyogoch Campus</b>, book quiet study slots, "
            "join Collaboration sessions, or submit club events — all right inside Telegram.\n\n"
            "Tap <b>📱 Share My Contact</b> below to complete your AUT student registration, or tap <b>Open AUT SpaceHub</b>."
        )
        _send_telegram_message_async(chat_id, reply, include_open_btn=True)
        # Send official Telegram Share My Contact reply keyboard button if not yet registered
        if tg_id:
            conn_c = get_connection()
            try:
                u_row = conn_c.execute("SELECT phone_number FROM users WHERE telegram_id = ?", (str(tg_id),)).fetchone()
                has_phone = bool(u_row and (u_row["phone_number"] or "").strip())
            finally:
                conn_c.close()
            if not has_phone:
                threading.Thread(
                    target=_tg_api_call,
                    args=(
                        "sendMessage",
                        {
                            "chat_id": int(chat_id),
                            "text": "📱 Tap the button below to share your phone number for AUT SpaceHub registration:",
                            "reply_markup": {
                                "keyboard": [[{"text": "📱 Share My Contact", "request_contact": True}]],
                                "resize_keyboard": True,
                                "one_time_keyboard": True,
                            },
                        },
                    ),
                    daemon=True,
                ).start()
        return {"ok": True}

    if cmd == "/rooms":
        date_str, time_str = _default_tashkent_date_time()
        conn = get_connection()
        try:
            rooms = conn.execute(
                """SELECT r.*, p.access_mode, p.open_time, p.close_time, p.buffer_minutes, p.notes AS perm_notes
                   FROM rooms r JOIN room_permissions p ON r.id = p.room_id
                   WHERE r.is_active = 1 AND p.access_mode IN ('student_only', 'shared')
                   ORDER BY r.floor, r.id"""
            ).fetchall()
            free_lines = []
            for r in rooms:
                avail = compute_room_availability(conn, r, r, date_str, time_str)
                if avail["status"] in ("available", "closing_soon"):
                    free_lines.append(
                        f"• <b>{r['name']}</b> — {avail['occupied_seats']}/{avail['capacity']} occupied · {avail['available_seats']} free"
                    )
                elif avail["status"] == "occupied":
                    free_lines.append(f"• <b>{r['name']}</b> — FULL · {avail['capacity']}/{avail['capacity']}")
        finally:
            conn.close()
        if free_lines:
            shown = "\n".join(free_lines[:8])
            more = f"\n<i>+{len(free_lines) - 8} more in SpaceHub</i>" if len(free_lines) > 8 else ""
            reply = f"🟢 <b>Free AUT Rooms Now ({time_str} Tashkent)</b>\n{shown}{more}"
        else:
            reply = (
                f"🕒 <b>AUT Campus Status ({time_str} Tashkent)</b>\n"
                "No rooms are free right now (campus study hours are 08:00–21:00). "
                "Open SpaceHub to view and book tomorrow's open slots."
            )
        _send_telegram_message_async(chat_id, reply, include_open_btn=True)
        return {"ok": True}

    if cmd == "/bookings":
        conn = get_connection()
        try:
            user = conn.execute("SELECT id FROM users WHERE telegram_id = ?", (tg_id,)).fetchone() if tg_id else None
            lines = []
            if user:
                res_rows = conn.execute(
                    """SELECT rr.room_id, rr.reservation_date, rr.start_time, rr.end_time, rr.booking_code
                       FROM room_reservations rr
                       WHERE rr.user_id = ? AND rr.status = 'confirmed'
                       ORDER BY rr.reservation_date, rr.start_time LIMIT 6""",
                    (user["id"],),
                ).fetchall()
                for row in res_rows:
                    lines.append(
                        f"• <b>Room {row['room_id']}</b> — {row['reservation_date']} "
                        f"({row['start_time']}–{row['end_time']}) · <code>{row['booking_code']}</code>"
                    )
                sess_rows = conn.execute(
                    """SELECT s.title, s.room_id, s.session_date, s.start_time, s.end_time
                       FROM session_registrations sr
                       JOIN study_sessions s ON s.id = sr.session_id
                       WHERE sr.user_id = ? AND sr.status = 'confirmed'
                       ORDER BY s.session_date, s.start_time LIMIT 6""",
                    (user["id"],),
                ).fetchall()
                for row in sess_rows:
                    lines.append(
                        f"• <b>{row['title']}</b> (Room {row['room_id']}) — "
                        f"{row['session_date']} ({row['start_time']}–{row['end_time']})"
                    )
        finally:
            conn.close()
        if lines:
            reply = "📅 <b>Your Active AUT SpaceHub Bookings</b>\n" + "\n".join(lines)
        else:
            reply = "📅 You don't have any active bookings yet. Tap below to reserve a study room or join a session!"
        _send_telegram_message_async(chat_id, reply, include_open_btn=True)
        return {"ok": True}

    if cmd == "/help":
        reply = (
            "ℹ️ <b>AUT SpaceHub Commands</b>\n"
            "/start — Welcome screen & launch button\n"
            "/rooms — Check free AUT rooms right now\n"
            "/bookings — See your active bookings\n"
            "/help — Show this help menu\n\n"
            "You'll also receive automatic Telegram confirmations here whenever you book a room or join a session."
        )
        _send_telegram_message_async(chat_id, reply, include_open_btn=True)
        return {"ok": True}

    reply = "Tap <b>Open AUT SpaceHub</b> below to browse rooms, join sessions, or manage bookings."
    _send_telegram_message_async(chat_id, reply, include_open_btn=True)
    return {"ok": True}
