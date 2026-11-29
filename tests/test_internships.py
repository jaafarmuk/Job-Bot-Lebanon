"""Internships: tech internships are kept and listed in their own group; non-tech ones are dropped."""
import pytest

from jobbot.filters import Filters
from jobbot.main import ROOT, load_config
from jobbot.models import Job

CFG = load_config(ROOT / "config.yaml")


def F():
    return Filters.from_config(CFG["filters"])


def J(title, desc="", company="Acme", **kw):
    return Job(title=title, company=company, url=f"https://x/{title}", description=desc, **kw)


def keep(f, j):
    return f.role_ok(j) and f.context_ok(j) and f.location_ok(j, "any")


@pytest.mark.parametrize("title", [
    "Software Engineering Intern", "Data Intern", "IT Intern", "Business Analyst Intern", "AI Intern",
    "Data & Analytics Internship", "Graduate Trainee - Technology", "Odoo Trainee", "QA Internship",
    "Internship - Software Development", "Summer Internship 2027", "Digital Transformation Intern",
    "GIS Intern", "Junior Developer (Internship)", "IT Operations Intern", "Technology Risk Intern",
])
def test_tech_internships_are_kept(title):
    assert keep(F(), J(title)), title


@pytest.mark.parametrize("title", [
    "Marketing Intern", "Sales Internship", "Internship - Marketing", "Finance Trainee", "HR Intern",
    "Mechanical Engineering Intern", "Internal Auditor", "Legal Internship", "Internship in Supply Chain",
    "Digital Marketing Intern", "Trainee Accountant", "Software Engineer Intern 2027 (USA)",
])
def test_non_tech_internships_are_dropped(title):
    assert not keep(F(), J(title)), title


def test_generic_internship_needs_a_tech_description():
    f = F()
    assert not keep(f, J("Summer Internship Program", "Join our retail store team and help customers in-store."))
    assert keep(f, J("Summer Internship Program", "You will build REST APIs in Python and work with SQL."))
    # a field in the title is enough, whatever the description says
    assert keep(f, J("Internship - Software Development", "Fun team, free lunch."))


@pytest.mark.parametrize("title,field", [
    ("Software Engineering Intern", "Software"), ("Data Analyst Intern", "Data / BI"),
    ("Business Analyst Internship", "BA / Analyst"), ("Summer Internship 2027", None),
    ("Summer Internship 2027", "Data / BI"),
])
def test_internships_get_their_own_group_with_the_field_as_a_tag(title, field):
    j = J(title, "Build dashboards in Power BI" if field == "Data / BI" and "Summer" in title else "")
    F().categorize(j)
    assert j.domain == "Internships"
    assert j.tags[:2] == (["Internships", field] if field else ["Internships"])


def test_internship_in_description_only_does_not_make_an_internship():
    j = J("Junior Python Developer", "We also run an internship program every summer.")
    F().categorize(j)
    assert j.domain == "Software"


def test_internships_listed_after_job_domains_before_other():
    f = F()
    jobs = [J("Data Intern"), J("React Developer"), J("Office Thing"), J("Business Analyst")]
    for j in jobs:
        f.categorize(j)
    assert [j.domain for j in f.order(jobs)] == ["BA / Analyst", "Software", "Internships", "Other"]


def test_sources_search_for_internships():
    s = CFG["sources"]
    assert any("&f_E=1" in q.get("params", "") for q in s["linkedin"]["searches"])
    assert any("internship" in q["keywords"] for q in s["linkedin"]["searches"])
    assert "Internship" in s["remote_board_options"]["himalayas"]["seniority_ok"]
    hl = next(b for b in s["html_boards"] if b["name"] == "hirelebanese")
    assert any(u.endswith("keywords=intern") for u in hl["urls"])
