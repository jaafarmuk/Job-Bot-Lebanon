"""Job boards: LinkedIn (guest search), remote-job boards with public APIs/RSS, Telegram job channels,
and HTML boards (Bayt, NaukriGulf, Beirut Digital District...) via the generic scraper."""
from __future__ import annotations

import datetime as dt
import html as htmlmod
import logging
import re
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from ..models import Job
from ..net import Fetcher
from ..text import clean_ws, html_to_text
from .generic import extract_description, scrape_page

log = logging.getLogger("jobbot.boards")

# ---------------------------------------------------------------- LinkedIn


def parse_linkedin_cards(html: str) -> list[Job]:
    soup = BeautifulSoup(html, "lxml")
    out = []
    for card in soup.select("div.base-card, li > div[data-entity-urn]"):
        urn = card.get("data-entity-urn", "")
        jid = urn.rsplit(":", 1)[-1] if urn else ""
        link = card.select_one("a.base-card__full-link") or card.find("a", href=True)
        href = (link["href"].split("?")[0] if link else "") or (f"https://www.linkedin.com/jobs/view/{jid}" if jid else "")
        if not jid:
            m = re.search(r"-(\d{6,})", href)
            jid = m.group(1) if m else ""
        title = card.select_one(".base-search-card__title")
        comp = card.select_one(".base-search-card__subtitle")
        loc = card.select_one(".job-search-card__location")
        t = card.find("time")
        if not title or not jid:
            continue
        out.append(Job(
            title=clean_ws(title.get_text(" ")),
            company=clean_ws(comp.get_text(" ")) if comp else "",
            url=f"https://www.linkedin.com/jobs/view/{jid}",
            location=clean_ws(loc.get_text(" ")) if loc else "",
            source="linkedin",
            posted=(t.get("datetime", "") if t else "")[:10],
        ))
    return out


def _linkedin_loader(f: Fetcher, jid: str):
    async def load() -> str:
        html = await f.get_text(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}")
        if not html:
            return ""
        soup = BeautifulSoup(html, "lxml")
        el = soup.select_one("div.show-more-less-html__markup") or soup.select_one("section.description")
        desc = html_to_text(str(el)) if el else ""
        crit = [clean_ws(li.get_text(" ")) for li in soup.select("li.description__job-criteria-item")]
        return desc + ("\n\n" + " | ".join(crit) if crit else "")
    return load


LINKEDIN_PAGE = 10   # the guest search API currently returns 10 cards per request (it used to be 25)


def linkedin_search_url(search: dict, cfg: dict, start: int) -> str:
    base = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    kw = quote_plus(search.get("keywords", ""))
    tpr = search.get("time_window", cfg.get("time_window", "r86400"))
    geo = str(search.get("geo_id", cfg.get("geo_id", "")) or "")
    # A bare location=Lebanon is resolved by LinkedIn to Lebanon, Pennsylvania; the numeric geoId is unambiguous.
    where = f"&geoId={geo}" if geo else f"&location={quote_plus(search.get('location', 'Lebanon'))}"
    return f"{base}?keywords={kw}{where}&f_TPR={tpr}&start={start}{search.get('params', '')}"


async def linkedin(f: Fetcher, cfg: dict) -> list[Job]:
    out: dict[str, Job] = {}
    for search in cfg.get("searches", []):
        extra = search.get("params", "")
        start = 0
        for _ in range(int(search.get("pages", 2))):
            html = await f.get_text(linkedin_search_url(search, cfg, start), retries=1)
            if not html:
                break
            cards = parse_linkedin_cards(html)
            for j in cards:
                jid = j.url.rsplit("/", 1)[-1]
                j.fetch_description = _linkedin_loader(f, jid)
                if "f_WT=2" in extra:
                    j.remote = True
                out.setdefault(j.url, j)
            if len(cards) < LINKEDIN_PAGE:
                break          # a short page is the last one
            start += len(cards)
    return list(out.values())


# ---------------------------------------------------------------- Remote boards (public APIs / RSS)


async def remotive(f: Fetcher, opts: dict | None = None) -> list[Job]:
    d = await f.get_json("https://remotive.com/api/remote-jobs?limit=300")
    if d is None:
        return None  # type: ignore[return-value]
    return [
        Job(title=j.get("title", ""), company=j.get("company_name", ""), url=j.get("url", ""),
            location=j.get("candidate_required_location") or "", description=html_to_text(j.get("description", "")),
            source="remotive", remote=True, posted=(j.get("publication_date") or "")[:10])
        for j in (d or {}).get("jobs", [])
    ]


async def remoteok(f: Fetcher, opts: dict | None = None) -> list[Job]:
    d = await f.get_json("https://remoteok.com/api")
    if d is None:
        return None  # type: ignore[return-value]
    out = []
    for j in d or []:
        if not isinstance(j, dict) or "position" not in j:
            continue
        out.append(Job(title=j.get("position", ""), company=j.get("company", ""),
                       url=j.get("url") or f"https://remoteok.com/remote-jobs/{j.get('id')}",
                       location=j.get("location") or "", description=html_to_text(j.get("description", "")),
                       source="remoteok", remote=True, posted=(j.get("date") or "")[:10]))
    return out


