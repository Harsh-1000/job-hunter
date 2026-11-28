"""🩺 LinkedIn watcher: Claude Code looks after the LinkedIn scanner's health.

Every 15 min (and right after a rate limit) it hands Claude the full picture: what the scanner does and must
never do, the current pause / rest state, the last 6 hours of scans in 15-minute buckets, and its own last
decisions with what happened after each. Claude answers with ONE action from a fixed list:

    none     carry on as is
    pause    pause LinkedIn requests for N minutes (5–90), with one test request halfway
    rest     rest N hours (1–6): no LinkedIn request at all, then a fresh start
    resume   end the current pause / rest now

The bot applies it (Claude has no tools: it can't run commands, change code, or reach LinkedIn) and tells the
admins what it did and why. If Claude is unavailable, the rule-based guard in scanner.start_cooldown keeps
working on its own (3 limits in an hour -> 3 h rest).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from . import db
from .config import settings
from .scanner import clear_cooldown, in_cooldown, resting_until, start_rest

log = logging.getLogger(__name__)

ACTIONS = ("none", "pause", "rest", "resume")
PAUSE_MIN, PAUSE_MAX = 5, 90            # minutes
REST_MIN, REST_MAX = 1.0, 6.0           # hours
HISTORY_HOURS = 6
BUCKET_MIN = 15
KEEP_DECISIONS = 20
MIN_GAP_MINUTES = 5                     # an event-triggered check never runs more often than this

ABOUT = (
    "The scanner reads LinkedIn's public logged-out job search (jobs-guest endpoints) from one home IP address. "
    f"Every {settings.scan_every_minutes:g} min it runs its searches (keywords joined with OR, about 2 requests) "
    "plus one request per new job for its description, 2-5 s apart. LinkedIn limits requests per IP: it answers "
    "HTTP 429, or refuses the connection, when there were too many. On the first 429 the scan stops (no retries) "
    "and pauses 10 -> 20 -> 40 -> 60 min, with one test request halfway through each pause. A rest means no "
    "request at all, so LinkedIn's count for the IP clears completely. Users get alerts for jobs at most "
    f"{settings.live_max_age_minutes} min old, so long gaps lose jobs; repeated 429s also lose them and may make "
    "LinkedIn stricter. 🌍 Worldwide jobs come from other sources and are not affected by any of this."
)


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def history(hours: int = HISTORY_HOURS, now: datetime | None = None) -> list[dict]:
    """The last `hours` of scans in 15-minute buckets: ok scans, 429s, refused, idle (paused / skipped)."""
    now = now or db.now()
    start = now - timedelta(hours=hours)
    with db.conn() as c:
        rows = c.execute("SELECT * FROM cycles WHERE ts >= ? ORDER BY ts", (db.iso(start),)).fetchall()
    buckets: dict[int, dict] = {}
    for r in rows:
        i = int((_parse(r["ts"]) - start).total_seconds() // (BUCKET_MIN * 60))
        b = buckets.setdefault(i, {"ok": 0, "limit_429": 0, "refused": 0, "net_error": 0, "idle": 0,
                                   "requests": 0, "new_jobs": 0})
        err = r["error"] or ""
        if "connection refused" in err:
            b["refused"] += 1
        elif "rate limit" in err:
            b["limit_429"] += 1
        elif err:
            b["net_error"] += 1
        elif not r["searches"]:
            b["idle"] += 1
        else:
            b["ok"] += 1
        b["requests"] += r["searches"] or 0
        b["new_jobs"] += r["new_jobs"] or 0
    out = []
    for i in sorted(buckets):
        t = start + timedelta(minutes=i * BUCKET_MIN)
        out.append({"from_utc": db.iso(t)[11:16], **buckets[i]})
    return out


def state() -> dict:
    until = in_cooldown()
    return {
        "now_utc": db.iso(),
        "local_timezone": settings.timezone,
        "paused_until_utc": until or None,
        "resting": bool(resting_until()),
        "rest_reason": db.get_meta("rest_reason") or None if resting_until() else None,
        "current_pause_minutes": int(db.get_meta("cooldown_minutes", "0") or 0),
        "test_request_at_utc": db.get_meta("cooldown_probe_at") or None,
        "last_scan": db.get_meta("last_cycle") or None,
    }


def decisions() -> list[dict]:
    try:
        d = json.loads(db.get_meta("watch_log") or "[]")
    except ValueError:
        return []
    return d if isinstance(d, list) else []


def _with_outcomes(ds: list[dict], now: datetime | None = None) -> list[dict]:
    """Each past decision plus what happened in the 30 min after it (ok scans / limits)."""
    now = now or db.now()
    out = []
    with db.conn() as c:
        for d in ds[-8:]:
            t = d.get("ts") or ""
            if not t:
                continue
            end = db.iso(min(now, _parse(t) + timedelta(minutes=30)))
            rows = c.execute("SELECT searches, error FROM cycles WHERE ts > ? AND ts <= ?", (t, end)).fetchall()
            ok = sum(1 for r in rows if r["searches"] and not r["error"])
            lim = sum(1 for r in rows if "rate limit" in (r["error"] or ""))
            out.append({**{k: d.get(k) for k in ("ts", "action", "minutes", "reason")},
                        "next_30_min": f"{ok} ok scans, {lim} rate limits"})
    return out


def context(trigger: str) -> dict:
    return {"about": ABOUT, "trigger": trigger, "state": state(), "history": history(),
            "past_decisions": _with_outcomes(decisions()),
            "limits": {"pause_minutes": [PAUSE_MIN, PAUSE_MAX], "rest_hours": [REST_MIN, REST_MAX]}}


def clean(d) -> dict | None:
    """Validate Claude's decision and clamp it to the allowed bounds."""
    if not isinstance(d, dict) or d.get("action") not in ACTIONS:
        return None
    action = d["action"]
    try:
        minutes = int(round(float(d.get("minutes") or 0)))
    except (TypeError, ValueError):
        minutes = 0
    if action == "pause":
        minutes = max(PAUSE_MIN, min(PAUSE_MAX, minutes or 10))
    elif action == "rest":
        minutes = int(max(REST_MIN * 60, min(REST_MAX * 60, minutes or 180)))
    else:
        minutes = 0
    return {"action": action, "minutes": minutes,
            "reason": " ".join(str(d.get("reason") or "").split())[:300],
            "notify": bool(d.get("notify")) or action != "none"}


