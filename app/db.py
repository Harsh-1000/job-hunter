"""SQLite storage.

users       one row per Telegram user: status, filters (JSON), parsed resume profile (JSON)
jobs        every LinkedIn job seen, shared by all users; full description fetched once
query_seen  which job IDs each LinkedIn search has already returned (stops paging early)
query_state when each search last ran
user_queries which searches each user has been attached to (to backfill a search others already ran)
deliveries  one row per (user, job): waiting -> [ai_wait] -> pending -> sent -> applied/saved/hidden, or rejected
ai_verdicts Claude's verdict per (job, resume hash): each job is judged once per resume
ai_prepared ✍️ Prepare kits (cover note, screening answers) per (user, job)
messages    message IDs in each chat, so "Clear chat" can delete them
world_jobs  🌍 Worldwide jobs from public job boards (app/world.py), with Claude's (or the rules') verdict
world_deliveries 🌍 which worldwide job went to which user: pending -> sent / hidden
cycles      one row per scheduled scan cycle (for "Is it working?", the watchdog and the daily report)
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterable

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    first_name TEXT, username TEXT,
    status TEXT NOT NULL DEFAULT 'pending',     -- pending | active | blocked
    is_admin INTEGER NOT NULL DEFAULT 0,
    filters TEXT, resume TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, last_seen TEXT, last_manual_scan TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    title TEXT, company TEXT, location TEXT, url TEXT, posted TEXT, posted_date TEXT,
    posted_at TEXT,                              -- when LinkedIn says it was posted (UTC), from "x min ago"
    easy_apply INTEGER,                          -- 1 Easy Apply · 0 company site · NULL unknown
    description TEXT, criteria TEXT, applicants TEXT, seniority TEXT, employment_type TEXT,
    detail_status TEXT NOT NULL DEFAULT 'none',  -- none | ok | failed
    detail_attempts INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS query_seen (
    qkey TEXT NOT NULL, job_id TEXT NOT NULL, seen_at TEXT NOT NULL,
    PRIMARY KEY (qkey, job_id)
);
CREATE TABLE IF NOT EXISTS query_state (qkey TEXT PRIMARY KEY, last_run TEXT, runs INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS deliveries (
    user_id INTEGER NOT NULL, job_id TEXT NOT NULL,
    keyword TEXT,
    status TEXT NOT NULL,          -- waiting | ai_wait | pending | sent | applied | saved | hidden | rejected
    score INTEGER, reason TEXT, reason_code TEXT, details TEXT,
    created_at TEXT NOT NULL, sent_at TEXT, message_id INTEGER,
    PRIMARY KEY (user_id, job_id)
);
CREATE INDEX IF NOT EXISTS deliveries_status ON deliveries(user_id, status);
CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, kind TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS user_queries (user_id INTEGER NOT NULL, qkey TEXT NOT NULL, PRIMARY KEY (user_id, qkey));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS cycles (
    ts TEXT NOT NULL, searches INTEGER, listings INTEGER, new_jobs INTEGER, matched INTEGER, error TEXT
);
CREATE INDEX IF NOT EXISTS cycles_ts ON cycles(ts);
CREATE TABLE IF NOT EXISTS questions (     -- things a job form asks that we don't know: asked in Telegram
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, job_id TEXT, question TEXT NOT NULL,
    status TEXT NOT NULL,          -- open | asked | answered | skipped
    message_id INTEGER, answer TEXT, ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS questions_user ON questions(user_id, status);
CREATE TABLE IF NOT EXISTS ai_prepared (
    user_id INTEGER NOT NULL, job_id TEXT NOT NULL, kit TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY (user_id, job_id)
);
CREATE TABLE IF NOT EXISTS world_jobs (
    uid TEXT PRIMARY KEY, source TEXT NOT NULL, company TEXT, title TEXT NOT NULL, location TEXT,
    remote INTEGER, url TEXT, description TEXT, posted_at TEXT, first_seen TEXT NOT NULL,
    verdict TEXT, judged_at TEXT
);
CREATE TABLE IF NOT EXISTS world_deliveries (
    user_id INTEGER NOT NULL, uid TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL, message_id INTEGER, PRIMARY KEY (user_id, uid)
);
CREATE TABLE IF NOT EXISTS ai_verdicts (
    job_id TEXT NOT NULL, phash TEXT NOT NULL, verdict TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY (job_id, phash)
);
"""

