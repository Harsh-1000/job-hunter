"""🩺 LinkedIn watcher: context for Claude, decision validation + bounds, applying actions, memory of past
decisions, admin messages, event trigger after a rate limit, the worker route. Claude is faked."""
import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import bot, db
from app import linkedin_watch as lw
from app.filters import Filters
from app.scanner import CycleResult, in_cooldown, probe_due, resting_until, start_cooldown
from tests.fakes import make_ctx


def run(coro):
    return asyncio.run(coro)


def cycle(minutes_ago, searches=2, error="", new=0):
    with db.conn() as c:
        c.execute("INSERT INTO cycles (ts, searches, listings, new_jobs, matched, error) VALUES (?,?,?,?,?,?)",
                  (db.iso(db.now() - timedelta(minutes=minutes_ago)), searches, 10, new, 0, error))


class FakeAI:
    enabled = True

    def __init__(self, decision=None):
        self.decision, self.bodies, self.last_error = decision, [], ""

    async def _post(self, path, body, key):
        assert path == "/linkedin-watch" and key == "decision"
        self.bodies.append(body)
        if self.decision is None:
            self.last_error = "over hourly budget"
        return self.decision


# ---------------- context ----------------

def test_history_buckets_classify_scans():
    cycle(50, new=3)
    cycle(47, error="LinkedIn rate limit (HTTP 429); backing off 10 min")
    cycle(44, searches=0)
    cycle(10, error="LinkedIn rate limit (connection refused); backing off 20 min")
    cycle(9, searches=0, error="network error: dns")
    cycle(400)                                      # older than 6 h: left out
    h = lw.history()
    tot = {k: sum(b[k] for b in h) for k in ("ok", "limit_429", "refused", "net_error", "idle", "new_jobs")}
    assert tot == {"ok": 1, "limit_429": 1, "refused": 1, "net_error": 1, "idle": 1, "new_jobs": 3}
    assert all(len(b["from_utc"]) == 5 for b in h)


def test_context_explains_the_job_and_shows_state():
    start_cooldown()
    ctx = lw.context("scheduled")
    assert "jobs-guest" in ctx["about"] and "429" in ctx["about"] and "rest" in ctx["about"]
    assert ctx["state"]["paused_until_utc"] and ctx["state"]["current_pause_minutes"] == 10
    assert ctx["limits"] == {"pause_minutes": [5, 90], "rest_hours": [1.0, 6.0]}


# ---------------- validation ----------------

@pytest.mark.parametrize("raw,expect", [
    ({"action": "pause", "minutes": 500, "reason": "x"}, ("pause", 90)),
    ({"action": "pause", "minutes": 1}, ("pause", 5)),
    ({"action": "rest", "minutes": 20}, ("rest", 60)),
    ({"action": "rest", "minutes": 9999}, ("rest", 360)),
    ({"action": "rest"}, ("rest", 180)),
    ({"action": "none", "minutes": 50}, ("none", 0)),
    ({"action": "resume", "minutes": "abc"}, ("resume", 0)),
])
def test_clean_clamps_to_bounds(raw, expect):
    d = lw.clean(raw)
    assert (d["action"], d["minutes"]) == expect


@pytest.mark.parametrize("raw", [None, "rest", {}, {"action": "use_proxy"}, {"action": "shell", "minutes": 1}])
def test_clean_rejects_anything_else(raw):
    assert lw.clean(raw) is None


def test_none_is_silent_unless_claude_asks():
    assert not lw.clean({"action": "none"})["notify"]
    assert lw.clean({"action": "none", "notify": True})["notify"]
    assert lw.clean({"action": "pause", "minutes": 10})["notify"]     # actions always reported


# ---------------- applying ----------------

def test_apply_pause_rest_resume():
    assert "paused LinkedIn for 30 min" in lw.apply(lw.clean({"action": "pause", "minutes": 30}))
    assert in_cooldown() and not resting_until() and not probe_due()
    probe = db.get_meta("cooldown_probe_at")
    assert db.iso(db.now() + timedelta(minutes=14)) < probe <= db.iso(db.now() + timedelta(minutes=15))
    assert "rested LinkedIn for 2 h" in lw.apply(lw.clean({"action": "rest", "minutes": 120}))
    assert resting_until() and not db.get_meta("cooldown_probe_at")
    assert "scanning LinkedIn again" in lw.apply(lw.clean({"action": "resume"}))
    assert not in_cooldown() and not resting_until()
    assert "nothing to resume" in lw.apply(lw.clean({"action": "resume"}))
    assert lw.apply(lw.clean({"action": "none"})) == "no change"


