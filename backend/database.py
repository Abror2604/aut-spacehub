import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from .config import DB_PATH, DATABASE_URL, APP_TIMEZONE

SERIAL_ID_TABLES = {
    "users",
    "clubs",
    "club_leaders",
    "club_leader_whitelist",
    "holiday_broadcast_log",
    "classroom_schedules",
    "schedule_exceptions",
    "room_reservations",
    "study_sessions",
    "club_events",
    "session_registrations",
    "notifications",
    "admin_actions",
}

ADVISORY_WRITE_LOCK_KEY = 800031


def now_tashkent_iso() -> str:
    return datetime.now(APP_TIMEZONE).isoformat(timespec="seconds")


def is_postgres_url(url: str = None) -> bool:
    u = (url if url is not None else os.getenv("DATABASE_URL", DATABASE_URL)).strip().lower()
    return u.startswith("postgresql://") or u.startswith("postgres://")


def _replace_qmark_placeholders(sql: str) -> str:
    """Translate SQLite '?' parameter placeholders to PostgreSQL '%s' outside string literals."""
    out = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_single = not in_single
            out.append(ch)
        elif ch == "?" and not in_single:
            out.append("%s")
        elif ch == "%" and not in_single:
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def translate_sql_for_postgres(sql: str) -> str:
    """Translate SQLite-flavored SQL/DDL used by SpaceHub into standard PostgreSQL."""
    s = sql.strip()
    s = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", s, flags=re.IGNORECASE)
    if re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", s, flags=re.IGNORECASE):
        s = re.sub(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, count=1, flags=re.IGNORECASE)
        if "ON CONFLICT" not in s.upper():
            s = s.rstrip(";") + " ON CONFLICT DO NOTHING"
    s = _replace_qmark_placeholders(s)
    return s


def _insert_table_name(sql: str):
    m = re.match(r"^INSERT\s+(?:OR\s+IGNORE\s+)?INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)", sql.strip(), flags=re.IGNORECASE)
    return m.group(1).lower() if m else None


class PostgresCursorWrapper:
    """Thin cursor wrapper presenting SQLite-compatible lastrowid / rowcount / fetch methods."""

    def __init__(self, raw_cursor, lastrowid=None):
        self._cur = raw_cursor
        self.lastrowid = lastrowid
        self.rowcount = getattr(raw_cursor, "rowcount", -1)

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class PostgresConnectionWrapper:
    """Thin connection wrapper allowing existing SpaceHub queries to run unchanged on PostgreSQL."""

    backend = "postgresql"

    def __init__(self, raw_conn):
        self._conn = raw_conn

    def execute(self, sql: str, params=()):
        pg_sql = translate_sql_for_postgres(sql)
        tbl = _insert_table_name(sql)
        want_returning = (
            tbl in SERIAL_ID_TABLES
            and "RETURNING" not in pg_sql.upper()
            and "ON CONFLICT DO NOTHING" not in pg_sql.upper()
        )
        if want_returning:
            pg_sql = pg_sql.rstrip(";") + " RETURNING id"

        cur = self._conn.cursor()
        cur.execute(pg_sql, params or ())
        last_id = None
        if want_returning:
            row = cur.fetchone()
            if row is not None:
                last_id = row["id"] if isinstance(row, dict) else row[0]
        return PostgresCursorWrapper(cur, lastrowid=last_id)

    def executemany(self, sql: str, seq_of_params):
        pg_sql = translate_sql_for_postgres(sql)
        cur = self._conn.cursor()
        cur.executemany(pg_sql, seq_of_params)
        return PostgresCursorWrapper(cur)

    def executescript(self, script_sql: str):
        for stmt in script_sql.split(";"):
            clean = stmt.strip()
            if clean:
                self.execute(clean)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def _open_postgres_connection(dsn: str) -> PostgresConnectionWrapper:
    try:
        import psycopg
        from psycopg.rows import dict_row
        raw = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        return PostgresConnectionWrapper(raw)
    except ImportError:
        try:
            import psycopg2
            from psycopg2.extras import RealDictCursor
            raw = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
            raw.autocommit = True
            return PostgresConnectionWrapper(raw)
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL points to PostgreSQL, but neither 'psycopg' nor 'psycopg2' is installed. "
                "Install dependencies with: pip install -r requirements.txt"
            ) from exc