SHOWN = ("sent", "applied", "saved", "hidden")


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).strftime("%Y-%m-%d %H:%M:%S")   # same format as SQLite datetime()


@contextmanager
def conn():
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(settings.db_path, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init() -> None:
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        # migrations for databases created by older versions
        cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        if "posted_at" not in cols:
            c.execute("ALTER TABLE jobs ADD COLUMN posted_at TEXT")
        if "easy_apply" not in cols:
            c.execute("ALTER TABLE jobs ADD COLUMN easy_apply INTEGER")
        ucols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        if "ai_allowed" not in ucols:   # 1 = may use the Claude judge (admins always may)
            c.execute("ALTER TABLE users ADD COLUMN ai_allowed INTEGER NOT NULL DEFAULT 0")


def posted_at_from(text: str, seen: datetime | None = None) -> str | None:
    from .linkedin import posted_age_minutes
    age = posted_age_minutes(text)
    return iso((seen or now()) - timedelta(minutes=age)) if age is not None else None


def age_minutes(posted_at: str | None) -> float | None:
    if not posted_at:
        return None
    t = datetime.strptime(posted_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return (now() - t).total_seconds() / 60


# ---------------- meta ----------------

def get_meta(key: str, default: str = "") -> str:
    with conn() as c:
        r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_meta(key: str, value: str) -> None:
    with conn() as c:
        c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, value))


# ---------------- users ----------------

