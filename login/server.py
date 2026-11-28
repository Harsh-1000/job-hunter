"""Remote sign-in: a real Chrome on the server, shown in the user's phone browser, for one site, for 10 minutes.

It's an ordinary, non-headless Chrome on a virtual screen (Xvfb), driven only by the person's own taps and typing:
nothing is disguised or automated (sites block headless Chrome, and that is their call).

The job sites (Naukri, Indeed, Wellfound, GFG, LinkedIn) have no sign-in for outside apps, and the bot never asks
for passwords. Instead the bot opens a *ticket* here and sends the user a single-use link. The link streams a
fresh headless Chrome (screencast over a websocket) sitting on that site's real login page; the user taps and
types into it themselves (OTP / CAPTCHA included). When they tap "Save", only that site's cookies are handed to
the bot (once), and the browser and its profile are destroyed.

Two ports:
    8791  internal API, Docker network only (never published):
          POST /tickets {user_id, site, label, login_url, hosts[]} -> {token, expires_in}
          GET  /tickets/<token>                                     -> {status, cookies?}  (cookies handed over once)
    8790  public, published on 127.0.0.1 only and exposed by Tailscale Funnel:
          GET  /s/<token>        the page        GET /s/<token>/ws   the stream
          everything else 404. Tokens are 32 random bytes, live 10 minutes, one browser each.

The browser may only open the site itself plus sign-in / CAPTCHA providers (ALLOWED_EXTRA); any other page is
blocked, so a link can't be used as a general-purpose browser. This container has no access to the bot's data,
its token, or anyone's files: it only ever holds one ticket's cookies until the bot collects them.
"""
from __future__ import annotations

import asyncio
import base64
from html import escape
import json
import logging
import os
import re
import secrets
import shutil
import socket
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import WSMsgType, web

log = logging.getLogger("login")

TTL_S = int(os.getenv("LOGIN_TTL_SECONDS", "600"))
MAX_BROWSERS = int(os.getenv("LOGIN_MAX_BROWSERS", "2"))
CHROME = os.getenv("CHROME_BIN", "chromium")
PAGE = (Path(__file__).parent / "page.html").read_text() if (Path(__file__).parent / "page.html").exists() else ""
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,64}$")
# besides the site itself: sign-in and CAPTCHA providers a login page may need
ALLOWED_EXTRA = ("google.com", "gstatic.com", "googleapis.com", "recaptcha.net", "hcaptcha.com",
                 "cloudflare.com", "apple.com", "microsoftonline.com", "live.com")
KEYS = {"Enter": (13, "\r"), "Backspace": (8, ""), "Tab": (9, ""), "Escape": (27, ""),
        "ArrowLeft": (37, ""), "ArrowRight": (39, "")}
MAX_SIDE = 1600


def host_ok(url: str, hosts: list[str]) -> bool:
    """May the remote browser open this URL? Only the site's hosts and the sign-in/CAPTCHA providers."""
    try:
        p = urlparse(url)
    except ValueError:
        return False
    if p.scheme in ("about", "data", "blob"):
        return True
    if p.scheme != "https":
        return False
    h = (p.hostname or "").lower()
    return any(h == x or h.endswith("." + x) for x in (*hosts, *ALLOWED_EXTRA))


def phone_ua(ua: str) -> bool:
    """A real mobile browser's user agent sent by the phone itself (used as-is, never made up)."""
    return isinstance(ua, str) and 20 < len(ua) < 400 and ua.startswith("Mozilla/5.0") and \
        any(k in ua for k in ("Android", "iPhone", "iPad", "Mobile")) and ua.isprintable()


def still_on_login(url: str, login_url: str) -> bool:
    """Save tapped while the browser still shows the login page: probably not signed in yet."""
    a, b = urlparse(url or ""), urlparse(login_url)
    if a.hostname == b.hostname and a.path.rstrip("/") == b.path.rstrip("/"):
        return True
    return bool(re.search(r"(^|[/._-])(n?login|signin|sign-in|auth|account/login)([/._-]|$)", a.path.lower()))


