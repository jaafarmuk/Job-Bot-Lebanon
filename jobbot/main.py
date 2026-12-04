"""Entry point.

    python -m jobbot run            # normal scheduled run (only acts at 9 AM / 9 PM Beirut unless --force)
    python -m jobbot run --force    # run now
    python -m jobbot run --dry-run  # print messages instead of sending them
    python -m jobbot test-telegram  # send a test message
    python -m jobbot report         # print which companies resolved to which job source
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import html
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import discovery
from . import health as health_mod
from .control import Control
from .filters import Filters
from .models import Company, Job
from .net import CURRENT_SOURCE, Fetcher
from .sources import ats as ats_mod
from .sources import boards
from .sources.generic import scrape_page
from .store import JsonState, SeenStore
from .telegram import Telegram, summary_line
from .text import norm_company

log = logging.getLogger("jobbot")
ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Beirut")

# Lower number = preferred when the same job appears in several places: the company's own careers page wins and
# LinkedIn is the last resort. Overridable with sending.source_priority in config.yaml.
DEFAULT_PRIORITY = ["company", "board", "remote", "telegram", "linkedin"]


def source_priority(cfg: dict) -> dict[str, int]:
    order = list(cfg.get("sending", {}).get("source_priority") or DEFAULT_PRIORITY)
    order += [k for k in DEFAULT_PRIORITY if k not in order]
    return {k: i for i, k in enumerate(order)}


@dataclass
class Batch:
    source_id: str          # used for "first time we see this source" seeding
    kind: str               # company | linkedin | board | remote | telegram
    scope: str              # lebanon | remote | any
    jobs: list[Job]


# ------------------------------------------------------------------ config


def load_config(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_companies(path: Path) -> list[Company]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: list[Company] = []
    seen: set[str] = set()
    for group, items in raw.items():
        default_tags = ["remote"] if group.startswith("remote") else ["lebanon"]
        for it in items or []:
            if isinstance(it, str):
                it = {"name": it}
            key = norm_company(it["name"])
            if key in seen:
                continue
            seen.add(key)
            out.append(Company(
                name=it["name"], website=it.get("website", ""), careers=it.get("careers", ""),
                ats=it.get("ats", ""), tags=it.get("tags", default_tags), link_regex=it.get("link_regex", ""),
            ))
    return out


# ------------------------------------------------------------------ schedule guard


def slot_now(cfg: dict, now: dt.datetime) -> str | None:
    """Return the slot id ("2026-11-23-09") if now is within a run window, else None.
    GitHub's scheduler is often hours late (or skips triggers), so the workflow triggers every hour and we
    accept a window of `grace_hours` after each target hour (crossing midnight: 21:00 + 10h = 07:00); the
    slot id prevents running twice. The latest slot that has started wins."""
    grace = dt.timedelta(hours=float(cfg["schedule"].get("grace_hours", 2)))
    best = None
    for days in (0, 1):
        day = now - dt.timedelta(days=days)
        for h in cfg["schedule"]["hours"]:
            start = day.replace(hour=int(h), minute=0, second=0, microsecond=0)
            if start <= now < start + grace and (best is None or start > best):
                best = start
    return best.strftime("%Y-%m-%d-%H") if best else None


def quiet_now(cfg: dict, now: dt.datetime) -> bool:
    """True during sending.quiet_hours ([23, 8] = 23:00 to 08:00 Beirut): messages arrive without a sound."""
    q = (cfg.get("sending") or {}).get("quiet_hours") or []
    if len(q) != 2:
        return False
    a, b = int(q[0]), int(q[1])
    return (a <= now.hour < b) if a <= b else (now.hour >= a or now.hour < b)


# ------------------------------------------------------------------ collection


async def collect_company(f: Fetcher, c: Company, entry: dict) -> list[Job] | None:
    ats = entry.get("ats", "")
    if not ats:
        return []
    platform, _, slug = ats.partition(":")
    if platform == "page":
        return await scrape_page(f, slug, c.name, link_regex=c.link_regex)
    adapter = ats_mod.ADAPTERS.get(platform)
    if not adapter:
        return []
    jobs = await adapter(f, slug, c.name)
    if jobs is not None:
        for j in jobs:
            if platform in ("workable", "smartrecruiters", "recruitee", "breezy") and norm_company(j.company) != norm_company(c.name):
                j.company = c.name if c.name else j.company
    return jobs


async def gather_all(f: Fetcher, cfg: dict, companies: list[Company], cache: dict, health: dict) -> list[Batch]:
    batches: list[Batch] = []

    async def guard(name: str, coro, kind: str, scope: str, source_id: str | None = None):
        t0 = time.time()
        crash = ""
        token = CURRENT_SOURCE.set(name)       # lets the fetcher attribute errors / blocks to this source
        try:
            jobs = await asyncio.wait_for(coro, timeout=cfg["network"].get("source_timeout", 300))
        except asyncio.TimeoutError:
            log.warning("source %s timed out", name)
            jobs, crash = None, "timed out"
        except Exception as ex:
            log.warning("source %s crashed: %s", name, ex)
            jobs, crash = None, f"crashed: {ex}"[:200]
        finally:
            CURRENT_SOURCE.reset(token)
        ok = jobs is not None
        record_health(health, name, jobs, f, crash, time.time() - t0)
        if ok:
            batches.append(Batch(source_id or name, kind, scope, jobs))
        return ok

    tasks = []
    for c in companies:
        key = norm_company(c.name) or c.name.lower()
        entry = cache.get(key) or {}
        if not entry.get("ats"):
            continue

        async def run_company(c=c, key=key, entry=entry):
            ok = await guard(f"company:{c.name}", collect_company(f, c, entry), "company", c.scope, f"company:{key}|{entry['ats']}")
            if not ok:
                cache[key]["fails"] = cache[key].get("fails", 0) + 1
        tasks.append(run_company())

    src = cfg["sources"]
    if src.get("linkedin", {}).get("enabled"):
        tasks.append(guard("linkedin", boards.linkedin(f, src["linkedin"]), "linkedin", "lebanon"))
    opts = src.get("remote_board_options") or {}
    for name in src.get("remote_boards", []):
        if name in boards.REMOTE_BOARDS:
            tasks.append(guard(f"remote:{name}", boards.REMOTE_BOARDS[name](f, opts.get(name)), "remote", "remote"))
    for b in src.get("html_boards", []):
        if b.get("enabled", True):
            tasks.append(guard(f"board:{b['name']}", boards.html_board(f, b), "board", b.get("scope", "any")))
    for feed in src.get("rss_feeds", []):
        if feed.get("enabled", True):
            tasks.append(guard(f"rss:{feed['name']}", boards.rss_feed(f, feed), "board", feed.get("scope", "lebanon")))
    for ch in src.get("telegram_channels", []):
        tasks.append(guard(f"telegram:{ch}", boards.telegram_channel(f, ch), "telegram", "any"))

    await asyncio.gather(*tasks)
    return batches


def prune_health(health: dict, now: float, days: int = 14) -> None:
    """Forget sources that haven't run for `days` (removed from the config, or switched off by local_only),
    so the weekly report doesn't keep listing them."""
    for name, h in list(health.items()):
        if not name.startswith("_") and isinstance(h, dict) and now - h.get("at", now) > days * 86400:
            del health[name]


