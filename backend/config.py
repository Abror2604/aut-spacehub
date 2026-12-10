import os
from zoneinfo import ZoneInfo

APP_TIMEZONE = ZoneInfo("Asia/Tashkent")
TIMEZONE_NAME = "Asia/Tashkent"

CAMPUS_OPEN_HOUR = int(os.getenv("CAMPUS_OPEN_HOUR", "8"))    # 08:00
CAMPUS_CLOSE_HOUR = int(os.getenv("CAMPUS_CLOSE_HOUR", "21")) # 21:00
DEFAULT_BOOKING_BUFFER_MINUTES = int(os.getenv("BOOKING_BUFFER_MINUTES", "0"))

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://aut-spacehub.onrender.com").strip().rstrip("/")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("SPACEHUB_DB_PATH", os.path.join(os.path.dirname(__file__), "..", "spacehub.db"))

# Security hardening:
# - In production (when TELEGRAM_BOT_TOKEN is configured), DEMO_MODE defaults to False.
# - In local/unit tests without TELEGRAM_BOT_TOKEN, DEMO_MODE defaults to True unless explicitly disabled.
_raw_demo = os.getenv("DEMO_MODE")
if _raw_demo is not None:
    DEMO_MODE = _raw_demo.strip().lower() == "true"
else:
    DEMO_MODE = not bool(BOT_TOKEN)

INIT_DATA_MAX_AGE_SECONDS = int(os.getenv("INIT_DATA_MAX_AGE_SECONDS", "86400"))  # 24 hours


def get_allowed_origins() -> list[str]:
    """Strict CORS allowlist (no wildcard '*') for AUT SpaceHub and Telegram WebApp origins."""
    env_val = os.getenv("ALLOWED_ORIGINS", "").strip()
    if env_val:
        return [o.strip().rstrip("/") for o in env_val.split(",") if o.strip()]
    origins = [
        "https://aut-spacehub.onrender.com",
        "https://spacehub.aut-edu.uz",
        "https://web.telegram.org",
        "https://webk.telegram.org",
        "https://webz.telegram.org",
        "https://t.me",
    ]
    for extra in (MINI_APP_URL, os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")):
        if extra and extra not in origins:
            origins.append(extra)
    return origins


ALLOWED_ORIGINS = get_allowed_origins()

# Policy defaults (configurable by Admin in DB settings)
DEFAULT_CLUB_AUTO_APPROVE = os.getenv("CLUB_AUTO_APPROVE", "false").lower() == "true"
MIN_RESERVATION_MINUTES = 30
MAX_STUDENT_RESERVATION_MINUTES = 180
MAX_CLUB_RESERVATION_MINUTES = 240
