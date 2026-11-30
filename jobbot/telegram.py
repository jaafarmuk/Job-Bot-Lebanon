"""Send jobs to Telegram via the Bot API."""
from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Optional

import httpx

from .models import Job
from .text import truncate

log = logging.getLogger("jobbot.telegram")

SOURCE_LABEL = {
    "linkedin": "LinkedIn", "careers-page": "company site", "greenhouse": "company site", "lever": "company site",
    "workable": "company site", "ashby": "company site", "smartrecruiters": "company site", "recruitee": "company site",
    "bamboohr": "company site", "breezy": "company site", "personio": "company site", "teamtailor": "company site",
    "workday": "company site", "manatal": "company site", "zoho": "company site",
}


def format_job(job: Job, desc_chars: int = 1800) -> str:
    e = html.escape
    star = f"⭐ {e(job.niche)} · " if job.niche else ""
    lines = [f"{star}<b>{e(job.title)}</b>"]
    if job.company:
        lines.append(f"🏢 {e(job.company)}")
    if job.location:
        lines.append(f"📍 {e(truncate(job.location, 120))}")
    meta = []
    if job.tags:
        meta.append(" · ".join(e(t) for t in job.tags))
    src = "🏢 company careers page" if job.from_company_site else SOURCE_LABEL.get(job.source, job.source)
    meta.append(f"via {e(src)}")
    if job.posted:
        meta.append(e(job.posted))
    lines.append("🏷 " + " | ".join(meta))
    if job.note:
        lines.append(f"⚠️ {e(job.note)}")
    head = "\n".join(lines)
    budget = min(desc_chars, 3900 - len(head))
    desc = truncate(job.description.strip(), budget) if job.description else "(no description available, so open the link)"
    return f"{head}\n\n{e(desc)}"