def record_health(health: dict, name: str, jobs, f: Fetcher, crash: str, secs: float) -> None:
    """Per-source health entry. Old keys (ok, jobs, secs, at, fails) are kept; new ones are only added."""
    ok = jobs is not None
    n = len(jobs or [])
    if ok:
        status = "ok" if n else ("blocked" if name in f.blocked_sources else "empty")
    else:
        status = "blocked" if name in f.blocked_sources else "failed"
    now = int(time.time())
    h = health.setdefault(name, {})
    h.update({"ok": ok, "jobs": n, "secs": round(secs, 1), "at": now, "status": status})
    h["fails"] = 0 if ok else h.get("fails", 0) + 1
    h["zero_runs"] = 0 if n else h.get("zero_runs", 0) + 1
    if n:
        h["last_jobs_at"] = now
    errs = f.source_errors.get(name) or {}
    h["error"] = crash or (next(iter(errs.values())) if errs and status != "ok" else "")


# ------------------------------------------------------------------ pipeline


async def enrich(jobs: list[Job], limit: int) -> None:
    sem = asyncio.Semaphore(10)

    async def one(j: Job) -> None:
        if j.description or not j.fetch_description:
            return
        async with sem:
            try:
                j.description = await j.fetch_description()
            except Exception as ex:
                log.debug("description fetch failed for %s: %s", j.url, ex)

    try:
        await asyncio.wait_for(asyncio.gather(*(one(j) for j in jobs[:limit])), timeout=600)
    except asyncio.TimeoutError:
        log.warning("description fetching hit the 10 min limit; sending what we have")


