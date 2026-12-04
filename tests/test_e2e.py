"""End-to-end: fake internet (httpx.MockTransport) + fake Telegram, three consecutive runs."""
import argparse
import asyncio
import datetime as dt
import json
import shutil
from pathlib import Path

import httpx
import pytest
import yaml

import jobbot.main as M
from jobbot import net, telegram

TODAY = dt.date.today().isoformat()


class World:
    def __init__(self):
        self.lever = [self._lever("1", "Junior Backend Developer"), self._lever("2", "Senior Staff Engineer")]
        self.linkedin_cards = [("4100000001", "Business Analyst", "Murex"), ("4100000002", "Chef de Cuisine", "Hotel")]
        self.requests: list[str] = []
        self.updates: list[dict] = []        # Telegram messages the user sent to the bot since the last run
        self.next_update_id = 100
        self.next_message_id = 500

    def command(self, text, chat_id=1):
        self.next_update_id += 1
        self.updates.append({"update_id": self.next_update_id, "message": {"chat": {"id": chat_id}, "text": text}})

    @staticmethod
    def _lever(i, title, loc="Beirut, Lebanon"):
        return {"id": i, "text": title, "hostedUrl": f"https://jobs.lever.co/toters/{i}",
                "categories": {"location": loc}, "descriptionPlain": f"{title}. 1-2 years of experience with Node.js. " * 5}

    def card(self, jid, title, comp):
        return (f'<div class="base-card" data-entity-urn="urn:li:jobPosting:{jid}"><a class="base-card__full-link" '
                f'href="https://lb.linkedin.com/jobs/view/x-{jid}"></a><h3 class="base-search-card__title">{title}</h3>'
                f'<h4 class="base-search-card__subtitle">{comp}</h4><span class="job-search-card__location">Beirut, Lebanon'
                f'</span><time datetime="{TODAY}"></time></div>')

    def handler(self, req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        self.requests.append(u)
        if u.startswith("https://api.lever.co/v0/postings/toters"):
            return httpx.Response(200, json=self.lever)
        if u.startswith("https://murex.com"):
            return httpx.Response(200, text='<a href="https://careers.murex.com/jobs">Careers</a>')
        if u.startswith("https://careers.murex.com/jobs"):
            return httpx.Response(200, text='<iframe src="https://boards.greenhouse.io/embed/job_board?for=murex"></iframe>')
        if u.startswith("https://boards-api.greenhouse.io/v1/boards/murex/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": 9, "title": "Business Analyst",
                "absolute_url": "https://careers.murex.com/job/9", "location": {"name": "Beirut"},
                "content": "&lt;p&gt;Gather requirements. 2+ years of experience.&lt;/p&gt;", "first_published": TODAY}]})
        if "seeMoreJobPostings" in u:
            if "start=0" in u and "keywords=business" in u:
                return httpx.Response(200, text="".join(self.card(*c) for c in self.linkedin_cards))
            return httpx.Response(200, text="")
        if "jobs-guest/jobs/api/jobPosting/" in u:
            return httpx.Response(200, text='<div class="show-more-less-html__markup">Requirements gathering. 2 years of experience.</div>')
        if u.startswith("https://remotive.com"):
            return httpx.Response(200, json={"jobs": [
                {"title": "Data Analyst", "company_name": "RemoteCo", "url": "https://remotive.com/1",
                 "candidate_required_location": "Worldwide", "description": "SQL and dashboards", "publication_date": TODAY},
                {"title": "Data Analyst", "company_name": "USCo", "url": "https://remotive.com/2",
                 "candidate_required_location": "USA Only", "description": "SQL", "publication_date": TODAY}]})
        return httpx.Response(404, text="nope")


