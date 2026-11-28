"""Remote sign-in: the login service (with a fake browser), the bot's /signin flow, the compose wiring."""
import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import bot, db, signin, storage, ui
from app.apply_sites import SITES, login_sites
from app.config import settings
from tests.fakes import FakeBot, make_ctx, make_update
from tests.test_apply_form import with_resume

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("login_server", ROOT / "login" / "server.py")
login = importlib.util.module_from_spec(_spec)   # its own name: ai/server.py is also "server"
sys.modules["login_server"] = login              # dataclasses look the module up by name
_spec.loader.exec_module(login)

NAUKRI = {"user_id": 1, "site": "naukri", "label": "Naukri", "login_url": "https://www.naukri.com/nlogin/login",
          "hosts": ["naukri.com"]}
COOKIES = [{"name": "nauk_at", "value": "S", "domain": ".naukri.com", "path": "/", "expires": 1.9e9, "httpOnly": True,
            "secure": True, "sameSite": "Lax"},
           {"name": "NID", "value": "G", "domain": ".google.com", "path": "/", "session": True}]


def run(coro):
    return asyncio.run(coro)


class FakeBrowser:
    instances: list = []

    def __init__(self, ticket):
        self.t, self.actions, self.closed, self.on_frame = ticket, [], False, None
        self.current_url, self.last_frame = "https://www.naukri.com/mnjuser/homepage", b""
        FakeBrowser.instances.append(self)

    async def start(self, w, h, ua=""):
        self.size, self.ua = (w, h), ua

    async def url(self):
        return self.current_url

    async def act(self, a):
        self.actions.append(a)
        if self.on_frame:
            await self.on_frame(b"\xff\xd8jpeg")

    async def cookies(self):
        return COOKIES

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _fresh():
    FakeBrowser.instances.clear()


# ---------------- pure helpers ----------------

@pytest.mark.parametrize("url, ok", [
    ("https://www.naukri.com/x", True), ("https://login.naukri.com", True), ("https://evilnaukri.com", False),
    ("http://www.naukri.com", False), ("https://accounts.google.com/o", True), ("https://www.recaptcha.net/x", True),
    ("https://challenges.cloudflare.com/x", True), ("https://example.com", False), ("javascript:alert(1)", False),
    ("about:blank", True), ("file:///etc/passwd", False)])
def test_host_ok(url, ok):
    assert login.host_ok(url, ["naukri.com"]) is ok


@pytest.mark.parametrize("ua, ok", [
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Mobile Safari/537.36", True),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 Version/17.5 Mobile/15E148", True),
    ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36", False),   # desktop: left alone
    ("curl/8", False), ("Mozilla/5.0 Android\n", False), (None, False), ("Mozilla/5.0 Mobile" + "x" * 500, False)])
def test_phone_ua(ua, ok):
    assert login.phone_ua(ua) is ok


def test_still_on_login():
    url = "https://www.naukri.com/nlogin/login"
    assert login.still_on_login("https://www.naukri.com/nlogin/login/?x=1", url)
    assert not login.still_on_login("https://www.naukri.com/mnjuser/homepage", url)
    assert login.still_on_login("https://www.naukri.com/mnjuser/login?x", url)        # the mobile login page
    assert login.still_on_login("https://secure.indeed.com/auth", "https://secure.indeed.com/auth")
    assert not login.still_on_login("https://www.naukri.com/jobs-by-loginless", url)


