"""Rippling ATS: https://ats.rippling.com/{token}/jobs

There is no JSON API: boards are Next.js pages with the data server-rendered
into __NEXT_DATA__. Gotchas handled here (all confirmed against live boards):
- the board paginates at 20 by default; ?pageSize=100 returns everything, and
  totalPages is still followed for boards with more than 100 postings.
- each item is one (job x location): the same job id repeats once per location,
  so items are grouped by id before a Job is built.
- the board carries no description, date or pay; those come from the job's own
  page, which is fetched only for postings that pass the title filter.
- locations are structured (countryCode / stateCode / workplaceType), so state
  and US-remote are read directly instead of guessed from a string.
Company name comes from the board's apiData (the real name, not the slug)."""
from __future__ import annotations

import json
import re
from typing import Dict, List, Optional, Tuple

from .. import filters
from ..models import Job
from ..normalize import derive_location, strip_html, to_iso_date

BOARD = "https://ats.rippling.com/{token}/jobs"
PAGE_SIZE = 100
MAX_PAGES = 20

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_PAY_MULT = {"YEAR": 1, "YEARLY": 1, "ANNUAL": 1, "MONTH": 12, "WEEK": 52, "HOUR": 2080}


def next_data(html: Optional[str]) -> Optional[dict]:
    m = _NEXT_DATA.search(html or "")
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def board_page(data: Optional[dict]) -> Optional[dict]:
    """The job-posts payload {items, page, totalPages, totalItems, ...}."""
    try:
        queries = data["props"]["pageProps"]["dehydratedState"]["queries"]
    except (KeyError, TypeError):
        return None
    for q in queries:
        key = q.get("queryKey") or []
        if len(key) > 2 and key[2] == "job-posts":
            payload = (q.get("state") or {}).get("data")
            if isinstance(payload, dict):
                return payload
    return None


def company_name(data: Optional[dict], fallback: str) -> str:
    try:
        name = data["props"]["pageProps"]["apiData"]["jobBoard"]["companyName"]
        return (name or "").strip() or fallback
    except (KeyError, TypeError):
        return fallback


def job_post(data: Optional[dict]) -> Optional[dict]:
    try:
        return data["props"]["pageProps"]["apiData"]["jobPost"]
    except (KeyError, TypeError):
        return None


def group_items(items: List[dict]) -> Dict[str, dict]:
    """Collapse (job x location) items into one entry per job id."""
    grouped: Dict[str, dict] = {}
    for it in items:
        jid = it.get("id")
        if not jid:
            continue
        g = grouped.setdefault(jid, {"name": (it.get("name") or "").strip(),
                                     "url": it.get("url") or "", "locations": []})
        g["locations"].extend(it.get("locations") or [])
    return grouped


def locate(locs: List[dict], cfg) -> Tuple[str, bool, bool, str]:
    """(state, remote_flag, reject, location_text) from structured locations.

    Prefers a location in an accepted state; otherwise US-remote; otherwise the
    first US state. Rejects only when every location is definitely outside the
    US. A location without a country code falls back to the string matcher."""
    names: List[str] = []
    states: List[str] = []
    us_remote = unknown = False
    non_us = 0
    for loc in locs or []:
        name = (loc.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
        cc = (loc.get("countryCode") or "").upper()
        remote = (loc.get("workplaceType") or "").upper() == "REMOTE"
        if cc and cc != "US":
            non_us += 1
        elif cc == "US":
            if remote:
                us_remote = True
            elif loc.get("stateCode"):
                states.append(loc["stateCode"].upper())
            else:
                unknown = True
        else:
            st, rem, rej = derive_location(name or ("Remote" if remote else ""), cfg)
            if rej:
                non_us += 1
            elif rem or remote:
                us_remote = True
            elif st not in ("?", "REMOTE"):
                states.append(st)
            else:
                unknown = True

    accepted = [s for s in states if s in cfg.states]
    if accepted:
        state = accepted[0]
    elif us_remote:
        state = "REMOTE"
    elif states:
        state = states[0]
    else:
        state = "?"
    reject = non_us > 0 and not states and not us_remote and not unknown
    return state, us_remote, reject, " / ".join(names)[:200]


def pay(ranges) -> Tuple[Optional[int], Optional[int]]:
    """Yearly USD (min, max) across payRangeDetails; non-USD entries ignored."""
    starts, ends = [], []
    for p in ranges or []:
        if (p.get("currency") or "USD").upper() != "USD":
            continue
        mult = _PAY_MULT.get((p.get("frequency") or "YEAR").upper())
        if not mult:
            continue
        for key, bucket in (("rangeStart", starts), ("rangeEnd", ends)):
            v = p.get(key)
            if isinstance(v, (int, float)) and v > 0:
                bucket.append(int(v * mult))
    lo = min(starts) if starts else (min(ends) if ends else None)
    hi = max(ends) if ends else None
    return lo, hi


def description(desc) -> str:
    if isinstance(desc, dict):
        # role first: that's the part the scoring keywords care about
        parts = [desc.get("role") or ""] + [v for k, v in desc.items()
                                            if k != "role" and isinstance(v, str)]
        return strip_html(" ".join(parts))
    return strip_html(desc if isinstance(desc, str) else "")


async def fetch_board(ctx, row) -> Optional[List[Job]]:
    token = (row.get("token") or "").strip()
    url = BOARD.format(token=token)
    first = await ctx.get(url, params={"pageSize": PAGE_SIZE})
    if first is None:
        return None
    data = next_data(first.text)
    page = board_page(data)
    if page is None:
        ctx.log.warning("rippling %s: no job data in page (blocked or layout changed)", token)
        return None

    company = company_name(data, row.get("company") or token)
    items = list(page.get("items") or [])
    total_pages = int(page.get("totalPages") or 1)
    for p in range(1, min(total_pages, MAX_PAGES)):
        r = await ctx.get(url, params={"page": p, "pageSize": PAGE_SIZE})
        more = board_page(next_data(r.text)) if r is not None else None
        if more is None:
            ctx.log.warning("rippling %s: page %d unavailable, partial board", token, p)
            break
        items.extend(more.get("items") or [])

    out: List[Job] = []
    for g in group_items(items).values():
        title = g["name"]
        if not filters.title_ok(ctx.cfg, title):
            continue
        state, remote, reject, loc = locate(g["locations"], ctx.cfg)

        desc, posted, smin, smax = "", None, None, None
        detail = await ctx.get(g["url"]) if g["url"] else None
        post = job_post(next_data(detail.text)) if detail is not None else None
        if post:
            desc = description(post.get("description"))
            posted = to_iso_date(post.get("createdOn"))
            smin, smax = pay(post.get("payRangeDetails"))

        out.append(Job(
            company=company, title=title, location=loc, state=state,
            remote_flag=remote, url=g["url"], posted_at=posted, source="rippling",
            salary_min=smin, salary_max=smax, description=desc, reject=reject,
        ))
    return out