def site_cookies(cookies: list[dict], hosts: list[str]) -> list[dict]:
    """Only the site's own cookies, in Playwright storage-state format."""
    out = []
    for c in cookies:
        d = str(c.get("domain") or "").lstrip(".").lower()
        if not any(d == h or d.endswith("." + h) for h in hosts):
            continue
        same = c.get("sameSite") if c.get("sameSite") in ("Strict", "Lax", "None") else "Lax"
        out.append({"name": c.get("name", ""), "value": c.get("value", ""), "domain": c.get("domain", ""),
                    "path": c.get("path", "/"), "expires": -1 if c.get("session") else c.get("expires", -1),
                    "httpOnly": bool(c.get("httpOnly")), "secure": bool(c.get("secure")), "sameSite": same})
    return out


@dataclass
class Ticket:
    token: str
    user_id: int
    site: str
    label: str
    login_url: str
    hosts: list[str]
    created: float = field(default_factory=time.time)
    status: str = "waiting"          # waiting | open | saved | collected | expired | failed
    cookies: list[dict] = field(default_factory=list)
    error: str = ""
    browser: "Browser | None" = None
    ws: web.WebSocketResponse | None = None

    @property
    def expired(self) -> bool:
        return time.time() - self.created > TTL_S

    def public(self) -> dict:
        return {"status": self.status, "site": self.site, "user_id": self.user_id, "error": self.error,
                "expires_in": max(0, int(TTL_S - (time.time() - self.created)))}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_displays: set[int] = set()


def _take_display() -> int:
    n = 101
    while n in _displays:
        n += 1
    _displays.add(n)
    return n