def is_fresh(job: Job, days: int) -> bool:
    if not job.posted:
        return False
    try:
        d = dt.date.fromisoformat(job.posted[:10])
    except ValueError:
        return False
    return (dt.date.today() - d).days <= days


def is_stale(job: Job, max_age_days: int) -> bool:
    if not job.posted:
        return False
    try:
        d = dt.date.fromisoformat(job.posted[:10])
    except ValueError:
        return False
    return (dt.date.today() - d).days > max_age_days


def build_digest_html(jobs: list[Job], title: str) -> bytes:
    e = html.escape
    rows = "\n".join(
        f"<tr><td>{'⭐ ' if j.niche else ''}<a href='{e(j.url)}'>{e(j.title)}</a></td><td>{e(j.company)}</td><td>{e(j.location)}</td>"
        f"<td>{e(' · '.join(j.tags))}</td><td>{e(j.posted)}</td></tr>"
        for j in jobs
    )
    doc = f"""<!doctype html><meta charset="utf-8"><title>{e(title)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #ddd;padding:6px 8px;text-align:left;font-size:14px}}th{{background:#f4f4f4}}</style>
<h2>{e(title)}</h2><p>{len(jobs)} jobs</p>
<table><tr><th>Title</th><th>Company</th><th>Location</th><th>Tags</th><th>Posted</th></tr>{rows}</table>"""
    return doc.encode("utf-8")


