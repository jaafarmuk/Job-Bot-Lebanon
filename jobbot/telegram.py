"""Send jobs to Telegram via the Bot API."""
from __future__ import annotations

import asyncio
import html
import logging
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

    async def close(self) -> None:
        await self.client.aclose()

    async def _call(self, method: str, **kw) -> Optional[dict]:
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

    async def send_document(self, filename: str, content: bytes, caption: str) -> None:
        if self.dry_run:
            print(f"--- [dry-run sendDocument {filename}, {len(content)} bytes] ---\n{caption}\n")
            return
        await self._call("sendDocument", data={"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML"},
                         files={"document": (filename, content, "text/html")})


def summary_line(jobs: list[Job]) -> str:
    """'📊 12 new jobs: 4 BA · 3 Odoo · 2 Data / BI · 3 Software' (niche if any, else the first tag)."""
    counts: dict[str, int] = {}
    for j in jobs:
        label = j.niche or next((t for t in j.tags if not t.endswith("yrs")), "Other")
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
