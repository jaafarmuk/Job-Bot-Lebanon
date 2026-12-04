"""Tests for the real-site fixes: LinkedIn geo/paging, bot-protection detection, dead hosts, HTML boards,
Himalayas, RSS, discovery scheduling. All network access goes through httpx.MockTransport."""
import asyncio
import time

import httpx
import pytest

from jobbot import discovery
from jobbot.filters import Filters
from jobbot.main import ROOT, load_config, record_health
from jobbot.models import Company, Job
from jobbot.net import CURRENT_SOURCE, Fetcher, is_challenge
from jobbot.sources import boards
from jobbot.sources.generic import link_key, parse_listing

CFG = load_config(ROOT / "config.yaml")
F = Filters.from_config({**CFG["filters"], "local_only": False})   # remote-job rules (local_only: false)


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    real = asyncio.sleep

    async def nosleep(*_a, **_k):
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", nosleep)


def fetcher(handler) -> Fetcher:
    f = Fetcher(concurrency=8, per_host=4, timeout=5)
    f.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return f


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- LinkedIn


def card(i):
    return (f'<div class="base-card" data-entity-urn="urn:li:jobPosting:{i}"><a class="base-card__full-link" '
            f'href="https://lb.linkedin.com/jobs/view/x-{i}"></a><h3 class="base-search-card__title">Dev {i}</h3>'
            f'<h4 class="base-search-card__subtitle">Co</h4><span class="job-search-card__location">Beirut, Lebanon</span></div>')


def test_linkedin_uses_geo_id_not_ambiguous_location():
    url = boards.linkedin_search_url({"keywords": "business analyst"}, {"geo_id": 101834488}, 0)
    assert "geoId=101834488" in url and "location=" not in url
    # without a geo id it falls back to the location text
    assert "location=Lebanon" in boards.linkedin_search_url({"keywords": "x"}, {}, 0)


def test_linkedin_pages_by_cards_returned():
    starts = []

    def handler(req):
        start = int(req.url.params["start"])
        starts.append(start)
        n = 10 if start < 20 else 3
        return httpx.Response(200, text="".join(card(4_100_000_000 + start + k) for k in range(n)))

    async def go():
        f = fetcher(handler)
        jobs = await boards.linkedin(f, {"geo_id": 1, "searches": [{"keywords": "dev", "pages": 5}]})
        await f.close()
        return jobs

    jobs = run(go())
    assert starts == [0, 10, 20]                  # moves 10 at a time; the short 3rd page is the last
    assert len(jobs) == 23


def test_lebanon_pennsylvania_is_not_lebanon():
    assert not F.location_ok(Job("Dev", "Co", "u", location="Lebanon, PA"), "lebanon")
    assert not F.location_ok(Job("Dev", "Co", "u", location="Lebanon, Pennsylvania, United States"), "lebanon")
    assert F.location_ok(Job("Dev", "Co", "u", location="Zouk Mosbeh, Keserwan-Jbeil Governorate, Lebanon"), "lebanon")
    assert F.location_ok(Job("Dev", "Co", "u", location="Beirut, Lebanon"), "lebanon")


# ---------------------------------------------------------------- bot protection / dead hosts


def resp(status, headers=None, text=""):
    return httpx.Response(status, headers=headers or {}, text=text)


def test_is_challenge():
    assert is_challenge(resp(403, {"cf-mitigated": "challenge", "server": "cloudflare"}))
    assert is_challenge(resp(202, {"x-amzn-waf-action": "challenge"}))
    assert is_challenge(resp(202))                                           # empty 202 = JS challenge
    assert is_challenge(resp(403, {"server": "cloudflare"}, "<title>Just a moment...</title>"))
    assert not is_challenge(resp(404, {"server": "cloudflare"}, "<html>not found</html>"))
    assert not is_challenge(resp(200, {"server": "cloudflare"}, "<html>jobs</html>"))
    assert not is_challenge(resp(403, {"server": "nginx"}, "forbidden"))