async def run(args: argparse.Namespace) -> int:
    cfg = load_config(ROOT / "config.yaml")
    state_dir = ROOT / "state"
    now = dt.datetime.now(TZ)
    seen = SeenStore(state_dir / "seen.json", ttl_days=cfg["dedup"]["ttl_days"],
                     sim_threshold=cfg["dedup"]["similarity"])

    slot = slot_now(cfg, now)
    if not args.force:
        if slot is None:
            log.info("Not a run window (%s Beirut). Use --force to run anyway.", now.strftime("%H:%M"))
            return 0
        if seen.meta.get("last_slot") == slot:
            log.info("Slot %s already done.", slot)
            return 0

    flt = Filters.from_config(cfg["filters"])
    companies = load_companies(ROOT / "companies.yaml")
    if flt.local_only:                     # remote-first companies only post remote jobs: don't even look
        companies = [c for c in companies if c.scope != "remote"]
    discovered = JsonState(state_dir / "discovered.json", {})
    agency = re.compile(cfg["discovery"]["skip_company_regex"], re.I)
    for name in list(discovered.data):
        if not agency.search(name):
            companies.append(Company(name=name, tags=["lebanon"]))
    cache_state = JsonState(state_dir / "companies.json", {})
    health_state = JsonState(state_dir / "health.json", {})
    cache, health = cache_state.data, health_state.data

    tg = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""),
                  dry_run=args.dry_run)
    tg.silent = quiet_now(cfg, now)        # a late catch-up run at 3 AM shouldn't ring your phone
    f = Fetcher(concurrency=cfg["network"]["concurrency"], per_host=cfg["network"]["per_host"],
                timeout=cfg["network"]["timeout"],
                insecure_ssl_fallback=cfg["network"].get("insecure_ssl_fallback", True))
    control = Control(state_dir / "control.json")
    try:
        # Telegram commands sent since the last run (/pause, /mute ...)
        await control.read_commands(tg, os.environ.get("TELEGRAM_CHAT_ID", ""))
        flt.set_muted(control.muted)

        budget = cfg["discovery"]["budget_per_run"] * (4 if seen.empty else 1)   # first run: map most companies at once
        dcfg = cfg["discovery"]
        await discovery.resolve_all(f, companies, cache, flt, budget=budget,
                                    recheck_days=dcfg["recheck_days"], concurrency=dcfg.get("concurrency", 8),
                                    per_company_timeout=dcfg.get("per_company_timeout", 150),
                                    max_seconds=dcfg.get("first_run_max_minutes" if seen.empty else "max_minutes",
                                                         dcfg.get("max_minutes", 15)) * 60)
        cache_state.save()
        batches = await gather_all(f, cfg, companies, cache, health)

        seeded: set[str] = set(seen.meta.get("seeded_sources", []))
        first_run = seen.empty and not seen.meta.get("bootstrapped")
        fresh_days = cfg["sending"]["fresh_days_for_new_sources"]
        max_age = cfg["sending"]["max_age_days"]

        # 1) cheap filters on titles/locations, remember new companies seen on boards
        prio = source_priority(cfg)
        company_bonus = int((cfg["filters"].get("relevance") or {}).get("company_site_bonus", 0))
        candidates: list[tuple[int, Job, bool]] = []   # (priority, job, quiet)
        want_openings = bool(control.data.get("openings_requested") or getattr(args, "openings", False))
        known_open: list[tuple[int, Job]] = []          # jobs sent before that are still open (for /openings)
        for b in batches:
            new_source = b.source_id not in seeded
            for j in b.jobs:
                j.title = (j.title or "").strip()
                if not j.title or not j.url:
                    continue
                if not flt.role_ok(j) or not flt.location_ok(j, b.scope) or is_stale(j, max_age):
                    continue
                # a company hiring for relevant roles that we don't track yet -> start watching its career site
                if b.kind in ("linkedin", "board") and j.company and not agency.search(j.company):
                    k = j.company.strip()
                    if norm_company(k) and norm_company(k) not in cache and k not in discovered.data:
                        discovered.data[k] = now.date().isoformat()
                if seen.is_dup(j):
                    if want_openings:
                        known_open.append((prio[b.kind], j))
                    continue
                quiet = first_run or (new_source and not is_fresh(j, fresh_days))
                candidates.append((prio[b.kind], j, quiet))
            seeded.add(b.source_id)

        candidates.sort(key=lambda t: (t[0], t[1].posted == "", t[1].posted), reverse=False)
        # 2) fetch descriptions only for jobs that will actually be sent (not for silent seeding)
        loud = [j for _, j, q in candidates if not q]
        await enrich(loud, cfg["sending"]["max_description_fetches"])
        # jobs that go into a list also get a description (for the excerpt and the years-of-experience filter),
        # company sites first, up to a cap so a big first run stays within time
        known_open.sort(key=lambda t: t[0])
        listed = [j for _, j, q in candidates if q] + [j for _, j in known_open]
        await enrich([j for j in listed if not j.description and j.fetch_description],
                     int(cfg["sending"].get("list_description_fetches", 120)))

        # 3) final filters + cross-source de-duplication (company sites first, so their link wins)
        to_send: list[Job] = []
        digest: list[Job] = []
        for p, j, quiet in candidates:
            if seen.is_dup(j):
                continue
            if j.description and not flt.years_ok(j):
                seen.add_rejected(j)
                continue
            if not flt.context_ok(j):          # vague title and the description shows it's not a tech role
                seen.add_rejected(j)
                continue
            flt.categorize(j)
            flt.score(j)
            if p == prio["company"]:
                j.score += company_bonus      # straight from the company's careers page: usually first and freshest
                j.from_company_site = True
            seen.add(j)
            (digest if quiet else to_send).append(j)

        openings: list[Job] = []
        if want_openings:
            # every matching job open right now: new ones from this run + ones sent before that are still listed
            run_seen = SeenStore(state_dir / "_openings.tmp.json")        # in-memory only, never saved
            for j in to_send + digest:
                run_seen.add(j)
                openings.append(j)
            for p, j in known_open:
                if run_seen.is_dup(j) or (j.description and not flt.years_ok(j)) or not flt.context_ok(j):
                    continue
                flt.categorize(j)
                flt.score(j)
                if p == prio["company"]:
                    j.score += company_bonus
                    j.from_company_site = True
                run_seen.add(j)
                openings.append(j)

        # 4) send
        cap = cfg["sending"]["max_messages_per_run"]

        async def send_list(jobs: list[Job], title: str) -> None:
            fmt = cfg["sending"].get("list_format", "messages")
            if fmt in ("messages", "both"):
                await tg.send_job_list(jobs, title, int(cfg["sending"].get("list_snippet_chars", 170)),
                                       int(cfg["sending"].get("list_jobs_per_message", 10)))
            if fmt in ("file", "both"):
                await tg.send_document(f"jobs-{now:%Y-%m-%d-%H}.html", build_digest_html(jobs, title),
                                       f"📋 {html.escape(title)}: {len(jobs)} jobs")
        n_src = len([b for b in batches if b.jobs])
        if first_run and n_src == 0:
            await tg.send_text("⚠️ Job bot couldn't reach any job source on its first run. It will try again next run.")
            first_run = False
            digest = []
        elif first_run:
            n_comp = sum(1 for e in cache.values() if e.get("ats"))
            await tg.send_text(
                f"✅ <b>Job bot is live.</b>\nWatching {n_comp} company career sites + job boards ({n_src} sources returned jobs).\n"
                f"Found <b>{len(digest)}</b> matching open jobs right now (listed below). "
                f"From now on you'll only get <b>new</b> postings, at 9 AM and 9 PM."
            )
            seen.meta["bootstrapped"] = True
        # grouped by domain (Software, BA / Analyst, Data / BI ...); company careers pages and newest first inside
        to_send, digest = flt.order(to_send), flt.order(digest)
        snd = cfg["sending"]
        overflow: list[Job] = []
        if control.paused and not first_run:
            # /pause: nothing is sent; the jobs are remembered (and marked seen) and come as one list on /resume
            control.keep_paused(to_send + digest)
            log.info("paused: kept %d jobs for later", len(to_send) + len(digest))
            to_send, digest = [], []
        elif control.data["paused_jobs"]:
            missed = control.take_paused()
            await send_list(missed, "Jobs found while you had paused the bot")
        if digest and not want_openings:      # with /openings they're part of the full list below
            await send_list(digest, "Current openings (first scan)" if first_run else "Openings from newly added sources")
        pins_left = int(snd.get("max_pins_per_run", 5)) if snd.get("pin_niche_jobs", True) else 0
        for j in to_send[:cap]:
            mid = await tg.send_job(j, snd["description_chars"])
            if j.niche and pins_left > 0:
                await control.pin(tg, mid)
                pins_left -= 1
        overflow = to_send[cap:]
        if overflow:
            await send_list(overflow, f"{len(overflow)} more new jobs this run")
        if want_openings:
            openings = flt.order(openings)
            if openings:
                await send_list(openings, "All current openings")
            else:
                await tg.send_text("📋 No matching openings right now.")
            control.data["openings_requested"] = False
        if to_send and snd.get("summary", True):
            await tg.send_text(summary_line(to_send))
        elif not first_run and not to_send and not control.paused and snd.get("notify_when_empty"):
            await tg.send_text(summary_line([]))
        if not args.dry_run:
            await control.unpin_old(tg, int(snd.get("pin_days", 7)))

        # weekly (Monday morning) or on request (/health): which sources work / are broken / return nothing
        health_due = health_mod.is_due(seen.meta, now, slot, int(cfg.get("health", {}).get("weekday", 0)))
        if health_due or control.data.get("health_requested"):
            report_ = health_mod.build({k: v for k, v in health.items() if not k.startswith("_")}, cache,
                                       empty_runs=int(cfg.get("health", {}).get("empty_runs", 14)),
                                       broken_fails=int(cfg.get("health", {}).get("broken_fails", 2)))
            await tg.send_text(report_.summary())
            await tg.send_document(f"health-{now:%Y-%m-%d}.html", health_mod.to_html(report_),
                                   "🩺 Source health report")
            seen.meta["health_week"] = now.strftime("%G-W%V")
            control.data["health_requested"] = False

        log.info("candidates=%d sent=%d digest=%d overflow=%d", len(candidates), tg.sent, len(digest), len(overflow))
        seen.meta["seeded_sources"] = sorted(seeded)
        if slot:
            seen.meta["last_slot"] = slot
        seen.meta["last_run"] = now.isoformat(timespec="minutes")
        control.data["last_run"] = now.strftime("%Y-%m-%d %H:%M")
        control.data["last_sent"] = tg.sent
        if not args.dry_run and not (seen.empty and n_src == 0):
            seen.save()
            discovered.save()
        if not args.dry_run:
            control.save()
        cache_state.save()
        health_state.data["_errors_sample"] = dict(list(f.errors.items())[:80])
        prune_health(health_state.data, time.time())
        health_state.save()
    finally:
        await f.close()
        await tg.close()
    return 0


