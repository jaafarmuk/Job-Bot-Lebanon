"""Find where each company publishes its jobs.

For every company we try, in order:
  1. an ATS given explicitly in companies.yaml           (e.g. ats: "workable:infoquest")
  2. the careers URL given in companies.yaml             -> detect embedded ATS, else scrape the page
  3. the company website                                 -> find its careers link -> detect ATS, else scrape
  4. guess board slugs from the name on popular ATSs     -> accept only if verified (name or Lebanon jobs)
Results are cached in state/companies.json and re-checked every `recheck_days`, or sooner if the source breaks.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .filters import Filters
from .models import Company
from .net import Fetcher
from .sources.ats import ADAPTERS, PROBE_ORDER, detect_ats
from .sources.generic import parse_listing
from .text import norm_company, slug_candidates, strip_accents

log = logging.getLogger("jobbot.discovery")

CAREER_LINK = re.compile(
    r"(career|jobs?\b|join[- ]?(us|our|the)|vacanc|work[- ]?with[- ]?us|we.?re[- ]?hiring|hiring|opportunit|"
    r"emplois?|recrutement|وظائف|توظيف)",
    re.I,
)
COMMON_PATHS = ["/careers", "/jobs", "/en/careers", "/careers/", "/join-us", "/career", "/vacancies"]


def _same_site(a: str, b: str) -> bool:
    ha, hb = urlparse(a).netloc.lower(), urlparse(b).netloc.lower()
    root = lambda h: ".".join(h.split(".")[-2:])
    return root(ha) == root(hb)


def find_career_links(html: str, base: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"].strip())
        txt = a.get_text(" ", strip=True)
        if not href.startswith("http"):
            continue
        if CAREER_LINK.search(txt) or CAREER_LINK.search(urlparse(href).path) or detect_ats(href):
            if href not in found:
                found.append(href)
    # prefer links that are themselves an ATS, then same-site paths
    found.sort(key=lambda u: (0 if detect_ats(u) else 1 if _same_site(u, base) else 2, len(u)))
    return found[:4]


async def _inspect(f: Fetcher, url: str) -> tuple[Optional[str], Optional[str], int]:
    """Fetch a page; return (ats, final_url, n_job_links)."""
    r = await f.request("GET", url, retries=1, quiet_404=True)
    if r is None:
        return None, None, 0
    final = str(r.url)
    ats = detect_ats(final) or detect_ats(r.text)
    n = len(parse_listing(r.text, final, "", "probe")) if not ats else 0
    return ats, final, n


async def _alive(f: Fetcher, ats: str) -> bool:
    """A careers page can link to a job board that no longer exists (e.g. a company that left Lever)."""
    platform, _, slug = ats.partition(":")
    if platform not in ADAPTERS:
        return True
    try:
        return await ADAPTERS[platform](f, slug, slug, quiet=True) is not None  # type: ignore[call-arg]
    except Exception:
        return False


async def _verify_probe(f: Fetcher, platform: str, slug: str, company: Company, flt: Filters) -> bool:
    jobs = await ADAPTERS[platform](f, slug, slug, quiet=True)  # type: ignore[call-arg]
    if jobs is None:
        return False
    want = norm_company(company.name)
    names = {norm_company(j.company) for j in jobs if j.company and j.company != slug}
    if platform == "greenhouse":
        meta = await f.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}", quiet_404=True)
        if isinstance(meta, dict) and meta.get("name"):
            names.add(norm_company(meta["name"]))
    if want and any(n == want or (len(want) > 5 and (want in n or n in want)) for n in names if n):
        return True
    if any(flt.lebanon.search(strip_accents(j.location)) for j in jobs):
        # board has Lebanon jobs; only accept if slug is the full name (not an acronym/first word)
        return slug.replace("-", "") == want.replace(" ", "")
    return False


async def resolve(f: Fetcher, c: Company, flt: Filters) -> dict:
    """Return a cache entry: {"ats": "platform:slug" | "page:<url>" | "", "how": str}."""
    if c.ats:
        return {"ats": c.ats, "how": "config"}

    candidates: list[str] = []
    if c.careers:
        candidates.append(c.careers)
    if c.website:
        site = c.website if c.website.startswith("http") else "https://" + c.website
        r = await f.request("GET", site, retries=1)
        host = urlparse(site).netloc
        if r is None and not host.startswith("www."):
            # many Lebanese sites only answer on www.
            r = await f.request("GET", site.replace("://" + host, "://www." + host, 1), retries=1)
        if r is not None:
            ats = detect_ats(r.text)
            if ats and await _alive(f, ats):
                return {"ats": ats, "how": "homepage"}
            candidates += find_career_links(r.text, str(r.url))
            base = f"{urlparse(str(r.url)).scheme}://{urlparse(str(r.url)).netloc}"
            if not candidates:
                candidates += [base + p for p in COMMON_PATHS[:3]]

    best_page, best_n = None, 0
    for url in candidates[:5]:
        ats, final, n = await _inspect(f, url)
        if ats and await _alive(f, ats):
            return {"ats": ats, "how": f"careers-page {url}"}
        if final and n > best_n:
            best_page, best_n = final, n
        if final:
            # one level deeper: careers landing pages often link to the real job list ("See open positions")
            html = await f.get_text(final, retries=0)
            for sub in (find_career_links(html, final) if html else [])[:2]:
                if sub == final:
                    continue
                ats2, final2, n2 = await _inspect(f, sub)
                if ats2 and await _alive(f, ats2):
                    return {"ats": ats2, "how": f"careers-subpage {sub}"}
                if final2 and n2 > best_n:
                    best_page, best_n = final2, n2

    for slug in slug_candidates(c.name)[:3]:
        for platform in PROBE_ORDER:
            if await _verify_probe(f, platform, slug, c, flt):
                return {"ats": f"{platform}:{slug}", "how": "slug-probe"}

    if best_page:
        return {"ats": f"page:{best_page}", "how": f"generic ({best_n} job-like links)"}
    if c.careers:
        return {"ats": f"page:{c.careers}", "how": "careers url (no jobs detected yet)"}
    return {"ats": "", "how": "not found"}


RETRY_HOW = ("timed out", "error", "skipped")


def needs_resolve(c: Company, e: dict | None, now: float, recheck_days: int) -> bool:
    if e is None:
        return True
    return bool(
        (c.ats and e.get("ats") != c.ats)
        or now - e.get("checked", 0) > recheck_days * 86400
        or e.get("fails", 0) >= 3
        or (not e.get("ats") and now - e.get("checked", 0) > 14 * 86400)
        or str(e.get("how", "")).startswith(RETRY_HOW)        # an unfinished attempt: try again next run
    )


async def resolve_all(f: Fetcher, companies: list[Company], cache: dict, flt: Filters,
                      budget: int, recheck_days: int, concurrency: int = 8,
                      per_company_timeout: float = 150, max_seconds: float = 900) -> None:
    """Resolve the companies whose cache entry is missing or stale.

    Only `concurrency` companies are resolved at once and each one's timeout starts when its turn comes (starting
    them all together made most of them time out while still waiting for a free connection). A company that times
    out or errors is NOT recorded as "not found": it keeps its previous source and is retried on the next run."""
    now = time.time()
    todo = []
    for c in companies:
        key = norm_company(c.name) or c.name.lower()
        if not needs_resolve(c, cache.get(key), now, recheck_days):
            continue
        if c.ats:
            # explicit ats: in companies.yaml needs no network lookup: record it now, outside the budget/time cap
            prev = cache.get(key, {})
            cache[key] = {"ats": c.ats, "how": "config", "name": c.name, "checked": int(now), "fails": 0,
                          "seeded": prev.get("seeded", False) and prev.get("ats") == c.ats}
            continue
        todo.append((c, key))
    # never-seen companies first, then the stalest
    todo.sort(key=lambda t: (t[1] in cache, cache.get(t[1], {}).get("checked", 0)))
    todo = todo[:budget]
    log.info("resolving %d companies (%d cached)", len(todo), len(companies) - len(todo))
    sem = asyncio.Semaphore(max(1, concurrency))
    deadline = time.monotonic() + max_seconds

    async def one(c: Company, key: str) -> None:
        async with sem:
            if time.monotonic() > deadline:
                return  # out of time this run; untouched entries are picked up next run
            try:
                res = await asyncio.wait_for(resolve(f, c, flt), timeout=per_company_timeout)
            except asyncio.TimeoutError:
                res = {"ats": "", "how": "timed out"}
            except Exception as ex:  # never let one company break the run
                log.warning("resolve %s failed: %s", c.name, ex)
                res = {"ats": "", "how": f"error {ex}"[:120]}
        prev = cache.get(key, {})
        if res["how"].startswith(RETRY_HOW):
            tries = prev.get("tries", 0) + 1
            if tries >= 3:   # keeps failing: stop spending budget on it for two weeks
                cache[key] = {**prev, "name": c.name, "how": f"gave up: {res['how']} 3 runs in a row",
                              "checked": int(now), "ats": prev.get("ats", ""), "tries": 0,
                              "fails": prev.get("fails", 0)}
                return
            # keep whatever worked before; checked=0 makes it due again next run
            cache[key] = {**prev, "name": c.name, "how": res["how"], "checked": 0, "tries": tries,
                          "ats": prev.get("ats", ""), "fails": prev.get("fails", 0)}
            return
        cache[key] = {**res, "name": c.name, "checked": int(now), "fails": 0,
                      "seeded": prev.get("seeded", False) and prev.get("ats") == res["ats"]}

    await asyncio.gather(*(one(c, k) for c, k in todo))
