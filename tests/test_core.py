import datetime as dt
from pathlib import Path

import pytest

from jobbot.filters import Filters
from jobbot.main import ROOT, load_config, slot_now, TZ
from jobbot.models import Job
from jobbot.sources.ats import detect_ats
from jobbot.sources.boards import parse_linkedin_cards, parse_telegram_channel
from jobbot.sources.generic import parse_listing
from jobbot.store import SeenStore
from jobbot.telegram import format_job
from jobbot.text import norm_company, norm_title, slug_candidates

CFG = load_config(ROOT / "config.yaml")
F = Filters.from_config({**CFG["filters"], "local_only": False})   # remote-job rules (local_only: false)


def J(title, company="Acme", loc="Beirut, Lebanon", desc="", **kw):
    return Job(title=title, company=company, url=kw.pop("url", f"https://x/{title}"), location=loc, description=desc, **kw)


# ---------------------------------------------------------------- role filter
@pytest.mark.parametrize("title", [
    "Business Analyst", "Junior Software Engineer", "Odoo Developer", "Salesforce Administrator",
    "Data Analyst", "AI Engineer", "QA Engineer", "GIS Automation Engineer", "Full-Stack Developer (React/Node)",
    "IT Support Specialist", "Functional Consultant - ERP", "Associate Product Manager", "DevOps Engineer",
    "Software Engineering Intern", "Power BI Developer", "Junior .NET Developer", "Techno-Functional Consultant",
])
def test_role_keeps(title):
    assert F.role_ok(J(title)), title


@pytest.mark.parametrize("title", [
    "Senior Software Engineer", "Lead Data Scientist", "Civil Engineer", "Sales Engineer", "Accountant",
    "Engineering Manager", "Graphic Designer", "Barista", "Mechanical Engineer", "Head of Engineering",
    "Principal Architect", "Sr. Backend Developer", "Marketing Officer", "Electrical Site Engineer",
])
def test_role_drops(title):
    assert not F.role_ok(J(title)), title


# ---------------------------------------------------------------- location
def test_location_lebanon_scope():
    assert F.location_ok(J("Dev", loc="Beirut, Beirut Governorate, Lebanon"), "lebanon")
    assert F.location_ok(J("Dev", loc=""), "lebanon")            # local careers pages often omit location
    assert not F.location_ok(J("Dev", loc="Paris, France"), "lebanon")
    assert F.location_ok(J("Dev", loc="Remote - EMEA"), "lebanon")


def test_location_remote_scope():
    assert F.location_ok(J("Dev", loc="Worldwide"), "remote")
    assert F.location_ok(J("Dev", loc="Remote (MENA)"), "remote")
    assert F.location_ok(J("Dev", loc="Europe & Middle East"), "remote")
    assert not F.location_ok(J("Dev", loc="USA Only"), "remote")
    assert not F.location_ok(J("Dev", loc="Remote, US"), "remote")
    assert not F.location_ok(J("Dev", loc="Remote"), "remote")    # unspecified -> off by default
    assert not F.location_ok(J("Dev", loc="London, UK"), "remote")


def test_years():
    assert F.required_years("Requirements: 2+ years of experience in Python") == 2
    assert F.required_years("Minimum 5 years experience; 7 years of Java is a plus") == 5
    assert F.required_years("3-5 years of relevant experience") == 3
    assert F.required_years("We were founded 20 years ago.") is None
    assert not F.years_ok(J("Dev", desc="At least 6 years of experience required"))
    assert F.years_ok(J("Dev", desc="0-2 years of experience"))


# ---------------------------------------------------------------- normalisation & dedup
def test_norm():
    assert norm_company("Murex S.A.S") == norm_company("MUREX") == "murex"
    assert norm_company("Toters Delivery S.A.L.") == "toters delivery"
    assert norm_title("Sr. Software Dev (Remote) - Beirut") == norm_title("Senior Software Developer")
    assert norm_title("Business Analyst | Full-time") == "business analyst"
    assert "capitalbankingsolutions" in slug_candidates("Capital Banking Solutions S.A.L.")