async def test_telegram() -> int:
    tg = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", ""))
    if tg.dry_run:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
        return 1
    await tg.send_text("👋 Test from your job bot. If you can read this, Telegram is set up correctly.")
    await tg.close()
    return 0


def report() -> int:
    cache = JsonState(ROOT / "state" / "companies.json", {}).data
    rows = sorted(cache.values(), key=lambda e: (not e.get("ats"), e.get("name", "")))
    for e in rows:
        print(f"{e.get('name', '?')[:40]:40}  {e.get('ats') or '-':60}  {e.get('how', '')}")
    found = sum(1 for e in rows if e.get("ats"))
    print(f"\n{found}/{len(rows)} companies have a job source")
    return 0


def health_report() -> int:
    """Print the same report the Monday Telegram message is built from."""
    cfg = load_config(ROOT / "config.yaml")
    health = JsonState(ROOT / "state" / "health.json", {}).data
    cache = JsonState(ROOT / "state" / "companies.json", {}).data
    rep = health_mod.build({k: v for k, v in health.items() if not k.startswith("_")}, cache,
                           empty_runs=int(cfg.get("health", {}).get("empty_runs", 14)),
                           broken_fails=int(cfg.get("health", {}).get("broken_fails", 2)))
    print(health_mod.to_text(rep))
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="jobbot")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--force", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("-v", "--verbose", action="store_true")
    r.add_argument("--openings", action="store_true", help="also send every matching job open right now")
    sub.add_parser("test-telegram")
    sub.add_parser("report")
    sub.add_parser("health")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "hpack", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.cmd == "run":
        sys.exit(asyncio.run(run(args)))
    if args.cmd == "test-telegram":
        sys.exit(asyncio.run(test_telegram()))
    if args.cmd == "report":
        sys.exit(report())
    if args.cmd == "health":
        sys.exit(health_report())


if __name__ == "__main__":
    main()