def get_user(user_id: int) -> sqlite3.Row | None:
    with conn() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def upsert_user(user_id: int, chat_id: int, first_name: str = "", username: str = "") -> sqlite3.Row:
    with conn() as c:
        c.execute(
            """INSERT INTO users (id, chat_id, first_name, username, created_at, last_seen)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET chat_id=excluded.chat_id, first_name=excluded.first_name,
                    username=excluded.username, last_seen=excluded.last_seen""",
            (user_id, chat_id, first_name, username, iso(), iso()))
        return c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def update_user(user_id: int, **fields) -> None:
    if not fields:
        return
    allowed = {"status", "is_admin", "filters", "resume", "paused", "last_manual_scan", "chat_id", "ai_allowed"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown user fields {bad}")
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE users SET {cols} WHERE id=?", (*fields.values(), user_id))


def users(status: str | None = None) -> list[sqlite3.Row]:
    with conn() as c:
        if status:
            return c.execute("SELECT * FROM users WHERE status=? ORDER BY created_at", (status,)).fetchall()
        return c.execute("SELECT * FROM users ORDER BY created_at").fetchall()


def admins() -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM users WHERE is_admin=1").fetchall()


def count_users(status: str) -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE status=?", (status,)).fetchone()[0]


def delete_user(user_id: int) -> None:
    with conn() as c:
        row = c.execute("SELECT chat_id FROM users WHERE id=?", (user_id,)).fetchone()
        c.execute("DELETE FROM deliveries WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM user_queries WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM ai_prepared WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM questions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM world_deliveries WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM meta WHERE key=?", (f"world_since:{user_id}",))
        c.execute("DELETE FROM users WHERE id=?", (user_id,))
        if row:
            c.execute("DELETE FROM messages WHERE chat_id=?", (row["chat_id"],))


# ---------------- jobs ----------------

def upsert_cards(cards: Iterable) -> None:
    with conn() as c:
        c.executemany(
            """INSERT INTO jobs (id, title, company, location, url, posted, posted_date, posted_at, first_seen)
               VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
            [(j.id, j.title, j.company, j.location, j.url, j.posted, j.posted_date, posted_at_from(j.posted), iso())
             for j in cards])


def save_details(job) -> None:
    with conn() as c:
        c.execute(
            """UPDATE jobs SET description=?, criteria=?, applicants=?, seniority=?, employment_type=?,
                   posted=COALESCE(NULLIF(?, ''), posted), posted_at=COALESCE(posted_at, ?),
                   easy_apply=?, detail_status='ok' WHERE id=?""",
            (job.description, json.dumps(job.criteria), job.applicants, job.seniority, job.employment_type,
             job.posted, posted_at_from(job.posted),
             None if job.easy_apply is None else int(job.easy_apply), job.id))


def detail_failed(job_id: str) -> int:
    with conn() as c:
        c.execute("UPDATE jobs SET detail_attempts=detail_attempts+1 WHERE id=?", (job_id,))
        n = c.execute("SELECT detail_attempts FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        if n >= 3:
            c.execute("UPDATE jobs SET detail_status='failed' WHERE id=?", (job_id,))
        return n


def get_job(job_id: str) -> sqlite3.Row | None:
    with conn() as c:
        return c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


# ---------------- searches ----------------

def query_seen_ids(qkey: str, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    with conn() as c:
        q = f"SELECT job_id FROM query_seen WHERE qkey=? AND job_id IN ({','.join('?' * len(ids))})"
        return {r[0] for r in c.execute(q, (qkey, *ids))}


def mark_query_seen(qkey: str, ids: list[str]) -> None:
    with conn() as c:
        c.executemany("INSERT OR IGNORE INTO query_seen (qkey, job_id, seen_at) VALUES (?,?,?)",
                      [(qkey, i, iso()) for i in ids])


def query_runs(qkey: str) -> int:
    with conn() as c:
        r = c.execute("SELECT runs FROM query_state WHERE qkey=?", (qkey,)).fetchone()
    return r[0] if r else 0


def query_ran(qkey: str) -> None:
    with conn() as c:
        c.execute("""INSERT INTO query_state (qkey, last_run, runs) VALUES (?,?,1)
                     ON CONFLICT(qkey) DO UPDATE SET last_run=excluded.last_run, runs=runs+1""", (qkey, iso()))


def attach_query(user_id: int, qkey: str) -> bool:
    """True the first time this user is attached to this search."""
    with conn() as c:
        return c.execute("INSERT OR IGNORE INTO user_queries (user_id, qkey) VALUES (?,?)",
                         (user_id, qkey)).rowcount > 0


def query_seen_since(qkey: str, hours: float) -> list[str]:
    with conn() as c:
        return [r[0] for r in c.execute("SELECT job_id FROM query_seen WHERE qkey=? AND seen_at >= ?",
                                        (qkey, iso(now() - timedelta(hours=hours))))]


# ---------------- deliveries ----------------

def add_waiting(user_id: int, job_ids: Iterable[str], keyword: str) -> int:
    with conn() as c:
        cur = c.executemany(
            """INSERT OR IGNORE INTO deliveries (user_id, job_id, keyword, status, created_at)
               VALUES (?,?,?, 'waiting', ?)""", [(user_id, j, keyword, iso()) for j in job_ids])
        return cur.rowcount


def deliveries(user_id: int, statuses: tuple[str, ...], limit: int = 500,
               since_hours: float | None = None) -> list[sqlite3.Row]:
    q = (f"""SELECT d.*, j.title, j.company, j.location, j.url, j.posted, j.applicants, j.seniority,
                    j.employment_type, j.description, j.detail_status, j.posted_at, j.easy_apply
             FROM deliveries d JOIN jobs j ON j.id=d.job_id
             WHERE d.user_id=? AND d.status IN ({','.join('?' * len(statuses))})""")
    args: list = [user_id, *statuses]
    if since_hours is not None:
        q += " AND d.created_at >= ?"
        args.append(iso(now() - timedelta(hours=since_hours)))
    q += " ORDER BY COALESCE(d.score, -1) DESC, d.created_at LIMIT ?"
    args.append(limit)
    with conn() as c:
        return c.execute(q, args).fetchall()


def get_delivery(user_id: int, job_id: str) -> sqlite3.Row | None:
    with conn() as c:
        return c.execute(
            """SELECT d.*, j.title, j.company, j.location, j.url, j.posted, j.applicants, j.seniority,
                      j.employment_type, j.description, j.detail_status, j.posted_at, j.easy_apply
               FROM deliveries d JOIN jobs j ON j.id=d.job_id WHERE d.user_id=? AND d.job_id=?""",
            (user_id, job_id)).fetchone()


def set_result(user_id: int, job_id: str, status: str, score: int | None, reason: str = "",
               reason_code: str = "", details: dict | None = None) -> None:
    with conn() as c:
        c.execute("""UPDATE deliveries SET status=?, score=?, reason=?, reason_code=?, details=?
                     WHERE user_id=? AND job_id=?""",
                  (status, score, reason, reason_code, json.dumps(details or {}), user_id, job_id))


def mark_sent(user_id: int, job_id: str, message_id: int | None) -> None:
    with conn() as c:
        c.execute("UPDATE deliveries SET status='sent', sent_at=?, message_id=? WHERE user_id=? AND job_id=?",
                  (iso(), message_id, user_id, job_id))


def set_status(user_id: int, job_id: str, status: str) -> bool:
    with conn() as c:
        return c.execute("UPDATE deliveries SET status=? WHERE user_id=? AND job_id=?",
                         (status, user_id, job_id)).rowcount > 0


def is_duplicate(user_id: int, job_id: str, title: str, company: str) -> bool:
    """Same title at the same company already queued/shown to this user in the last 7 days."""
    with conn() as c:
        return c.execute(
            f"""SELECT 1 FROM deliveries d JOIN jobs j ON j.id=d.job_id
                WHERE d.user_id=? AND d.job_id<>? AND lower(j.title)=lower(?) AND lower(j.company)=lower(?)
                  AND d.status IN ('pending',{','.join(repr(s) for s in SHOWN)})
                  AND d.created_at >= ?""",
            (user_id, job_id, title, company, iso(now() - timedelta(days=7)))).fetchone() is not None


def user_stats(user_id: int) -> dict[str, int]:
    with conn() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM deliveries WHERE user_id=? GROUP BY status",
                         (user_id,)).fetchall()
        today = c.execute("SELECT COUNT(*) FROM deliveries WHERE user_id=? AND sent_at >= date('now')",
                          (user_id,)).fetchone()[0]
    out = {r["status"]: r["n"] for r in rows}
    out["sent_today"] = today
    return out


def global_stats() -> dict[str, int]:
    with conn() as c:
        return {
            "users": c.execute("SELECT COUNT(*) FROM users WHERE status='active'").fetchone()[0],
            "pending_users": c.execute("SELECT COUNT(*) FROM users WHERE status='pending'").fetchone()[0],
            "jobs": c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
            "sent": c.execute("SELECT COUNT(*) FROM deliveries WHERE sent_at IS NOT NULL").fetchone()[0],
            "sent_today": c.execute("SELECT COUNT(*) FROM deliveries WHERE sent_at >= date('now')").fetchone()[0],
        }


def prune(job_days: int = 30, seen_days: int = 35) -> None:
    """Drop old jobs (and their non-kept deliveries) and old search history."""
    with conn() as c:
        cut = iso(now() - timedelta(days=job_days))
        c.execute("DELETE FROM deliveries WHERE created_at < ? AND status NOT IN ('applied','saved')", (cut,))
        c.execute("DELETE FROM jobs WHERE first_seen < ? AND id NOT IN (SELECT job_id FROM deliveries)", (cut,))
        c.execute("DELETE FROM query_seen WHERE seen_at < ?", (iso(now() - timedelta(days=seen_days)),))
        c.execute("DELETE FROM messages WHERE ts < ?", (iso(now() - timedelta(days=3)),))
        c.execute("DELETE FROM cycles WHERE ts < ?", (iso(now() - timedelta(days=2)),))
        c.execute("DELETE FROM ai_verdicts WHERE ts < ?", (cut,))
        c.execute("DELETE FROM ai_prepared WHERE ts < ?", (cut,))
        c.execute("DELETE FROM questions WHERE ts < ? AND status IN ('answered','skipped')", (cut,))
        c.execute("DELETE FROM world_deliveries WHERE created_at < ?", (cut,))
        c.execute("DELETE FROM world_jobs WHERE first_seen < ? AND uid NOT IN (SELECT uid FROM world_deliveries)",
                  (cut,))


# ---------------- Claude verdicts ----------------

def get_ai_verdict(job_id: str, phash: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT verdict FROM ai_verdicts WHERE job_id=? AND phash=?", (job_id, phash)).fetchone()
    return json.loads(r["verdict"]) if r else None


def put_ai_verdict(job_id: str, phash: str, verdict: dict) -> None:
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO ai_verdicts (job_id, phash, verdict, ts) VALUES (?,?,?,?)",
                  (job_id, phash, json.dumps(verdict), iso()))


def get_prepared(user_id: int, job_id: str) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT kit FROM ai_prepared WHERE user_id=? AND job_id=?", (user_id, job_id)).fetchone()
    return json.loads(r["kit"]) if r else None


def put_prepared(user_id: int, job_id: str, kit: dict) -> None:
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO ai_prepared (user_id, job_id, kit, ts) VALUES (?,?,?,?)",
                  (user_id, job_id, json.dumps(kit), iso()))


def ai_calls_since(hours: float) -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM ai_verdicts WHERE ts >= ?",
                         (iso(now() - timedelta(hours=hours)),)).fetchone()[0]


# ---------------- scan cycles (health) ----------------

def record_cycle(res) -> None:
    with conn() as c:
        c.execute("INSERT INTO cycles (ts, searches, listings, new_jobs, matched, error) VALUES (?,?,?,?,?,?)",
                  (iso(), res.searches, res.listings, res.new_jobs, res.matched, res.error or ""))


def last_cycle(ok_only: bool = False) -> sqlite3.Row | None:
    """Latest cycle; ok_only = latest one that actually searched LinkedIn without an error."""
    q = "SELECT * FROM cycles"
    if ok_only:
        q += " WHERE searches > 0 AND (error IS NULL OR error = '')"
    with conn() as c:
        return c.execute(q + " ORDER BY ts DESC LIMIT 1").fetchone()


def cycles_since(hours: float) -> dict[str, int]:
    with conn() as c:
        r = c.execute("""SELECT COUNT(*) n, COALESCE(SUM(listings),0) listings, COALESCE(SUM(new_jobs),0) new_jobs,
                                SUM(CASE WHEN error <> '' AND searches > 0 THEN 1 ELSE 0 END) errors
                         FROM cycles WHERE ts >= ?""", (iso(now() - timedelta(hours=hours)),)).fetchone()
    return {"cycles": r["n"], "listings": r["listings"], "new_jobs": r["new_jobs"], "errors": r["errors"] or 0}


def user_window(user_id: int, start: datetime, end: datetime | None = None) -> dict:
    """What happened for one user between start and end (UTC): checked, matched, sent, best score."""
    a, b = iso(start), iso(end or now())
    with conn() as c:
        checked = c.execute("SELECT COUNT(*) FROM deliveries WHERE user_id=? AND created_at >= ? AND created_at <= ?",
                            (user_id, a, b)).fetchone()[0]
        matched = c.execute(
            """SELECT COUNT(*), MAX(score) FROM deliveries WHERE user_id=? AND created_at >= ? AND created_at <= ?
               AND status IN ('pending','sent','applied','saved','hidden')""", (user_id, a, b)).fetchone()
        sent = c.execute("SELECT COUNT(*) FROM deliveries WHERE user_id=? AND sent_at >= ? AND sent_at <= ?",
                         (user_id, a, b)).fetchone()[0]
    return {"checked": checked, "matched": matched[0], "best": matched[1], "sent": sent}


# ---------------- chat messages (for Clear chat) ----------------

def track_message(chat_id: int, message_id: int, kind: str) -> None:
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO messages (chat_id, message_id, kind, ts) VALUES (?,?,?,?)",
                  (chat_id, message_id, kind, iso()))


def tracked_messages(chat_id: int, keep_kinds: tuple[str, ...] = ()) -> list[int]:
    """Message IDs Telegram still lets a bot delete (younger than 48 h), minus kept kinds."""
    with conn() as c:
        rows = c.execute("SELECT message_id, kind FROM messages WHERE chat_id=? AND ts >= ? ORDER BY message_id",
                         (chat_id, iso(now() - timedelta(hours=47, minutes=50)))).fetchall()
    return [r["message_id"] for r in rows if r["kind"] not in keep_kinds]


def forget_messages(chat_id: int, ids: list[int]) -> None:
    with conn() as c:
        c.executemany("DELETE FROM messages WHERE chat_id=? AND message_id=?", [(chat_id, i) for i in ids])


# ---------------- questions for the user (answer bank) ----------------

def _norm_q(q: str) -> str:
    return " ".join("".join(ch for ch in q.lower() if ch.isalnum() or ch.isspace()).split())


def add_question(user_id: int, job_id: str | None, question: str) -> int | None:
    """Queue a question to ask in Telegram. None if the same question is already waiting."""
    question = " ".join(question.split())[:200]
    if not question:
        return None
    with conn() as c:
        for r in c.execute("SELECT question FROM questions WHERE user_id=? AND status IN ('open','asked')",
                           (user_id,)):
            if _norm_q(r["question"]) == _norm_q(question):
                return None
        cur = c.execute("INSERT INTO questions(user_id, job_id, question, status, ts) VALUES (?,?,?,?,?)",
                        (user_id, job_id, question, "open", iso()))
        return cur.lastrowid


def questions(user_id: int, statuses: tuple[str, ...]) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(f"SELECT * FROM questions WHERE user_id=? AND status IN ({','.join('?' * len(statuses))}) "
                         "ORDER BY id", (user_id, *statuses)).fetchall()


def question_asked(qid: int, message_id: int) -> None:
    with conn() as c:
        c.execute("UPDATE questions SET status='asked', message_id=? WHERE id=?", (message_id, qid))


def question_by_message(user_id: int, message_id: int) -> sqlite3.Row | None:
    with conn() as c:
        return c.execute("SELECT * FROM questions WHERE user_id=? AND message_id=? AND status='asked'",
                         (user_id, message_id)).fetchone()


def close_question(qid: int, answer: str | None) -> None:
    with conn() as c:
        c.execute("UPDATE questions SET status=?, answer=? WHERE id=?",
                  ("answered" if answer else "skipped", answer, qid))


# ---------------- 🌍 Worldwide (app/world.py) ----------------

def world_add_jobs(jobs: Iterable[dict]) -> int:
    """New jobs only; a job already stored keeps its verdict."""
    t = iso()
    with conn() as c:
        cur = c.executemany(
            """INSERT OR IGNORE INTO world_jobs (uid, source, company, title, location, remote, url, description,
                                                 posted_at, first_seen)
               VALUES (:uid, :source, :company, :title, :location, :remote, :url, :description, :posted_at, :t)""",
            [{**j, "remote": None if j.get("remote") is None else int(bool(j["remote"])), "t": t} for j in jobs])
        return cur.rowcount


def world_get(uid: str) -> sqlite3.Row | None:
    with conn() as c:
        return c.execute("SELECT rowid, * FROM world_jobs WHERE uid=?", (uid,)).fetchone()


def world_get_by_rowid(rowid: int) -> sqlite3.Row | None:
    with conn() as c:
        return c.execute("SELECT rowid, * FROM world_jobs WHERE rowid=?", (rowid,)).fetchone()


def world_unjudged(limit: int, older_than: str | None = None) -> list[sqlite3.Row]:
    q = "SELECT rowid, * FROM world_jobs WHERE verdict IS NULL"
    args: list = []
    if older_than:
        q += " AND first_seen <= ?"
        args.append(older_than)
    with conn() as c:
        return c.execute(q + " ORDER BY first_seen, rowid LIMIT ?", (*args, limit)).fetchall()


def world_set_verdict(uid: str, verdict: dict) -> None:
    with conn() as c:
        c.execute("UPDATE world_jobs SET verdict=?, judged_at=? WHERE uid=?", (json.dumps(verdict), iso(), uid))


def world_judged_since(since: str) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT rowid, * FROM world_jobs WHERE verdict IS NOT NULL AND first_seen >= ? "
                         "ORDER BY first_seen", (since,)).fetchall()


def world_queue(user_id: int, uid: str) -> int:
    with conn() as c:
        return c.execute("INSERT OR IGNORE INTO world_deliveries (user_id, uid, status, created_at) "
                         "VALUES (?,?, 'pending', ?)", (user_id, uid, iso())).rowcount


def world_pending(user_id: int, limit: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("""SELECT w.rowid, w.*, d.status FROM world_deliveries d JOIN world_jobs w ON w.uid=d.uid
                            WHERE d.user_id=? AND d.status='pending' ORDER BY d.created_at, w.rowid LIMIT ?""",
                         (user_id, limit)).fetchall()


def world_mark(user_id: int, uid: str, status: str, message_id: int | None = None) -> None:
    with conn() as c:
        if message_id is None:
            c.execute("UPDATE world_deliveries SET status=? WHERE user_id=? AND uid=?", (status, user_id, uid))
        else:
            c.execute("UPDATE world_deliveries SET status=?, message_id=? WHERE user_id=? AND uid=?",
                      (status, message_id, user_id, uid))


def world_stats(user_id: int) -> dict:
    with conn() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM world_deliveries WHERE user_id=? GROUP BY status",
                         (user_id,)).fetchall()
        total = c.execute("SELECT COUNT(*) FROM world_jobs").fetchone()[0]
    out = {r["status"]: r["n"] for r in rows}
    out["jobs"] = total
    return out
