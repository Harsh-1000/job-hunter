"""🌍 Worldwide: AI and backend engineer jobs for 0–2 years of experience, from anywhere in the world.

A separate feature next to the LinkedIn scanner: own tables (world_jobs / world_deliveries), own schedule,
own alerts. It never touches the LinkedIn scanner, its searches or its deliveries.

Where jobs come from (all public job feeds meant to be read by programs, no login, no scraping of pages):
  * company job boards on Greenhouse, Lever and Ashby (official JSON board APIs);
  * Remotive, Remote OK, Arbeitnow (public job APIs; alerts link back to them, as they ask).

How it works, per cycle:
  1. fetch the sources that are due (each has its own polite interval), keep only engineering titles that
     look AI or backend and not senior (cheap, no Claude);
  2. Claude reads each new job (batched, no tools) and decides: AI / backend / other, the experience it
     really asks for, whether 0–2 years is fine, remote or on-site, open to candidates in India, visa
     sponsorship, a score and one line why. One verdict per job, shared by every user;
  3. if Claude is off or busy for too long, simple rules decide instead (marked "⚙️ Rule match");
  4. each user who switched 🌍 on gets the jobs that fit their roles and "where" choice.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

import httpx
from bs4 import BeautifulSoup

from . import db
from .config import settings
from .filters import Filters

log = logging.getLogger(__name__)

UA = "job-hunter-bot/1.0 (personal job alerts)"
MAX_YEARS = 2                 # the feature is for 0–2 years of experience
MAX_AGE_DAYS = 14             # older postings are ignored
MIN_SCORE = 50                # Claude's score needed to send a job
BATCH = 6                     # jobs per Claude call
AI_CALLS_PER_CYCLE = 3        # keeps the LinkedIn judge first in line for the shared Claude budget
AI_WAIT_MINUTES = 120         # a job Claude couldn't read by then is decided by the rules
REQUESTS_PER_CYCLE = 15
REQUEST_GAP_S = 1.5
BOARD_EVERY_H = 3
MISSING_RETRY_DAYS = 7
DESC_CHARS = 2500             # of each description sent to Claude
SEND_PER_CYCLE = 5            # worldwide alerts per user per cycle

ROLES = {"ai": "🤖 AI / ML", "backend": "🧩 Backend"}
WHERE = {
    "open": "🌐 Remote open to India + on-site with visa sponsorship",
    "remote": "🏠 Remote open to India only",
    "any": "🗺️ Everything (also on-site abroad without sponsorship)",
}
SOURCE_NAMES = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby",
                "remotive": "Remotive", "remoteok": "Remote OK", "arbeitnow": "Arbeitnow"}

# Company boards: (kind, board token, company name). A token that answers 404 is skipped for a week and
# listed in /world (admin), so a wrong or renamed one costs nothing. Add more with WORLD_BOARDS in .env:
#   WORLD_BOARDS=greenhouse:somecompany,lever:other,ashby:third
BOARDS: list[tuple[str, str, str]] = [
    ("greenhouse", "anthropic", "Anthropic"), ("greenhouse", "databricks", "Databricks"),
    ("greenhouse", "scaleai", "Scale AI"), ("greenhouse", "stripe", "Stripe"),
    ("greenhouse", "cloudflare", "Cloudflare"), ("greenhouse", "airbnb", "Airbnb"),
    ("greenhouse", "figma", "Figma"), ("greenhouse", "discord", "Discord"),
    ("greenhouse", "coinbase", "Coinbase"), ("greenhouse", "dropbox", "Dropbox"),
    ("greenhouse", "gitlab", "GitLab"), ("greenhouse", "mongodb", "MongoDB"),
    ("greenhouse", "elastic", "Elastic"), ("greenhouse", "twilio", "Twilio"),
    ("greenhouse", "datadog", "Datadog"), ("greenhouse", "postman", "Postman"),
    ("greenhouse", "vercel", "Vercel"), ("greenhouse", "samsara", "Samsara"),
    ("greenhouse", "brex", "Brex"), ("greenhouse", "robinhood", "Robinhood"),
    ("greenhouse", "instacart", "Instacart"), ("greenhouse", "pinterest", "Pinterest"),
    ("greenhouse", "reddit", "Reddit"), ("greenhouse", "lyft", "Lyft"),
    ("greenhouse", "asana", "Asana"), ("greenhouse", "affirm", "Affirm"),
    ("greenhouse", "okta", "Okta"), ("greenhouse", "intercom", "Intercom"),
    ("lever", "mistral", "Mistral AI"), ("lever", "palantir", "Palantir"),
    ("lever", "spotify", "Spotify"), ("lever", "plaid", "Plaid"), ("lever", "meesho", "Meesho"),
    ("ashby", "openai", "OpenAI"), ("ashby", "cohere", "Cohere"), ("ashby", "notion", "Notion"),
    ("ashby", "linear", "Linear"), ("ashby", "ramp", "Ramp"), ("ashby", "replit", "Replit"),
    ("ashby", "elevenlabs", "ElevenLabs"), ("ashby", "langchain", "LangChain"),
    ("ashby", "supabase", "Supabase"), ("ashby", "posthog", "PostHog"), ("ashby", "modal", "Modal"),
    ("ashby", "perplexity", "Perplexity"),
]
FEEDS: list[tuple[str, float]] = [("remotive", 6), ("remoteok", 2), ("arbeitnow", 2)]   # (source, every N hours)

URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{token}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{token}",
    "remotive": "https://remotive.com/api/remote-jobs?category=software-dev",
    "remoteok": "https://remoteok.com/api",
    "arbeitnow": "https://www.arbeitnow.com/api/job-board-api",
}

# ---------------- titles: cheap first pass, before Claude ----------------

AI_TITLE = re.compile(r"\b(ai|a\.i\.|ml|machine learning|llm|llms|genai|gen ai|generative|nlp|deep learning|"
                      r"applied scientist|research engineer|mlops|data scientist|computer vision|agents?)\b", re.I)
BACKEND_TITLE = re.compile(r"\b(back[\s-]?end|backend|server[\s-]?side|api|platform|distributed systems|"
                           r"software engineer|software developer|sde|swe|python|golang|go engineer|node(\.js)?|"
                           r"java|full[\s-]?stack|infrastructure)\b", re.I)
ENGINEER = re.compile(r"\b(engineer|developer|scientist|sde|swe|programmer)\b", re.I)
TOO_SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead|leader|manager|director|head|vp|vice president|"
                        r"architect|distinguished|chief|cto|iii|iv|intern|internship|working student)\b", re.I)


def title_role(title: str) -> str | None:
    """'ai' / 'backend' for an engineering title that isn't senior, else None."""
    t = title or ""
    if not ENGINEER.search(t) or TOO_SENIOR.search(t):
        return None
    if AI_TITLE.search(t):
        return "ai"
    if BACKEND_TITLE.search(t):
        return "backend"
    return None


