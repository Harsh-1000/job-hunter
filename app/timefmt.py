"""Times shown to people: the server's TIMEZONE (default Asia/Kolkata), 12-hour clock, e.g. "6:15 PM IST".
Everything is stored in UTC ("YYYY-MM-DD HH:MM:SS"); only what's displayed is converted."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .config import settings


def local_time(value: str | datetime | None, now: datetime | None = None) -> str:
    """'2026-11-28 12:45:54' (UTC) -> '6:15 PM IST'; another day -> '29 Nov, 6:15 PM IST'."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            dt = datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return value
    else:
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(settings.timezone)
    loc = dt.astimezone(tz)
    out = loc.strftime("%I:%M %p").lstrip("0") + f" {loc.tzname()}"
    if loc.date() != (now or datetime.now(timezone.utc)).astimezone(tz).date():
        out = f"{loc.day} {loc:%b}, " + out
    return out
