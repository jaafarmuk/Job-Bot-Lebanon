"""Fixes from reviewing the first-run list (HireLebanese details, places in titles, domain tagging, gig/sales
roles, several jobs on one careers page)."""
from pathlib import Path

import pytest

from jobbot.filters import Filters
from jobbot.main import ROOT, load_config
from jobbot.models import Job
from jobbot.sources.boards import parse_hirelebanese
from jobbot.sources.generic import parse_listing
from jobbot.store import SeenStore

CFG = load_config(ROOT / "config.yaml")


def F():
    return Filters.from_config(CFG["filters"])


def J(title, desc="", loc="", company="Acme", **kw):
    return Job(title=title, company=company, url=f"https://x/{title}", location=loc, description=desc, **kw)


HL = """<div class="panel panel-default jobs-margin"><div class=panel-heading><div class=panel-title>
<h4><a href="../jobdetails.aspx?id=289319">Project Cost Controller &amp; ERP Officer</a></h4></div>
<div class=row><div class=col-xs-9>People's Solution - Lebanon </div></div>
<div class=row><div class=col-xs-12 style="color: gray ">Posted at Nov 22, 2026</div></div>
<div class=row><div class=col-xs-12>We're Hiring: Project Cost Controller</div></div></div></div>
<div class="panel panel-default jobs-margin"><div class=panel-heading><div class=panel-title>
<h4><a href="../jobdetails.aspx?id=287023">ERP Functional Consultant</a></h4></div>
<div class=row><div class=col-xs-9>Confidential 1 - Lebanon</div></div>
<div class=row><div class=col-xs-12>Posted at Nov 3, 2026</div></div></div></div>"""


def test_hirelebanese_cards_give_company_country_and_date():
    jobs = parse_hirelebanese(HL, "https://www.hirelebanese.com/searchresults.aspx?order=date&keywords=erp")
    assert [(j.title, j.company, j.location, j.posted) for j in jobs] == [
        ("Project Cost Controller & ERP Officer", "People's Solution", "Lebanon", "2026-11-22"),
        ("ERP Functional Consultant", "Confidential 1", "Lebanon", "2026-11-03")]
    assert jobs[0].url == "https://www.hirelebanese.com/jobdetails.aspx?id=289319"


def test_reposts_by_one_company_are_merged(tmp_path: Path):
    s = SeenStore(tmp_path / "seen.json")
    copies = [Job("ERP Functional Consultant", "Confidential 1", f"https://www.hirelebanese.com/jobdetails.aspx?id={i}")
              for i in range(287023, 287028)]
    kept = []
    for j in copies:
        if not s.is_dup(j):
            s.add(j)
            kept.append(j)
    assert len(kept) == 1


@pytest.mark.parametrize("title", [
    "Odoo Developer (Remote, Egypt/Syria)", "ERP Implementer / Consultant – Odoo (Egypt, Remote)",
    "Software Engineer Intern 2027 (USA)", "Data Analyst - Remote Europe/UK",
    "Technical Support Engineer II - Costa Rica, Colombia, Mexico",
])
def test_title_naming_another_country_is_dropped(title):
    f = F()
    for scope in ("any", "remote", "lebanon"):
        assert not f.location_ok(J(title, loc="Worldwide"), scope), (title, scope)


@pytest.mark.parametrize("title", [
    "Odoo Developer (Beirut)", "Business Analyst – Lebanon/UAE", "Support Engineer (EMEA)",
    "Software Engineer - Remote, Worldwide", "Data Analyst (MENA)", "Junior Developer",
])
def test_title_with_our_region_is_kept(title):
    f = F()
    f.local_only = False                 # remote-job rules
    assert f.location_ok(J(title, loc="Worldwide"), "remote"), title


@pytest.mark.parametrize("title,desc,domain", [
    ("Flutter Developer", "Requirements: 2 years of Flutter. You will gather requirements from clients.", "Software"),
    ("Backend Developer (NestJS)", "Requirements: Node.js", "Software"),
    ("IT Support Specialist", "Requirements: Windows, networking", "IT / Support"),
    ("Business Analyst", "Work with developers", "BA / Analyst"),
    ("Odoo Developer", "", "Odoo / ERP"),
    ("Security Analyst - GRC", "", "Security"),
    ("Data & Automation Internship", "Build dashboards with Power BI", "Internships"),
])
def test_domain_comes_from_the_title(title, desc, domain):
    j = J(title, desc)
    F().categorize(j)
    assert j.domain == domain
    if domain == "Internships":
        assert j.tags[:2] == ["Internships", "Data / BI"]


@pytest.mark.parametrize("title,company", [
    ("Business Developer", "Acme"), ("Embedded Devices Software Solution Sales - All Roles", "Canonical"),
    ("Sales Coordinator - Software ERP", "Acme"), ("Motion Graphic Animator & AI Video Artist", "Acme"),
    ("LQA Game Tester (Turkish) - Freelance Remote", "Pole To Win"),
    ("Business Analyst - Fully Remote | Upto $160/hr", "Acme"),
    ("Data Analyst - Insights Specialist", "mercor"), ("Unreal Engine Developer", "micro1"),
])
def test_sales_gig_and_creative_roles_dropped(title, company):
    assert not F().role_ok(J(title, company=company)), title


def test_salesforce_and_presales_still_kept():
    f = F()
    assert f.role_ok(J("Salesforce Administrator"))
    assert f.role_ok(J("Presales Consultant (Cybersecurity & Networking)"))


def test_several_jobs_on_one_careers_page_stay_separate(tmp_path: Path):
    page = """<script type="application/ld+json">[
      {"@context":"https://schema.org","@type":"JobPosting","title":"React Native Mobile Developer"},
      {"@context":"https://schema.org","@type":"JobPosting","title":"Flutter Mobile Developer"},
      {"@context":"https://schema.org","@type":"JobPosting","title":"Full Stack Web Developer"}]</script>"""
    jobs = parse_listing(page, "https://www.compu-vision.me/careers", "COMPU-VISION", "careers-page")
    urls = [j.url for j in jobs]
    assert len(set(urls)) == 3 and "https://www.compu-vision.me/careers#job-react-native-mobile-developer" in urls
    s = SeenStore(tmp_path / "seen.json")
    s.add(jobs[0])
    assert not s.is_dup(jobs[1]) and not s.is_dup(jobs[2]) and s.is_dup(jobs[0])