class Browser:
    """One Chrome on its own virtual screen + one CDP connection to its page."""

    def __init__(self, ticket: Ticket) -> None:
        self.t = ticket
        self.proc: asyncio.subprocess.Process | None = None
        self.xvfb: asyncio.subprocess.Process | None = None
        self.display = 0
        self.last_frame: bytes = b""
        self.profile = ""
        self.ws = None
        self.session = None
        self.ids = 0
        self.waiting: dict[int, asyncio.Future] = {}
        self.on_frame = None          # async callback(jpeg_bytes)
        self.reader: asyncio.Task | None = None

    async def start(self, width: int, height: int, ua: str = "") -> None:
        import aiohttp
        self.profile = tempfile.mkdtemp(prefix="signin-")
        port = _free_port()
        self.display = _take_display()
        self.xvfb = await asyncio.create_subprocess_exec(
            "Xvfb", f":{self.display}", "-screen", "0", f"{width + 40}x{height + 160}x24", "-nolisten", "tcp",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.sleep(0.4)
        self.proc = await asyncio.create_subprocess_exec(
            CHROME, "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage", "--window-position=0,0",
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
            f"--user-data-dir={self.profile}", f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
            "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
            "--password-store=basic", f"--window-size={width},{height}", "about:blank",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "DISPLAY": f":{self.display}"})
        self.session = aiohttp.ClientSession()
        page_ws = ""
        for _ in range(100):
            try:
                async with self.session.get(f"http://127.0.0.1:{port}/json/list") as r:
                    pages = [p for p in await r.json() if p.get("type") == "page"]
                    if pages:
                        page_ws = pages[0]["webSocketDebuggerUrl"]
                        break
            except (aiohttp.ClientError, ValueError):
                pass
            await asyncio.sleep(0.15)
        if not page_ws:
            raise RuntimeError("browser did not start")
        self.ws = await self.session.ws_connect(page_ws, max_msg_size=32 * 1024 * 1024)
        self.reader = asyncio.create_task(self._read())
        await self.send("Page.enable")
        await self.send("Network.enable")
        mobile = width < 800
        if phone_ua(ua):   # the visitor's own phone browser, so the site serves the page meant for that phone
            await self.send("Emulation.setUserAgentOverride", userAgent=ua)
        await self.send("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1,
                        mobile=mobile)
        await self.send("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=1)
        await self.send("Fetch.enable", patterns=[{"resourceType": "Document", "requestStage": "Request"}])
        # stream first: started during the first navigation, Chrome answers "Not attached to an active page"
        await self.send("Page.startScreencast", format="jpeg", quality=55, maxWidth=width, maxHeight=height)
        await self.send("Page.navigate", url=self.t.login_url)

    async def send(self, method: str, **params):
        self.ids += 1
        fut = asyncio.get_running_loop().create_future()
        self.waiting[self.ids] = fut
        await self.ws.send_str(json.dumps({"id": self.ids, "method": method, "params": params}))
        return await asyncio.wait_for(fut, 15)

    async def _read(self) -> None:
        async for msg in self.ws:
            if msg.type != WSMsgType.TEXT:
                continue
            m = json.loads(msg.data)
            if "id" in m:
                fut = self.waiting.pop(m["id"], None)
                if fut and not fut.done():
                    fut.set_result(m.get("result", {})) if "error" not in m else fut.set_exception(
                        RuntimeError(m["error"].get("message", "cdp error")))
                continue
            method, p = m.get("method"), m.get("params", {})
            if method == "Page.screencastFrame":
                asyncio.create_task(self._ack(p["sessionId"]))
                self.last_frame = base64.b64decode(p["data"])   # kept for a phone that (re)connects later
                if self.on_frame:
                    await self.on_frame(self.last_frame)
            elif method == "Fetch.requestPaused":
                asyncio.create_task(self._guard(p))

    async def _ack(self, sid: int) -> None:
        try:
            await self.send("Page.screencastFrameAck", sessionId=sid)
        except Exception:   # noqa: BLE001 - the browser may be closing
            pass

    async def _guard(self, p: dict) -> None:
        """Pages outside the site and the sign-in / CAPTCHA providers are blocked."""
        try:
            if host_ok(p["request"]["url"], self.t.hosts):
                await self.send("Fetch.continueRequest", requestId=p["requestId"])
            else:
                log.info("blocked a page outside %s", self.t.site)
                await self.send("Fetch.failRequest", requestId=p["requestId"], errorReason="BlockedByClient")
        except Exception:   # noqa: BLE001
            pass

    async def act(self, a: dict) -> None:
        """One input from the phone: tap, scroll, text, key, back, reload."""
        t = a.get("t")
        x, y = float(a.get("x", 0)), float(a.get("y", 0))
        if t == "tap":
            pt = [{"x": x, "y": y}]
            await self.send("Input.dispatchTouchEvent", type="touchStart", touchPoints=pt)
            await self.send("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        elif t == "click":
            for kind in ("mousePressed", "mouseReleased"):
                await self.send("Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=1)
        elif t == "scroll":
            await self.send("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y,
                            deltaX=0, deltaY=max(-3000, min(3000, float(a.get("dy", 0)))))
        elif t == "text":
            text = str(a.get("s", ""))[:500]
            if text:
                await self.send("Input.insertText", text=text)
        elif t == "key" and a.get("k") in KEYS:
            code, char = KEYS[a["k"]]
            await self.send("Input.dispatchKeyEvent", type="keyDown", key=a["k"], windowsVirtualKeyCode=code,
                            **({"text": char} if char else {}))
            await self.send("Input.dispatchKeyEvent", type="keyUp", key=a["k"], windowsVirtualKeyCode=code)
        elif t == "back":
            h = await self.send("Page.getNavigationHistory")
            if h.get("currentIndex", 0) > 0:
                await self.send("Page.navigateToHistoryEntry", entryId=h["entries"][h["currentIndex"] - 1]["id"])
        elif t == "reload":
            await self.send("Page.reload")

    async def url(self) -> str:
        r = await self.send("Runtime.evaluate", expression="location.href")
        return str(r.get("result", {}).get("value", ""))

    async def cookies(self) -> list[dict]:
        return (await self.send("Network.getAllCookies")).get("cookies", [])

    async def close(self) -> None:
        if self.reader:
            self.reader.cancel()
        try:
            if self.ws is not None:
                await self.ws.close()
            if self.session is not None:
                await self.session.close()
        finally:
            for proc in (self.proc, self.xvfb):
                if proc and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            _displays.discard(self.display)
            if self.profile:
                shutil.rmtree(self.profile, ignore_errors=True)


class Hub:
    def __init__(self, browser_factory=Browser) -> None:
        self.tickets: dict[str, Ticket] = {}
        self.browser_factory = browser_factory

    def new(self, body: dict) -> Ticket:
        uid, site, url = body.get("user_id"), str(body.get("site") or ""), str(body.get("login_url") or "")
        hosts = [str(h).lower() for h in body.get("hosts") or [] if re.fullmatch(r"[a-z0-9.-]{3,80}", str(h).lower())]
        if not isinstance(uid, int) or isinstance(uid, bool) or not re.fullmatch(r"[a-z0-9_]{2,30}", site) \
                or not hosts or not host_ok(url, hosts) or not url.startswith("https://"):
            raise ValueError("bad ticket request")
        for tok, old in list(self.tickets.items()):   # one live ticket per user + site
            if old.user_id == uid and old.site == site and old.status in ("waiting", "open"):
                old.status = "expired"
        t = Ticket(token=secrets.token_urlsafe(32), user_id=uid, site=site, label=str(body.get("label") or site)[:40],
                   login_url=url, hosts=hosts)
        self.tickets[t.token] = t
        return t

    def get(self, token: str) -> Ticket | None:
        t = self.tickets.get(token) if TOKEN_RE.match(token or "") else None
        if t and t.expired and t.status in ("waiting", "open"):
            t.status = "expired"
        return t

    def live_browsers(self) -> int:
        return sum(1 for t in self.tickets.values() if t.browser is not None)

    async def sweep(self) -> None:
        """Close expired browsers; forget old tickets."""
        for tok, t in list(self.tickets.items()):
            if t.expired and t.browser is not None:
                if t.status in ("waiting", "open"):
                    t.status = "expired"
                await self.close_browser(t)
            if time.time() - t.created > TTL_S + 600:
                self.tickets.pop(tok, None)

    async def close_browser(self, t: Ticket) -> None:
        b, t.browser = t.browser, None
        if b is not None:
            await b.close()

    # ---------- internal API (bot only) ----------

    async def api_create(self, request: web.Request) -> web.Response:
        try:
            t = self.new(await request.json())
        except (ValueError, json.JSONDecodeError):
            return web.json_response({"error": "bad request"}, status=400)
        return web.json_response({"token": t.token, "expires_in": TTL_S})

    async def api_status(self, request: web.Request) -> web.Response:
        t = self.get(request.match_info["token"])
        if not t:
            return web.json_response({"status": "unknown"}, status=404)
        out = t.public()
        if t.status == "saved":          # the cookies leave this container exactly once
            out["cookies"], t.cookies, t.status = t.cookies, [], "collected"
            out["status"] = "collected"
        return web.json_response(out)

    # ---------- public: the page + its stream ----------

    async def page(self, request: web.Request) -> web.Response:
        t = self.get(request.match_info["token"])
        if not t or t.status not in ("waiting", "open"):
            return web.Response(text="This sign-in link has expired or was already used. Ask the bot for a new "
                                     "one (/signin).", status=410, content_type="text/plain")
        html = PAGE.replace("__SITE__", escape(t.label)).replace("__TTL__", str(t.public()["expires_in"]))
        return web.Response(text=html, content_type="text/html", headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                       "img-src blob: data:; connect-src 'self'"})

    async def stream(self, request: web.Request) -> web.WebSocketResponse:
        t = self.get(request.match_info["token"])
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=64 * 1024)
        await ws.prepare(request)
        if not t or t.status not in ("waiting", "open"):
            await ws.send_json({"t": "end", "why": "expired"})
            return await self._bye(ws)
        if t.ws is not None and not t.ws.closed:   # newest tab wins
            await t.ws.close()
        t.ws = ws

        async def frame(jpeg: bytes) -> None:
            if not ws.closed:
                await ws.send_bytes(jpeg)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    a = json.loads(msg.data)
                except ValueError:
                    continue
                if t.expired:
                    await ws.send_json({"t": "end", "why": "expired"})
                    break
                if a.get("t") == "hello":
                    if t.browser is None:
                        if self.live_browsers() >= MAX_BROWSERS:
                            await ws.send_json({"t": "end", "why": "busy"})
                            break
                        w = max(320, min(MAX_SIDE, int(a.get("w", 390))))
                        h = max(480, min(MAX_SIDE, int(a.get("h", 800))))
                        t.browser = self.browser_factory(t)
                        t.browser.on_frame = frame
                        try:
                            await t.browser.start(w, h, str(a.get("ua") or ""))
                        except Exception as err:   # noqa: BLE001
                            log.warning("browser start failed: %s", err)
                            t.status, t.error = "failed", "browser did not start"
                            await self.close_browser(t)
                            await ws.send_json({"t": "end", "why": "failed"})
                            break
                    t.status = "open"
                    t.browser.on_frame = frame
                    if getattr(t.browser, "last_frame", b""):
                        await ws.send_bytes(t.browser.last_frame)
                elif a.get("t") == "save" and t.browser is not None:
                    if not a.get("force") and still_on_login(await t.browser.url(), t.login_url):
                        await ws.send_json({"t": "confirm"})
                        continue
                    t.cookies = site_cookies(await t.browser.cookies(), t.hosts)
                    if not t.cookies:
                        await ws.send_json({"t": "nosave"})
                        continue
                    t.status = "saved"
                    await self.close_browser(t)
                    await ws.send_json({"t": "end", "why": "saved", "n": len(t.cookies)})
                    break
                elif a.get("t") == "cancel":
                    t.status = "expired"
                    await self.close_browser(t)
                    await ws.send_json({"t": "end", "why": "cancelled"})
                    break
                elif t.browser is not None:
                    try:
                        await t.browser.act(a)
                    except Exception as err:   # noqa: BLE001 - one bad input never ends the session
                        log.info("input failed: %s", err)
        finally:
            if t.ws is ws:
                t.ws = None
        return await self._bye(ws)

    @staticmethod
    async def _bye(ws: web.WebSocketResponse) -> web.WebSocketResponse:
        if not ws.closed:
            await ws.close()
        return ws


def internal_app(hub: Hub) -> web.Application:
    app = web.Application(client_max_size=16 * 1024)
    app.router.add_post("/tickets", hub.api_create)
    app.router.add_get("/tickets/{token}", hub.api_status)

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "browsers": hub.live_browsers(), "chrome": bool(shutil.which(CHROME))})
    app.router.add_get("/health", health)
    return app


def public_app(hub: Hub) -> web.Application:
    app = web.Application(client_max_size=16 * 1024)
    app.router.add_get("/s/{token}", hub.page)
    app.router.add_get("/s/{token}/ws", hub.stream)
    return app


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    hub = Hub()
    runners = []
    for app, port in ((public_app(hub), 8790), (internal_app(hub), 8791)):
        r = web.AppRunner(app, access_log=None)   # no access log: URLs carry tokens
        await r.setup()
        await web.TCPSite(r, "0.0.0.0", port).start()
        runners.append(r)
    log.info("sign-in service: public :8790, internal :8791, chrome=%s", shutil.which(CHROME) or "missing")
    while True:
        await asyncio.sleep(15)
        await hub.sweep()


if __name__ == "__main__":
    asyncio.run(main())