@pytest.fixture
def env(tmp_path, monkeypatch):
    shutil.copy(M.ROOT / "config.yaml", tmp_path / "config.yaml")
    cfg = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    cfg["sources"]["linkedin"]["searches"] = [{"keywords": "business analyst", "location": "Lebanon", "pages": 1}]
    cfg["sources"]["remote_boards"] = ["remotive"]
    cfg["filters"]["local_only"] = False      # this scenario also checks remote jobs (see test_local_only_run)
    cfg["sources"]["telegram_channels"] = []
    cfg["sources"]["html_boards"] = []
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (tmp_path / "companies.yaml").write_text(yaml.safe_dump({"lebanon": [
        {"name": "Toters", "ats": "lever:toters"}, {"name": "Murex", "website": "murex.com"}]}))
    monkeypatch.setattr(M, "ROOT", tmp_path)

    world = World()
    orig_init = net.Fetcher.__init__

    def init(self, *a, **k):
        orig_init(self, *a, **k)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(world.handler), follow_redirects=True)

    monkeypatch.setattr(net.Fetcher, "__init__", init)
    monkeypatch.setattr(asyncio, "sleep", _nosleep)
    monkeypatch.setattr(M.health_mod, "is_due", lambda *a, **k: False)   # no Monday report in these runs

    sent: list[tuple[str, dict]] = []

    async def fake_call(self, method, **kw):
        sent.append((method, kw.get("data", {})))
        if method == "getUpdates":
            ups = [u for u in world.updates if u["update_id"] >= int(kw["data"]["offset"])]
            world.updates = []
            return {"ok": True, "result": ups}
        if method == "sendMessage":
            world.next_message_id += 1
            return {"ok": True, "result": {"message_id": world.next_message_id}}
        return {"ok": True, "result": True}

    monkeypatch.setattr(telegram.Telegram, "_call", fake_call)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    return tmp_path, world, sent


_real_sleep = asyncio.sleep


async def _nosleep(*_a, **_k):
    await _real_sleep(0)


def run_bot():
    return asyncio.run(M.run(argparse.Namespace(force=True, dry_run=False)))


def messages(sent, method="sendMessage"):
    return [d for m, d in sent if m == method]


def test_three_runs(env):
    tmp, world, sent = env

    # ---- run 1: first ever run -> welcome message + attached list, no individual job spam
    run_bot()
    texts = [d["text"] for d in messages(sent)]
    assert any("Job bot is live" in t for t in texts)
    assert not messages(sent, "sendDocument")                     # no HTML attachment any more...
    lists = [t for t in texts if t.startswith("📋 <b>Current openings (first scan)</b>: 3 jobs")]
    assert len(lists) == 1                                        # ...the openings come as one readable message
    assert 'href="https://jobs.lever.co/toters/1"' in lists[0] and "Junior Backend Developer" in lists[0]
    assert not any("reply_markup" in d for d in messages(sent))
    cache = json.loads((tmp / "state" / "companies.json").read_text())
    assert cache["murex"]["ats"] == "greenhouse:murex"       # careers link -> embedded Greenhouse detected
    assert cache["toters"]["ats"] == "lever:toters"
    seen = json.loads((tmp / "state" / "seen.json").read_text())
    # Murex BA (greenhouse) and Murex BA (LinkedIn) are the same job -> stored once; senior + chef filtered
    titles = sorted(v["n"] for v in seen["jobs"].values() if not v.get("r"))
    assert titles == ["business analyst", "data analyst", "junior backend developer"], titles
    disc = json.loads((tmp / "state" / "discovered.json").read_text())
    assert "Hotel" not in disc                                # irrelevant job -> company not tracked

    # ---- run 2: Toters posts a new job; LinkedIn also shows it -> exactly ONE message, with the company link
    sent.clear()
    world.lever.append(world._lever("3", "Odoo Developer"))
    world.linkedin_cards.append(("4100000003", "Odoo Developer", "Toters"))
    run_bot()
    jobs = [d for d in messages(sent) if "reply_markup" in d]
    assert len(jobs) == 1, [d["text"][:60] for d in jobs]
    assert "Odoo Developer" in jobs[0]["text"] and "jobs.lever.co/toters/3" in jobs[0]["reply_markup"]
    assert "Odoo / ERP" in jobs[0]["text"]
    assert jobs[0]["text"].startswith("<b>Odoo Developer</b>")          # no stars by default...
    assert not messages(sent, "pinChatMessage")                         # ...and no pins
    assert any(d["text"].startswith("📊 <b>1 new job</b>: 1 Odoo / ERP") for d in messages(sent))

    # ---- run 3: nothing new -> nothing sent
    sent.clear()
    run_bot()
    assert not [d for d in messages(sent) if "reply_markup" in d]
    assert not messages(sent, "sendDocument")