def apply(d: dict) -> str:
    """Carry out a (validated) decision. Returns a short description for the admin message."""
    a, m = d["action"], d["minutes"]
    if a == "pause":
        until = db.now() + timedelta(minutes=m)
        db.set_meta("cooldown_until", db.iso(until))
        db.set_meta("cooldown_probe_at", db.iso(db.now() + timedelta(minutes=m / 2)))
        db.set_meta("rest_until", "")
        return f"paused LinkedIn for {m} min (one test request after {m // 2} min)"
    if a == "rest":
        start_rest(m / 60, reason="decided by the LinkedIn watcher")
        return f"rested LinkedIn for {m / 60:g} h: no requests at all, then a fresh start"
    if a == "resume":
        if not in_cooldown():
            return "nothing to resume: LinkedIn wasn't paused"
        clear_cooldown()
        return "ended the pause: scanning LinkedIn again now"
    return "no change"


def record(d: dict, done: str, trigger: str) -> None:
    ds = decisions() + [{"ts": db.iso(), "trigger": trigger, "action": d["action"], "minutes": d["minutes"],
                         "reason": d["reason"], "done": done}]
    db.set_meta("watch_log", json.dumps(ds[-KEEP_DECISIONS:]))
    db.set_meta("watch_last", db.iso())


def recently_ran(minutes: int = MIN_GAP_MINUTES) -> bool:
    last = db.get_meta("watch_last")
    return bool(last) and last > db.iso(db.now() - timedelta(minutes=minutes))


async def check(trigger: str = "scheduled", client=None) -> dict | None:
    """One watcher round. Returns {"decision", "done"} or None if Claude couldn't answer."""
    from . import ai as ai_mod
    client = client or ai_mod.AIClient()
    if not client.enabled:
        return None
    raw = await client._post("/linkedin-watch", context(trigger), "decision")
    d = clean(raw)
    if d is None:
        log.info("LinkedIn watcher: no usable answer (%s)", client.last_error or "invalid")
        db.set_meta("watch_last", db.iso())
        return None
    done = apply(d)
    record(d, done, trigger)
    log.info("LinkedIn watcher: %s (%s) — %s", d["action"], done, d["reason"])
    return {"decision": d, "done": done}