def get_connection(db_path: str = None):
    if db_path is None and is_postgres_url():
        dsn = os.getenv("DATABASE_URL", DATABASE_URL).strip()
        return _open_postgres_connection(dsn)

    path = db_path or os.getenv("SPACEHUB_DB_PATH", DB_PATH)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


@contextmanager
def transaction(conn, lock_key: int = ADVISORY_WRITE_LOCK_KEY):
    """
    Serializable write transaction across both backends:
    - SQLite: BEGIN IMMEDIATE (single-writer database lock)
    - PostgreSQL: BEGIN + pg_advisory_xact_lock(lock_key) (auto-released on COMMIT/ROLLBACK)
    """
    is_pg = getattr(conn, "backend", "sqlite") == "postgresql"
    if is_pg:
        conn.execute("BEGIN;")
        conn.execute("SELECT pg_advisory_xact_lock(?);", (int(lock_key),))
    else:
        conn.execute("BEGIN IMMEDIATE;")
    committed = False
    try:
        yield conn
        conn.execute("COMMIT;")
        committed = True
    finally:
        if not committed:
            conn.execute("ROLLBACK;")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id TEXT UNIQUE NOT NULL,
    username TEXT,
    full_name TEXT NOT NULL,
    email TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('student', 'club_leader', 'admin')),
    granted_by INTEGER REFERENCES users(id),
    granted_at TEXT NOT NULL,
    UNIQUE(user_id, role)
);

CREATE TABLE IF NOT EXISTS clubs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    category TEXT NOT NULL,
    description TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS club_leaders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    club_id INTEGER NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'revoked')),
    approved_by INTEGER REFERENCES users(id),
    approved_at TEXT,
    UNIQUE(user_id, club_id)
);

CREATE TABLE IF NOT EXISTS club_leader_whitelist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    added_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS holiday_broadcast_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    holiday_key TEXT NOT NULL,
    broadcast_year INTEGER NOT NULL,
    sent_count INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT NOT NULL,
    UNIQUE(holiday_key, broadcast_year)
);

CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    building TEXT NOT NULL DEFAULT 'Beshyogoch Main Campus',
    floor INTEGER NOT NULL,
    room_type TEXT NOT NULL,
    capacity INTEGER NOT NULL,
    amenities TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    qr_token TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS room_permissions (
    room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
    access_mode TEXT NOT NULL CHECK (access_mode IN ('student_only', 'club_only', 'shared', 'unavailable')),
    open_time TEXT NOT NULL DEFAULT '08:00',
    close_time TEXT NOT NULL DEFAULT '21:00',
    buffer_minutes INTEGER NOT NULL DEFAULT 0,
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS classroom_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    day_of_week TEXT NOT NULL CHECK (day_of_week IN ('Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday')),
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    course_title TEXT NOT NULL,
    instructor TEXT DEFAULT '',
    is_demo INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS schedule_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    exception_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    reason TEXT NOT NULL,
    exception_type TEXT NOT NULL CHECK (exception_type IN ('maintenance', 'admin_block', 'special_event', 'closure')),
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_code TEXT UNIQUE NOT NULL,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reservation_type TEXT NOT NULL CHECK (reservation_type IN ('student_study', 'club_event')),
    reservation_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    purpose TEXT DEFAULT '',
    expected_attendees INTEGER NOT NULL DEFAULT 1,
    is_exclusive INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('pending_approval', 'confirmed', 'checked_in', 'completed', 'rejected', 'cancelled', 'no_show')),
    check_in_deadline TEXT,
    checked_in_at TEXT,
    cancelled_at TEXT,
    cancellation_reason TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS study_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_code TEXT UNIQUE NOT NULL,
    session_type TEXT NOT NULL CHECK (session_type IN ('quiet', 'collaboration', 'club_event')),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    session_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    max_capacity INTEGER NOT NULL,
    min_group_size INTEGER NOT NULL DEFAULT 1,
    max_groups INTEGER,
    club_event_id INTEGER,
    is_public INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled')),
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS club_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    club_id INTEGER NOT NULL REFERENCES clubs(id) ON DELETE CASCADE,
    leader_user_id INTEGER NOT NULL REFERENCES users(id),
    reservation_id INTEGER REFERENCES room_reservations(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    category TEXT NOT NULL,
    event_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    room_id TEXT NOT NULL REFERENCES rooms(id),
    expected_participants INTEGER NOT NULL,
    is_open_to_all INTEGER NOT NULL DEFAULT 1,
    is_published INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('pending_approval', 'confirmed', 'rejected', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES study_sessions(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    group_size INTEGER NOT NULL DEFAULT 1,
    notes TEXT DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('confirmed', 'cancelled')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_key TEXT UNIQUE NOT NULL,
    notif_type TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    is_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_user_id INTEGER NOT NULL REFERENCES users(id),
    action_type TEXT NOT NULL,
    target_entity TEXT NOT NULL,
    target_id TEXT NOT NULL,
    details TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def init_db(db_path: str = None, seed: bool = True):
    conn = get_connection(db_path)
    conn.executescript(SCHEMA_SQL)
    for alter_sql in (
        "ALTER TABLE room_reservations ADD COLUMN checked_in_at TEXT",
        "ALTER TABLE room_reservations ADD COLUMN is_exclusive INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE room_reservations ADD COLUMN check_in_deadline TEXT",
        "ALTER TABLE room_reservations ADD COLUMN cancelled_at TEXT",
        "ALTER TABLE room_reservations ADD COLUMN cancellation_reason TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN show_name_in_occupancy INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE rooms ADD COLUMN qr_token TEXT",
        "ALTER TABLE users ADD COLUMN phone_number TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN language_code TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN is_premium INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN photo_url TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN last_active_at TEXT DEFAULT ''",
        "ALTER TABLE study_sessions ADD COLUMN created_by_user_id INTEGER REFERENCES users(id)",
        "ALTER TABLE room_reservations ADD COLUMN expiry_reminder_sent INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN study_year TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN study_cohort TEXT DEFAULT ''",
    ):
        try:
            conn.execute(alter_sql)
        except Exception:
            pass
    # On PostgreSQL, expand status CHECK constraint safely so existing Neon DBs accept checked_in/completed/no_show
    if getattr(conn, "backend", "sqlite") == "postgresql":
        for pg_sql in (
            "ALTER TABLE room_reservations DROP CONSTRAINT IF EXISTS room_reservations_status_check",
            "ALTER TABLE room_reservations ADD CONSTRAINT room_reservations_status_check CHECK (status IN ('pending_approval', 'confirmed', 'checked_in', 'completed', 'rejected', 'cancelled', 'no_show'))",
        ):
            try:
                conn.execute(pg_sql)
            except Exception:
                pass
    for k, v in (("max_group_seats", "6"), ("check_in_grace_minutes", "15"), ("max_booking_hours", "2"), ("weekend_open_time", "08:00"), ("weekend_close_time", "21:00"), ("ramadan_hayit_date", "2027-03-10"), ("kurban_hayit_date", "2027-05-17")):
        try:
            conn.execute("INSERT OR IGNORE INTO platform_settings (key, value) VALUES (?, ?)", (k, v))
        except Exception:
            pass
    if seed:
        seed_campus_data(conn)
    # Pre-approved AUT Club Leader Telegram usernames (case-insensitive, stored lowercase without @)
    initial_club_leaders = [
        "ganiyev_ab", "asiilbegimm", "abroratabaev", "uzblaw077", "ikramoffm",
        "iskandar_husainov", "bill_edon", "d1sstr0yss", "bmadat", "firdazzz",
        "generationkill00", "reiiiichhh", "zakkkak", "tshvaz", "dilshodbek_qodirovich",
    ]
    ts_wl = now_tashkent_iso()
    for uname in initial_club_leaders:
        try:
            conn.execute(
                "INSERT OR IGNORE INTO club_leader_whitelist (username, created_at) VALUES (?, ?)",
                (uname.lower(), ts_wl),
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    try:
        conn.commit()
    except Exception:
        pass
    # Idempotent schedule correction for existing live databases (Friday 08:00 COM 263 -> Room 301, Dr. Nilufar Khakimova)
    try:
        conn.execute(
            """UPDATE classroom_schedules
               SET room_id = '301', instructor = 'Dr. Nilufar Khakimova'
               WHERE room_id = '201' AND day_of_week = 'Friday'
                 AND start_time = '08:00' AND course_title = 'COM 263 (Int. Trade)'"""
        )
        for old_t, new_t in (
            ("TGM 312 (Int. Trade)", "TGM 312 (Int. Trade 2024)"),
            ("MGT 302 (Int. Trade)", "MGT 302 (Int. Trade 2024)"),
            ("ECN 306 (Int. Trade)", "ECN 306 (Int. Trade 2024)"),
            ("TGM 310 (Int. Trade)", "TGM 310 (Int. Trade 2024)"),
        ):
            conn.execute("UPDATE classroom_schedules SET course_title = ? WHERE course_title = ?", (new_t, old_t))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    # One-time migration: align existing room capacities with official AUT Beshyogoch floor plan
    try:
        cap_flag = conn.execute(
            "SELECT value FROM platform_settings WHERE key = 'official_blueprint_capacities_v1'"
        ).fetchone()
        if not cap_flag:
            official_caps = [
                ("201", 60, "Lecture Classroom (60 seats)"),
                ("202", 50, "Lecture Classroom (50 seats)"),
                ("301", 50, "Quiet Study & Classroom"),
                ("302", 50, "Business Collaboration Classroom"),
                ("303", 40, "PC Lab (303A + 303B)"),
                ("304", 50, "TEM 230 / Trade Classroom"),
                ("401", 50, "Lecture Classroom (50 seats)"),
                ("402", 50, "Physics & Study Classroom"),
                ("403", 50, "PC Lab (403A + 403B)"),
                ("404", 50, "Club & Collaboration Classroom"),
                ("501", 50, "Club Event Classroom"),
                ("503", 50, "PC Lab (503A + 503B)"),
                ("601", 50, "Lecture & Club Classroom"),
            ]
            for rid, cap, rtype in official_caps:
                conn.execute("UPDATE rooms SET capacity = ?, room_type = ? WHERE id = ?", (cap, rtype, rid))
            conn.execute(
                "INSERT OR REPLACE INTO platform_settings (key, value) VALUES ('official_blueprint_capacities_v1', 'true')"
            )
            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    # Ensure every room has a unique QR check-in token
    import secrets
    missing_qr = conn.execute("SELECT id FROM rooms WHERE qr_token IS NULL OR qr_token = ''").fetchall()
    for r in missing_qr:
        tok = f"rm{r['id']}_{secrets.token_urlsafe(8).replace('-', '').replace('_', '')[:10]}"
        conn.execute("UPDATE rooms SET qr_token = ? WHERE id = ?", (tok, r["id"]))
    return conn


def seed_campus_data(conn: sqlite3.Connection):
    """
    Seeds ONLY real AUT campus structure (13 Beshyogoch rooms, Fall 2026 class timetables,
    official clubs, and open upcoming study sessions with ZERO fake user bookings).
    """
    cur = conn.execute("SELECT COUNT(*) AS cnt FROM rooms")
    if cur.fetchone()["cnt"] > 0:
        return

    now_dt = datetime.now(APP_TIMEZONE)
    today = now_dt.date()
    tomorrow = today + timedelta(days=1)
    day_after = today + timedelta(days=2)
    ts = now_dt.isoformat(timespec="seconds")

    with transaction(conn):
        settings = [
            ("club_auto_approve", "false"),
            ("demo_mode", "false"),
            ("schedule_last_updated", today.isoformat()),
            ("schedule_term", "AUT Fall 2026 Timetable"),
            ("cancellation_cutoff_minutes", "15"),
            ("max_group_seats", "6"),
            ("check_in_grace_minutes", "15"),
        ]
        conn.executemany("INSERT OR IGNORE INTO platform_settings (key, value) VALUES (?, ?)", settings)

        # Official AUT Clubs (no fake users pre-seeded; real Telegram users register automatically on /start or Mini App open)
        clubs = [
            ("AUT Innovation & Entrepreneurship Club", "Business & Innovation", "Workshops, startup pitches, and design sprints for AUT students.", 1, ts),
            ("AUT Tech & Coding Society", "Technology", "Algorithm jams, hackathons, and software engineering study circles.", 1, ts),
            ("AUT Debate & Diplomacy Club", "Public Speaking", "Weekly parliamentary debates and MUN preparation.", 1, ts),
        ]
        conn.executemany(
            "INSERT INTO clubs (name, category, description, is_active, created_at) VALUES (?, ?, ?, ?, ?)",
            clubs,
        )

        # 13 AUT Beshyogoch Campus Rooms
        rooms = [
            ("201", "Room 201", "Beshyogoch Main Campus", 2, "Lecture Classroom (60 seats)", 60, "Whiteboard, Projector, Power Outlets"),
            ("202", "Room 202", "Beshyogoch Main Campus", 2, "Lecture Classroom (50 seats)", 50, "Whiteboard, Projector, Wi-Fi"),
            ("301", "Room 301", "Beshyogoch Main Campus", 3, "Quiet Study & Classroom", 50, "Quiet Zone, Whiteboard, Power Outlets"),
            ("302", "Room 302", "Beshyogoch Main Campus", 3, "Business Collaboration Classroom", 50, "Movable Tables, Whiteboard, Screen"),
            ("303", "Room 303", "Beshyogoch Main Campus", 3, "PC Lab (303A + 303B)", 40, "40 Workstations (20+20), Projector, Power Strips"),
            ("304", "Room 304", "Beshyogoch Main Campus", 3, "TEM 230 / Trade Classroom", 50, "Whiteboard, Projector, Natural Light"),
            ("401", "Room 401", "Beshyogoch Main Campus", 4, "Lecture Classroom (50 seats)", 50, "Whiteboard, Projector, AC"),
            ("402", "Room 402", "Beshyogoch Main Campus", 4, "Physics & Study Classroom", 50, "Large Desks, Projector, Power Outlets"),
            ("403", "Room 403", "Beshyogoch Main Campus", 4, "PC Lab (403A + 403B)", 50, "50 Workstations (25+25), Hybrid AV, Wi-Fi"),
            ("404", "Room 404", "Beshyogoch Main Campus", 4, "Club & Collaboration Classroom", 50, "Group Tables, Dual Whiteboards, Projector"),
            ("501", "Room 501", "Beshyogoch Main Campus", 5, "Club Event Classroom", 50, "Projector, Stage Mic, AV System"),
            ("503", "Room 503", "Beshyogoch Main Campus", 5, "PC Lab (503A + 503B)", 50, "50 Workstations (25+25), Quiet Zone, Projector"),
            ("601", "Room 601", "Beshyogoch Main Campus", 6, "Lecture & Club Classroom", 50, "Large Hall, Projector, Sound System"),
        ]
        conn.executemany(
            "INSERT INTO rooms (id, name, building, floor, room_type, capacity, amenities) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rooms,
        )

        perms = [
            ("201", "student_only", "08:00", "21:00", 0, "Individual & small-group student study"),
            ("202", "shared", "08:00", "21:00", 0, "Open for students and approved club activities"),
            ("301", "student_only", "08:00", "21:00", 0, "Quiet study priority"),
            ("302", "shared", "08:00", "21:00", 0, "Collaboration & club workshops"),
            ("303", "student_only", "08:00", "21:00", 0, "Student coding & study"),
            ("304", "shared", "08:00", "21:00", 0, "Study & club sessions"),
            ("401", "student_only", "08:00", "21:00", 0, "Quiet study"),
            ("402", "student_only", "08:00", "21:00", 0, "Student study"),
            ("403", "unavailable", "08:00", "21:00", 0, "Reserved for faculty & graduate labs"),
            ("404", "club_only", "08:00", "21:00", 0, "Dedicated club collaboration & workshop room"),
            ("501", "club_only", "08:00", "21:00", 0, "Dedicated club event hall"),
            ("503", "student_only", "08:00", "21:00", 0, "Quiet computer lab"),
            ("601", "shared", "08:00", "21:00", 0, "Large hall for major club events & open study"),
        ]
        conn.executemany(
            "INSERT INTO room_permissions (room_id, access_mode, open_time, close_time, buffer_minutes, notes) VALUES (?, ?, ?, ?, ?, ?)",
            perms,
        )

        # AUT Fall 2026 Class Schedules (Freshmen, SoDT, SoB)
        classes = [
            # Monday
            ("202", "Monday", "08:00", "10:50", "COM 225 (Sec 1)", "Zarrina"),
            ("202", "Monday", "12:00", "14:50", "COM 225 (Sec 2)", "Zarrina"),
            ("301", "Monday", "08:00", "10:50", "AEC 101 (Data Sci)", "Max Olson"),
            ("301", "Monday", "12:00", "14:50", "MAT 114 (Sec 11)", "Dr. Alisher"),
            ("302", "Monday", "08:00", "10:50", "AEC 101 (Ind. Eng)", "Max Olson"),
            ("303", "Monday", "12:00", "14:50", "SER 315 (SE 2024)", "Dr. Shirin N."),
            ("303", "Monday", "18:30", "21:00", "CSE 575 (M.S. SE)", "Dr. Rajan T."),
            ("304", "Monday", "08:00", "10:50", "TEM 230 (Int. Trade)", "Muhammad Yusuf M."),
            ("304", "Monday", "12:00", "14:50", "TGM 312 (Int. Trade 2024)", "Muhammad Yusuf M."),
            ("401", "Monday", "08:00", "10:50", "ECN 212 (BA Sec B)", "Dr. James"),
            ("401", "Monday", "12:00", "14:50", "SOS 110 (Bus & Tech)", "Dr. James"),
            ("402", "Monday", "08:00", "10:50", "PHY 121 (SE 2025)", "Dr. Daniyarbek R."),
            ("402", "Monday", "11:00", "11:50", "PHY 122 (SE 2025)", "Dr. Daniyarbek R."),
            ("403", "Monday", "15:00", "17:50", "FSE 100 (Sec 5)", "Dr. Uveze"),
            ("404", "Monday", "15:00", "16:00", "AIL 101 (Sec 11)", "Dr. Mohammed Talib"),
            ("404", "Monday", "17:00", "18:00", "AIL 101 (Sec 3)", "Khurshidbek A."),
            ("501", "Monday", "08:00", "10:50", "AEC 101 (BA Sec A)", "Mr. Khasan"),
            ("501", "Monday", "15:00", "17:50", "PRM 203 (Tourism)", "Khabibullo D."),
            ("601", "Monday", "08:00", "10:50", "FIS 201 (CS 2025)", "Dr. Artem"),
            ("601", "Monday", "15:00", "16:00", "AIL 101 (Sec 4)", "Dr. Khamidulla"),
            # Tuesday
            ("201", "Tuesday", "15:00", "17:50", "COM 225 (Sec 11)", "Dr. James"),
            ("202", "Tuesday", "10:00", "11:00", "AIL 101 (CS 2025)", "Dinora Gafurova"),
            ("301", "Tuesday", "08:00", "10:50", "COM 225 (Sec 10)", "Dr. James"),
            ("302", "Tuesday", "12:00", "14:50", "ECN 212 (Bus & Tech)", "Dr. Khamidulla"),
            ("303", "Tuesday", "12:00", "14:50", "CIS 105 (Sec 7)", "Nilufar Nosirjonova"),
            ("304", "Tuesday", "11:00", "12:00", "AIL 101 (SE 2025)", "Dinora Gafurova"),
            ("401", "Tuesday", "08:00", "10:50", "FIS 201 (Data Sci)", "Akbarjon K."),
            ("402", "Tuesday", "12:00", "14:50", "MGT 302 (Int. Trade 2024)", "Muzaffar Aripkhodjaev"),
            ("404", "Tuesday", "12:00", "14:50", "FIS 201 (BA Sec A)", "Akbarjon K."),
            ("501", "Tuesday", "08:00", "10:50", "FIS 201 (Int. Trade)", "Muzaffar Aripkhodjaev"),
            ("503", "Tuesday", "08:00", "10:50", "CIS 105 (Sec 1)", "Nilufar Nosirjonova"),
            ("601", "Tuesday", "08:00", "10:50", "MAT 275 (Ind. Eng)", "Mukhabbat K."),
            # Wednesday
            ("201", "Wednesday", "08:00", "10:50", "AEC 101 (Int. Trade)", "Max Olson"),
            ("201", "Wednesday", "15:00", "17:50", "COM 225 (Sec 11)", "Dr. James"),
            ("202", "Wednesday", "08:00", "10:50", "AEC 101 (BA Sec B)", "Mr. Khasan"),
            ("202", "Wednesday", "15:00", "17:50", "MAT 265 (Sec 5)", "Azizbek Abdullayev"),
            ("301", "Wednesday", "08:00", "10:50", "MAT 267 (CS 2025)", "Mukhabbat K."),
            ("303", "Wednesday", "15:00", "17:50", "FSE 100 (Sec 3)", "Dr. Uveze"),
            ("401", "Wednesday", "08:00", "10:50", "ECN 212 (BA Sec A)", "Dr. James"),
            ("402", "Wednesday", "08:00", "10:50", "PHY 121 (Ind. Eng)", "Dr. Daniyar R."),
            ("402", "Wednesday", "11:00", "11:50", "PHY 122 (Ind. Eng)", "Dr. Daniyar R."),
            ("403", "Wednesday", "11:00", "12:00", "AIL 101 (Bus & Tech)", "Khabibullo D."),
            ("404", "Wednesday", "15:00", "17:50", "COM 225 (Sec 7)", "Dr. Kuba"),
            ("501", "Wednesday", "12:00", "14:50", "COM 225 (Bus & Tech)", "Dr. James"),
            ("501", "Wednesday", "15:00", "17:50", "MAT 343 (SE 2024)", "Dr. Daniyarbek R."),
            ("503", "Wednesday", "08:00", "10:50", "SER 222 (SE 2025)", "Dr. Shirin N."),
            ("601", "Wednesday", "08:00", "10:50", "MAT 210 (Sec 2)", "Dr. Alisher"),
            ("601", "Wednesday", "15:00", "17:50", "MAT 210 (Sec 1)", "Dr. Alisher"),
            # Thursday
            ("201", "Thursday", "12:00", "14:50", "MAT 267 (SE 2025)", "Mukhabbat K."),
            ("202", "Thursday", "12:00", "14:50", "COM 225 (Sec 3)", "Zarrina"),
            ("301", "Thursday", "12:00", "14:50", "AEC 101 (CS 2025)", "Mr. Khasan"),
            ("302", "Thursday", "12:00", "14:50", "ECN 306 (Int. Trade 2024)", "Dr. Khamidulla"),
            ("303", "Thursday", "08:00", "10:50", "DAT 250 (Data Sci)", "Dr. Shirin"),
            ("304", "Thursday", "12:00", "14:50", "MAT 114 (Sec 11)", "Dr. Alisher"),
            ("401", "Thursday", "08:00", "10:50", "SOS 110 (BA Sec A)", "Khabibullo D."),
            ("402", "Thursday", "12:00", "14:50", "AEC 101 (Bus & Tech)", "Mr. Danyor"),
            ("404", "Thursday", "08:00", "10:50", "MAT 267 (Ind. Eng)", "Mukhabbat K."),
            ("501", "Thursday", "08:00", "10:50", "COM 225 (Sec 8)", "Dr. Kuba"),
            ("503", "Thursday", "15:00", "17:50", "SER 334 (SE 2024)", "Dr. Mohammed Uveze"),
            ("601", "Thursday", "08:00", "10:50", "ECN 211 (Int. Trade)", "Dr. Khamidulla"),
            # Friday
            ("301", "Friday", "08:00", "10:50", "COM 263 (Int. Trade)", "Dr. Nilufar Khakimova"),
            ("202", "Friday", "08:00", "10:50", "TGM 310 (Int. Trade 2024)", "Dr. Aisena"),
            ("302", "Friday", "10:00", "10:50", "AIL 101 (Ind. Eng)", "Dilafruz Ikramova"),
            ("304", "Friday", "08:00", "10:50", "AEC 101 (SE 2025)", "Max Olson"),
            ("402", "Friday", "08:00", "10:50", "PHY 121 (CS 2025)", "Dr. Daniyarbek R."),
            ("404", "Friday", "08:00", "09:00", "AIL 101 (Sec 8)", "Khurshidbek A."),
            ("501", "Friday", "08:00", "10:50", "MAT 265 (Sec 3)", "Dr. Jamol"),
            ("601", "Friday", "08:00", "09:00", "AIL 101 (BA Sec A)", "Khabibullo D."),
        ]
        conn.executemany(
            "INSERT INTO classroom_schedules (room_id, day_of_week, start_time, end_time, course_title, instructor) VALUES (?, ?, ?, ?, ?, ?)",
            classes,
        )

        # Open Study Sessions (100% open seats, ZERO fake bookings)
        sessions = [
            ("QS-101", "quiet", "Quiet Study — Final Exam & Reading Focus", "Silent individual workspace for exam prep, essays, and focused coursework.", "301", tomorrow.isoformat(), "12:00", "14:00", 15, 1, None, None, 1, "active", None, ts),
            ("QS-102", "quiet", "Quiet Study — Afternoon Focus Block", "Distraction-free silent study session in the computer lab.", "503", day_after.isoformat(), "13:00", "15:00", 12, 1, None, None, 1, "active", None, ts),
            ("CS-201", "collaboration", "Collaboration — Group Project & Case Prep", "Active, interactive room where discussion and whiteboarding are encouraged. Min 3 students per group.", "302", tomorrow.isoformat(), "14:00", "16:00", 16, 3, 4, None, 1, "active", None, ts),
        ]
        conn.executemany(
            """INSERT INTO study_sessions
            (session_code, session_type, title, description, room_id, session_date, start_time, end_time,
             max_capacity, min_group_size, max_groups, club_event_id, is_public, status, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            sessions,
        )
