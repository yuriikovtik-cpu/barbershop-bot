import html
import os
import re
from datetime import datetime, timedelta, date, time
import pytz

KYIV_TZ = pytz.timezone("Europe/Kyiv")
PHONE_DIGITS_RE = re.compile(r"\d")


def parse_admin_ids() -> list[int]:
    ids: list[int] = []
    for raw in os.getenv("ADMIN_IDS", "").split(","):
        cleaned = raw.strip()
        if cleaned.isdigit():
            ids.append(int(cleaned))
    return ids


def to_kyiv(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(KYIV_TZ)
    return KYIV_TZ.localize(dt)


def kyiv_day_bounds(target_date: date) -> tuple[datetime, datetime]:
    start = KYIV_TZ.localize(datetime.combine(target_date, time.min))
    end = KYIV_TZ.localize(datetime.combine(target_date, time.max))
    return start, end


def escape_html(value: str | None, fallback: str = "") -> str:
    return html.escape(value if value is not None else fallback)


def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    digits = PHONE_DIGITS_RE.findall(cleaned)
    if len(digits) < 9 or len(digits) > 15:
        return None
    return cleaned


def get_available_slots(
    target_date: date,
    work_start: time,
    work_end: time,
    service_duration_mins: int,
    existing_appointments: list,
    now_dt: datetime | None = None,
) -> list[str]:
    available_slots: list[str] = []
    current_time = datetime.combine(target_date, work_start)
    end_time = datetime.combine(target_date, work_end)
    service_duration = timedelta(minutes=service_duration_mins)

    occupied_slots: list[tuple[datetime, datetime]] = []
    for appt in existing_appointments:
        dt_start = to_kyiv(appt.datetime_start).replace(tzinfo=None)
        duration = appt.service.duration if appt.service else 60
        dt_end = dt_start + timedelta(minutes=duration)
        occupied_slots.append((dt_start, dt_end))

    now_kyiv = to_kyiv(now_dt).replace(tzinfo=None) if now_dt else datetime.now(KYIV_TZ).replace(tzinfo=None)
    while current_time + service_duration <= end_time:
        if target_date == now_kyiv.date() and current_time <= now_kyiv:
            current_time += timedelta(minutes=30)
            continue

        slot_end = current_time + service_duration
        is_free = True
        for o_start, o_end in occupied_slots:
            if current_time < o_end and slot_end > o_start:
                is_free = False
                break

        if is_free:
            available_slots.append(current_time.strftime("%H:%M"))

        current_time += timedelta(minutes=30)  # Крок у 30 хвилин

    return available_slots