def test_check_records_memory_with_outcomes():
    ai = FakeAI({"action": "pause", "minutes": 20, "reason": "3 limits in 30 min", "notify": False})
    out = run(lw.check("rate limit just now", client=ai))
    assert out["decision"]["action"] == "pause" and in_cooldown()
    cycle(-5)   # a scan after the decision
    ai2 = FakeAI({"action": "none", "minutes": 0, "reason": "ok", "notify": False})
    run(lw.check(client=ai2))
    past = ai2.bodies[0]["past_decisions"]
    assert past[0]["action"] == "pause" and past[0]["reason"] == "3 limits in 30 min"
    assert "next_30_min" in past[0]
    assert len(lw.decisions()) == 2 and lw.recently_ran()


def test_memory_is_capped():
    for _ in range(lw.KEEP_DECISIONS + 5):
        lw.record(lw.clean({"action": "none"}), "no change", "t")
    assert len(lw.decisions()) == lw.KEEP_DECISIONS


def test_no_answer_changes_nothing():
    start_cooldown()
    before = db.get_meta("cooldown_until")
    assert run(lw.check(client=FakeAI(None))) is None
    assert db.get_meta("cooldown_until") == before and not lw.decisions()
    assert run(lw.check(client=SimpleNamespace(enabled=False))) is None


# ---------------- bot ----------------

def admin(uid=1):
    db.upsert_user(uid, uid * 10, f"u{uid}")
    db.update_user(uid, status="active", is_admin=1, filters=Filters().to_json())


def test_bot_tells_admins_what_it_did(monkeypatch):
    admin(1)
    db.upsert_user(2, 20, "u2")
    db.update_user(2, status="active", filters=Filters().to_json())
    ai = FakeAI({"action": "rest", "minutes": 180, "reason": "Limits every 10 min all evening.", "notify": False})
    monkeypatch.setattr(lw, "check", lambda trigger="scheduled", client=None: _real_check(trigger, ai))
    ctx = make_ctx()
    run(bot.run_linkedin_watch(ctx.application))
    msgs = [m for m in ctx.bot.sent]
    assert len(msgs) == 1 and msgs[0].chat_id == 10                       # admins only
    assert "LinkedIn watcher" in msgs[0].text and "Rested LinkedIn for 3 h" in msgs[0].text
    assert "Limits every 10 min" in msgs[0].text


_orig_check = lw.check


def _real_check(trigger, ai):
    return _orig_check(trigger, client=ai)


def test_bot_silent_when_nothing_to_say(monkeypatch):
    admin(1)
    ai = FakeAI({"action": "none", "minutes": 0, "reason": "healthy", "notify": False})
    monkeypatch.setattr(lw, "check", lambda trigger="scheduled", client=None: _real_check(trigger, ai))
    ctx = make_ctx()
    run(bot.run_linkedin_watch(ctx.application))
    assert not ctx.bot.sent


def test_rate_limit_triggers_a_check_right_away(monkeypatch):
    monkeypatch.setattr(bot, "settings", _with_ai())

    class LimitedScanner:
        async def run(self, only_user=None):
            return CycleResult(error="LinkedIn rate limit (HTTP 429); backing off 10 min")
    monkeypatch.setattr(bot, "Scanner", LimitedScanner)
    ctx = make_ctx()
    started = []
    ctx.application.create_task = lambda coro: (started.append(coro), coro.close())
    run(bot.run_cycle(ctx.application))
    assert len(started) == 1
    db.set_meta("watch_last", db.iso())                 # just ran: no second check within 5 min
    run(bot.run_cycle(ctx.application))
    assert len(started) == 1


def _with_ai():
    import dataclasses
    from app.config import settings
    return dataclasses.replace(settings, ai_url="http://ai:8787")


# ---------------- worker ----------------

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ai"))
import server  # noqa: E402


def test_worker_prompt_and_schema():
    body = lw.context("scheduled")
    p = server.watch_prompt(body)
    assert "<history_15min_buckets_utc>" in p and "Never" not in p        # rules in the prompt, hard line in system
    assert "proxies" in server.WATCH_SYSTEM and "cannot run commands" in server.WATCH_SYSTEM
    assert server.WATCH_SCHEMA["properties"]["action"]["enum"] == ["none", "pause", "rest", "resume"]
    with pytest.raises(server.AIError):
        server.watch_prompt({"state": "x"})


def test_worker_route(monkeypatch):
    monkeypatch.setattr(server, "_limited", lambda prompt, system, schema: {"action": "none", "minutes": 0,
                                                                           "reason": "", "notify": False})
    assert server.watch(lw.context("t"))["action"] == "none"


def test_admin_cli_reports_no_answer(monkeypatch):
    from app import admin as admin_cli

    async def none(trigger="manual", client=None):
        return None
    monkeypatch.setattr(lw, "check", none)
    assert admin_cli.main(["linkedin-watch"]) == 1


def test_watchdog_explains_a_rest():
    from app.scanner import start_rest
    start_rest(3, reason="3 rate limits within an hour")
    msg = bot.watchdog_problem(make_ctx().application)
    assert "resting until" in msg and "3 rate limits within an hour" in msg and "/world" in msg
