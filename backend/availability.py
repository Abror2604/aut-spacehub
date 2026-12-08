"""
Authoritative Room Availability & Seat-Capacity Engine (Asia/Tashkent).
Supports:
- Exclusive hard blockers (classes, admin exceptions, exclusive full-room bookings)
- Exact sweep-line seat summation across overlapping student, group, and club bookings
- Zero double-counting at adjacent boundaries (e.g., 08:00-09:00 and 09:00-10:00)
"""
from datetime import date
from typing import Dict, List, Optional, Tuple
from .config import TIMEZONE_NAME


FALL_CLASSES_END_DATE = "2026-12-29"
NEW_YEAR_CLOSED_START = "2026-12-30"
NEW_YEAR_CLOSED_END = "2027-01-02"


def is_new_year_closed(date_str: str) -> bool:
    return bool(date_str) and NEW_YEAR_CLOSED_START <= date_str <= NEW_YEAR_CLOSED_END


def to_mins(hhmm: str) -> int:
    h, m = hhmm.strip().split(":")
    return int(h) * 60 + int(m)


def to_hhmm(minutes: int) -> str:
    h = minutes // 60
    m = minutes % 60
    return f"{h:02d}:{m:02d}"


def format_duration(minutes: int) -> str:
    if minutes <= 0:
        return "0 minutes"
    hrs = minutes // 60
    mins = minutes % 60
    parts = []
    if hrs > 0:
        parts.append(f"{hrs} hour" + ("s" if hrs != 1 else ""))
    if mins > 0:
        parts.append(f"{mins} minute" + ("s" if mins != 1 else ""))
    return " ".join(parts)


def weekday_name(date_str: str) -> str:
    d = date.fromisoformat(date_str)
    return d.strftime("%A")


