"""Times shown to people: local time zone (IST by default), 12-hour clock."""
from datetime import datetime, timezone

import pytest

from app import ui
from app.timefmt import local_time

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)      # 5:30 PM IST


@pytest.mark.parametrize("value, out", [
    ("2026-11-28 12:45:54", "6:15 PM IST"),
    ("2026-11-28 03:30:00", "9:00 AM IST"),
    ("2026-11-28 18:29:00", "11:59 PM IST"),
    ("2026-11-28 18:30:00", "29 Nov, 12:00 AM IST"),               # next day in India
    (datetime(2026, 11, 27, 6, 30, tzinfo=timezone.utc), "27 Nov, 12:00 PM IST"),
    ("", ""), (None, ""), ("not a time", "not a time"),
])
def test_local_time(value, out):
    assert local_time(value, now=NOW) == out


def test_no_utc_in_user_texts():
    import inspect
    from app import bot, scanner
    for mod in (ui, bot, scanner):
        src = inspect.getsource(mod)
        assert " UTC\"" not in src and " UTC.\"" not in src and "} UTC" not in src, mod.__name__


def test_ai_error_text_hides_server_details():
    from app import ai
    for err in (ai.NO_LOGIN, "offline (ConnectError)", "HTTP 500: boom", "over hourly budget", ""):
        t = ui.ai_error_text(err)
        assert "jobhunter" not in t and "HTTP" not in t and "Connect" not in t and t.startswith("Claude")