def test_dedup_across_sources(tmp_path: Path):
    s = SeenStore(tmp_path / "seen.json")
    desc = "We are looking for a business analyst to gather requirements, write user stories, work with engineering " * 3
    a = J("Business Analyst", company="Murex S.A.S", url="https://careers.murex.com/1", desc=desc)
    s.add(a)
    # same job on LinkedIn: different URL, company spelled differently, title noise
    b = J("Business Analyst - Beirut (Hybrid)", company="MUREX", url="https://www.linkedin.com/jobs/view/123?trk=x")
    assert s.is_dup(b)
    # confidential re-post on a board with same text
    c = J("Business Analyst", company="Client of HireLebanese", url="https://hirelebanese/1", desc=desc + " Apply now.")
    assert s.is_dup(c)
    # a different job is not a dup
    d = J("Data Analyst", company="Murex", url="https://careers.murex.com/2", desc="SQL dashboards " * 20)
    assert not s.is_dup(d)
    # persistence
    s.save()
    s2 = SeenStore(tmp_path / "seen.json")
    assert s2.is_dup(b) and not s2.is_dup(d)


def test_url_dup(tmp_path):
    s = SeenStore(tmp_path / "seen.json")
    s.add(J("X Dev", url="https://www.linkedin.com/jobs/view/42"))
    assert s.is_dup(J("Totally other", company="Other", url="https://www.linkedin.com/jobs/view/42/?refId=abc"))


def test_telegram_text_dedup(tmp_path):
    s = SeenStore(tmp_path / "seen.json")
    post = "We're hiring a Junior PHP Developer in Hamra. Requirements: Laravel, MySQL, 1 year experience. Send CV to hr@x.com " * 2
    s.add(Job(title="We're hiring!", company="", url="https://t.me/RLebanon/1", description=post, text_only=True))
    again = Job(title="🚀 Hiring", company="", url="https://t.me/RLebanon/9", description=post + " #jobs", text_only=True)
    assert s.is_dup(again)


# ---------------------------------------------------------------- parsers
def test_detect_ats():
    assert detect_ats('<a href="https://jobs.lever.co/toters/abc">') == "lever:toters"
    assert detect_ats('<iframe src="https://boards.greenhouse.io/embed/job_board?for=murex">') == "greenhouse:murex"
    assert detect_ats("https://apply.workable.com/infoquest/") == "workable:infoquest"
    assert detect_ats("https://acme.bamboohr.com/careers") == "bamboohr:acme"
    assert detect_ats("https://salesforce.wd12.myworkdayjobs.com/External_Career_Site").startswith("workday:https://salesforce.wd12")
    assert detect_ats("<html>no ats here</html>") is None


LINKEDIN_HTML = """
<li><div class="base-card relative" data-entity-urn="urn:li:jobPosting:4100000001">
 <a class="base-card__full-link" href="https://lb.linkedin.com/jobs/view/business-analyst-at-murex-4100000001?trk=x"></a>
 <h3 class="base-search-card__title">  Business Analyst </h3>
 <h4 class="base-search-card__subtitle"><a>Murex</a></h4>
 <span class="job-search-card__location">Beirut, Beirut Governorate, Lebanon</span>
 <time class="job-search-card__listdate" datetime="2026-11-22">1 day ago</time>
</div></li>"""


def test_linkedin_parse():
    jobs = parse_linkedin_cards(LINKEDIN_HTML)
    assert len(jobs) == 1
    j = jobs[0]
    assert (j.title, j.company, j.posted) == ("Business Analyst", "Murex", "2026-11-22")
    assert j.url == "https://www.linkedin.com/jobs/view/4100000001"


def test_generic_jsonld_and_links():
    page = """<html><script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting",
      "title":"Odoo Developer","datePosted":"2026-11-20","description":"<p>Build Odoo modules</p>",
      "hiringOrganization":{"name":"Analyb"},"jobLocation":{"address":{"addressLocality":"Beirut","addressCountry":"LB"}}}
      </script></html>"""
    jobs = parse_listing(page, "https://analyb.com/jobs", "Analyb", "careers-page")
    assert jobs[0].title == "Odoo Developer" and "Beirut" in jobs[0].location and "Odoo modules" in jobs[0].description

    links = """<ul><li><a href="/jobs/odoo-developer-12">Odoo Developer</a><span class="location">Beirut</span></li>
      <li><a href="/jobs/odoo-developer-12">Apply</a></li><li><a href="/privacy">Privacy</a></li>
      <li><a href="/careers/">Careers</a></li><li class="card"><h3>Business Analyst</h3><a href="/jobs/ba-7">View job</a></li></ul>"""
    jobs = parse_listing(links, "https://acme.com/careers", "Acme", "careers-page")
    assert [j.title for j in jobs] == ["Odoo Developer", "Business Analyst"]
    assert jobs[0].location == "Beirut"


