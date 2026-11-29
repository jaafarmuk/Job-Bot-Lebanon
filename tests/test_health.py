import datetime as dt
import time

from jobbot import health
from jobbot.main import TZ
from jobbot.telegram import summary_line
from jobbot.models import Job

NOW = int(time.time())

HEALTH = {
    "linkedin": {"ok": True, "jobs": 20, "status": "ok", "fails": 0, "zero_runs": 0, "last_jobs_at": NOW},
    "board:bayt": {"ok": False, "jobs": 0, "status": "blocked", "fails": 5, "zero_runs": 5,
                   "error": "blocked (bot protection, HTTP 403)"},
    "board:bdd": {"ok": True, "jobs": 0, "status": "empty", "fails": 0, "zero_runs": 20,
                  "last_jobs_at": NOW - 12 * 86400},
    "remote:remotive": {"ok": False, "jobs": 0, "status": "failed", "fails": 3, "zero_runs": 3, "error": "HTTP 500"},
    "company:Murex": {"ok": True, "jobs": 18, "fails": 0},          # entry written by the old version (no status)
    "_errors_sample": {"https://x": "HTTP 404"},
}
CACHE = {
    "murex": {"name": "Murex", "ats": "workday:https://murex.wd3.myworkdayjobs.com/MurexCareerPage1"},
    "anghami": {"name": "Anghami", "ats": "", "how": "not found"},
    "sgbl": {"name": "SGBL", "ats": "", "how": "gave up: timed out 3 runs in a row"},
}


def test_build_groups_sources():
    r = health.build(HEALTH, CACHE)
    assert [n for n, _ in r.working] == ["company:Murex", "linkedin"]
    assert [n for n, _ in r.blocked] == ["board:bayt"]
    assert [n for n, _ in r.empty] == ["board:bdd"]
    assert [n for n, _ in r.broken] == ["remote:remotive"]
    assert r.no_source == [("Anghami", "not found"), ("SGBL", "gave up: timed out 3 runs in a row")]
    assert (r.companies_with_source, r.companies_total) == (1, 3)
    s = r.summary()
    assert "1 failing" in s and "1 blocked" in s and "1/3 companies" in s and "remote:remotive" in s


def test_html_and_text_report():
    r = health.build({**HEALTH, "board:<x>": {"ok": False, "fails": 4, "error": "<script>"}}, CACHE)
    page = health.to_html(r).decode()
    assert "&lt;script&gt;" in page and "<script>" not in page
    assert "Anghami" in page and "12 days ago" in page
    txt = health.to_text(r)
    assert "FAILING (2)" in txt and "NO JOB SOURCE (2)" in txt


def test_weekly_once():
    monday = dt.datetime(2026, 11, 23, 9, 5, tzinfo=TZ)
    meta: dict = {}
    assert health.is_due(meta, monday, "2026-11-23-09")
    meta["health_week"] = monday.strftime("%G-W%V")
    assert not health.is_due(meta, monday.replace(hour=21), "2026-11-23-21")      # already sent this week
    assert not health.is_due({}, monday + dt.timedelta(days=1), "2026-11-24-09")  # Tuesday
    assert not health.is_due({}, monday, None)                                    # forced run outside a slot


def test_summary_line():
    jobs = [Job("a", "c", "u", tags=["BA / Analyst"], niche="BA"), Job("b", "c", "u", tags=["Odoo / ERP"], niche="Odoo"),
            Job("c", "c", "u", tags=["Odoo / ERP"], niche="Odoo"), Job("d", "c", "u", tags=["Software", "2+ yrs"])]
    assert summary_line(jobs) == "📊 <b>4 new jobs</b>: 2 Odoo · 1 BA · 1 Software"
    assert "No new" in summary_line([])


def test_control_commands(tmp_path):
    from jobbot.control import Control
    c = Control(tmp_path / "control.json")
    assert "Paused" in c.apply("/pause@MyJobBot")             # bot-name suffix used in groups
    assert c.paused
    assert "php, wordpress" in c.apply("/mute PHP, wordpress")
    assert "wordpress" in c.apply("/unmute php") and c.muted == ["wordpress"]
    c.apply("/unmute all")
    assert c.muted == []
    assert "paused" in c.apply("/status")
    assert "/pause" in c.apply("/help") and "Unknown" in c.apply("/foo")
    assert "Usage" in c.apply("/mute")
    c.keep_paused([Job("Odoo Dev", "Acme", "https://x/1", tags=["Odoo / ERP"])])
    c.save()
    c2 = Control(tmp_path / "control.json")               # persisted
    assert c2.paused and [j.title for j in c2.take_paused()] == ["Odoo Dev"] and c2.take_paused() == []



def test_job_list_messages():
    from jobbot.telegram import build_job_list, job_snippet
    desc = ("About us\nWe are a leading company.\nYou will build and customise Odoo modules for retail clients, "
            "write technical specs and support go-lives across the region.")
    jobs = [Job(f"Odoo Developer {i} <x>", "Acme & Co", f"https://acme.test/jobs/{i}?a=1&b=2",
                location="Beirut, Lebanon", description=desc, tags=["Odoo / ERP"], niche="Odoo" if i == 0 else "")
            for i in range(23)]
    msgs = build_job_list(jobs, "Current openings")
    assert len(msgs) == 3 and all(len(m) <= 4096 for m in msgs)                # 10 + 10 + 3 jobs
    assert msgs[0].startswith("📋 <b>Current openings</b>: 23 jobs (part 1/3)")
    assert msgs[1].startswith("📋 Current openings (part 2/3)")
    first = msgs[0].split("\n\n")[1]
    assert first.startswith('<b>1.</b> ⭐ <a href="https://acme.test/jobs/0?a=1&amp;b=2">Odoo Developer 0 &lt;x&gt;</a>')
    assert "🏢 Acme &amp; Co · 📍 Beirut, Lebanon" in first and "<i>You will build and customise Odoo" in first
    assert "About us" not in first and "leading company" not in first        # boilerplate skipped
    assert "<b>23.</b>" in msgs[2]
    assert job_snippet("") == "" and len(job_snippet("x" * 50 + "\n" + "y" * 400, 170)) <= 171


def test_job_list_grouped_by_domain():
    from jobbot.telegram import build_job_list
    jobs = [Job("Business Analyst", "A", "https://a/1"), Job("Junior BA", "B", "https://a/2"),
            Job("React Developer", "C", "https://a/3")]
    jobs[0].domain = jobs[1].domain = "BA / Analyst"
    jobs[2].domain = "Software"
    msg = build_job_list(jobs, "New")[0]
    assert msg.index("💼 <b>BA / Analyst</b> · 2") < msg.index("Business Analyst") < msg.index("Junior BA") \
        < msg.index("💼 <b>Software</b> · 1") < msg.index("React Developer")
    assert msg.count("💼") == 2
