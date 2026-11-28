"""Rippling adapter tests. Fixtures mirror the live __NEXT_DATA__ shapes
(confirmed against real boards); no network calls."""
import asyncio
import json
import logging

from jobfeed.config import Config
from jobfeed.sources import rippling

CFG = Config({
    "titles": {"include": ["(?i)\\bproduct manager\\b"], "exclude": ["(?i)\\bintern\\b"]},
    "locations": {
        "accept_remote_us": True, "states": ["CA", "WA"],
        "city_hints": {"CA": ["San Diego"]},
        "remote_hints": ["Remote"], "reject_hints": ["London"],
    },
    "scoring": {},
})


def html(next_data: dict) -> str:
    return ('<html><script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(next_data)}</script></html>")


def board(items, page, total_pages, company="Acme Robotics"):
    return {"props": {"pageProps": {
        "apiData": {"jobBoard": {"companyName": company}},
        "dehydratedState": {"queries": [
            {"queryKey": ["board", "acme", "locations"], "state": {"data": {"items": []}}},
            {"queryKey": ["board", "acme", "job-posts", False, {"page": page}],
             "state": {"data": {"items": items, "page": page, "totalPages": total_pages}}},
        ]},
    }}}


def detail(created, pay_ranges, desc):
    return {"props": {"pageProps": {"apiData": {"jobPost": {
        "createdOn": created, "payRangeDetails": pay_ranges, "description": desc,
    }}}}}


def loc(name, cc="US", state=None, wp="ON_SITE"):
    return {"name": name, "countryCode": cc, "stateCode": state, "workplaceType": wp}


class _Resp:
    def __init__(self, text):
        self.text = text


class FakeCtx:
    def __init__(self, routes):
        self.cfg = CFG
        self.log = logging.getLogger("test")
        self.routes = routes
        self.calls = []

    async def get(self, url, params=None):
        key = (url, tuple(sorted((params or {}).items())))
        self.calls.append(key)
        body = self.routes.get(key)
        return _Resp(body) if body is not None else None


# ── parsing ──────────────────────────────────────────────────────────────

def test_board_page_finds_job_posts_query_not_first():
    nd = board([{"id": "a"}], 0, 1)
    assert rippling.board_page(nd)["items"] == [{"id": "a"}]
    assert rippling.company_name(nd, "slug") == "Acme Robotics"


def test_missing_or_garbled_next_data():
    assert rippling.next_data("<html>challenge page</html>") is None
    assert rippling.board_page(None) is None
    assert rippling.board_page({"props": {"pageProps": {}}}) is None
    assert rippling.company_name(None, "fallback") == "fallback"
    assert rippling.company_name(board([], 0, 1, company="  "), "slug") == "slug"


def test_group_items_collapses_job_x_location():
    items = [
        {"id": "j1", "name": "PM", "url": "u1", "locations": [loc("Huntsville, AL", state="AL")]},
        {"id": "j1", "name": "PM", "url": "u1", "locations": [loc("San Diego, CA", state="CA")]},
        {"id": "j2", "name": "PM 2", "url": "u2", "locations": []},
    ]
    g = rippling.group_items(items)
    assert set(g) == {"j1", "j2"}
    assert [l["name"] for l in g["j1"]["locations"]] == ["Huntsville, AL", "San Diego, CA"]


# ── location ─────────────────────────────────────────────────────────────

def test_locate_prefers_accepted_state_among_many():
    st, rem, rej, text = rippling.locate(
        [loc("Huntsville, AL", state="AL"), loc("San Diego, CA", state="CA")], CFG)
    assert (st, rem, rej) == ("CA", False, False)
    assert text == "Huntsville, AL / San Diego, CA"


def test_locate_us_remote():
    st, rem, rej, _ = rippling.locate([loc("Remote (US)", wp="REMOTE")], CFG)
    assert (st, rem, rej) == ("REMOTE", True, False)


def test_locate_all_non_us_is_rejected():
    st, rem, rej, _ = rippling.locate([loc("Bangkok, Thailand", cc="TH")], CFG)
    assert rej is True and rem is False


def test_locate_non_us_plus_us_keeps_us():
    st, rem, rej, _ = rippling.locate(
        [loc("Bangkok, Thailand", cc="TH"), loc("Austin, TX", state="TX")], CFG)
    assert (st, rej) == ("TX", False)


def test_locate_no_country_falls_back_to_string_matcher():
    assert rippling.locate([loc("Remote", cc="", wp="")], CFG)[:2] == ("REMOTE", True)
    assert rippling.locate([loc("London", cc="")], CFG)[2] is True
    assert rippling.locate([loc("San Diego", cc="")], CFG)[0] == "CA"


def test_locate_no_locations_is_unknown_not_dropped():
    assert rippling.locate([], CFG) == ("?", False, False, "")


# ── pay + description ────────────────────────────────────────────────────

def test_pay_yearly_hourly_and_currency():
    assert rippling.pay([{"currency": "USD", "frequency": "YEAR",
                          "rangeStart": 140000, "rangeEnd": 175000}]) == (140000, 175000)
    assert rippling.pay([{"currency": "USD", "frequency": "HOUR",
                          "rangeStart": 50, "rangeEnd": 60}]) == (104000, 124800)
    assert rippling.pay([{"currency": "EUR", "frequency": "YEAR",
                          "rangeStart": 90000, "rangeEnd": 99000}]) == (None, None)
    assert rippling.pay([]) == (None, None)
    assert rippling.pay(None) == (None, None)


def test_description_role_first_and_html_stripped():
    d = rippling.description({"company": "<p>About Acme</p>", "role": "<h3>You will</h3> lead"})
    assert d.startswith("You will lead") and "About Acme" in d and "<" not in d
    assert rippling.description("<b>plain</b>") == "plain"
    assert rippling.description(None) == ""


# ── end to end ───────────────────────────────────────────────────────────

def test_fetch_board_paginates_groups_filters_and_enriches():
    base = "https://ats.rippling.com/acme/jobs"
    p0 = [
        {"id": "A", "name": "Senior Product Manager", "url": "https://x/A",
         "locations": [loc("Huntsville, AL", state="AL")]},
        {"id": "B", "name": "Account Executive", "url": "https://x/B",
         "locations": [loc("San Francisco, CA", state="CA")]},
    ]
    p1 = [
        {"id": "A", "name": "Senior Product Manager", "url": "https://x/A",
         "locations": [loc("San Diego, CA", state="CA")]},
        {"id": "C", "name": "Product Manager, Growth", "url": "https://x/C",
         "locations": [loc("Remote (US)", wp="REMOTE")]},
    ]
    routes = {
        (base, (("pageSize", 100),)): html(board(p0, 0, 2)),
        (base, (("page", 1), ("pageSize", 100))): html(board(p1, 1, 2)),
        ("https://x/A", ()): html(detail(
            "2026-07-15T12:39:51-07:00",
            [{"currency": "USD", "frequency": "YEAR", "rangeStart": 150000, "rangeEnd": 190000}],
            {"role": "<p>Own the marketplace roadmap</p>", "company": "<p>Acme</p>"})),
        ("https://x/C", ()): html(detail("2026-08-01T09:00:00Z", [], {"role": "growth"})),
    }
    ctx = FakeCtx(routes)
    jobs = asyncio.run(rippling.fetch_board(ctx, {"token": "acme", "company": "acme"}))

    by_title = {j.title: j for j in jobs}
    assert set(by_title) == {"Senior Product Manager", "Product Manager, Growth"}

    a = by_title["Senior Product Manager"]
    assert a.company == "Acme Robotics"                     # real name, not the slug
    assert a.state == "CA" and a.reject is False           # page-2 location wins
    assert a.location == "Huntsville, AL / San Diego, CA"
    assert (a.salary_min, a.salary_max) == (150000, 190000)
    assert a.posted_at == "2026-07-15"
    assert a.description.startswith("Own the marketplace roadmap")
    assert a.source == "rippling" and a.url == "https://x/A"

    c = by_title["Product Manager, Growth"]
    assert (c.state, c.remote_flag) == ("REMOTE", True)

    # B failed the title filter, so its detail page is never requested
    assert ("https://x/B", ()) not in ctx.calls
    assert len(ctx.calls) == 4


def test_fetch_board_dead_or_blocked_returns_none():
    ctx = FakeCtx({})                                            # 404 -> ctx.get None
    assert asyncio.run(rippling.fetch_board(ctx, {"token": "gone"})) is None
    base = "https://ats.rippling.com/cf/jobs"
    ctx = FakeCtx({(base, (("pageSize", 100),)): "<html>Just a moment...</html>"})
    assert asyncio.run(rippling.fetch_board(ctx, {"token": "cf"})) is None