# ---------------- normalised job ----------------

@dataclass
class WorldJob:
    uid: str                 # "<source>:<board>:<id>", unique
    source: str              # greenhouse / lever / ashby / remotive / remoteok / arbeitnow
    company: str
    title: str
    location: str = ""
    remote: bool | None = None
    url: str = ""
    description: str = ""
    posted_at: str | None = None   # "YYYY-MM-DD HH:MM:SS" UTC

    def to_dict(self) -> dict:
        return asdict(self)


def text_of(raw: str | None, limit: int = 8000) -> str:
    """HTML (sometimes HTML-escaped HTML, like Greenhouse) to plain text."""
    s = raw or ""
    if "&lt;" in s:
        s = html.unescape(s)
    soup = BeautifulSoup(s, "html.parser")
    for br in soup.find_all(["br", "li", "p", "h1", "h2", "h3", "h4"]):
        br.insert_before("\n")
    out = re.sub(r"[ \t\xa0]+", " ", soup.get_text(" "))
    return re.sub(r"\n\s*\n+", "\n", out).strip()[:limit]


def _ts(v) -> str | None:
    """ISO string / epoch seconds / epoch ms -> 'YYYY-MM-DD HH:MM:SS' UTC."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
            n = float(v)
            dt = datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        return None


def _remote_words(*parts: str) -> bool | None:
    s = " ".join(p or "" for p in parts).lower()
    if re.search(r"\b(remote|anywhere|worldwide|distributed|work from home|wfh)\b", s):
        return True
    return None


def parse_greenhouse(data: dict, token: str, company: str) -> list[WorldJob]:
    out = []
    for j in (data.get("jobs") if isinstance(data, dict) else None) or []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("title"):
            continue
        loc = ((j.get("location") or {}).get("name") or "") if isinstance(j.get("location"), dict) else ""
        out.append(WorldJob(f"greenhouse:{token}:{j['id']}", "greenhouse", company, str(j["title"]).strip(), loc,
                            _remote_words(loc), j.get("absolute_url") or "", text_of(j.get("content")),
                            _ts(j.get("first_published") or j.get("updated_at"))))
    return out


def parse_lever(data: list, token: str, company: str) -> list[WorldJob]:
    out = []
    for j in data if isinstance(data, list) else []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("text"):
            continue
        cat = j.get("categories") or {}
        loc = cat.get("location") or ", ".join(cat.get("allLocations") or [])
        wt = str(j.get("workplaceType") or "").lower()
        remote = True if wt == "remote" else (False if wt in ("onsite", "on-site") else _remote_words(loc))
        desc = j.get("descriptionPlain") or text_of(j.get("description"))
        for block in j.get("lists") or []:
            if isinstance(block, dict):
                desc += f"\n{block.get('text', '')}\n" + text_of(block.get("content"))
        out.append(WorldJob(f"lever:{token}:{j['id']}", "lever", company, str(j["text"]).strip(), loc, remote,
                            j.get("hostedUrl") or "", desc[:8000], _ts(j.get("createdAt"))))
    return out


def parse_ashby(data: dict, token: str, company: str) -> list[WorldJob]:
    out = []
    for j in (data.get("jobs") if isinstance(data, dict) else None) or []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("title") or j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        extra = [a.get("location", "") for a in j.get("secondaryLocations") or [] if isinstance(a, dict)]
        loc = ", ".join([loc] + [x for x in extra if x])
        remote = j.get("isRemote") if isinstance(j.get("isRemote"), bool) else _remote_words(loc)
        out.append(WorldJob(f"ashby:{token}:{j['id']}", "ashby", company, str(j["title"]).strip(), loc, remote,
                            j.get("jobUrl") or j.get("applyUrl") or "",
                            j.get("descriptionPlain") or text_of(j.get("descriptionHtml")), _ts(j.get("publishedAt"))))
    return out


def parse_remotive(data: dict) -> list[WorldJob]:
    out = []
    for j in (data.get("jobs") if isinstance(data, dict) else None) or []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("title"):
            continue
        loc = j.get("candidate_required_location") or "Remote"
        out.append(WorldJob(f"remotive:{j['id']}", "remotive", j.get("company_name") or "", str(j["title"]).strip(),
                            loc, True, j.get("url") or "", text_of(j.get("description")),
                            _ts(j.get("publication_date"))))
    return out


def parse_remoteok(data: list) -> list[WorldJob]:
    out = []
    for j in data if isinstance(data, list) else []:
        if not isinstance(j, dict) or not j.get("id") or not j.get("position"):   # first item is a legal notice
            continue
        out.append(WorldJob(f"remoteok:{j['id']}", "remoteok", j.get("company") or "", str(j["position"]).strip(),
                            j.get("location") or "Remote", True, j.get("url") or "", text_of(j.get("description")),
                            _ts(j.get("epoch") or j.get("date"))))
    return out


def parse_arbeitnow(data: dict) -> list[WorldJob]:
    out = []
    for j in (data.get("data") if isinstance(data, dict) else None) or []:
        if not isinstance(j, dict) or not j.get("slug") or not j.get("title"):
            continue
        out.append(WorldJob(f"arbeitnow:{j['slug']}", "arbeitnow", j.get("company_name") or "",
                            str(j["title"]).strip(), j.get("location") or "",
                            True if j.get("remote") else None, j.get("url") or "", text_of(j.get("description")),
                            _ts(j.get("created_at"))))
    return out


def parse(source: str, data, token: str = "", company: str = "") -> list[WorldJob]:
    if source == "greenhouse":
        return parse_greenhouse(data, token, company)
    if source == "lever":
        return parse_lever(data, token, company)
    if source == "ashby":
        return parse_ashby(data, token, company)
    return {"remotive": parse_remotive, "remoteok": parse_remoteok, "arbeitnow": parse_arbeitnow}[source](data)


def fresh(job: WorldJob, now: datetime | None = None) -> bool:
    if not job.posted_at:
        return True
    t = datetime.strptime(job.posted_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return (now or db.now()) - t <= timedelta(days=MAX_AGE_DAYS)


def boards() -> list[tuple[str, str, str]]:
    extra = []
    for part in (settings.world_boards or "").split(","):
        kind, _, token = part.strip().partition(":")
        token = token.strip().lower()
        if kind in ("greenhouse", "lever", "ashby") and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,60}", token or ""):
            extra.append((kind, token, token.replace("-", " ").title()))
    seen, out = set(), []
    for b in BOARDS + extra:
        if (b[0], b[1]) not in seen:
            seen.add((b[0], b[1]))
            out.append(b)
    return out


# ---------------- rules: used when Claude can't read a job ----------------

YEARS_RE = re.compile(r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|to)?\s*(?:\d{1,2})?\s*\+?\s*(?:years?|yrs?)", re.I)
VISA_YES = re.compile(r"\b(visa sponsorship (is )?(available|provided|offered)|we (will |can )?sponsor|"
                      r"sponsorship available|relocation (and|&) visa)\b", re.I)
VISA_NO = re.compile(r"\b(no (visa )?sponsorship|unable to sponsor|cannot sponsor|not (able to )?sponsor|"
                     r"must (be|have) (legally )?authori[sz]ed)\b", re.I)
INDIA = re.compile(r"\b(india|bengaluru|bangalore|hyderabad|pune|delhi|gurgaon|gurugram|noida|mumbai|chennai|"
                   r"apac|asia|anywhere|worldwide|global)\b", re.I)
REGION_ONLY = re.compile(r"\b(us only|usa only|united states only|us-based|eu only|europe only|uk only|"
                         r"canada only|must (live|reside) in)\b", re.I)


def rule_verdict(job: dict) -> dict:
    """What we can tell without Claude. Conservative: unknown stays unknown."""
    desc = job.get("description") or ""
    years = [int(m.group(1)) for m in YEARS_RE.finditer(desc[:4000]) if int(m.group(1)) <= 15]
    min_years = min(years) if years else None
    role = title_role(job.get("title") or "") or "other"
    loc = f"{job.get('location') or ''} {desc[:1500]}"
    remote = job.get("remote")
    where = "remote_global" if remote and re.search(r"anywhere|worldwide|global", loc, re.I) else (
        "remote_region" if remote else "onsite")
    india = "yes" if INDIA.search(job.get("location") or "") else (
        "no" if REGION_ONLY.search(loc) else "unknown")
    visa = "yes" if VISA_YES.search(desc) else ("no" if VISA_NO.search(desc) else "unknown")
    ok = role != "other" and (min_years is None or min_years <= MAX_YEARS)
    return {"role": role, "min_years": min_years, "entry_level_ok": ok, "where": where, "open_to_india": india,
            "visa": visa, "score": 60 if ok else 20, "why": "", "by": "rules"}


VERDICT_KEYS = {"role": ("ai", "backend", "other"), "where": ("remote_global", "remote_region", "onsite"),
                "open_to_india": ("yes", "no", "unknown"), "visa": ("yes", "no", "unknown")}


def clean_verdict(v) -> dict | None:
    """Validate one of Claude's answers (it is data, never trusted blindly)."""
    if not isinstance(v, dict):
        return None
    out = {}
    for k, allowed in VERDICT_KEYS.items():
        val = str(v.get(k) or "").lower()
        if val not in allowed:
            return None
        out[k] = val
    try:
        out["score"] = max(0, min(100, int(round(float(v.get("score"))))))
    except (TypeError, ValueError):
        return None
    my = v.get("min_years")
    try:
        out["min_years"] = None if my in (None, "") else max(0.0, min(30.0, float(my)))
    except (TypeError, ValueError):
        out["min_years"] = None
    out["entry_level_ok"] = bool(v.get("entry_level_ok"))
    out["why"] = re.sub(r"\s+", " ", str(v.get("why") or "")).strip()[:220]
    out["by"] = "claude"
    return out


