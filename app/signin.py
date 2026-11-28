"""Bot side of the remote sign-in service (login/server.py): open a ticket, collect the cookies once."""
from __future__ import annotations

import httpx

from .apply_sites import SITES
from .config import settings


class SigninClient:
    def __init__(self, base_url: str | None = None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = (base_url if base_url is not None else settings.login_api).rstrip("/")
        self.http = httpx.AsyncClient(base_url=self.base_url or "http://signin-disabled", transport=transport,
                                      timeout=15)

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and settings.signin_public_url)

    async def create(self, user_id: int, site: str) -> str | None:
        """A single-use sign-in link for this user + site, or None if the service is down."""
        s = SITES[site]
        try:
            r = await self.http.post("/tickets", json={"user_id": user_id, "site": site, "label": s["label"],
                                                       "login_url": s["login_url"], "hosts": list(s["hosts"])})
            token = r.json().get("token") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        return f"{settings.signin_public_url.rstrip('/')}/s/{token}" if token else None

    async def status(self, token: str) -> dict:
        """{"status": waiting|open|collected|expired|failed|unknown, "cookies": [...] only once, when saved}."""
        try:
            r = await self.http.get(f"/tickets/{token}")
            return r.json() if r.status_code in (200, 404) else {"status": "error"}
        except (httpx.HTTPError, ValueError):
            return {"status": "error"}

    async def close(self) -> None:
        await self.http.aclose()


def token_of(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]