def test_telegram_parse():
    html = """<div class="tgme_widget_message" data-post="RLebanon/555"><div class="tgme_widget_message_text">
      🚀 Junior Data Analyst needed<br>Company: X<br>Requirements: SQL, Power BI, fresh graduates welcome. Send CV.</div>
      <time datetime="2026-11-22T10:00:00+00:00"></time></div>"""
    jobs = parse_telegram_channel(html, "RLebanon")
    assert jobs[0].url == "https://t.me/RLebanon/555" and jobs[0].title.startswith("Junior Data Analyst")
    assert F.role_ok(jobs[0])


def test_format_job_escapes_and_limits():
    j = J("Dev <script>", desc="x" * 10000, tags=["Software"])
    msg = format_job(j, 1800)
    assert "&lt;script&gt;" in msg and len(msg) < 4096


# ---------------------------------------------------------------- schedule
def test_slots():
    at = lambda h, m=0: dt.datetime(2026, 11, 23, h, m, tzinfo=TZ)
    assert slot_now(CFG, at(9, 5)) == "2026-11-23-09"
    assert slot_now(CFG, at(10, 40)) == "2026-11-23-09"   # late GitHub trigger still counts
    assert slot_now(CFG, at(21, 0)) == "2026-11-23-21"
    assert slot_now(CFG, at(8, 0)) is None and slot_now(CFG, at(19, 30)) is None
    assert slot_now(CFG, at(16, 37)) == "2026-11-23-09"   # 9 AM trigger never came: caught up in the afternoon
    assert slot_now(CFG, at(3, 36)) == "2026-11-22-21"    # last night's 9 PM trigger arrived at 3:36 AM


def test_quiet_hours_make_messages_silent():
    import asyncio
    import httpx
    from jobbot.main import quiet_now
    from jobbot.telegram import Telegram
    at = lambda h: dt.datetime(2026, 11, 23, h, 10, tzinfo=TZ)
    assert quiet_now(CFG, at(3)) and quiet_now(CFG, at(23)) and not quiet_now(CFG, at(9)) and not quiet_now(CFG, at(21))
    sent = []

    def handler(req):
        sent.append(dict(httpx.QueryParams(req.content.decode())))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async def go():
        tg = Telegram("t", "c")
        tg.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        tg.silent = True
        await tg.send_text("hello")
        tg.silent = False
        await tg.send_text("hi")
        await tg.close()

    asyncio.run(go())
    assert sent[0]["disable_notification"] == "true" and "disable_notification" not in sent[1]


def test_local_only_keeps_only_jobs_in_lebanon():
    f = Filters.from_config(CFG["filters"])
    assert f.local_only                                            # the default in config.yaml
    assert f.location_ok(J("Dev", loc="Beirut, Lebanon"), "lebanon")
    assert f.location_ok(J("Dev", loc=""), "lebanon")              # local careers page without a location
    assert f.location_ok(J("Dev", loc=""), "any")                  # LinkedIn searched in Lebanon, local boards
    assert f.location_ok(J("Dev", loc="Lebanon (Remote)"), "any")  # remote, but for people in Lebanon
    for loc in ("Remote - EMEA", "Worldwide", "Remote", "Remote (MENA)", "Dubai, UAE", "Lebanon, PA"):
        assert not f.location_ok(J("Dev", loc=loc), "lebanon"), loc
        assert not f.location_ok(J("Dev", loc=loc), "any"), loc
    assert not f.location_ok(J("Dev", loc=""), "remote")           # remote-first companies / remote boards
    assert not f.location_ok(J("Dev", loc="", remote=True), "lebanon")


def test_stale_health_entries_are_forgotten():
    from jobbot.main import prune_health
    now = 1_000_000_000
    h = {"remote:remotive": {"at": now - 20 * 86400}, "linkedin": {"at": now - 3600}, "_errors_sample": {}}
    prune_health(h, now)
    assert set(h) == {"linkedin", "_errors_sample"}