def test_blocked_board_reported_as_blocked():
    calls = []

    def handler(req):
        calls.append(str(req.url))
        return resp(403, {"server": "cloudflare"}, "<title>Just a moment...</title>")

    async def go():
        f = fetcher(handler)
        token = CURRENT_SOURCE.set("board:bayt")
        try:
            jobs = await boards.html_board(f, {"name": "bayt", "urls": ["https://bayt.test/a", "https://bayt.test/b"]})
        finally:
            CURRENT_SOURCE.reset(token)
        await f.close()
        return f, jobs

    f, jobs = run(go())
    assert jobs is None                              # board could not be read at all -> failure, not "0 jobs"
    assert len(calls) == 1                           # second URL on the blocked host is not even requested
    health: dict = {}
    record_health(health, "board:bayt", jobs, f, "", 1.0)
    assert health["board:bayt"]["status"] == "blocked" and health["board:bayt"]["ok"] is False
    assert "bot protection" in health["board:bayt"]["error"]


def test_dead_host_is_skipped_after_repeated_timeouts():
    calls = []

    def handler(req):
        calls.append(str(req.url))
        raise httpx.ConnectTimeout("timed out", request=req)

    async def go():
        f = fetcher(handler)
        for i in range(4):
            assert await f.get_text(f"https://dead.test/{i}", retries=1) is None
        await f.close()
        return f

    f = run(go())
    assert len(calls) == 4                           # 2 requests x 2 attempts, then the host is skipped
    assert f.dead_hosts() == ["dead.test"]
    assert "skipped" in f.errors["https://dead.test/3"]


def test_health_statuses():
    f = Fetcher()
    h: dict = {}
    record_health(h, "a", [Job("x", "c", "u")], f, "", 1)
    record_health(h, "b", [], f, "", 1)
    record_health(h, "c", None, f, "timed out", 1)
    record_health(h, "b", [], f, "", 1)
    assert (h["a"]["status"], h["b"]["status"], h["c"]["status"]) == ("ok", "empty", "failed")
    assert h["b"]["zero_runs"] == 2 and h["a"]["zero_runs"] == 0 and h["c"]["error"] == "timed out"
    asyncio.run(f.close())


# ---------------------------------------------------------------- HTML boards


def test_link_key_keeps_real_query_params():
    assert link_key("https://x/jobdetails.aspx?id=1&utm_source=a") == "https://x/jobdetails.aspx?id=1"
    assert link_key("https://x/jobdetails.aspx?id=1") != link_key("https://x/jobdetails.aspx?id=2")
    assert link_key("https://x/job/5?trk=abc#top") == "https://x/job/5"


def test_hirelebanese_style_links_are_all_kept():
    page = """<table><tr><td><a href="../jobdetails.aspx?id=282497">Web developer</a></td></tr>
      <tr><td><a href="../jobdetails.aspx?id=289138">Fullstack Software Developer</a></td></tr>
      <tr><td><a href="../jobdetails.aspx?id=288866">Odoo Developer</a></td></tr></table>"""
    jobs = parse_listing(page, "https://www.hirelebanese.com/searchresults.aspx?keywords=developer", "", "hirelebanese",
                         "(jobdetails|job_details|viewjob)")
    assert [j.title for j in jobs] == ["Web developer", "Fullstack Software Developer", "Odoo Developer"]
    assert jobs[0].url == "https://www.hirelebanese.com/jobdetails.aspx?id=282497"


# ---------------------------------------------------------------- remote boards


def test_himalayas_country_search():
    seen_urls = []

    def handler(req):
        seen_urls.append(str(req.url))
        jobs = [
            {"title": "Junior Business Analyst", "companyName": "A", "applicationLink": "https://h/1",
             "locationRestrictions": [], "seniority": ["Entry-level"], "pubDate": 1795387187, "description": "<p>x</p>"},
            {"title": "Business Analyst", "companyName": "B", "applicationLink": "https://h/2",
             "locationRestrictions": [f"C{i}" for i in range(40)] + ["Lebanon"], "seniority": ["Mid-level"],
             "pubDate": 1795387187},
            {"title": "Principal BA", "companyName": "C", "applicationLink": "https://h/3",
             "locationRestrictions": [], "seniority": ["Senior"], "pubDate": 1795387187},
        ]
        return httpx.Response(200, json={"jobs": jobs, "totalCount": 3})

    async def go():
        f = fetcher(handler)
        out = await boards.himalayas(f, {"queries": ["business analyst"], "pages": 2})
        await f.close()
        return out

    jobs = run(go())
    assert "country=LB" in seen_urls[0] and "q=business+analyst" in seen_urls[0]
    assert len(seen_urls) == 1                        # fewer than 20 results -> no second page
    assert [j.title for j in jobs] == ["Junior Business Analyst", "Business Analyst"]   # senior-only dropped
    assert jobs[0].posted == "2026-11-22" and jobs[0].location == "Worldwide"
    assert "open to Lebanon" in jobs[1].location
    assert all(F.location_ok(j, "remote") for j in jobs)