def _iso_date(v) -> str:
    """ISO date from an ISO string, a Unix timestamp (seconds or ms) or an RFC-822 date; '' if unknown."""
    if v in (None, ""):
        return ""
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        ts = float(v)
        if ts > 1e11:
            ts /= 1000
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()
    s = str(v)
    if re.match(r"\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    try:
        return parsedate_to_datetime(s).date().isoformat()
    except (TypeError, ValueError):
        return ""


HIMALAYAS_DEFAULT = {
    "country": "LB",
    "queries": ["business analyst", "developer", "software engineer", "data", "salesforce", "erp", "gis", "qa",
                "analyst", "ai"],
    "pages": 2,
    "seniority_ok": ["Entry-level", "Junior", "Mid-level", "Internship"],
}


def himalayas_job(j: dict, country: str) -> Job:
    restr = j.get("locationRestrictions") or []
    if not restr:
        loc = "Worldwide"
    elif len(restr) > 6:
        loc = f"Remote, open to {country or 'many countries'} ({len(restr)} countries)"
    else:
        loc = "; ".join(restr)
    return Job(title=j.get("title", ""), company=j.get("companyName", ""),
               url=j.get("applicationLink") or j.get("guid", ""), location=loc,
               description=html_to_text(j.get("description", "")), source="himalayas", remote=True,
               posted=_iso_date(j.get("pubDate")))


async def himalayas(f: Fetcher, opts: dict | None = None) -> list[Job] | None:
    """Himalayas' search API can filter by a country the job is open to (LB = Lebanon), which is exactly what we
    need: its plain feed is dominated by US-only jobs."""
    o = {**HIMALAYAS_DEFAULT, **(opts or {})}
    country = o.get("country", "")
    ok_levels = {s.lower() for s in o.get("seniority_ok") or []}
    out: dict[str, Job] = {}
    any_response = False
    for q in o["queries"]:
        for page in range(1, int(o["pages"]) + 1):
            d = await f.get_json(f"https://himalayas.app/jobs/api/search?country={country}&q={quote_plus(q)}&page={page}")
            if not isinstance(d, dict):
                break
            any_response = True
            jobs = d.get("jobs") or []
            for j in jobs:
                levels = {s.lower() for s in j.get("seniority") or []}
                if ok_levels and levels and not (levels & ok_levels):
                    continue
                job = himalayas_job(j, "Lebanon" if country.upper() == "LB" else country)
                if job.url:
                    out.setdefault(job.url, job)
            if len(jobs) < 20:
                break
    return list(out.values()) if any_response else None


async def jobicy(f: Fetcher, opts: dict | None = None) -> list[Job]:
    d = await f.get_json("https://jobicy.com/api/v2/remote-jobs?count=100")
    if d is None:
        return None  # type: ignore[return-value]
    return [
        Job(title=html_to_text(j.get("jobTitle", "")), company=j.get("companyName", ""), url=j.get("url", ""),
            location=j.get("jobGeo") or "", description=html_to_text(j.get("jobDescription", "")),
            source="jobicy", remote=True, posted=_iso_date(j.get("pubDate")))
        for j in (d or {}).get("jobs", [])
    ]


async def workingnomads(f: Fetcher, opts: dict | None = None) -> list[Job]:
    d = await f.get_json("https://www.workingnomads.com/api/exposed_jobs/")
    if d is None:
        return None  # type: ignore[return-value]
    return [
        Job(title=j.get("title", ""), company=j.get("company_name", ""), url=j.get("url", ""),
            location=j.get("location") or "", description=html_to_text(j.get("description", "")),
            source="workingnomads", remote=True, posted=(j.get("pub_date") or "")[:10])
        for j in (d or [])
    ]


WWR_FEEDS = [
    "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
    "https://weworkremotely.com/categories/remote-product-jobs.rss",
]


async def weworkremotely(f: Fetcher, opts: dict | None = None) -> list[Job]:
    out = []
    got_any = False
    for feed in WWR_FEEDS:
        txt = await f.get_text(feed)
        if not txt:
            continue
        got_any = True
        try:
            root = ET.fromstring(txt)
        except ET.ParseError:
            continue
        for it in root.iter("item"):
            raw = it.findtext("title", "")
            company, _, title = raw.partition(":")
            out.append(Job(title=title.strip() or raw, company=company.strip() if title else "",
                           url=it.findtext("link", ""), location=it.findtext("region", "") or "",
                           description=html_to_text(it.findtext("description", "")), source="weworkremotely",
                           remote=True))
    return out if got_any else None  # type: ignore[return-value]


REMOTE_BOARDS = {
    "remotive": remotive,
    "remoteok": remoteok,
    "himalayas": himalayas,
    "jobicy": jobicy,
    "workingnomads": workingnomads,
    "weworkremotely": weworkremotely,
}

# ---------------------------------------------------------------- Telegram public channels (t.me/s/<channel>)


def parse_telegram_channel(html: str, channel: str) -> list[Job]:
    soup = BeautifulSoup(html, "lxml")
    out = []
    for msg in soup.select("div.tgme_widget_message"):
        post = msg.get("data-post", "")
        body = msg.select_one("div.tgme_widget_message_text")
        if not post or not body:
            continue
        text = html_to_text(str(body))
        if len(text) < 60:
            continue
        first = next((ln.strip("*#🚀📢🔔📌 ").strip() for ln in text.splitlines() if ln.strip()), "")
        t = msg.find("time")
        out.append(Job(title=first[:120], company="", url=f"https://t.me/{post}", description=text,
                       source=f"telegram:{channel}", posted=(t.get("datetime", "") if t else "")[:10], text_only=True))
    return out


async def telegram_channel(f: Fetcher, channel: str) -> list[Job]:
    html = await f.get_text(f"https://t.me/s/{channel}")
    return parse_telegram_channel(html, channel) if html is not None else None  # type: ignore[return-value]


# ---------------------------------------------------------------- HTML boards


_HL_DATE = re.compile(r"Posted at\s+([A-Z][a-z]{2} \d{1,2}, \d{4})")


def parse_hirelebanese(html: str, page_url: str, f: Fetcher | None = None) -> list[Job]:
    """HireLebanese result cards: title link, "Company - Country", "Posted at Nov 22, 2026", a teaser."""
    from urllib.parse import urljoin
    from .generic import description_loader
    soup = BeautifulSoup(html, "lxml")
    out = []
    for card in soup.select("div.panel-heading"):
        a = card.select_one("h4 a[href*=jobdetails]")
        if not a:
            continue
        url = urljoin(page_url, a["href"])
        rows = [clean_ws(r.get_text(" ")) for r in card.select("div.row")]
        company, location = "", ""
        if rows:
            company, _, location = rows[0].rpartition(" - ")
            if not company:                      # no " - Country" part
                company, location = location, ""
        posted = ""
        m = next((_HL_DATE.search(r) for r in rows if _HL_DATE.search(r)), None)
        if m:
            posted = _iso_date(m.group(1) + " 00:00:00 +0000") or ""
            if not posted:
                try:
                    posted = dt.datetime.strptime(m.group(1), "%b %d, %Y").date().isoformat()
                except ValueError:
                    posted = ""
        out.append(Job(title=clean_ws(a.get_text(" ")), company=company.strip(), url=url, location=location.strip(),
                       source="hirelebanese", posted=posted,
                       fetch_description=description_loader(f, url) if f else None))
    return out


BOARD_PARSERS = {"hirelebanese": parse_hirelebanese}


async def html_board(f: Fetcher, board: dict) -> list[Job] | None:
    out: list[Job] = []
    failed = 0
    urls = board.get("urls", [])
    parser = BOARD_PARSERS.get(board.get("parser", ""))
    for url in urls:
        if parser:
            page = await f.get_text(url)
            jobs = parser(page, url, f) if page is not None else None
        else:
            jobs = await scrape_page(f, url, board.get("company", ""), source=board["name"],
                                     link_regex=board.get("link_regex", ""))
        if jobs is None:
            failed += 1
        out.extend(jobs or [])
    return None if urls and failed == len(urls) else out   # None = the board could not be read at all


# ---------------------------------------------------------------- RSS feeds (e.g. ReliefWeb NGO/UN jobs)


_RSS_COUNTRY = re.compile(r"Country:\s*([^<\n]+)", re.I)
_RSS_ORG = re.compile(r"Organi[sz]ation:\s*([^<\n]+)", re.I)


def parse_rss(xml: str, name: str) -> list[Job]:
    root = ET.fromstring(xml)
    out = []
    for it in root.iter("item"):
        raw = it.findtext("description", "") or ""
        raw_text = htmlmod.unescape(raw)
        countries = [c.strip() for c in _RSS_COUNTRY.findall(raw_text)]
        org = _RSS_ORG.search(raw_text)
        # <source> is often the feed's own name ("ReliefWeb - Lebanon Jobs"), so the organisation line comes first
        company = ((org.group(1) if org else "") or it.findtext("author", "") or it.findtext("source", "")).strip()
        out.append(Job(title=clean_ws(it.findtext("title", "")), company=company, url=it.findtext("link", "").strip(),
                       location="; ".join(countries), description=html_to_text(raw), source=name,
                       posted=_iso_date(it.findtext("pubDate", ""))))
    return out


async def rss_feed(f: Fetcher, feed: dict) -> list[Job] | None:
    txt = await f.get_text(feed["url"])
    if txt is None:
        return None
    try:
        return parse_rss(txt, feed["name"])
    except ET.ParseError:
        f.errors[feed["url"]] = "invalid RSS"
        return None


__all__ = ["linkedin", "REMOTE_BOARDS", "telegram_channel", "html_board", "rss_feed", "extract_description"]
