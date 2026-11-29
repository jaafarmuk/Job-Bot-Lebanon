"""Find where each company publishes its jobs.

For every company we try, in order:
  1. an ATS given explicitly in companies.yaml           (e.g. ats: "workable:infoquest")
  2. the careers URL given in companies.yaml             -> detect embedded ATS, else scrape the page
  3. the company website (guessed if missing)            -> careers link / sitemap / common paths -> ATS or page
  4. guess board slugs from the name on popular ATSs     -> accept only if verified (name or Lebanon jobs)
  5. the careers page even if it has no openings today   -> watched, so new postings arrive the day they appear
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
COMMON_PATHS = ["/careers", "/jobs", "/career", "/join-us", "/en/careers", "/vacancies", "/careers.html",
                "/about/careers", "/work-with-us"]
# a URL path that is itself a careers page (used to accept a careers page that has no openings right now)
CAREER_PATH = re.compile(r"(career|/jobs?(/|$|\.)|vacanc|join[-_]?(us|our|the)|work[-_]?with[-_]?us|opportunit|"
                         r"hiring|emplois?|recrutement)", re.I)
NOT_CAREERS_PATH = re.compile(r"(business[-_ ]?opportunit|tender|procurement|supplier|investor|partner[-_ ]?with|"
                              r"login|log-in|signin|sign-in|/auth)",
                              re.I)
NOT_FOUND = re.compile(r"(page not found|404|cannot be found|doesn.t exist|no longer available)", re.I)
GUESS_TLDS = [".com.lb", ".com", ".me", ".net", ".co", ".ai", ".io", ".tech", ".lb"]
LEBANON_TEXT = re.compile(r"(lebanon|liban|beirut|beyrouth|لبنان|بيروت)", re.I)


def _same_site(a: str, b: str) -> bool:
    ha, hb = urlparse(a).netloc.lower(), urlparse(b).netloc.lower()
    root = lambda h: ".".join(h.split(".")[-2:])
    return root(ha) == root(hb)


# pages that are never a company's own careers page (they refuse bots, or are other job boards)
NOT_CAREERS_SITE = re.compile(r"https?://([\w-]+\.)*(linkedin|facebook|instagram|twitter|x|youtube|tiktok|glassdoor|"
                              r"indeed|bayt|wuzzuf|naukrigulf|gulftalent)\.com/", re.I)


def find_career_links(html: str, base: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"].strip())
        txt = a.get_text(" ", strip=True)
        if not href.startswith("http") or NOT_CAREERS_SITE.match(href):
            continue
        if CAREER_LINK.search(txt) or CAREER_LINK.search(urlparse(href).path) or detect_ats(href):
            if href not in found:
                found.append(href)
    # prefer links that are themselves an ATS, then same-site paths
    found.sort(key=lambda u: (0 if detect_ats(u) else 1 if _same_site(u, base) else 2, len(u)))
    return found[:4]


async def _inspect(f: Fetcher, url: str, home: str = "") -> tuple[Optional[str], Optional[str], int, bool]:
    """Fetch a page; return (ats, final_url, n_job_links, looks_like_a_careers_page). A page identical to the
    homepage (single-page apps answer every URL with it) is not a careers page."""
    r = await f.request("GET", url, retries=1, quiet_404=True)
    if r is None:
        return None, None, 0, False
    final = str(r.url).split("#")[0]
    ats = detect_ats(final) or detect_ats(r.text)
    n = len(parse_listing(r.text, final, "", "probe")) if not ats else 0
    title = re.search(r"<title[^>]*>(.*?)</title>", r.text[:20000], re.I | re.S)
    title_txt = title.group(1) if title else ""
    looks = bool(CAREER_PATH.search(urlparse(final).path) or CAREER_PATH.search(title_txt)) \
        and not NOT_CAREERS_PATH.search(urlparse(final).path) \
        and not NOT_FOUND.search(title_txt) and not (home and r.text.strip() == home.strip())
    return ats, final, n, looks


async def sitemap_career_urls(f: Fetcher, base: str, limit: int = 3) -> list[str]:
    """Careers pages listed in the site's sitemap (for sites whose menu doesn't link to them)."""
    xml = await f.get_text(base + "/sitemap.xml", retries=0, quiet_404=True)
    if not xml or "<loc>" not in xml:
        return []
    locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)
    if "<sitemapindex" in xml:          # an index of sitemaps: look inside the page sitemaps
        subs = [u for u in locs if re.search(r"page|post-type|main|en", u, re.I)][:2] or locs[:2]
        locs = []
        for u in subs:
            sub = await f.get_text(u, retries=0, quiet_404=True)
            locs += re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sub or "")
    hits = [u for u in locs if CAREER_PATH.search(urlparse(u).path)
            and not re.search(r"/(blog|news|events?|press|article|posts?)/", u, re.I)]
    return sorted(set(hits), key=len)[:limit]


async def guess_website(f: Fetcher, name: str) -> Optional[str]:
    """For companies listed by name only: try <name>.com.lb, <name>.com, ... and accept a site only if it names
    the company AND looks Lebanese (.lb domain, or mentions Lebanon/Beirut), to avoid same-name foreign firms."""
    words = norm_company(name).split()
    if not words:
        return None
    joined = "".join(words)
    if len(joined) < 4:
        return None
    stems = [joined] + (["-".join(words)] if len(words) > 1 else [])
    for stem in stems:
        for tld in GUESS_TLDS:
            url = f"https://{stem}{tld}"
            r = await f.request("GET", url, retries=0)
            if r is None:
                continue
            text = r.text[:60000]
            plain = re.sub(r"[^a-z0-9]", "", strip_accents(text.lower()))
            if joined not in plain:
                continue
            if tld.endswith(".lb") or LEBANON_TEXT.search(text):
                return str(r.url)
    return None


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
    """Return a cache entry: {"ats": "platform:slug" | "page:<url>" | "", "how": str}.

    The company's own careers page is what we want (jobs appear there first). In order:
      1. job system linked from the homepage / careers page (Greenhouse, Workable, Manatal, Zoho...)
      2. the careers page itself if it lists jobs
      3. a job board found by guessing its slug from the company name
      4. the careers page even with no openings right now (so new postings are caught the day they appear)"""
    if c.ats:
        return {"ats": c.ats, "how": "config"}

    candidates: list[str] = []
    if c.careers:
        candidates.append(c.careers)
    website, how_site = c.website, ""
    if not website and not c.careers:
        website = await guess_website(f, c.name) or ""
        how_site = f" (website guessed: {website})" if website else ""
    site_ok, home = False, ""
    if website:
        site = website if website.startswith("http") else "https://" + website
        r = await f.request("GET", site, retries=1)
        host = urlparse(site).netloc
        if r is None and not host.startswith("www."):
            # many Lebanese sites only answer on www.
            r = await f.request("GET", site.replace("://" + host, "://www." + host, 1), retries=1)
        if r is not None:
            site_ok, home = True, r.text
            ats = detect_ats(r.text)
            if ats and await _alive(f, ats):
                return {"ats": ats, "how": "homepage" + how_site}
            links = find_career_links(r.text, str(r.url))
            base = f"{urlparse(str(r.url)).scheme}://{urlparse(str(r.url)).netloc}"
            if not links:
                links = await sitemap_career_urls(f, base)
            candidates += links or [base + p for p in COMMON_PATHS]

    best_page, best_n, careers_page = None, 0, None
    for url in candidates[:9]:
        ats, final, n, looks = await _inspect(f, url, home)
        if ats and await _alive(f, ats):
            return {"ats": ats, "how": f"careers-page {url}" + how_site}
        # the company's job list: a careers-looking page, or one with several job links, never the homepage
        if final and n > best_n and urlparse(final).path.strip("/") and (looks or n >= 3):
            best_page, best_n = final, n
        if final and looks and careers_page is None:
            careers_page = final
        if final and (looks or n):
            # one level deeper: careers landing pages often link to the real job list ("See open positions")
            html = await f.get_text(final, retries=0)
            for sub in (find_career_links(html, final) if html else [])[:2]:
                if sub == final:
                    continue
                ats2, final2, n2, looks2 = await _inspect(f, sub, home)
                if ats2 and await _alive(f, ats2):
                    return {"ats": ats2, "how": f"careers-subpage {sub}" + how_site}
                if final2 and n2 > best_n and urlparse(final2).path.strip("/") and (looks2 or n2 >= 3):
                    best_page, best_n = final2, n2
        if best_n and careers_page:
            break                      # found the company's own job list; no need to look further

    if best_page:
        return {"ats": f"page:{best_page}", "how": f"careers page ({best_n} job links)" + how_site}

    # guessing a job-board slug is slow (several platforms per name), so it's limited when the site worked
    for slug in slug_candidates(c.name)[: (1 if careers_page else 3)]:
        for platform in PROBE_ORDER:
            if await _verify_probe(f, platform, slug, c, flt):
                return {"ats": f"{platform}:{slug}", "how": "slug-probe" + how_site}

    if careers_page:
        return {"ats": f"page:{careers_page}", "how": "careers page (no openings listed right now)" + how_site}
    if c.careers:
        return {"ats": f"page:{c.careers}", "how": "careers url (no jobs detected yet)"}
    why = "no careers page found on " + website if site_ok else ("website unreachable" if website else "no website")
    return {"ats": "", "how": "not found: " + why}


RETRY_HOW = ("timed out", "error", "skipped")


def needs_resolve(c: Company, e: dict | None, now: float, recheck_days: int) -> bool:
    if e is None:
        return True
    cached = str(e.get("ats", ""))
    how = str(e.get("how", ""))
    return bool(
        (c.ats and cached != c.ats)
        or (not c.ats and how == "config")                     # explicit ats: removed from companies.yaml
        or (how.startswith("careers url") and cached != f"page:{c.careers}")   # careers: URL changed/removed
        or (cached.startswith("page:") and NOT_CAREERS_SITE.match(cached[5:]))  # e.g. a LinkedIn page cached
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
