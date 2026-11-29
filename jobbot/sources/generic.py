"""Fallback for career pages that don't use a known ATS, and for HTML job boards.

Strategy:
1. If the page embeds schema.org JobPosting JSON-LD (very common, Google requires it for job search), use it.
2. Otherwise collect links that look like individual job postings; each new link becomes a job,
   and its description is fetched lazily (only if the job passes the filters and is new).
"""
from __future__ import annotations

import json
import re
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from ..models import Job
from ..net import Fetcher
from ..text import clean_ws, html_to_text

JOB_LINK_HINT = re.compile(
    r"(/jobs?/|/careers?/.+|/vacanc|/position|/opening|/opportunit|/job-?details|jobid=|job_id=|/requisition|"
    r"/show/job|/apply/|/posting|-jid-\d+|/jobs/view/)",
    re.I,
)
NOT_JOB = re.compile(
    r"(login|signin|sign-up|register|privacy|cookie|terms|facebook\.com|twitter\.com|x\.com|instagram|"
    r"linkedin\.com/company|youtube|mailto:|tel:|\.pdf$|#|/blog/|/news/|/events?/|/category/|/tag/|"
    r"/jobs/?$|/careers/?$|/search|page=|/alerts?|/companies/)",
    re.I,
)
# link texts that are navigation, not job titles ("Explore AI & Careers", "Life at Acme", "Why join us")
MENU_TEXT = re.compile(r"^(explore|discover|learn|see|view|read|meet|life at|why|our|about|working at|join (us|our)|"
                       r"apply (now|here|today)|search|browse|find)\b", re.I)
GENERIC_TEXT = {
    "apply", "apply now", "read more", "learn more", "view", "details", "view job", "more", "see more",
    "view all jobs", "all jobs", "careers", "jobs", "join us", "view details", "see details", "back",
}


_TRACKING_PARAM = re.compile(r"^(utm_|trk|ref|refid|trackingid|position|pagenum|src|source|from|fbclid|gclid)", re.I)


def link_key(href: str) -> str:
    """Identity of a job link: drop the #fragment and tracking parameters but keep real ones like ?id=123
    (pages such as jobdetails.aspx?id=… differ only by their query string)."""
    u = urlparse(href.split("#")[0])
    params = [p for p in u.query.split("&") if p and not _TRACKING_PARAM.match(p.split("=")[0])]
    return u._replace(query="&".join(params)).geturl()


def _iter_jsonld(soup: BeautifulSoup):
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or s.get_text() or "")
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                if "@graph" in d:
                    stack.append(d["@graph"])
                if "itemListElement" in d:
                    stack.append(d["itemListElement"])
                if d.get("item"):
                    stack.append(d["item"])
                t = d.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    yield d


def _jsonld_location(d: dict) -> str:
    locs = d.get("jobLocation") or []
    if isinstance(locs, dict):
        locs = [locs]
    parts = []
    for l in locs:
        a = (l or {}).get("address") or {}
        if isinstance(a, str):
            parts.append(a)
        else:
            country = a.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            parts.append(", ".join(x for x in (a.get("addressLocality"), a.get("addressRegion"), country) if x))
    if d.get("jobLocationType") == "TELECOMMUTE":
        parts.append("Remote")
    return "; ".join(p for p in parts if p)


def _jsonld_job(d: dict, page_url: str, company: str, source: str) -> Job:
    org = d.get("hiringOrganization") or {}
    org_name = org.get("name") if isinstance(org, dict) else str(org)
    return Job(
        title=clean_ws(str(d.get("title") or d.get("name") or "")),
        company=org_name or company,
        # several postings on one careers page without their own URL: keep them apart (#job-<title>)
        url=d.get("url") or f"{page_url.split('#')[0]}#job-{re.sub(r'[^a-z0-9]+', '-', str(d.get('title') or '').lower()).strip('-')}",
        location=_jsonld_location(d),
        description=html_to_text(d.get("description", "")),
        source=source,
        posted=str(d.get("datePosted") or "")[:10],
        remote=d.get("jobLocationType") == "TELECOMMUTE",
    )


def extract_description(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for d in _iter_jsonld(soup):
        txt = html_to_text(d.get("description", ""))
        if len(txt) > 80:
            return txt
    for sel in ("div.show-more-less-html__markup", "[class*=job-description]", "[class*=jobDescription]",
                "[id*=job-description]", "[class*=description]", "article", "main"):
        el = soup.select_one(sel)
        if el and len(el.get_text(strip=True)) > 150:
            return html_to_text(str(el))
    body = soup.body
    return html_to_text(str(body))[:4000] if body else ""


def description_loader(f: Fetcher, url: str):
    async def load() -> str:
        html = await f.get_text(url)
        return extract_description(html) if html else ""
    return load


def parse_listing(html: str, page_url: str, company: str, source: str, link_regex: str = "",
                  f: Optional[Fetcher] = None) -> list[Job]:
    soup = BeautifulSoup(html, "lxml")
    jobs = [_jsonld_job(d, page_url, company, source) for d in _iter_jsonld(soup)]
    jobs = [j for j in jobs if j.title]
    if jobs:
        return jobs

    rx = re.compile(link_regex, re.I) if link_regex else None
    page_host = urlparse(page_url).netloc
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        if not href.startswith("http") or href.rstrip("/") == page_url.rstrip("/"):
            continue
        if rx:
            if not rx.search(href):
                continue
        else:
            if not JOB_LINK_HINT.search(href) or NOT_JOB.search(href):
                continue
            host = urlparse(href).netloc
            if host != page_host and not host.endswith(page_host.split(".", 1)[-1]):
                continue
        text = clean_ws(a.get_text(" ")).split("\n")[0].strip()
        if not text or text.lower() in GENERIC_TEXT or len(text) < 4:
            # use the nearest heading inside the card instead
            card = a.find_parent(["li", "article", "div", "tr"])
            h = card.find(["h2", "h3", "h4", "h5", "strong"]) if card else None
            text = clean_ws(h.get_text(" ")) if h else ""
        if not text or len(text) > 140 or text.lower() in GENERIC_TEXT or MENU_TEXT.match(text):
            continue
        key = link_key(href)
        if key in seen:
            continue
        seen.add(key)
        loc = ""
        card = a.find_parent(["li", "article", "tr"]) or a.parent
        if card:
            ltag = card.find(class_=re.compile("location|loc|city", re.I))
            if ltag:
                loc = clean_ws(ltag.get_text(" "))[:80]
        jobs.append(Job(
            title=text, company=company, url=href, location=loc, source=source,
            fetch_description=description_loader(f, href) if f else None,
        ))
    return jobs


async def scrape_page(f: Fetcher, url: str, company: str, source: str = "careers-page",
                      link_regex: str = "") -> Optional[list[Job]]:
    html = await f.get_text(url)
    if html is None:
        return None
    return parse_listing(html, url, company, source, link_regex, f)