def test_remote_board_failure_is_reported():
    async def go():
        f = fetcher(lambda req: httpx.Response(500))
        out = [await boards.remotive(f), await boards.himalayas(f, {"queries": ["x"]}), await boards.weworkremotely(f)]
        await f.close()
        return out

    assert run(go()) == [None, None, None]


RSS = """<?xml version="1.0"?><rss><channel>
<item><title>GIS and Information Management Officer</title><link>https://reliefweb.int/job/1/gis</link>
<pubDate>Wed, 11 Nov 2026 04:51:31 +0000</pubDate><source>ReliefWeb - Lebanon Jobs</source>
<description>&lt;div class="tag country"&gt;Country: Lebanon&lt;/div&gt;&lt;div class="tag source"&gt;Organization: UNHCR&lt;/div&gt;&lt;p&gt;Manage GIS data. 2 years of experience.&lt;/p&gt;</description></item>
</channel></rss>"""


def test_reliefweb_rss():
    jobs = boards.parse_rss(RSS, "reliefweb")
    j = jobs[0]
    assert (j.title, j.company, j.location, j.posted) == ("GIS and Information Management Officer", "UNHCR",
                                                          "Lebanon", "2026-11-11")
    assert "Manage GIS data" in j.description and F.role_ok(j) and F.location_ok(j, "lebanon")


# ---------------------------------------------------------------- discovery


def test_discovery_concurrency_avoids_queue_timeouts(monkeypatch):
    """Many companies, each taking a moment: with bounded concurrency none of them time out while queued."""
    async def slow_resolve(f, c, flt):
        await asyncio.sleep(0)
        time.sleep(0.01)
        return {"ats": f"lever:{c.name}", "how": "config"}

    monkeypatch.setattr(discovery, "resolve", slow_resolve)
    cache: dict = {}
    comps = [Company(name=f"co{i}") for i in range(30)]
    run(discovery.resolve_all(Fetcher(), comps, cache, F, budget=100, recheck_days=30, concurrency=4,
                              per_company_timeout=5))
    assert len(cache) == 30 and all(e["ats"].startswith("lever:") for e in cache.values())


def test_discovery_timeout_is_retried_not_cached_as_not_found(monkeypatch):
    async def hang(f, c, flt):
        raise asyncio.TimeoutError

    monkeypatch.setattr(discovery, "resolve", hang)
    cache = {"acme": {"ats": "lever:acme", "how": "config", "checked": 1, "name": "Acme"}}
    c = Company(name="Acme")
    for attempt in (1, 2):
        run(discovery.resolve_all(Fetcher(), [c], cache, F, budget=10, recheck_days=30))
        assert cache["acme"]["ats"] == "lever:acme"          # previous source kept
        assert cache["acme"]["how"] == "timed out" and cache["acme"]["checked"] == 0
        assert discovery.needs_resolve(c, cache["acme"], time.time(), 30)
    run(discovery.resolve_all(Fetcher(), [c], cache, F, budget=10, recheck_days=30))
    assert cache["acme"]["how"].startswith("gave up")        # third timeout in a row: back off for a while
    assert not discovery.needs_resolve(c, cache["acme"], time.time(), 30)


def test_old_timed_out_entries_are_retried():
    """State written by the previous version cached timeouts as 'not found' for 14 days; those are redone now."""
    e = {"ats": "", "how": "timed out", "checked": int(time.time()), "name": "X"}
    assert discovery.needs_resolve(Company(name="X"), e, time.time(), 30)


def test_dead_ats_link_on_careers_page_is_ignored():
    def handler(req):
        u = str(req.url)
        if u.startswith("https://kitopi.test"):
            return httpx.Response(200, text='<a href="https://jobs.lever.co/kitopi">Careers</a>')
        return httpx.Response(404)

    async def go():
        f = fetcher(handler)
        res = await discovery.resolve(f, Company(name="Kitopi", website="https://kitopi.test"), F)
        await f.close()
        return res

    res = run(go())
    assert res["ats"] != "lever:kitopi"


# ---------------------------------------------------------------- companies.yaml


