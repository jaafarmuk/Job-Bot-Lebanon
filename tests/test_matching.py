"""Matching quality: false positives, vague titles, Arabic-only posts, relevance score, muted words."""
import pytest

from jobbot.filters import Filters, latin_ratio
from jobbot.main import ROOT, load_config
from jobbot.models import Job

CFG = load_config(ROOT / "config.yaml")


def F():
    return Filters.from_config(CFG["filters"])


def J(title, desc="", loc="Beirut, Lebanon", company="Acme", **kw):
    return Job(title=title, company=company, url=f"https://x/{title}", location=loc, description=desc, **kw)


@pytest.mark.parametrize("title", [
    "Quality Assurance Rater - Spanish speakers in Spain", "AI Trainer - Video Annotation", "Sales Consultant",
    "Insurance Consultant", "Real Estate Consultant", "Customer Service Representative", "Expert Talent Pool, AI",
    "Data Annotation Specialist",
])
def test_false_positives_dropped(title):
    assert not F().role_ok(J(title))


@pytest.mark.parametrize("title", [
    "Business Analyst", "AI Engineer", "Salesforce Administrator", "Odoo Functional Consultant", "GIS Analyst",
    "QA Automation Engineer", "Information Management Officer", "Junior Data Analyst",
])
def test_real_roles_kept(title):
    assert F().role_ok(J(title))


def test_vague_titles_need_tech_context():
    f = F()
    pharma = J("Product Specialist", "Promote our oncology products to doctors and pharmacies in Beirut.")
    assert f.role_ok(pharma) and pharma.needs_context
    assert not f.context_ok(pharma)

    crm = J("Product Specialist", "Own our Salesforce CRM implementation, write user stories and test releases.")
    assert f.role_ok(crm) and f.context_ok(crm)

    marketing = J("CRM Executive", "Plan email campaigns and loyalty offers for our retail customers.")
    assert f.role_ok(marketing) and not f.context_ok(marketing)

    unknown = J("Product Specialist")                   # no description yet: can't tell, keep it
    assert f.role_ok(unknown) and f.context_ok(unknown)

    clear = J("Business Analyst", "Bank operations.")    # clear title: no context needed
    assert f.role_ok(clear) and not clear.needs_context and f.context_ok(clear)


def test_arabic_only_telegram_posts_dropped():
    f = F()
    arabic = Job(title="مطلوب موظف", company="", url="https://t.me/x/1", text_only=True,
                 description="مطلوب مطور برمجيات للعمل في بيروت developer براتب جيد والتقديم عبر الواتساب " * 3)
    assert latin_ratio(arabic.description) < 0.3
    assert not f.role_ok(arabic)

    english = Job(title="WE ARE HIRING! ✨", company="", url="https://t.me/x/2", text_only=True,
                  description="✨ WE ARE HIRING! ✨\nJunior PHP Developer – Hamra\nLaravel, MySQL. Send your CV.")
    assert f.role_ok(english)
    assert english.title == "Junior PHP Developer – Hamra"     # the line naming the role becomes the title


def test_role_must_be_in_first_lines_of_a_post():
    post = Job(title="Restaurant hiring", company="", url="https://t.me/x/3", text_only=True,
               description="Restaurant in Achrafieh hiring waiters\nShifts 8h\nGood salary\nCall us\n" + "x " * 50
               + "\nwe use a mobile app developer for our website")
    assert not F().role_ok(post)


def test_relevance_score_ranks_niches_first():
    f = F()
    f.stars = True                                     # stars are off by default; the score itself still works
    jobs = [J("Software Engineer", "Node.js APIs"), J("Junior Odoo Developer", "Odoo modules"),
            J("Salesforce Administrator", "Salesforce flows"), J("Data Analyst", "SQL dashboards"),
            J("Business Analyst", "Requirements gathering. 3+ years of experience.")]
    for j in jobs:
        f.score(j)
    ranked = [j.title for j in sorted(jobs, key=lambda j: j.score, reverse=True)]
    assert ranked[0] == "Junior Odoo Developer"
    assert ranked[-1] == "Software Engineer"
    assert {j.title: j.niche for j in jobs}["Salesforce Administrator"] == "Salesforce"
    assert {j.title: j.niche for j in jobs}["Software Engineer"] == ""
    # a niche mentioned only in the description counts a little, without a star
    se_erp = J("Software Engineer", "You will customise our Odoo ERP")
    f.score(se_erp)
    assert 0 < se_erp.score < 10 and not se_erp.niche


def test_muted_words():
    f = F()
    f.set_muted(["php", "Toters"])
    assert not f.role_ok(J("Junior PHP Developer"))
    assert not f.role_ok(J("Backend Developer", company="Toters"))
    assert f.role_ok(J("Backend Developer", company="Murex"))
    f.set_muted([])
    assert f.role_ok(J("Junior PHP Developer"))



def test_no_stars_by_default():
    f = F()
    j = J("Junior Odoo Developer", "Odoo modules")
    f.score(j)
    assert j.score > 0 and j.niche == ""


def test_jobs_grouped_by_domain_company_first_then_newest():
    f = F()
    jobs = [J("React Developer", posted="2026-11-20"), J("Business Analyst", posted="2026-11-01"),
            J("Node.js Developer", posted="2026-11-25"), J("Data Analyst", posted="2026-11-10"),
            J("Junior Developer", posted="2026-11-02"), J("Sales Person Unknown", posted="2026-11-03")]
    jobs[4].from_company_site = True
    for j in jobs:
        f.categorize(j)
    assert [j.domain for j in jobs][:4] == ["Software", "BA / Analyst", "Software", "Data / BI"]
    assert jobs[5].domain == "Other"
    ordered = [j.title for j in f.order(jobs)]
    assert ordered == ["Business Analyst", "Data Analyst",
                       "Junior Developer",                       # company site first within Software
                       "Node.js Developer", "React Developer",   # then newest first
                       "Sales Person Unknown"]
