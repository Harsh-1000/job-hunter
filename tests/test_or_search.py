"""Keywords grouped into OR searches: fewer LinkedIn requests, same matching, right "via" keyword."""
import asyncio
import json

from app import db
from app.filters import Filters, Query, keyword_groups, or_keyword, queries_for
from app.resume import ResumeProfile
from app.scanner import Scanner
from tests.fakes import FakeLinkedIn, factory

ME = ResumeProfile(skills=["Node.js", "TypeScript", "RAG", "LLMs", "MCP", "AWS"], years=2.5)
GOOD = "2-4 years of experience. Node.js, TypeScript, RAG, LLMs, MCP on AWS."
SEVEN = ["AI Engineer", "Generative AI Engineer", "LLM Engineer", "Backend Developer", "Software Engineer",
         "Node.js Developer", "Full Stack Developer"]


def add_user(uid, keywords, locations=None):
    db.upsert_user(uid, uid * 10, f"u{uid}")
    f = Filters(keywords=list(keywords), posted="r86400", **({"locations": locations} if locations else {}))
    db.update_user(uid, status="active", filters=f.to_json(), resume=json.dumps(ME.to_dict()))


def test_or_keyword_syntax():
    assert or_keyword(["AI Engineer"]) == "AI Engineer"
    assert or_keyword(["AI Engineer", "LLM Engineer"]) == '"AI Engineer" OR "LLM Engineer"'
    assert or_keyword(['Say "hi" dev', "X"]) == '"Say  hi  dev" OR "X"'   # no broken quotes


def test_default_is_four_per_search():
    from app.config import settings
    assert settings.keywords_per_search == 4


def test_groups_of_four():
    assert keyword_groups(SEVEN, 4) == [tuple(SEVEN[:4]), tuple(SEVEN[4:])]
    assert keyword_groups(SEVEN, 1) == [(k,) for k in SEVEN]
    assert keyword_groups([], 4) == []
    assert keyword_groups(["a"], 0) == [("a",)]


def test_seven_keywords_become_two_searches():
    qs = queries_for(Filters(keywords=SEVEN), per_search=4)
    assert len(qs) == 2
    assert qs[0].params()["keywords"] == '"AI Engineer" OR "Generative AI Engineer" OR "LLM Engineer" OR "Backend Developer"'
    assert qs[1].keywords == tuple(SEVEN[4:])
    # per location
    assert len(queries_for(Filters(keywords=SEVEN, locations=["India", "Remote"]), per_search=4)) == 4


def test_one_per_search_is_the_old_behaviour():
    qs = queries_for(Filters(keywords=SEVEN), per_search=1)
    assert [q.keyword for q in qs] == SEVEN and all(q.keywords == (q.keyword,) for q in qs)


def test_single_keyword_query_key_unchanged():
    """A user with one keyword keeps the same search key (its seen-jobs history stays valid)."""
    f = Filters(keywords=["AI Engineer"], locations=["India"])
    old = Query("AI Engineer", "India", f.posted, tuple(f.experience_levels), tuple(f.job_types),
                tuple(f.work_types), f.easy_apply)
    new = queries_for(f)[0]
    assert new.key == old.key


def test_term_for_picks_the_matching_keyword():
    q = queries_for(Filters(keywords=["AI Engineer", "Backend Developer", "Node.js Developer"]), per_search=4)[0]
    assert q.term_for("Senior Backend Developer (Go)") == "Backend Developer"
    assert q.term_for("Node.js Developer") == "Node.js Developer"
    assert q.term_for("AI Engineer II") == "AI Engineer"
    assert q.term_for("") in q.keywords


def test_scanner_uses_one_request_and_tags_each_job():
    add_user(1, ["AI Engineer", "Backend Developer", "Node.js Developer"])
    listings = {"AI Engineer": [("1", "AI Engineer", "Acme")],
                "Backend Developer": [("2", "Backend Developer", "Beta"), ("1", "AI Engineer", "Acme")],
                "Node.js Developer": [("3", "Node.js Developer", "Gamma")]}
    descs = {"1": GOOD, "2": GOOD, "3": GOOD}
    res = asyncio.run(Scanner(factory(listings=listings, descriptions=descs)).run())
    assert res.searches == 1 and res.new_jobs == 3          # one OR search instead of three
    fake = FakeLinkedIn.instances[-1]
    assert len(fake.searches) == 1 and " OR " in fake.searches[0][0]
    kw = {r["job_id"]: r["keyword"] for r in db.deliveries(1, ("pending", "rejected", "waiting"))}
    assert kw == {"1": "AI Engineer", "2": "Backend Developer", "3": "Node.js Developer"}


def test_users_with_same_keywords_share_the_or_search():
    add_user(1, ["AI Engineer", "Backend Developer"])
    add_user(2, ["AI Engineer", "Backend Developer"])
    listings = {"AI Engineer": [("1", "AI Engineer", "Acme")], "Backend Developer": [("2", "Backend Developer", "B")]}
    res = asyncio.run(Scanner(factory(listings=listings, descriptions={"1": GOOD, "2": GOOD})).run())
    assert res.searches == 1
    for uid in (1, 2):
        assert {r["job_id"] for r in db.deliveries(uid, ("pending", "rejected", "waiting"))} == {"1", "2"}


def test_late_joiner_gets_recent_jobs_tagged_by_keyword():
    add_user(1, ["AI Engineer", "Backend Developer"])
    listings = {"AI Engineer": [("1", "AI Engineer", "Acme")], "Backend Developer": [("2", "Backend Developer", "B")]}
    sc = Scanner(factory(listings=listings, descriptions={"1": GOOD, "2": GOOD}))
    asyncio.run(sc.run())
    add_user(2, ["AI Engineer", "Backend Developer"])
    sc._plan(None)
    kw = {r["job_id"]: r["keyword"] for r in db.deliveries(2, ("waiting",))}
    assert kw == {"1": "AI Engineer", "2": "Backend Developer"}