# ---------------- per-user choice ----------------

def fits_user(v: dict, f: Filters) -> bool:
    if v.get("role") not in (f.world_roles or list(ROLES)):
        return False
    if not v.get("entry_level_ok"):
        return False
    if v.get("min_years") is not None and v["min_years"] > MAX_YEARS:
        return False
    if v.get("by") == "claude" and v.get("score", 0) < MIN_SCORE:
        return False
    remote_ok = v.get("where") in ("remote_global", "remote_region") and v.get("open_to_india") != "no"
    if f.world_where == "remote":
        return remote_ok
    if f.world_where == "any":
        return True
    return remote_ok or v.get("visa") == "yes" or v.get("open_to_india") == "yes"


# ---------------- fetching ----------------

class BoardMissing(Exception):
    pass


class WorldClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, gap_s: float = REQUEST_GAP_S) -> None:
        self.gap_s = gap_s
        self.requests = 0
        self._http = httpx.AsyncClient(transport=transport, timeout=25, follow_redirects=True,
                                       headers={"User-Agent": UA, "Accept": "application/json"})

    async def close(self) -> None:
        await self._http.aclose()

    async def fetch(self, source: str, token: str = "", company: str = "") -> list[WorldJob]:
        if self.requests:
            await asyncio.sleep(self.gap_s)
        self.requests += 1
        r = await self._http.get(URLS[source].format(token=token))
        if r.status_code == 404:
            raise BoardMissing(f"{source}:{token}")
        r.raise_for_status()
        return parse(source, r.json(), token, company)


