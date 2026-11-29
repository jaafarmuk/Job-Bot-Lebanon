"""Adapters for applicant-tracking systems (ATS) that expose public job feeds.

Most companies don't build their own careers page: they embed one of these platforms.
Each adapter takes the company's board slug and returns a list of Job objects.
"""
from __future__ import annotations

import html as htmlmod
import json
import re
import xml.etree.ElementTree as ET
from typing import Awaitable, Callable, Optional

from ..models import Job
from ..net import Fetcher
from ..text import html_to_text

Adapter = Callable[[Fetcher, str, str], Awaitable[Optional[list[Job]]]]
# An adapter returns None when the board does not exist / failed, [] when it exists but is empty.


async def greenhouse(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    d = await f.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", quiet_404=quiet)
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    out = []
    for j in d["jobs"]:
        out.append(Job(
            title=j.get("title", ""), company=(j.get("company_name") or company) if company == slug else company,
            url=j.get("absolute_url", ""),
            location=(j.get("location") or {}).get("name", ""),
            description=html_to_text(j.get("content", "")), source="greenhouse",
            posted=(j.get("first_published") or j.get("updated_at") or "")[:10],
        ))
    return out


async def lever(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    out: list[Job] = []
    for host in ("api.lever.co", "api.eu.lever.co"):
        d = await f.get_json(f"https://{host}/v0/postings/{slug}?mode=json", quiet_404=True)
        if isinstance(d, list):
            break
    else:
        if not quiet:
            f.errors[f"lever:{slug}"] = "board not found"
        return None
    for j in d:
        cats = j.get("categories") or {}
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append(f"\n{lst.get('text', '')}\n{html_to_text(lst.get('content', ''))}")
        parts.append(j.get("additionalPlain") or "")
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        out.append(Job(
            title=j.get("text", ""), company=company, url=j.get("hostedUrl", ""),
            location=loc, description="\n".join(p for p in parts if p).strip(), source="lever",
            remote=(j.get("workplaceType") == "remote"),
        ))
    return out


async def workable(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    d = await f.get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true", quiet_404=quiet)
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    name = d.get("name") or company
    out = []
    for j in d["jobs"]:
        locs = j.get("locations") or []
        if locs:
            loc = "; ".join(", ".join(x for x in (l.get("city"), l.get("country")) if x) for l in locs)
        else:
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x)
        out.append(Job(
            title=j.get("title", ""), company=name if company == slug else company,
            url=j.get("url") or j.get("shortlink") or f"https://apply.workable.com/{slug}/j/{j.get('shortcode')}/",
            location=loc, description=html_to_text(j.get("description", "")), source="workable",
            remote=bool(j.get("telecommuting")), posted=(j.get("published_on") or j.get("created_at") or "")[:10],
        ))
    return out


async def ashby(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    d = await f.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", quiet_404=quiet)
    if not isinstance(d, dict) or "jobs" not in d:
        return None
    out = []
    for j in d["jobs"]:
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        out.append(Job(
            title=j.get("title", ""), company=company, url=j.get("jobUrl", ""),
            location="; ".join(l for l in locs if l),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
            source="ashby", remote=bool(j.get("isRemote")), posted=(j.get("publishedAt") or "")[:10],
        ))
    return out


async def smartrecruiters(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    out: list[Job] = []
    offset = 0
    while True:
        d = await f.get_json(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}", quiet_404=quiet
        )
        if not isinstance(d, dict) or "content" not in d:
            return None if offset == 0 else out
        if offset == 0 and d.get("totalFound", 0) == 0 and quiet:
            return None  # SmartRecruiters returns 200 + empty list for unknown slugs; treat as "not found" when probing
        for j in d["content"]:
            loc = j.get("location") or {}
            ref = j.get("ref") or f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{j.get('id')}"

            def make_loader(ref=ref):
                async def load() -> str:
                    dd = await f.get_json(ref)
                    secs = ((dd or {}).get("jobAd") or {}).get("sections") or {}
                    return "\n\n".join(
                        html_to_text((secs.get(k) or {}).get("text", ""))
                        for k in ("jobDescription", "qualifications", "additionalInformation")
                    ).strip()
                return load

            out.append(Job(
                title=j.get("name", ""), company=(j.get("company") or {}).get("name") or company,
                url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
                location=loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("country")) if x),
                source="smartrecruiters", remote=bool(loc.get("remote")),
                posted=(j.get("releasedDate") or "")[:10], fetch_description=make_loader(),
            ))
        offset += 100
        if offset >= d.get("totalFound", 0) or offset >= 1000:
            return out


async def recruitee(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    d = await f.get_json(f"https://{slug}.recruitee.com/api/offers/", quiet_404=quiet)
    if not isinstance(d, dict) or "offers" not in d:
        return None
    return [
        Job(
            title=j.get("title", ""), company=j.get("company_name") or company, url=j.get("careers_url", ""),
            location=j.get("location") or ", ".join(x for x in (j.get("city"), j.get("country")) if x),
            description=html_to_text((j.get("description") or "") + (j.get("requirements") or "")),
            source="recruitee", remote=bool(j.get("remote")), posted=(j.get("published_at") or "")[:10],
        )
        for j in d["offers"]
    ]


async def bamboohr(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    d = await f.get_json(f"https://{slug}.bamboohr.com/careers/list", quiet_404=quiet)
    if not isinstance(d, dict) or "result" not in d:
        return None
    out = []
    for j in d["result"]:
        loc = j.get("location") or {}
        ats_loc = j.get("atsLocation") or {}
        jid = j.get("id")

        def make_loader(jid=jid):
            async def load() -> str:
                dd = await f.get_json(f"https://{slug}.bamboohr.com/careers/{jid}/detail")
                return html_to_text((((dd or {}).get("result") or {}).get("jobOpening") or {}).get("description", ""))
            return load

        out.append(Job(
            title=j.get("jobOpeningName", ""), company=company, url=f"https://{slug}.bamboohr.com/careers/{jid}",
            location=", ".join(x for x in (loc.get("city"), loc.get("state"), ats_loc.get("country")) if x),
            source="bamboohr", remote=bool(j.get("isRemote")), fetch_description=make_loader(),
        ))
    return out


async def breezy(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    d = await f.get_json(f"https://{slug}.breezy.hr/json", quiet_404=quiet)
    if not isinstance(d, list):
        return None
    out = []
    for j in d:
        loc = j.get("location") or {}
        country = (loc.get("country") or {}).get("name", "") if isinstance(loc.get("country"), dict) else ""
        out.append(Job(
            title=j.get("name", ""), company=(j.get("company") or {}).get("name") or company, url=j.get("url", ""),
            location=loc.get("name") or ", ".join(x for x in (loc.get("city"), country) if x),
            description=html_to_text(j.get("description", "")), source="breezy",
            remote=bool(loc.get("is_remote")), posted=(j.get("published_date") or "")[:10],
        ))
    return out


async def personio(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    for tld in ("de", "com"):
        txt = await f.get_text(f"https://{slug}.jobs.personio.{tld}/xml", quiet_404=True)
        if txt and "<workzag-jobs" in txt:
            break
    else:
        return None
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        return None
    out = []
    for p in root.findall("position"):
        jid = p.findtext("id", "")
        desc = "\n\n".join(
            f"{d.findtext('name', '')}\n{html_to_text(d.findtext('value', ''))}"
            for d in p.findall("jobDescriptions/jobDescription")
        )
        out.append(Job(
            title=p.findtext("name", ""), company=company, url=f"https://{slug}.jobs.personio.{tld}/job/{jid}",
            location=p.findtext("office", ""), description=desc, source="personio",
            posted=(p.findtext("createdAt", "") or "")[:10],
        ))
    return out


async def teamtailor(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    txt = await f.get_text(f"https://{slug}.teamtailor.com/jobs.rss", quiet_404=quiet)
    if not txt or "<rss" not in txt:
        return None
    try:
        root = ET.fromstring(txt)
    except ET.ParseError:
        return None
    out = []
    for it in root.iter("item"):
        loc = ""
        for child in it:
            if child.tag.endswith("location") or child.tag.endswith("city"):
                loc = loc or "".join(child.itertext()).strip()
        out.append(Job(
            title=it.findtext("title", ""), company=company, url=it.findtext("link", ""), location=loc,
            description=html_to_text(it.findtext("description", "")), source="teamtailor",
        ))
    return out


_WD = re.compile(r"https?://(?P<host>[\w.-]+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[\w-]+)")


async def workday(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    """slug is the full careers URL, e.g. https://deloitte.wd1.myworkdayjobs.com/en-US/Lebanon."""
    m = _WD.match(slug)
    if not m:
        return None
    host, site = m["host"], m["site"]
    tenant = host.split(".")[0]
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    out: list[Job] = []
    for offset in range(0, 200, 20):
        r = await f.request("POST", f"{api}/jobs", json={"appliedFacets": {}, "limit": 20, "offset": offset,
                                                         "searchText": "Lebanon"})
        if r is None:
            return None if offset == 0 else out
        d = r.json()
        posts = d.get("jobPostings") or []
        for j in posts:
            path = j.get("externalPath", "")

            def make_loader(path=path):
                async def load() -> str:
                    dd = await f.get_json(f"{api}{path}")
                    return html_to_text(((dd or {}).get("jobPostingInfo") or {}).get("jobDescription", ""))
                return load

            out.append(Job(
                title=j.get("title", ""), company=company, url=f"https://{host}/{site}{path}",
                location=j.get("locationsText", ""), source="workday", fetch_description=make_loader(),
            ))
        if len(posts) < 20:
            break
    return out


async def manatal(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    """Manatal career pages (<slug>.careers-page.com) have a public JSON API."""
    out: list[Job] = []
    url: Optional[str] = f"https://api.manatal.com/open/v3/career-page/{slug}/jobs/?page_size=100"
    pages = 0
    while url and pages < 5:
        d = await f.get_json(url, quiet_404=quiet)
        if not isinstance(d, dict) or "results" not in d:
            return None if pages == 0 else out
        for j in d["results"]:
            out.append(Job(
                title=j.get("position_name", ""), company=company,
                url=f"https://www.careers-page.com/{slug}/job/{j.get('hash')}",
                location=j.get("location_display") or ", ".join(x for x in (j.get("city"), j.get("country")) if x),
                description=html_to_text(j.get("description", "")), source="manatal",
                remote=bool(j.get("is_remote")),
            ))
        url, pages = d.get("next"), pages + 1
    return out


_ZOHO_VALUE = re.compile(r'value="(\[\{[^"]*)"')


def _zoho_jobs(page: str) -> Optional[list[dict]]:
    """The page has several hidden JSON inputs (form metadata, jobs...); the jobs list is the one whose entries
    have a Job_Opening_Name."""
    for m in _ZOHO_VALUE.finditer(page):
        try:
            items = json.loads(htmlmod.unescape(m.group(1)))
        except ValueError:
            continue
        if isinstance(items, list) and items and isinstance(items[0], dict) and "Job_Opening_Name" in items[0]:
            return items
    return None


async def zoho(f: Fetcher, slug: str, company: str, quiet: bool = False) -> Optional[list[Job]]:
    """Zoho Recruit career sites. slug = "<account>.zohorecruit.com/jobs/<Portal>". The job list is embedded in the
    page as JSON (their RSS feed was removed)."""
    host, _, portal = slug.partition("/jobs/")
    page = await f.get_text(f"https://{host}/jobs/{portal}", quiet_404=quiet)
    if page is None:
        return None
    items = _zoho_jobs(page)
    if items is None:
        return [] if "zohorecruit" in page else None
    out = []
    for j in items:
        if j.get("Publish") is False:
            continue
        title = j.get("Posting_Title") or j.get("Job_Opening_Name") or ""
        url = f"https://{host}/jobs/{portal}/{j.get('id')}/{re.sub(r'[^A-Za-z0-9]+', '-', title).strip('-')}"
        out.append(Job(
            title=title, company=company, url=url + "?source=CareerSite",
            location=", ".join(x for x in (j.get("City"), j.get("State"), j.get("Country")) if x),
            # the description is loaded by JavaScript on Zoho's job page, so there is none to fetch
            source="zoho", remote=bool(j.get("Remote_Job")),
        ))
    return out


ADAPTERS: dict[str, Adapter] = {
    "greenhouse": greenhouse,
    "lever": lever,
    "workable": workable,
    "ashby": ashby,
    "smartrecruiters": smartrecruiters,
    "recruitee": recruitee,
    "bamboohr": bamboohr,
    "breezy": breezy,
    "personio": personio,
    "teamtailor": teamtailor,
    "workday": workday,
    "manatal": manatal,
    "zoho": zoho,
}

# Platforms cheap enough to probe by guessing a slug from the company name.
PROBE_ORDER = ["workable", "lever", "greenhouse", "ashby", "smartrecruiters", "recruitee", "breezy", "manatal"]


# Patterns that reveal which ATS a careers page embeds, and the slug.
ATS_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", re.I)),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([\w-]+)", re.I)),
    ("workable", re.compile(r"([\w-]+)\.workable\.com", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([\w-]+)", re.I)),
    ("recruitee", re.compile(r"([\w-]+)\.recruitee\.com", re.I)),
    ("bamboohr", re.compile(r"([\w-]+)\.bamboohr\.com", re.I)),
    ("breezy", re.compile(r"([\w-]+)\.breezy\.hr", re.I)),
    ("personio", re.compile(r"([\w-]+)\.jobs\.personio\.(?:de|com)", re.I)),
    ("teamtailor", re.compile(r"([\w-]+)\.teamtailor\.com", re.I)),
    ("workday", re.compile(r"(https?://[\w.-]+\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?[\w-]+)", re.I)),
    ("manatal", re.compile(r"([\w-]+)\.careers-page\.com", re.I)),
    ("manatal", re.compile(r"careers-page\.com/([\w-]+)", re.I)),
    ("zoho", re.compile(r"([\w-]+\.zohorecruit\.(?:com|eu|in|com\.au)/jobs/[\w-]+)", re.I)),
]
_BAD_SLUGS = {"www", "apply", "jobs", "careers", "embed", "api", "app", "static", "assets", "cdn", "v1", "boards",
              "j", "job", "company"}   # apply.workable.com/j/<code> links carry no account slug


def detect_ats(html: str) -> Optional[str]:
    for platform, pat in ATS_PATTERNS:
        for m in pat.finditer(html):
            slug = m.group(1).strip("/").rstrip(".")
            if slug.lower() not in _BAD_SLUGS:
                return f"{platform}:{slug}"
    return None
