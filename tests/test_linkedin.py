import asyncio

import httpx
import pytest

from app.filters import Query
from app.linkedin import DETAIL_URL, Job, LinkedInClient, RateLimited, Refused, applicants_count, parse_detail, parse_search
from tests.conftest import FIXTURES

Q = Query("Backend Developer", "India", "r86400", ("2", "3"))


def test_parse_search_fixture():
    jobs = parse_search((FIXTURES / "list.html").read_text(), "backend")
    assert len(jobs) == 10
    for j in jobs:
        assert j.id.isdigit() and j.title and j.company and j.location
        assert j.url == f"https://www.linkedin.com/jobs/view/{j.id}/"
    assert jobs[0].posted_date.count("-") == 2


def test_parse_detail_fixture():
    j = parse_detail((FIXTURES / "detail.html").read_text(), Job(id="1", title="t", company="c", location="l"))
    assert len(j.description) > 200
    assert j.seniority and j.employment_type and "applicants" in j.applicants.lower()


def test_parse_empty():
    assert parse_search("", "x") == []


@pytest.mark.parametrize("text,n", [("Over 200 applicants", 200), ("35 applicants", 35),
                                    ("Be among the first 25 applicants", 25), ("1,234 applicants", 1234), ("", None)])
def test_applicants_count(text, n):
    assert applicants_count(text) == n


def run(coro):
    return asyncio.run(coro)


def client_with(handler):
    return LinkedInClient(transport=httpx.MockTransport(handler), backoff_s=0)


def test_search_sends_filters_and_parses():
    seen = {}

    def handler(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, text=(FIXTURES / "list.html").read_text())

    async def go():
        c = client_with(handler)
        jobs = await c.search(Q, start=10)
        await c.close()
        return jobs
    assert len(run(go())) == 10
    assert seen["keywords"] == "Backend Developer" and seen["f_TPR"] == "r86400" and seen["f_E"] == "2,3"
    assert seen["start"] == "10" and seen["sortBy"] == "DD"


def test_stops_at_first_429_without_retrying():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(429)

    async def go():
        c = client_with(handler)
        try:
            await c.search(Q)
        finally:
            await c.close()
    with pytest.raises(RateLimited):
        run(go())
    assert calls["n"] == 1          # no retries against a server that just said "slow down"


def test_999_is_a_rate_limit_too():
    async def go():
        c = client_with(lambda req: httpx.Response(999))
        try:
            await c.details(Job(id="9", title="", company="", location=""))
        finally:
            await c.close()
    with pytest.raises(RateLimited):
        run(go())


def test_refused_connection_is_a_rate_limit():
    def handler(req):
        raise httpx.ConnectError("All connection attempts failed")

    async def go():
        c = client_with(handler)
        try:
            await c.search(Q)
        finally:
            await c.close()
    with pytest.raises(Refused) as err:
        run(go())
    assert isinstance(err.value, RateLimited)


def test_read_timeout_is_still_a_normal_network_error():
    def handler(req):
        raise httpx.ReadTimeout("slow")

    async def go():
        c = client_with(handler)
        try:
            await c.search(Q)
        finally:
            await c.close()
    with pytest.raises(httpx.ReadTimeout):
        run(go())


def test_400_past_last_page_is_empty():
    async def go():
        c = client_with(lambda req: httpx.Response(400))
        r = await c.search(Q, start=990)
        await c.close()
        return r
    assert run(go()) == []


def test_detail_url():
    assert DETAIL_URL.format(id="123").endswith("/jobPosting/123")


@pytest.mark.parametrize("text,minutes", [
    ("9 minutes ago", 9), ("1 minute ago", 1), ("2 hours ago", 120), ("Reposted 3 hours ago", 180),
    ("1 day ago", 1440), ("2 weeks ago", 20160), ("30 seconds ago", 0.5), ("Just now", 0), ("", None), ("soon", None),
])
def test_posted_age_minutes(text, minutes):
    from app.linkedin import posted_age_minutes
    assert posted_age_minutes(text) == minutes



def test_detect_easy_apply():
    from app.linkedin import detect_easy_apply
    assert detect_easy_apply((FIXTURES / "detail.html").read_text()) is True     # saved real Easy Apply page
    assert detect_easy_apply('<a data-tracking-control-name="public_jobs_apply-link-offsite_x">') is False
    assert detect_easy_apply("<html>no button</html>") is None
    j = parse_detail((FIXTURES / "detail.html").read_text(), Job(id="1", title="t", company="c", location="l"))
    assert j.easy_apply is True