def merge_intervals(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not intervals:
        return []
    sorted_iv = sorted(intervals, key=lambda x: (x[0], x[1]))
    merged = [sorted_iv[0]]
    for start, end in sorted_iv[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def get_room_blocking_events(conn, room_id: str, target_date: str) -> List[Dict]:
    """
    Collects ALL authoritative schedule & reservation intervals for a room on target_date:
    1. Official recurring classroom schedules (exclusive=True)
    2. Administrative schedule exceptions / maintenance blocks (exclusive=True)
    3. Confirmed, checked-in, or pending_approval room reservations (seat-based unless is_exclusive=1)
    4. Active standalone study sessions (seat-based; club_event sessions linked to a club reservation are not double-counted)
    """
    dow = weekday_name(target_date)
    blocks: List[Dict] = []

    # 1. Recurring classes (exclusive; Fall 2026 classes end Dec 29, 2026)
    if target_date <= FALL_CLASSES_END_DATE:
        for r in conn.execute(
            "SELECT id, start_time, end_time, course_title, instructor FROM classroom_schedules WHERE room_id = ? AND day_of_week = ?",
            (room_id, dow),
        ).fetchall():
            blocks.append({
                "source": "class",
                "title": r["course_title"],
                "subtitle": r["instructor"],
                "start": r["start_time"],
                "end": r["end_time"],
                "start_min": to_mins(r["start_time"]),
                "end_min": to_mins(r["end_time"]),
                "exclusive": True,
                "seats": 0,
            })

    # 2. Schedule exceptions / admin blocks (exclusive)
    for r in conn.execute(
        "SELECT id, start_time, end_time, reason, exception_type FROM schedule_exceptions WHERE room_id = ? AND exception_date = ?",
        (room_id, target_date),
    ).fetchall():
        blocks.append({
            "source": "exception",
            "title": f"{r['exception_type'].replace('_', ' ').title()}: {r['reason']}",
            "subtitle": "Admin restriction",
            "start": r["start_time"],
            "end": r["end_time"],
            "start_min": to_mins(r["start_time"]),
            "end_min": to_mins(r["end_time"]),
            "exclusive": True,
            "seats": 0,
        })

    # 3. Room reservations (seat-based unless is_exclusive=1, joined with privacy-safe user label)
    for r in conn.execute(
        """SELECT rr.id, rr.booking_code, rr.reservation_type, rr.start_time, rr.end_time, rr.purpose,
                  rr.expected_attendees, rr.status, COALESCE(rr.is_exclusive, 0) AS is_exclusive,
                  u.username, u.full_name, COALESCE(u.show_name_in_occupancy, 0) AS show_name
           FROM room_reservations rr
           JOIN users u ON u.id = rr.user_id
           WHERE rr.room_id = ? AND rr.reservation_date = ? AND rr.status IN ('confirmed', 'checked_in', 'pending_approval')""",
        (room_id, target_date),
    ).fetchall():
        seats = int(r["expected_attendees"] or 1)
        is_excl = bool(r["is_exclusive"])
        uname = (r["username"] or "").strip().lstrip("@")
        full_name = (r["full_name"] or "").strip() or "AUT Student"
        occupant_label = f"{full_name} (@{uname})" if uname else full_name
        blocks.append({
            "source": r["reservation_type"],
            "title": r["purpose"] or ("Club Reservation" if r["reservation_type"] == "club_event" else "Study Booking"),
            "subtitle": f"{occupant_label} · {seats} seat{'s' if seats != 1 else ''} ({r['status']})",
            "occupant_label": occupant_label,
            "occupant_name": full_name,
            "occupant_username": uname,
            "status": r["status"],
            "start": r["start_time"],
            "end": r["end_time"],
            "start_min": to_mins(r["start_time"]),
            "end_min": to_mins(r["end_time"]),
            "exclusive": is_excl,
            "seats": seats,
        })

    # 4. Active standalone study sessions (skip club_event sessions already backed by a club_events room_reservation)
    for r in conn.execute(
        """SELECT id, session_code, session_type, title, start_time, end_time, max_capacity, club_event_id
           FROM study_sessions
           WHERE room_id = ? AND session_date = ? AND status = 'active'""",
        (room_id, target_date),
    ).fetchall():
        if r["club_event_id"] is not None:
            continue
        seats = int(r["max_capacity"] or 1)
        blocks.append({
            "source": f"session_{r['session_type']}",
            "title": r["title"],
            "subtitle": f"{r['session_code']} · {seats} seats",
            "start": r["start_time"],
            "end": r["end_time"],
            "start_min": to_mins(r["start_time"]),
            "end_min": to_mins(r["end_time"]),
            "exclusive": False,
            "seats": seats,
        })

    blocks.sort(key=lambda b: (b["start_min"], b["end_min"]))
    return blocks


def compute_peak_occupancy(
    blocks: List[Dict],
    capacity: int,
    start_min: int,
    end_min: int,
    buffer_min: int = 0,
) -> Tuple[int, Optional[str], bool]:
    """
    Exact sweep-line calculation over [start_min, end_min).
    Returns (peak_occupied_seats, exclusive_blocker_title_or_None, has_exclusive_blocker).
    Adjacent intervals [08:00, 09:00) and [09:00, 10:00) do NOT conflict because end events (-seats)
    are processed before start events (+seats) at the same timestamp.
    """
    events: List[Tuple[int, int]] = []
    for b in blocks:
        b_s = b["start_min"] - buffer_min
        b_e = b["end_min"] + buffer_min
        if b_s < end_min and b_e > start_min:
            if b.get("exclusive"):
                return capacity, b["title"], True
            ov_s = max(start_min, b_s)
            ov_e = min(end_min, b_e)
            if ov_e > ov_s:
                seats = int(b.get("seats") or 1)
                events.append((ov_s, seats))
                events.append((ov_e, -seats))

    if not events:
        return 0, None, False

    # Sort by time, then negative deltas BEFORE positive deltas at the exact same minute
    events.sort(key=lambda x: (x[0], x[1]))
    curr = 0
    peak = 0
    for _, delta in events:
        curr += delta
        if curr > peak:
            peak = curr
    return min(peak, capacity), None, False


def _compute_full_intervals(
    blocks: List[Dict],
    capacity: int,
    open_min: int,
    close_min: int,
    buffer_min: int = 0,
) -> List[Tuple[int, int]]:
    """
    Returns merged intervals within [open_min, close_min) where the room has 0 available seats
    (either due to an exclusive blocker or because total booked seats >= capacity).
    """
    exclusive_ivs: List[Tuple[int, int]] = []
    seat_events: List[Tuple[int, int]] = []
    for b in blocks:
        b_s = max(open_min, b["start_min"] - buffer_min)
        b_e = min(close_min, b["end_min"] + buffer_min)
        if b_e <= b_s:
            continue
        if b.get("exclusive"):
            exclusive_ivs.append((b_s, b_e))
        else:
            seats = int(b.get("seats") or 1)
            seat_events.append((b_s, seats))
            seat_events.append((b_e, -seats))

    full_ivs = list(exclusive_ivs)
    if seat_events:
        seat_events.sort(key=lambda x: (x[0], x[1]))
        curr = 0
        full_start = None
        i = 0
        n = len(seat_events)
        while i < n:
            t = seat_events[i][0]
            while i < n and seat_events[i][0] == t:
                curr += seat_events[i][1]
                i += 1
            if curr >= capacity and full_start is None:
                full_start = t
            elif curr < capacity and full_start is not None:
                if t > full_start:
                    full_ivs.append((full_start, t))
                full_start = None
        if full_start is not None and close_min > full_start:
            full_ivs.append((full_start, close_min))

    return merge_intervals(full_ivs)


def get_effective_hours(conn, perm_row, target_date: str):
    """Return (open_min, close_min), using Admin-configured weekend hours on Saturday/Sunday."""
    dow = weekday_name(target_date)
    if dow in ("Saturday", "Sunday"):
        try:
            wo = conn.execute("SELECT value FROM platform_settings WHERE key = 'weekend_open_time'").fetchone()
            wc = conn.execute("SELECT value FROM platform_settings WHERE key = 'weekend_close_time'").fetchone()
            o_str = (wo["value"] if wo and wo["value"] else "08:00")
            c_str = (wc["value"] if wc and wc["value"] else "21:00")
            return to_mins(o_str), to_mins(c_str)
        except Exception:
            return to_mins("08:00"), to_mins("21:00")
    return to_mins(perm_row["open_time"]), to_mins(perm_row["close_time"])


def compute_room_availability(
    conn,
    room_row,
    perm_row,
    target_date: str,
    check_time: str,
) -> Dict:
    """
    Authoritative capacity-aware free-interval calculation in Asia/Tashkent.
    Returns exact status, occupied_seats, available_seats, free_until,
    remaining_minutes, next_available_window, and all continuous bookable windows.
    """
    open_min, close_min = get_effective_hours(conn, perm_row, target_date)
    buffer_min = int(perm_row["buffer_minutes"] or 0)
    now_min = to_mins(check_time)
    capacity = int(room_row["capacity"])

    access_mode = perm_row["access_mode"]
    blocks = get_room_blocking_events(conn, room_row["id"], target_date)

    sched_count = conn.execute("SELECT COUNT(*) AS cnt FROM classroom_schedules").fetchone()["cnt"]
    schedule_warning = None if sched_count > 0 else "University timetable data is missing; availability cannot be confirmed."

    if is_new_year_closed(target_date):
        return {
            "room_id": room_row["id"],
            "name": room_row["name"],
            "building": room_row["building"],
            "floor": room_row["floor"],
            "room_type": room_row["room_type"],
            "capacity": capacity,
            "occupied_seats": 0,
            "available_seats": 0,
            "amenities": room_row["amenities"],
            "access_mode": access_mode,
            "student_bookable": False,
            "club_bookable": False,
            "date": target_date,
            "check_time": check_time,
            "status": "closed",
            "holiday_closed": True,
            "holiday_message": "🎉 Happy New Year! Campus & study rooms are closed Dec 30 – Jan 2 and reopen normally on Jan 3.",
            "free_until": None,
            "remaining_minutes": 0,
            "remaining_text": "Closed (New Year)",
            "next_available_start": "2027-01-03 08:00",
            "next_available_window": "Reopens Jan 3, 08:00",
            "free_windows": [],
            "events": [],
            "schedule_warning": None,
        }

    if access_mode == "unavailable" or not room_row["is_active"]:
        return {
            "room_id": room_row["id"],
            "name": room_row["name"],
            "building": room_row["building"],
            "floor": room_row["floor"],
            "room_type": room_row["room_type"],
            "capacity": capacity,
            "occupied_seats": capacity,
            "available_seats": 0,
            "is_full": True,
            "amenities": [a.strip() for a in room_row["amenities"].split(",") if a.strip()],
            "access_mode": access_mode,
            "timezone": TIMEZONE_NAME,
            "date": target_date,
            "checked_at": check_time,
            "status": "unavailable",
            "status_label": "UNAVAILABLE",
            "free_until": None,
            "remaining_minutes": 0,
            "remaining_text": "0 minutes",
            "next_available_start": None,
            "next_available_end": None,
            "next_available_window": None,
            "current_event": None,
            "free_windows": [],
            "events": blocks,
            "schedule_warning": schedule_warning,
        }

    merged_full = _compute_full_intervals(blocks, capacity, open_min, close_min, buffer_min)

    # Free (bookable >= 1 seat) windows are the complement of merged_full inside [open_min, close_min)
    free_windows: List[Tuple[int, int]] = []
    cursor = open_min
    for b_start, b_end in merged_full:
        if b_start > cursor:
            free_windows.append((cursor, b_start))
        cursor = max(cursor, b_end)
    if cursor < close_min:
        free_windows.append((cursor, close_min))

    free_window_dicts = [
        {"start": to_hhmm(s), "end": to_hhmm(e), "duration_minutes": e - s, "duration_text": format_duration(e - s)}
        for s, e in free_windows
    ]

    # Outside operating hours
    if now_min < open_min or now_min >= close_min:
        next_win = free_windows[0] if (now_min < open_min and free_windows) else None
        return {
            "room_id": room_row["id"],
            "name": room_row["name"],
            "building": room_row["building"],
            "floor": room_row["floor"],
            "room_type": room_row["room_type"],
            "capacity": capacity,
            "occupied_seats": 0,
            "available_seats": 0,
            "is_full": False,
            "amenities": [a.strip() for a in room_row["amenities"].split(",") if a.strip()],
            "access_mode": access_mode,
            "timezone": TIMEZONE_NAME,
            "date": target_date,
            "checked_at": check_time,
            "status": "closed",
            "status_label": "CLOSED",
            "free_until": None,
            "remaining_minutes": 0,
            "remaining_text": "0 minutes",
            "next_available_start": to_hhmm(next_win[0]) if next_win else None,
            "next_available_end": to_hhmm(next_win[1]) if next_win else None,
            "next_available_window": f"{to_hhmm(next_win[0])}–{to_hhmm(next_win[1])}" if next_win else None,
            "current_event": None,
            "free_windows": free_window_dicts,
            "events": blocks,
            "schedule_warning": schedule_warning,
        }

    # Exact seat occupancy at check_time
    occ_now, _, _ = compute_peak_occupancy(blocks, capacity, now_min, min(close_min, now_min + 1), buffer_min)
    avail_now = max(0, capacity - occ_now)

    # Check if check_time falls inside a free (at least 1 seat open) window
    active_free = next(((s, e) for s, e in free_windows if s <= now_min < e), None)
    if active_free and avail_now > 0:
        _, free_end = active_free
        remaining = free_end - now_min
        status = "closing_soon" if remaining <= 30 else "available"
        status_label = f"{avail_now}/{capacity} SEATS FREE" if occ_now > 0 else f"FREE UNTIL {to_hhmm(free_end)}"
        return {
            "room_id": room_row["id"],
            "name": room_row["name"],
            "building": room_row["building"],
            "floor": room_row["floor"],
            "room_type": room_row["room_type"],
            "capacity": capacity,
            "occupied_seats": occ_now,
            "available_seats": avail_now,
            "is_full": False,
            "amenities": [a.strip() for a in room_row["amenities"].split(",") if a.strip()],
            "access_mode": access_mode,
            "timezone": TIMEZONE_NAME,
            "date": target_date,
            "checked_at": check_time,
            "status": status,
            "status_label": status_label,
            "free_until": to_hhmm(free_end),
            "remaining_minutes": remaining,
            "remaining_text": format_duration(remaining),
            "next_available_start": check_time,
            "next_available_end": to_hhmm(free_end),
            "next_available_window": f"{check_time}–{to_hhmm(free_end)}",
            "current_event": None,
            "free_windows": free_window_dicts,
            "events": blocks,
            "schedule_warning": schedule_warning,
        }

    # Currently full or blocked by class/exception
    current_ev = next((b for b in blocks if b["start_min"] <= now_min < b["end_min"]), None)
    next_win = next(((s, e) for s, e in free_windows if s > now_min), None)
    next_start = to_hhmm(next_win[0]) if next_win else None
    next_end = to_hhmm(next_win[1]) if next_win else None
    next_window_str = f"{next_start}–{next_end}" if next_win else None
    status_label = f"OCCUPIED · NEXT FREE {next_start}" if next_start else "FULL · NO MORE SLOTS TODAY"

    return {
        "room_id": room_row["id"],
        "name": room_row["name"],
        "building": room_row["building"],
        "floor": room_row["floor"],
        "room_type": room_row["room_type"],
        "capacity": capacity,
        "occupied_seats": capacity,
        "available_seats": 0,
        "is_full": True,
        "amenities": [a.strip() for a in room_row["amenities"].split(",") if a.strip()],
        "access_mode": access_mode,
        "timezone": TIMEZONE_NAME,
        "date": target_date,
        "checked_at": check_time,
        "status": "occupied",
        "status_label": status_label,
        "free_until": None,
        "remaining_minutes": 0,
        "remaining_text": "0 minutes",
        "next_available_start": next_start,
        "next_available_end": next_end,
        "next_available_window": next_window_str,
        "current_event": current_ev,
        "free_windows": free_window_dicts,
        "events": blocks,
        "schedule_warning": schedule_warning,
    }


def check_capacity_available(
    conn,
    room_row,
    perm_row,
    target_date: str,
    start_time: str,
    end_time: str,
    requested_seats: int = 1,
    is_exclusive: bool = False,
) -> Tuple[bool, str, int]:
    """
    Authoritative seat-capacity check for [start_time, end_time).
    Returns (ok, reason, remaining_seats_before_this_booking).
    """
    s_min = to_mins(start_time)
    e_min = to_mins(end_time)
    if e_min <= s_min:
        return False, "End time must be after start time.", 0
    if is_new_year_closed(target_date):
        return False, "🎉 Happy New Year! Campus & study rooms are closed Dec 30 – Jan 2 and reopen on Jan 3.", 0
    open_min, close_min = get_effective_hours(conn, perm_row, target_date)
    if s_min < open_min or e_min > close_min:
        return False, f"Requested time is outside room booking hours ({perm_row['open_time']}–{perm_row['close_time']}).", 0

    capacity = int(room_row["capacity"])
    buffer_min = int(perm_row["buffer_minutes"] or 0)
    blocks = get_room_blocking_events(conn, room_row["id"], target_date)
    peak_occ, blocker_title, has_exclusive = compute_peak_occupancy(blocks, capacity, s_min, e_min, buffer_min)

    if has_exclusive:
        return False, f"Time conflict with '{blocker_title}' during {start_time}–{end_time}.", 0

    if is_exclusive and peak_occ > 0:
        return False, f"Exclusive full-room booking unavailable: {peak_occ}/{capacity} seat(s) already reserved.", 0

    remaining = max(0, capacity - peak_occ)
    if requested_seats > remaining:
        return (
            False,
            f"Not enough seats available for {start_time}–{end_time} ({peak_occ}/{capacity} occupied, {remaining} remaining).",
            remaining,
        )
    return True, "OK", remaining


def is_interval_free(conn, room_id: str, perm_row, target_date: str, start_time: str, end_time: str) -> Tuple[bool, str]:
    """Backwards-compatible helper checking whether at least 1 seat is available in [start_time, end_time)."""
    room_row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if not room_row:
        return False, "Room not found."
    ok, reason, _ = check_capacity_available(conn, room_row, perm_row, target_date, start_time, end_time, requested_seats=1)
    return ok, reason