@dataclass
class WorldResult:
    fetched: int = 0          # feeds/boards read
    listings: int = 0
    candidates: int = 0       # engineering titles that look AI/backend and not senior
    new: int = 0
    judged_claude: int = 0
    judged_rules: int = 0
    queued: int = 0           # alerts queued for users
    errors: int = 0
    skipped: str = ""

    def summary(self) -> str:
        if self.skipped:
            return self.skipped
        return (f"{self.fetched} feeds, {self.listings} listings, {self.new} new candidates, "
                f"{self.judged_claude} read by Claude, {self.judged_rules} by rules, {self.queued} alerts queued"
                + (f", {self.errors} errors" if self.errors else ""))


def world_users() -> list[tuple]:
    from .scanner import user_context
    out = []
    for u in db.users("active"):
        if u["paused"]:
            continue
        f, _ = user_context(u)
        if f.world_scan:
            out.append((u, f))
    return out


def due_sources(now: datetime | None = None) -> list[tuple[str, str, str]]:
    """(source, token, company) to read this cycle: least recently read first."""
    now = now or db.now()
    items: list[tuple[str, tuple[str, str, str]]] = []
    for kind, token, company in boards():
        key = f"{kind}:{token}"
        missing = db.get_meta(f"world_missing:{key}")
        if missing and missing > db.iso(now - timedelta(days=MISSING_RETRY_DAYS)):
            continue
        last = db.get_meta(f"world_last:{key}")
        if not last or last <= db.iso(now - timedelta(hours=BOARD_EVERY_H)):
            items.append((last, (kind, token, company)))
    for source, hours in FEEDS:
        last = db.get_meta(f"world_last:{source}")
        if not last or last <= db.iso(now - timedelta(hours=hours)):
            items.append((last, (source, "", SOURCE_NAMES[source])))
    items.sort(key=lambda x: x[0])
    return [s for _, s in items[:REQUESTS_PER_CYCLE]]