class Telegram:
    def __init__(self, token: str, chat_id: str, dry_run: bool = False):
        self.token = token
        self.chat_id = chat_id
        self.dry_run = dry_run or not token
        self.client = httpx.AsyncClient(timeout=30)
        self.sent = 0
        self.silent = False        # True = every message arrives without a sound (quiet hours)

    async def close(self) -> None:
        await self.client.aclose()

    async def _call(self, method: str, **kw) -> Optional[dict]:
        if self.silent and method in ("sendMessage", "sendDocument") and isinstance(kw.get("data"), dict):
            kw["data"]["disable_notification"] = "true"
        if self.dry_run:
            text = kw.get("data", {}).get("text") or kw.get("data", {}).get("caption") or ""
            print(f"--- [dry-run {method}] ---\n{text}\n")
            return {"ok": True}
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        for attempt in range(5):
            try:
                r = await self.client.post(url, **kw)
                d = r.json()
            except (httpx.HTTPError, ValueError) as ex:
                log.warning("telegram %s failed: %s", method, ex)
                await asyncio.sleep(3)
                continue
            if d.get("ok"):
                return d
            retry = (d.get("parameters") or {}).get("retry_after")
            if retry:
                await asyncio.sleep(int(retry) + 1)
                continue
            log.error("telegram %s error: %s", method, d.get("description"))
            return None
        return None

    async def call(self, method: str, **kw) -> Optional[dict]:
        return await self._call(method, **kw)

    async def send_job(self, job: Job, desc_chars: int) -> Optional[int]:
        """Send one job; returns its message id (None if it failed or the id is unknown)."""
        data = {
            "chat_id": self.chat_id,
            "text": format_job(job, desc_chars),
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
            "reply_markup": '{"inline_keyboard":[[{"text":"Open / Apply","url":%s}]]}' % _json_str(job.url),
        }
        res = await self._call("sendMessage", data=data)
        if res is not None:
            self.sent += 1
        await asyncio.sleep(1.1)   # Telegram allows ~1 message/second per chat
        return ((res or {}).get("result") or {}).get("message_id")

    async def send_text(self, text: str) -> None:
        for chunk in _chunks(text, 3900):
            await self._call("sendMessage", data={"chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                                                  "disable_web_page_preview": "true"})
            await asyncio.sleep(1.1)

    async def send_job_list(self, jobs: list[Job], title: str, snippet_chars: int = 170,
                            per_message: int = 10) -> None:
        """Send a list of jobs as text messages. Only the first one makes a sound; the rest arrive silently."""
        for k, text in enumerate(build_job_list(jobs, title, snippet_chars, per_message)):
            data = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
            if k:
                data["disable_notification"] = "true"
            await self._call("sendMessage", data=data)
            await asyncio.sleep(1.1)

    async def send_document(self, filename: str, content: bytes, caption: str) -> None:
        if self.dry_run:
            print(f"--- [dry-run sendDocument {filename}, {len(content)} bytes] ---\n{caption}\n")
            return
        await self._call("sendDocument", data={"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML"},
                         files={"document": (filename, content, "text/html")})


_SKIP_LINE = re.compile(r"^(about (us|the company|the role)|who we are|company|location|job type|employment type|"
                        r"department|salary|apply|date posted|posted)\b", re.I)


def job_snippet(description: str, chars: int = 170) -> str:
    """A short excerpt of the description for job lists: skips headings and 'About us' style lines."""
    if not description:
        return ""
    parts = []
    for ln in description.splitlines():
        ln = ln.strip(" •-*\t")
        if len(ln) < 40 or _SKIP_LINE.match(ln):
            continue
        parts.append(ln)
        if sum(len(x) for x in parts) > chars:
            break
    return truncate(" ".join(parts), chars)


def format_list_item(job: Job, n: int, snippet_chars: int = 170) -> str:
    e = html.escape
    star = "⭐ " if job.niche else ""
    lines = [f"<b>{n}.</b> {star}<a href=\"{e(job.url, quote=True)}\">{e(job.title)}</a>"]
    where = " · ".join(x for x in (f"🏢 {e(job.company)}" if job.company else "",
                                   f"📍 {e(truncate(job.location, 60))}" if job.location else "") if x)
    if where:
        lines.append(where)
    meta = [e(t) for t in job.tags]
    if job.from_company_site:
        meta.append("company site")
    if job.posted:
        meta.append(e(job.posted))
    if meta:
        lines.append("🏷 " + " · ".join(meta))
    snip = job_snippet(job.description, snippet_chars)
    if snip:
        lines.append(f"<i>{e(snip)}</i>")
    return "\n".join(lines)


def build_job_list(jobs: list[Job], title: str, snippet_chars: int = 170, per_message: int = 10,
                   max_chars: int = 3900) -> list[str]:
    """Split a job list into Telegram messages (HTML), ~per_message jobs each, never over Telegram's size limit.
    Jobs are expected in domain order; a heading ("💼 Software · 12") starts each domain."""
    counts: dict[str, int] = {}
    for j in jobs:
        counts[j.domain] = counts.get(j.domain, 0) + 1
    items, prev = [], None
    for i, j in enumerate(jobs):
        it = format_list_item(j, i + 1, snippet_chars)
        if j.domain and j.domain != prev:
            it = f"💼 <b>{html.escape(j.domain)}</b> · {counts[j.domain]}\n\n" + it
        prev = j.domain
        items.append(it)
    chunks: list[list[str]] = [[]]
    for it in items:
        cur = chunks[-1]
        if cur and (len(cur) >= per_message or sum(len(x) + 2 for x in cur) + len(it) > max_chars - 120):
            chunks.append([])
        chunks[-1].append(it[: max_chars - 200])
    total = len(chunks)
    out = []
    for k, chunk in enumerate(chunks, 1):
        if k == 1:
            head = f"📋 <b>{html.escape(title)}</b>: {len(jobs)} jobs"
            head += f" (part 1/{total})" if total > 1 else ""
        else:
            head = f"📋 {html.escape(title)} (part {k}/{total})"
        out.append(head + "\n\n" + "\n\n".join(chunk))
    return out


def summary_line(jobs: list[Job]) -> str:
    """'📊 12 new jobs: 4 Software · 3 BA / Analyst · 2 Data / BI' (by domain)."""
    counts: dict[str, int] = {}
    for j in jobs:
        label = j.domain or j.niche or next((t for t in j.tags if not t.endswith("yrs")), "Other")
        counts[label] = counts.get(label, 0) + 1
    parts = " · ".join(f"{n} {html.escape(k)}" for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    word = "job" if len(jobs) == 1 else "jobs"
    n_site = sum(1 for j in jobs if j.from_company_site)
    site = f" ({n_site} from company careers pages)" if n_site else ""
    return f"📊 <b>{len(jobs)} new {word}</b>: {parts}{site}" if jobs else "📊 No new matching jobs this run."


def _json_str(s: str) -> str:
    import json
    return json.dumps(s)


def _chunks(s: str, n: int) -> list[str]:
    out, cur = [], ""
    for line in s.split("\n"):
        if len(cur) + len(line) + 1 > n:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur)
    return out
