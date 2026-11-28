"""Server-wide settings from .env (see .env.example). Per-user preferences live in the database."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    v = os.getenv(name, "").strip()
    return int(v) if v else default


def _float(name: str, default: float) -> float:
    v = os.getenv(name, "").strip()
    return float(v) if v else default


def _ids(name: str) -> set[int]:
    return {int(x) for x in os.getenv(name, "").replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}


@dataclass(frozen=True)
class Settings:
    bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    # Telegram user IDs that are admins. Empty: the first person to /start becomes admin.
    admin_ids: set[int] = field(default_factory=lambda: _ids("ADMIN_IDS"))
    # approval: new users wait for an admin to approve them. open: anyone can use the bot.
    access_mode: str = os.getenv("ACCESS_MODE", "approval").strip().lower()
    max_users: int = _int("MAX_USERS", 50)

    # How often the scanner runs. LinkedIn rate-limits fast clients, so there is a hard floor.
    scan_every_minutes: float = max(2.0, _float("SCAN_EVERY_MINUTES", 3))
    # "⚡ Just posted" (the default date filter): only jobs at most this old are sent.
    live_max_age_minutes: int = max(5, _int("LIVE_MAX_AGE_MINUTES", 30))
    # Keywords combined into one LinkedIn search ("A" OR "B" OR ...). 7 keywords at 4 per search = 2 requests per
    # cycle instead of 7, which is most of what triggers LinkedIn's rate limit. 1 = one search per keyword.
    keywords_per_search: int = max(1, min(10, _int("KEYWORDS_PER_SEARCH", 4)))
    pages_first_scan: int = _int("PAGES_FIRST_SCAN", 3)   # backlog pages for a brand-new search
    max_per_cycle: int = _int("MAX_PER_CYCLE", 10)         # job messages per user per cycle
    manual_scan_cooldown_s: int = _int("MANUAL_SCAN_COOLDOWN_SECONDS", 120)
    delay_min: float = _float("REQUEST_DELAY_MIN", 2)
    delay_max: float = _float("REQUEST_DELAY_MAX", 5)
    max_cooldown_minutes: int = _int("MAX_COOLDOWN_MINUTES", 60)
    # LinkedIn health guard: this many rate limits within an hour -> a long rest with NO requests at all (not even
    # test requests), so LinkedIn's count for this IP clears completely; then a fresh start.
    linkedin_rest_after: int = max(2, _int("LINKEDIN_REST_AFTER", 3))
    # 🩺 LinkedIn watcher (app/linkedin_watch.py): Claude checks the scanner's health every N minutes and right after
    # a rate limit, and picks none / pause / rest / resume. 0 = off (the rule-based guard still works).
    linkedin_watch_minutes: float = _float("LINKEDIN_WATCH_MINUTES", 15)
    linkedin_rest_hours: float = max(0.5, _float("LINKEDIN_REST_HOURS", 3))

    # Logs (data/logs) are rotated hourly and deleted after this many hours.
    log_retention_hours: int = max(1, _int("LOG_RETENTION_HOURS", 12))
    max_resume_mb: float = _float("MAX_RESUME_MB", 5)
    timezone: str = os.getenv("TIMEZONE", "Asia/Kolkata")
    data_dir: Path = ROOT / os.getenv("DATA_DIR", "data")

    # Claude worker (the `ai` container). Empty AI_URL = AI off, keyword match only.
    ai_url: str = os.getenv("AI_URL", "").strip().rstrip("/")
    ai_max_per_cycle: int = max(0, _int("AI_MAX_PER_CYCLE", 20))
    ai_timeout_s: float = _float("AI_TIMEOUT_SECONDS", 100)
    # 📝 Application form: the static Mini App page (GitHub Pages of this repo, folder docs/apply-form)
    # remote sign-in service (login container) and its public address (Tailscale Funnel / any HTTPS tunnel)
    login_api: str = os.getenv("LOGIN_API", "")
    signin_public_url: str = os.getenv("SIGNIN_PUBLIC_URL", "")
    # 🌍 Worldwide (app/world.py): how often it runs, and extra company boards ("greenhouse:x,lever:y,ashby:z")
    world_every_minutes: float = max(10.0, _float("WORLD_SCAN_EVERY_MINUTES", 30))
    world_boards: str = os.getenv("WORLD_BOARDS", "")
    form_url: str = os.getenv("FORM_URL", "https://harsh-1000.github.io/job-hunter/apply-form/").strip()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobhunter.db"

    @property
    def users_dir(self) -> Path:
        return self.data_dir / "users"


settings = Settings()