def test_pause_resume_mute_and_health_commands(env):
    tmp, world, sent = env
    run_bot()                                                    # bootstrap run

    # ---- /pause from me, /mute from a stranger (ignored); a new job appears -> nothing sent
    sent.clear()
    world.command("/pause")
    world.command("/mute odoo", chat_id=999)
    world.lever.append(world._lever("3", "Odoo Developer"))
    run_bot()
    assert not [d for d in messages(sent) if "reply_markup" in d]
    replies = [d["text"] for d in messages(sent)]
    assert any("Paused" in t for t in replies) and not any("Muted" in t for t in replies)
    control = json.loads((tmp / "state" / "control.json").read_text(encoding="utf-8"))
    assert control["paused"] is True and control["muted"] == []
    assert [j["title"] for j in control["paused_jobs"]] == ["Odoo Developer"]

    # ---- /resume + /mute qa: the paused job arrives as one list; a new QA job is muted; a new BA job is sent
    sent.clear()
    world.command("/resume")
    world.command("/mute qa, Tester")
    world.lever.append(world._lever("4", "QA Engineer"))
    world.lever.append(world._lever("5", "Junior Business Analyst"))
    run_bot()
    lists = [d["text"] for d in messages(sent) if d["text"].startswith("📋")]
    assert len(lists) == 1 and "while you had paused" in lists[0] and "Odoo Developer" in lists[0]
    jobs = [d["text"] for d in messages(sent) if "reply_markup" in d]
    assert len(jobs) == 1 and "Junior Business Analyst" in jobs[0]
    control = json.loads((tmp / "state" / "control.json").read_text(encoding="utf-8"))
    assert control["paused"] is False and control["muted"] == ["qa", "tester"] and control["paused_jobs"] == []

    # ---- /health -> report message + attached HTML on this run; offset means old commands aren't re-applied
    sent.clear()
    world.command("/health")
    run_bot()
    texts = [d["text"] for d in messages(sent)]
    assert any("Weekly health check" in t for t in texts)
    assert any("health" in d["caption"].lower() for d in messages(sent, "sendDocument"))
    assert not any("Resumed" in t for t in texts)


def test_openings_command_lists_every_open_job(env):
    tmp, world, sent = env
    run_bot()                                                     # bootstrap: 3 jobs seen
    sent.clear()
    world.command("/openings")
    world.lever.append(world._lever("3", "Odoo Developer"))
    run_bot()
    texts = [d["text"] for d in messages(sent)]
    new = [d for d in messages(sent) if "reply_markup" in d]
    assert len(new) == 1 and "Odoo Developer" in new[0]["text"]    # the new job still comes as its own message
    lists = [t for t in texts if t.startswith("📋 <b>All current openings</b>")]
    assert len(lists) == 1
    for title in ("Odoo Developer", "Junior Backend Developer", "Business Analyst", "Data Analyst"):
        assert title in lists[0], title                          # already-sent jobs that are still open are listed
    # grouped by domain, in the order of filters.categories: BA, ..., Odoo / ERP, ..., Data / BI, ..., Software
    body = lists[0]
    assert "💼 <b>BA / Analyst</b>" in body and "💼 <b>Software</b>" in body
    assert body.index("Business Analyst") < body.index("Odoo Developer") < body.index("Data Analyst") \
        < body.index("Junior Backend Developer")
    control = json.loads((tmp / "state" / "control.json").read_text(encoding="utf-8"))
    assert control["openings_requested"] is False
    sent.clear()
    run_bot()                                                     # one-off: not repeated on the next run
    assert not [d for d in messages(sent) if d["text"].startswith("📋")]


def test_local_only_run(env):
    """filters.local_only: true (the default config): the remote board's "Worldwide" job is not sent."""
    tmp, world, sent = env
    cfg = yaml.safe_load((tmp / "config.yaml").read_text(encoding="utf-8"))
    cfg["filters"]["local_only"] = True
    (tmp / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    run_bot()
    texts = " | ".join(d["text"] for d in messages(sent))
    assert "Current openings (first scan)</b>: 2 jobs" in texts
    assert "remotive.com" not in texts and "Junior Backend Developer" in texts and "Business Analyst" in texts