def test_site_cookies_only_the_site_in_storage_state_format():
    out = login.site_cookies(COOKIES + [{"name": "x", "domain": "evilnaukri.com"}], ["naukri.com"])
    assert [c["name"] for c in out] == ["nauk_at"]
    assert set(out[0]) == {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite"}


@pytest.mark.parametrize("bad", [{**NAUKRI, "user_id": "1"}, {**NAUKRI, "user_id": True}, {**NAUKRI, "site": "../x"},
                                 {**NAUKRI, "hosts": []}, {**NAUKRI, "login_url": "https://evil.com/login"},
                                 {**NAUKRI, "login_url": "http://www.naukri.com/"}, {**NAUKRI, "hosts": ["a b"]}])
def test_ticket_request_validated(bad):
    with pytest.raises(ValueError):
        login.Hub(FakeBrowser).new(bad)


def test_tokens_random_and_one_live_ticket_per_site():
    hub = login.Hub(FakeBrowser)
    a, b = hub.new(NAUKRI), hub.new(NAUKRI)
    assert a.token != b.token and len(a.token) >= 40 and a.status == "expired" and b.status == "waiting"
    assert hub.get("short") is None and hub.get("x" * 43) is None


# ---------------- HTTP: internal API + public page/stream ----------------

async def _clients(hub):
    pub = TestClient(TestServer(login.public_app(hub)))
    api = TestClient(TestServer(login.internal_app(hub)))
    await pub.start_server()
    await api.start_server()
    return pub, api


def test_full_signin_flow():
    async def go():
        hub = login.Hub(FakeBrowser)
        pub, api = await _clients(hub)
        try:
            r = await api.post("/tickets", json=NAUKRI)
            token = (await r.json())["token"]
            page = await pub.get(f"/s/{token}")
            html = await page.text()
            assert page.status == 200 and "Sign in to Naukri" in html and "__SITE__" not in html
            assert "default-src 'none'" in page.headers["Content-Security-Policy"]
            assert page.headers["Cache-Control"] == "no-store"
            assert (await (await api.get(f"/tickets/{token}")).json())["status"] == "waiting"
            ws = await pub.ws_connect(f"/s/{token}/ws")
            await ws.send_json({"t": "hello", "w": 5000, "h": 10, "ua": "Mozilla/5.0 (iPhone) Mobile"})
            await ws.send_json({"t": "tap", "x": 10, "y": 20})
            frame = await ws.receive(timeout=5)
            assert frame.data == b"\xff\xd8jpeg"
            b = FakeBrowser.instances[0]
            assert b.size == (login.MAX_SIDE, 480) and b.actions == [{"t": "tap", "x": 10, "y": 20}]
            assert b.ua == "Mozilla/5.0 (iPhone) Mobile"
            b.current_url = "https://www.naukri.com/nlogin/login"          # save while still on the login page
            await ws.send_json({"t": "save"})
            assert (await ws.receive_json(timeout=5)) == {"t": "confirm"} and not b.closed
            b.current_url = "https://www.naukri.com/mnjuser/homepage"
            assert (await (await api.get(f"/tickets/{token}")).json())["status"] == "open"
            await ws.send_json({"t": "save"})
            end = await ws.receive_json(timeout=5)
            assert end == {"t": "end", "why": "saved", "n": 1} and b.closed
            st = await (await api.get(f"/tickets/{token}")).json()
            assert st["status"] == "collected" and [c["name"] for c in st["cookies"]] == ["nauk_at"]
            again = await (await api.get(f"/tickets/{token}")).json()
            assert "cookies" not in again                                  # handed over exactly once
            assert (await pub.get(f"/s/{token}")).status == 410            # link is used up
        finally:
            await pub.close()
            await api.close()
    run(go())


def test_public_port_has_no_api_and_api_rejects_bad_body():
    async def go():
        hub = login.Hub(FakeBrowser)
        pub, api = await _clients(hub)
        try:
            assert (await pub.post("/tickets", json=NAUKRI)).status in (404, 405)
            assert (await pub.get("/tickets/x")).status == 404
            assert (await pub.get("/health")).status == 404
            assert (await api.post("/tickets", data="nope")).status == 400
            assert (await api.get("/tickets/" + "a" * 43)).status == 404
        finally:
            await pub.close()
            await api.close()
    run(go())


def test_expired_and_busy_and_nosave():
    async def go():
        hub = login.Hub(FakeBrowser)
        pub, api = await _clients(hub)
        try:
            t = hub.new(NAUKRI)
            t.created -= login.TTL_S + 1
            assert (await pub.get(f"/s/{t.token}")).status == 410
            ws = await pub.ws_connect(f"/s/{t.token}/ws")
            assert (await ws.receive_json(timeout=5))["why"] == "expired"
            # busy: MAX_BROWSERS already running
            others = [hub.new({**NAUKRI, "user_id": 10 + i}) for i in range(login.MAX_BROWSERS + 1)]
            for o in others[:-1]:
                o.browser = FakeBrowser(o)
            ws = await pub.ws_connect(f"/s/{others[-1].token}/ws")
            await ws.send_json({"t": "hello", "w": 390, "h": 800})
            assert (await ws.receive_json(timeout=5))["why"] == "busy"
            # save before logging in: no site cookies -> nothing saved, session continues
            for o in others:
                o.browser = None
            saved, COOKIES[:] = list(COOKIES), [c for c in COOKIES if "google" in c["domain"]]
            try:
                t2 = hub.new({**NAUKRI, "user_id": 99})
                ws = await pub.ws_connect(f"/s/{t2.token}/ws")
                await ws.send_json({"t": "hello", "w": 390, "h": 800})
                await ws.send_json({"t": "save"})
                assert (await ws.receive_json(timeout=5)) == {"t": "nosave"} and t2.status == "open"
                await ws.send_json({"t": "cancel"})
                assert (await ws.receive_json(timeout=5))["why"] == "cancelled" and t2.status == "expired"
            finally:
                COOKIES[:] = saved
        finally:
            await pub.close()
            await api.close()
    run(go())


def test_sweep_closes_expired_browsers():
    hub = login.Hub(FakeBrowser)
    t = hub.new(NAUKRI)
    t.browser = FakeBrowser(t)
    b = t.browser
    t.created -= login.TTL_S + 1
    run(hub.sweep())
    assert b.closed and t.browser is None and t.status == "expired"
    t.created -= 700
    run(hub.sweep())
    assert t.token not in hub.tickets


def test_page_template_and_no_tokens_in_logs():
    html = (ROOT / "login" / "page.html").read_text()
    assert "__SITE__" in html and "__TTL__" in html and "never sees your password" in html
    assert "fetch(" not in html and "localStorage" not in html
    src = (ROOT / "login" / "server.py").read_text()
    assert "access_log=None" in src


# ---------------- bot side ----------------

@pytest.fixture
def signin_on():
    old = (settings.ai_url, settings.login_api, settings.signin_public_url)
    for k, v in (("ai_url", "http://ai"), ("login_api", "http://login:8791"),
                 ("signin_public_url", "https://black-box.example.ts.net")):
        object.__setattr__(settings, k, v)
    yield
    for k, v in zip(("ai_url", "login_api", "signin_public_url"), old):
        object.__setattr__(settings, k, v)


def test_client_create_and_status():
    seen = []

    def h(req):
        seen.append(json.loads(req.content) if req.content else req.url.path)
        if req.method == "POST":
            return httpx.Response(200, json={"token": "T" * 43})
        return httpx.Response(200, json={"status": "collected", "cookies": [1]})
    old = settings.signin_public_url
    object.__setattr__(settings, "signin_public_url", "https://x.ts.net/")
    try:
        c = signin.SigninClient("http://login", transport=httpx.MockTransport(h))
        url = run(c.create(1, "naukri"))
        assert url == "https://x.ts.net/s/" + "T" * 43 and signin.token_of(url) == "T" * 43
        assert seen[0] == {"user_id": 1, "site": "naukri", "label": "Naukri", "login_url": SITES["naukri"]["login_url"],
                           "hosts": ["naukri.com"]}
        assert run(c.status("T" * 43))["status"] == "collected"
        down = signin.SigninClient("http://login", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
        assert run(down.create(1, "naukri")) is None and run(down.status("x"))["status"] == "error"
    finally:
        object.__setattr__(settings, "signin_public_url", old)


def test_signin_command_gates(signin_on):
    with_resume(1)
    b = FakeBot()
    run(bot.cmd_signin(make_update(uid=1), make_ctx(b)))
    assert "turn Claude on" in b.sent[-1].text                     # not AI-allowed
    db.update_user(1, is_admin=1)
    object.__setattr__(settings, "signin_public_url", "")
    run(bot.cmd_signin(make_update(uid=1), make_ctx(b)))
    assert "jobhunter tunnel on" in b.sent[-1].text                # admin: told how to fix it
    db.update_user(1, is_admin=0, ai_allowed=1)
    run(bot.cmd_signin(make_update(uid=1), make_ctx(b)))
    assert "isn't available yet" in b.sent[-1].text and "jobhunter" not in b.sent[-1].text   # users: no server details
    db.update_user(1, is_admin=1)
    object.__setattr__(settings, "signin_public_url", "https://black-box.example.ts.net")
    storage.save_session(1, "naukri", [{"name": "a", "value": "b", "domain": ".naukri.com"}])
    run(bot.cmd_signin(make_update(uid=1), make_ctx(b)))
    kb = b.sent[-1].kw["reply_markup"].inline_keyboard
    datas = [x.callback_data for r in kb for x in r]
    assert "si:indeed" in datas and "so:naukri" in datas and "so:indeed" not in datas
    assert "✅ Naukri" in b.sent[-1].text and "never see or store your password" in b.sent[-1].text


class FakeJobQueue:
    def __init__(self):
        self.jobs = []

    def get_jobs_by_name(self, name):
        return [j for j in self.jobs if j.name == name]

    def run_repeating(self, cb, interval, first, name, data):
        from types import SimpleNamespace
        j = SimpleNamespace(cb=cb, name=name, data=data, removed=False)
        j.schedule_removal = lambda: setattr(j, "removed", True)
        self.jobs.append(j)
        return j


def test_signin_button_sends_link_then_poll_saves_cookies(signin_on, monkeypatch):
    with_resume(1)
    db.update_user(1, is_admin=1)
    statuses = [{"status": "open"}, {"status": "collected", "cookies": COOKIES[:1]}]

    class FakeSignin:
        def __init__(self, *a, **kw):
            pass
        enabled = True

        async def create(self, uid, site):
            assert (uid, site) == (1, "naukri")
            return "https://black-box.example.ts.net/s/" + "T" * 43

        async def status(self, token):
            assert token == "T" * 43
            return statuses.pop(0)

        async def close(self):
            pass
    monkeypatch.setattr(bot.signin, "SigninClient", FakeSignin)
    b, jq = FakeBot(), FakeJobQueue()
    ctx = make_ctx(b)
    ctx.job_queue = jq
    run(bot.on_signin_button(make_update(uid=1, data="si:naukri"), ctx))
    btn = b.sent[-1].kw["reply_markup"].inline_keyboard[0][0]
    assert btn.url.endswith("/s/" + "T" * 43) and "Naukri" in btn.text and "Don't forward" in b.sent[-1].text
    job = jq.jobs[0]
    pctx = make_ctx(b)
    pctx.job = job
    run(bot.signin_poll(pctx))                               # still open: nothing yet
    assert not job.removed and not storage.session_status(1)
    run(bot.signin_poll(pctx))
    assert job.removed and storage.session_status(1)["naukri"]["cookies"] == 1
    assert "Signed in to Naukri" in b.sent[-1].text
    path = storage.session_path(1, "naukri")
    assert oct(path.stat().st_mode & 0o777) == "0o600" and oct(path.parent.stat().st_mode & 0o777) == "0o700"


def test_signin_poll_expiry_message(signin_on, monkeypatch):
    class Gone:
        def __init__(self, *a, **kw):
            pass

        async def status(self, token):
            return {"status": "expired"}

        async def close(self):
            pass
    monkeypatch.setattr(bot.signin, "SigninClient", Gone)
    from types import SimpleNamespace
    b = FakeBot()
    ctx = make_ctx(b)
    ctx.job = SimpleNamespace(data={"uid": 1, "chat": 10, "site": "gfg", "token": "x", "until": time.time() + 60},
                              schedule_removal=lambda: None)
    run(bot.signin_poll(ctx))
    assert "expired without saving" in b.sent[-1].text


def test_signout_button(signin_on):
    with_resume(1)
    db.update_user(1, is_admin=1)
    storage.save_session(1, "gfg", [{"name": "a", "value": "b"}])
    upd = make_update(uid=1, data="so:gfg")
    run(bot.on_signout_button(upd, make_ctx()))
    assert not storage.session_status(1) and "Signed out" in upd.callback_query.answer.call_args.args[0]


def test_compose_login_service_isolated():
    f = ROOT / "docker-compose.yml"
    if not f.exists():
        pytest.skip("compose file not in the image")
    block = f.read_text().split("\n  login:")[1]
    assert '"127.0.0.1:8790:8790"' in block and "8791" not in block      # only the page port, only on localhost
    assert "volumes" not in block and "read_only: true" in block and "TELEGRAM" not in block
    assert "LOGIN_API: http://login:8791" in f.read_text()