def test_companies_yaml_is_consistent():
    import yaml
    from jobbot.main import load_companies
    from jobbot.sources.ats import ADAPTERS
    from jobbot.text import norm_company

    raw = yaml.safe_load((ROOT / "companies.yaml").read_text(encoding="utf-8"))
    names = [norm_company(it["name"]) for items in raw.values() for it in items]
    dupes = {n for n in names if names.count(n) > 1}
    assert not dupes, dupes
    for c in load_companies(ROOT / "companies.yaml"):
        if c.ats:
            platform = c.ats.split(":", 1)[0]
            assert platform in ADAPTERS or platform == "page", c.ats
        assert not c.website.startswith("http") or "://" in c.website


def test_bare_domain_falls_back_to_www():
    def handler(req):
        if req.url.host == "acme.test":
            raise httpx.ConnectError("Name or service not known", request=req)
        if req.url.host == "www.acme.test" and req.url.path == "/":
            return httpx.Response(200, text='<a href="https://jobs.lever.co/acme">Careers</a>')
        if str(req.url).startswith("https://api.lever.co/v0/postings/acme"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async def go():
        f = fetcher(handler)
        res = await discovery.resolve(f, Company(name="Acme", website="acme.test"), F)
        await f.close()
        return res

    assert run(go())["ats"] == "lever:acme"


def test_workday_tenants_share_one_rate_limit():
    from jobbot.net import _host_group
    assert _host_group("murex.wd3.myworkdayjobs.com") == _host_group("pwc.wd3.myworkdayjobs.com")
    assert _host_group("api.lever.co") == "api.lever.co"


def test_explicit_ats_is_recorded_even_when_out_of_time(monkeypatch):
    async def never(f, c, flt):
        raise AssertionError("explicit ats must not be looked up")

    monkeypatch.setattr(discovery, "resolve", never)
    cache: dict = {}
    comps = [Company(name="GitLab", ats="greenhouse:gitlab"), Company(name="Tamara", ats="greenhouse:tamara")]
    run(discovery.resolve_all(Fetcher(), comps, cache, F, budget=0, recheck_days=30, max_seconds=0))
    assert cache["gitlab"]["ats"] == "greenhouse:gitlab" and cache["tamara"]["how"] == "config"


# ---------------------------------------------------------------- company careers pages first


def site(routes: dict):
    """MockTransport handler from {url-prefix: (status, text)}; everything else 404s / doesn't resolve."""
    def handler(req):
        u = str(req.url)
        for prefix, (status, body) in routes.items():
            if u.startswith(prefix):
                return httpx.Response(status, text=body) if isinstance(body, str) else httpx.Response(status, json=body)
        if req.url.host.endswith(".invalid") or "guess" in req.url.host:
            raise httpx.ConnectError("Name or service not known", request=req)
        return httpx.Response(404, text="<title>Page not found</title>")
    return handler


def resolve_with(routes, company):
    async def go():
        f = fetcher(site(routes))
        res = await discovery.resolve(f, company, F)
        await f.close()
        return res
    return run(go())


def test_careers_page_without_openings_is_still_watched():
    res = resolve_with({
        "https://acme.test/careers": (200, "<title>Careers | Acme</title><p>No open positions right now. Follow us!</p>"),
        "https://acme.test": (200, '<a href="/careers">Join our team</a>'),
    }, Company(name="Acme Lebanon Systems", website="acme.test"))
    assert res["ats"] == "page:https://acme.test/careers" and "no openings" in res["how"]


def test_careers_page_found_through_sitemap():
    res = resolve_with({
        "https://acme.test/sitemap.xml": (200, "<urlset><url><loc>https://acme.test/about</loc></url>"
                                               "<url><loc>https://acme.test/about/join-our-team</loc></url>"
                                               "<url><loc>https://acme.test/blog/careers-advice</loc></url></urlset>"),
        "https://acme.test/about/join-our-team": (200, '<title>Join our team</title><ul><li>'
                                                       '<a href="/jobs/odoo-developer-3">Odoo Developer</a></li></ul>'),
        "https://acme.test": (200, "<p>We build ERP systems.</p>"),
    }, Company(name="Acme Lebanon Systems", website="acme.test"))
    assert res["ats"] == "page:https://acme.test/about/join-our-team" and "1 job links" in res["how"]


def test_soft_404_common_path_is_not_a_careers_page():
    res = resolve_with({"https://acme.test/careers": (200, "<title>404 - Page not found</title>"),
                        "https://acme.test": (200, "<p>Home</p>")},
                       Company(name="Zzqx Unlikely Name Co", website="acme.test"))
    assert res["ats"] == ""


def test_website_guess_requires_name_and_lebanon():
    lebanese = {"https://netwaysguess.com.lb": (200, "<title>Netways Guess</title><p>Odoo partner in Beirut</p>")}
    assert run(_guess(lebanese, "Netways Guess")) == "https://netwaysguess.com.lb"
    foreign = {"https://netwaysguess.com": (200, "<title>Netways Guess Inc.</title><p>Ohio's favourite ISP</p>")}
    assert run(_guess(foreign, "Netways Guess")) is None


async def _guess(routes, name):
    def handler(req):
        u = str(req.url).rstrip("/")
        if u in routes:
            status, body = routes[u]
            return httpx.Response(status, text=body)
        raise httpx.ConnectError("Name or service not known", request=req)
    f = fetcher(handler)
    try:
        return await discovery.guess_website(f, name)
    finally:
        await f.close()


def test_manatal_and_zoho_adapters():
    from jobbot.sources.ats import ADAPTERS, detect_ats
    assert detect_ats('<a href="https://itgholding.careers-page.com/">') == "manatal:itgholding"
    assert detect_ats('<a href="https://acme.zohorecruit.com/jobs/Careers">') == "zoho:acme.zohorecruit.com/jobs/Careers"
    assert detect_ats('<a href="https://apply.workable.com/j/04DCE35BA9">') is None      # no account slug in /j/ links

    zoho_page = ('<input type="hidden" value="[{&#34;api_name&#34;:&#34;City&#34;}]" id="meta">'
                 '<input type="hidden" value="[{&#34;Job_Opening_Name&#34;:&#34;DevOps Engineer&#34;,'
                 '&#34;Posting_Title&#34;:&#34;DevOps Engineer&#34;,&#34;City&#34;:&#34;Beirut&#34;,'
                 '&#34;Country&#34;:&#34;Lebanon&#34;,&#34;id&#34;:&#34;6531&#34;,&#34;Publish&#34;:true}]" id="jobs">'
                 "zohorecruit")
    routes = {
        "https://api.manatal.com/open/v3/career-page/itg/jobs/": (200, {"next": None, "results": [
            {"hash": "3W757W4V", "position_name": "Junior Product Consultant", "location_display": "Beirut, Lebanon",
             "description": "<p>T24 core banking</p>"}]}),
        "https://acme.zohorecruit.com/jobs/Careers": (200, zoho_page),
    }

    async def go():
        f = fetcher(site(routes))
        m = await ADAPTERS["manatal"](f, "itg", "ITG")
        z = await ADAPTERS["zoho"](f, "acme.zohorecruit.com/jobs/Careers", "Acme")
        await f.close()
        return m, z

    m, z = run(go())
    assert (m[0].title, m[0].url) == ("Junior Product Consultant", "https://www.careers-page.com/itg/job/3W757W4V")
    assert "T24" in m[0].description
    assert (z[0].title, z[0].location) == ("DevOps Engineer", "Beirut, Lebanon")
    assert z[0].url == "https://acme.zohorecruit.com/jobs/Careers/6531/DevOps-Engineer?source=CareerSite"


def test_source_priority_company_first_linkedin_last():
    from jobbot.main import source_priority
    p = source_priority(CFG)
    assert p["company"] == 0 and p["linkedin"] == max(p.values())
    assert source_priority({"sending": {"source_priority": ["linkedin"]}})["linkedin"] == 0   # overridable
    assert set(source_priority({})) == {"company", "board", "remote", "telegram", "linkedin"}


def test_company_site_label():
    from jobbot.telegram import format_job
    j = Job("Odoo Developer", "Acme", "https://acme/jobs/1", source="careers-page")
    j.from_company_site = True
    assert "via 🏢 company careers page" in format_job(j)


def test_homepage_and_menu_links_are_not_a_job_list():
    from jobbot.sources.generic import parse_listing
    page = ('<ul><li><a href="/careers/explore-ai">Explore AI & Careers</a></li>'
            '<li><a href="/careers/life">Life at Acme</a></li>'
            '<li><a href="/careers/jobs/seeking-dev-12">Seeking a Developer</a></li></ul>')
    assert [j.title for j in parse_listing(page, "https://acme.test/careers", "Acme", "x")] == ["Seeking a Developer"]
    # a homepage with a couple of job-looking links (news, products) is not accepted as the careers page
    res = resolve_with({"https://acme.test": (200, '<a href="/jobs/news-1">Big news</a><a href="/opening/x">Our new office</a>')},
                       Company(name="Zzqx Unlikely Name Co", website="acme.test"))
    assert not res["ats"].startswith("page:https://acme.test/")



# ---------------------------------------------------------------- source fixes (Workable pacing, walls, stale cache)


def test_more_bot_walls_are_detected():
    assert is_challenge(httpx.Response(999, text=""))                                   # LinkedIn
    f5 = '<html><script>window["bobcmn"] = "1011/TSPD/3000";</script></html>'
    assert is_challenge(httpx.Response(200, text=f5))                                  # F5 BIG-IP (Alfa, AUB)
    assert not is_challenge(httpx.Response(200, text="<html>" + "jobs " * 5000 + "TSPD bobcmn</html>"))


def test_social_pages_are_never_a_careers_page():
    from jobbot.discovery import find_career_links
    page = ('<a href="https://www.linkedin.com/company/dar-al-handasah/jobs/">Jobs</a>'
            '<a href="https://www.facebook.com/acme/careers">Careers</a><a href="/careers">Careers</a>')
    assert find_career_links(page, "https://dar.test") == ["https://dar.test/careers"]


def test_paced_hosts_send_one_request_at_a_time():
    from jobbot.net import PACED_HOSTS
    assert PACED_HOSTS["apply.workable.com"][0] == 1 and PACED_HOSTS["www.linkedin.com"][0] == 1
    active, peak = 0, 0

    async def go():
        nonlocal active, peak
        real = Fetcher._send

        async def slow_send(self, method, url, **kw):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return httpx.Response(200, json={"jobs": []}, request=httpx.Request(method, url))

        Fetcher._send = slow_send
        try:
            f = Fetcher(concurrency=20, per_host=8)
            await asyncio.gather(*(f.get_json(f"https://apply.workable.com/api/v1/widget/accounts/c{i}") for i in range(6)))
            await f.close()
        finally:
            Fetcher._send = real

    run(go())
    assert peak == 1


def test_stale_cached_sources_are_rechecked():
    now = time.time()
    fresh = {"checked": int(now), "fails": 0}
    nr = discovery.needs_resolve
    # explicit ats removed from companies.yaml (Deel)
    assert nr(Company(name="Deel", website="deel.com"), {**fresh, "ats": "bamboohr:deel", "how": "config"}, now, 30)
    # a LinkedIn page cached as the careers page (Dar)
    assert nr(Company(name="Dar", careers="https://dar.com/careers"),
              {**fresh, "ats": "page:https://www.linkedin.com/company/dar/jobs/", "how": "careers page (29 job links)"},
              now, 30)
    # careers URL removed from companies.yaml (AUB)
    assert nr(Company(name="AUB"), {**fresh, "ats": "page:https://aub.test/jobs.aspx", "how": "careers url (no jobs)"},
              now, 30)
    # unchanged entries stay cached
    assert not nr(Company(name="Acme", website="acme.test"),
                  {**fresh, "ats": "page:https://acme.test/careers", "how": "careers page (3 job links)"}, now, 30)
    assert not nr(Company(name="GitLab", ats="greenhouse:gitlab"), {**fresh, "ats": "greenhouse:gitlab", "how": "config"},
                  now, 30)



def test_tender_pages_are_not_careers_pages():
    res = resolve_with({"https://alfa.test/en/businessopportunity": (200, "<title>Business opportunity</title>"),
                        "https://alfa.test": (200, '<a href="/en/businessopportunity">Opportunities</a>')},
                       Company(name="Zzqx Alfa Test", website="alfa.test"))
    assert res["ats"] == ""



def test_login_pages_are_not_careers_pages():
    res = resolve_with({"https://careers.uni.test/Login": (200, "<title>Careers - Sign in</title>"),
                        "https://uni.test": (200, '<a href="https://careers.uni.test/Login">Careers</a>')},
                       Company(name="Zzqx Uni Test", website="uni.test"))
    assert res["ats"] == ""
