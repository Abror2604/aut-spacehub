import hashlib
import hmac
import json
import os
import time
from typing import Dict, Optional
from urllib.parse import parse_qsl
from fastapi import Header, HTTPException
from .config import INIT_DATA_MAX_AGE_SECONDS
from .database import get_connection, now_tashkent_iso


def _active_bot_token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _is_demo_mode() -> bool:
    raw = os.getenv("DEMO_MODE")
    if raw is not None:
        return raw.strip().lower() == "true"
    return not bool(_active_bot_token())


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_seconds: int = INIT_DATA_MAX_AGE_SECONDS,
) -> Dict:
    """
    Official Telegram Mini App initData HMAC-SHA256 verification + auth_date replay/expiry guard.
    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data or not bot_token:
        raise HTTPException(status_code=401, detail="Missing Telegram initData or bot token.")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Invalid Telegram initData: missing hash.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData signature.")

    # Enforce auth_date freshness to block replayed/expired Telegram sessions
    auth_date_raw = pairs.get("auth_date")
    if not auth_date_raw or not str(auth_date_raw).isdigit():
        raise HTTPException(status_code=401, detail="Invalid Telegram initData: missing auth_date.")
    now_ts = int(time.time())
    auth_ts = int(auth_date_raw)
    if auth_ts > now_ts + 60:
        raise HTTPException(status_code=401, detail="Invalid Telegram initData: auth_date is in the future.")
    if max_age_seconds > 0 and (now_ts - auth_ts) > max_age_seconds:
        raise HTTPException(status_code=401, detail="Telegram session expired. Please reopen SpaceHub from Telegram.")

    user_raw = pairs.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Telegram initData missing user payload.")
    return json.loads(user_raw)


def resolve_user_from_db(conn, telegram_id: str, full_name: str = "AUT Student", username: str = "", language_code: str = "", is_premium: bool = False, photo_url: str = "") -> Dict:
    tg_id = str(telegram_id)
    row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tg_id,)).fetchone()
    ts = now_tashkent_iso()

    if not row:
        cur = conn.execute(
            """INSERT INTO users (telegram_id, username, full_name, language_code, is_premium, photo_url, last_active_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (tg_id, username, full_name, language_code or "", 1 if is_premium else 0, photo_url or "", ts, ts),
        )
        user_id = cur.lastrowid
        conn.execute(
            "INSERT OR IGNORE INTO user_roles (user_id, role, granted_at) VALUES (?, 'student', ?)",
            (user_id, ts),
        )
        # Auto-assign Admin + Approved Club Leader to configured ADMIN_TELEGRAM_IDS,
        # OR to the very first real Telegram user who opens the platform when no admin exists yet.
        admin_ids = {x.strip() for x in os.getenv("ADMIN_TELEGRAM_IDS", "").split(",") if x.strip()}
        existing_admins = conn.execute("SELECT COUNT(*) AS cnt FROM user_roles WHERE role = 'admin'").fetchone()["cnt"]
        if (admin_ids and tg_id in admin_ids) or (not admin_ids and existing_admins == 0):
            conn.execute("INSERT OR IGNORE INTO user_roles (user_id, role, granted_at) VALUES (?, 'admin', ?)", (user_id, ts))
            conn.execute("INSERT OR IGNORE INTO user_roles (user_id, role, granted_by, granted_at) VALUES (?, 'club_leader', ?, ?)", (user_id, user_id, ts))
            first_club = conn.execute("SELECT id FROM clubs ORDER BY id LIMIT 1").fetchone()
            if first_club:
                conn.execute(
                    "INSERT OR IGNORE INTO club_leaders (user_id, club_id, status, approved_by, approved_at) VALUES (?, ?, 'approved', ?, ?)",
                    (user_id, first_club["id"], user_id, ts),
                )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    else:
        # Keep live Telegram profile fields & last_active_at updated on every open/request
        new_full = full_name if (full_name and full_name != "AUT Student") else row["full_name"]
        new_un = username or row["username"] or ""
        new_lang = language_code or (row["language_code"] if "language_code" in row.keys() else "") or ""
        new_prem = 1 if is_premium else (int(row["is_premium"]) if "is_premium" in row.keys() and row["is_premium"] else 0)
        new_photo = photo_url or (row["photo_url"] if "photo_url" in row.keys() else "") or ""
        conn.execute(
            "UPDATE users SET full_name = ?, username = ?, language_code = ?, is_premium = ?, photo_url = ?, last_active_at = ? WHERE id = ?",
            (new_full, new_un, new_lang, new_prem, new_photo, ts, row["id"]),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()

    # Check if user's Telegram @username is on the Admin-approved Club Leaders whitelist
    clean_uname = (row["username"] or "").strip().lstrip("@").lower()
    is_whitelisted_leader = False
    if clean_uname:
        wl_row = conn.execute(
            "SELECT id FROM club_leader_whitelist WHERE LOWER(username) = ?",
            (clean_uname,),
        ).fetchone()
        if wl_row:
            is_whitelisted_leader = True
            conn.execute(
                "INSERT OR IGNORE INTO user_roles (user_id, role, granted_at) VALUES (?, 'club_leader', ?)",
                (row["id"], ts),
            )

    roles = [
        r["role"]
        for r in conn.execute("SELECT role FROM user_roles WHERE user_id = ?", (row["id"],)).fetchall()
    ]
    approved_clubs = [
        dict(c)
        for c in conn.execute(
            """SELECT c.id, c.name, c.category FROM club_leaders cl
               JOIN clubs c ON c.id = cl.club_id
               WHERE cl.user_id = ? AND cl.status = 'approved' AND c.is_active = 1""",
            (row["id"],),
        ).fetchall()
    ]
    is_approved_leader = (
        is_whitelisted_leader
        or ("admin" in roles)
        or ("club_leader" in roles and len(approved_clubs) > 0)
    )
    return {
        "id": row["id"],
        "telegram_id": row["telegram_id"],
        "username": row["username"],
        "full_name": row["full_name"],
        "email": row["email"],
        "show_name_in_occupancy": bool(row["show_name_in_occupancy"]) if "show_name_in_occupancy" in row.keys() else False,
        "study_year": (row["study_year"] if "study_year" in row.keys() and row["study_year"] else ""),
        "study_cohort": (row["study_cohort"] if "study_cohort" in row.keys() and row["study_cohort"] else ""),
        "roles": roles,
        "is_admin": "admin" in roles,
        "is_whitelisted_club_leader": is_whitelisted_leader,
        "is_approved_club_leader": is_approved_leader,
        "approved_clubs": approved_clubs,
    }


def get_current_user(
    x_telegram_init_data: Optional[str] = Header(default=None),
    x_demo_telegram_id: Optional[str] = Header(default=None),
) -> Dict:
    """
    Authenticates via cryptographically signed Telegram WebApp initData (HMAC-SHA256).
    If BOT_TOKEN is not yet passed to uvicorn, safely parses Telegram initData user payload
    only when DEMO_MODE=true; in production set TELEGRAM_BOT_TOKEN on uvicorn and DEMO_MODE=false.
    """
    conn = get_connection()
    try:
        bot_token = _active_bot_token()
        demo_mode = _is_demo_mode()

        if x_telegram_init_data:
            if bot_token:
                tg_user = verify_telegram_init_data(x_telegram_init_data, bot_token)
            elif demo_mode:
                pairs = dict(parse_qsl(x_telegram_init_data, keep_blank_values=True))
                user_raw = pairs.get("user")
                if not user_raw:
                    raise HTTPException(status_code=401, detail="Telegram initData missing user payload.")
                tg_user = json.loads(user_raw)
            else:
                raise HTTPException(status_code=401, detail="Server TELEGRAM_BOT_TOKEN not configured.")

            full_name = f"{tg_user.get('first_name', '')} {tg_user.get('last_name', '')}".strip() or "AUT Student"
            return resolve_user_from_db(
                conn,
                str(tg_user["id"]),
                full_name,
                tg_user.get("username", ""),
                tg_user.get("language_code", ""),
                bool(tg_user.get("is_premium", False)),
                tg_user.get("photo_url", ""),
            )

        if demo_mode and x_demo_telegram_id:
            return resolve_user_from_db(conn, str(x_demo_telegram_id), f"AUT User {x_demo_telegram_id}", "")

        raise HTTPException(status_code=401, detail="Open SpaceHub from Telegram to authenticate.")
    finally:
        conn.close()


def require_club_leader(user: Dict) -> Dict:
    if not user.get("is_approved_club_leader"):
        raise HTTPException(status_code=403, detail="Access denied: Approved Club Leader permissions required.")
    return user


def require_admin(user: Dict) -> Dict:
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Access denied: Administrator permissions required.")
    return user
