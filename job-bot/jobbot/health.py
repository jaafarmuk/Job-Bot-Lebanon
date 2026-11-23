"""Weekly health report: which sources work, which are broken/blocked, which return nothing, and which companies
have no job source at all. Sent on Monday mornings (or after /health) as a short message + an HTML file, and
printed by `python -m jobbot health`."""
from __future__ import annotations

import html
import time
from dataclasses import dataclass, field

DAY = 86400


@dataclass
class Report:
    working: list[tuple[str, dict]] = field(default_factory=list)
    empty: list[tuple[str, dict]] = field(default_factory=list)       # reachable but nothing for a while
    blocked: list[tuple[str, dict]] = field(default_factory=list)
    broken: list[tuple[str, dict]] = field(default_factory=list)
    no_source: list[tuple[str, str]] = field(default_factory=list)    # (company, why)
    companies_total: int = 0
    companies_with_source: int = 0

    def summary(self) -> str:
        return (f"🩺 <b>Weekly health check</b>\n"
                f"✅ {len(self.working)} sources working\n"
                f"💤 {len(self.empty)} returning nothing for a while\n"
                f"🚫 {len(self.blocked)} blocked by bot protection\n"
                f"❌ {len(self.broken)} failing\n"
                f"🏢 {self.companies_with_source}/{self.companies_total} companies have a job source "
                f"({len(self.no_source)} without one)\n"
                + ("\nFailing: " + ", ".join(html.escape(n) for n, _ in self.broken[:12]) if self.broken else "")
                + "\nFull report attached.")


def build(health: dict, cache: dict, empty_runs: int = 14, broken_fails: int = 2) -> Report:
    """empty_runs: consecutive runs with 0 jobs before a source counts as 'returning nothing' (14 = one week).
    Company career pages with 0 jobs are normal (no openings) so they are only listed, not alarmed on."""
    r = Report()
    for name, h in sorted(health.items()):
        if name.startswith("_") or not isinstance(h, dict):
            continue
        status = h.get("status") or ("ok" if h.get("ok") else "failed")
        if status == "blocked":
            r.blocked.append((name, h))
        elif not h.get("ok") and h.get("fails", 0) >= broken_fails:
            r.broken.append((name, h))
        elif h.get("zero_runs", 0) >= empty_runs:
            r.empty.append((name, h))
        elif h.get("ok"):
            r.working.append((name, h))
        else:
            r.broken.append((name, h))       # failed once or twice: listed so you see it early
    for e in cache.values():
        r.companies_total += 1
        if e.get("ats"):
            r.companies_with_source += 1
        else:
            r.no_source.append((e.get("name", "?"), e.get("how", "")))
    r.no_source.sort()
    return r


def _ago(ts) -> str:
    if not ts:
        return "never"
    d = (time.time() - ts) / DAY
    return "today" if d < 1 else f"{int(d)} days ago"


def to_html(r: Report, title: str = "Job bot health report") -> bytes:
    e = html.escape

    def table(rows: list[tuple[str, dict]], cols: str) -> str:
        if not rows:
            return "<p><i>none</i></p>"
        body = []
        for name, h in rows:
            body.append(f"<tr><td>{e(name)}</td><td>{h.get('jobs', 0)}</td><td>{h.get('fails', 0)}</td>"
                        f"<td>{h.get('zero_runs', 0)}</td><td>{e(_ago(h.get('last_jobs_at')))}</td>"
                        f"<td>{e(str(h.get('error', ''))[:160])}</td></tr>")
        return (f"<table><tr><th>Source</th><th>Jobs last run</th><th>Failed runs in a row</th>"
                f"<th>Empty runs in a row</th><th>Last had jobs</th><th>{cols}</th></tr>{''.join(body)}</table>")

    no_src = "".join(f"<tr><td>{e(n)}</td><td>{e(w)}</td></tr>" for n, w in r.no_source) or \
        "<tr><td colspan=2><i>none</i></td></tr>"
    doc = f"""<!doctype html><meta charset="utf-8"><title>{e(title)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;max-width:1100px}}table{{border-collapse:collapse;width:100%;margin-bottom:24px}}
td,th{{border-bottom:1px solid #ddd;padding:5px 8px;text-align:left;font-size:13px;vertical-align:top}}th{{background:#f4f4f4}}
h3{{margin-top:28px}}</style>
<h2>{e(title)}</h2>
<p>{r.companies_with_source}/{r.companies_total} companies have a job source.</p>
<h3>❌ Failing ({len(r.broken)})</h3><p>Usually a changed URL or a site that is down. Fix the entry in config.yaml /
companies.yaml, or wait a few runs.</p>{table(r.broken, "Last error")}
<h3>🚫 Blocked by bot protection ({len(r.blocked)})</h3><p>The site refuses automated readers. Nothing to fix on our
side; set <code>enabled: false</code> to stop trying.</p>{table(r.blocked, "Detail")}
<h3>💤 Reachable but returning nothing for a week+ ({len(r.empty)})</h3><p>For boards this usually means the page
layout changed (update <code>link_regex</code>). For companies it can simply mean no openings.</p>{table(r.empty, "Note")}
<h3>🏢 Companies with no job source found ({len(r.no_source)})</h3><p>Add a <code>careers:</code> URL or an
<code>ats:</code> slug in companies.yaml.</p><table><tr><th>Company</th><th>Why</th></tr>{no_src}</table>
<h3>✅ Working ({len(r.working)})</h3>{table(r.working, "Note")}"""
    return doc.encode("utf-8")


def to_text(r: Report) -> str:
    out = [f"{r.companies_with_source}/{r.companies_total} companies have a job source", ""]
    for label, rows in (("FAILING", r.broken), ("BLOCKED", r.blocked), ("EMPTY FOR A WEEK+", r.empty),
                        ("WORKING", r.working)):
        out.append(f"== {label} ({len(rows)})")
        for name, h in rows:
            out.append(f"  {name[:45]:45} jobs={h.get('jobs', 0):<4} fails={h.get('fails', 0):<3} "
                       f"empty_runs={h.get('zero_runs', 0):<3} {str(h.get('error', ''))[:70]}")
        out.append("")
    out.append(f"== NO JOB SOURCE ({len(r.no_source)})")
    out += [f"  {n[:45]:45} {w}" for n, w in r.no_source]
    return "\n".join(out)


def is_due(meta: dict, now, slot: str | None, weekday: int = 0) -> bool:
    """Monday's first run (or later that day if it was missed), once per ISO week."""
    week = now.strftime("%G-W%V")
    return bool(slot) and now.weekday() == weekday and meta.get("health_week") != week