class WorldScanner:
    def __init__(self, client_factory=WorldClient, ai_client=None) -> None:
        self.client_factory = client_factory
        self.ai_client = ai_client

    async def run(self) -> WorldResult:
        res = WorldResult()
        users = world_users()
        if not users:
            res.skipped = "nobody has 🌍 Worldwide on"
            return res
        client = self.client_factory()
        try:
            for source, token, company in due_sources():
                key = f"{source}:{token}" if token else source
                try:
                    jobs = await client.fetch(source, token, company)
                except BoardMissing:
                    db.set_meta(f"world_missing:{key}", db.iso())
                    log.info("world: board %s not found, skipping it for %d days", key, MISSING_RETRY_DAYS)
                    continue
                except (httpx.HTTPError, ValueError) as err:
                    res.errors += 1
                    log.warning("world: %s failed: %s", key, err)
                    db.set_meta(f"world_last:{key}", db.iso())   # try again next interval, not every cycle
                    continue
                db.set_meta(f"world_last:{key}", db.iso())
                db.set_meta(f"world_missing:{key}", "")
                res.fetched += 1
                res.listings += len(jobs)
                keep = [j for j in jobs if title_role(j.title) and fresh(j)]
                res.candidates += len(keep)
                res.new += db.world_add_jobs([j.to_dict() for j in keep])
        finally:
            await client.close()
        await self.judge(res)
        res.queued = queue_for_users(users)
        db.set_meta("world_last_cycle", db.iso())
        db.set_meta("world_last_summary", res.summary())
        log.info("world cycle: %s", res.summary())
        return res

    async def judge(self, res: WorldResult) -> None:
        from . import ai as ai_mod
        client = self.ai_client or (ai_mod.AIClient() if settings.ai_url else None)
        calls = 0
        if client is not None and client.enabled:
            while calls < AI_CALLS_PER_CYCLE:
                rows = db.world_unjudged(BATCH)
                if not rows:
                    break
                calls += 1
                verdicts = await client.world([world_payload(r) for r in rows])
                if verdicts is None:
                    log.info("world: Claude unavailable (%s)", client.last_error)
                    break
                for r in rows:
                    v = clean_verdict(verdicts.get(str(r["rowid"])))
                    if v is None:   # Claude skipped or mangled this one: the rules decide
                        db.world_set_verdict(r["uid"], rule_verdict(dict(r)))
                        res.judged_rules += 1
                    else:
                        db.world_set_verdict(r["uid"], v)
                        res.judged_claude += 1
        # Claude off, or a job waited too long: rules
        older = None if (client is None or not client.enabled) else db.iso(db.now() - timedelta(minutes=AI_WAIT_MINUTES))
        for r in db.world_unjudged(200, older_than=older):
            db.world_set_verdict(r["uid"], rule_verdict(dict(r)))
            res.judged_rules += 1


def world_payload(r) -> dict:
    return {"id": str(r["rowid"]), "title": r["title"], "company": r["company"], "location": r["location"] or "",
            "remote": r["remote"] if r["remote"] is None else bool(r["remote"]),
            "description": (r["description"] or "")[:DESC_CHARS]}


def queue_for_users(users: list[tuple]) -> int:
    """Queue judged jobs for each user whose choices they fit (jobs seen since the user switched 🌍 on,
    with a one-day head start so switching on isn't silent)."""
    total = 0
    for u, f in users:
        since = db.get_meta(f"world_since:{u['id']}") or db.iso()
        since = db.iso(datetime.strptime(since, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) - timedelta(days=1))
        for r in db.world_judged_since(since):
            v = json.loads(r["verdict"])
            if fits_user(v, f):
                total += db.world_queue(u["id"], r["uid"])
    return total
