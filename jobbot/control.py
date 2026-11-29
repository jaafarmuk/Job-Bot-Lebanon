"""Telegram commands, read at the start of every run (the bot isn't always online, so a command sent at 3 PM takes
effect at the 9 PM run).

    /pause            stop sending jobs; they're collected silently and sent as one list after /resume
    /resume           start sending again
    /mute php, wordpress   never send jobs whose title (or company) contains these words
    /unmute php       remove a muted word   (/unmute all clears the list)
    /status           paused?, muted words, last run
    /health           send the source health report with the next run
    /openings         send every matching job open right now (as a list) with the next run
    /help             this list

Only messages from TELEGRAM_CHAT_ID are obeyed. State lives in state/control.json.
"""
from __future__ import annotations

import html
import logging
import time
from pathlib import Path

from .models import Job
from .store import JsonState

log = logging.getLogger("jobbot.control")

HELP = (
    "<b>Job bot commands</b> (applied at the next 9 AM / 9 PM run)\n"
    "/pause: stop sending jobs (they're kept and sent as one list when you resume)\n"
    "/resume: start sending again\n"
    "/mute php, wordpress: skip jobs whose title or company contains these words\n"
    "/unmute php: remove a muted word (/unmute all clears them)\n"
    "/status: show paused/muted state\n"
    "/health: get the source health report\n"
    "/openings: get every matching job open right now, as a list"
)
MAX_PAUSED_JOBS = 400


class Control:
    def __init__(self, path: Path):
        self.state = JsonState(path, {})
        d = self.state.data
        d.setdefault("paused", False)
        d.setdefault("muted", [])
        d.setdefault("update_offset", 0)
        d.setdefault("pins", [])
        d.setdefault("paused_jobs", [])

    @property
    def data(self) -> dict:
        return self.state.data

    @property
    def paused(self) -> bool:
        return bool(self.data["paused"])

    @property
    def muted(self) -> list[str]:
        return list(self.data["muted"])

    def save(self) -> None:
        self.state.save()

    # ------------------------------------------------------------------ commands

    def apply(self, text: str) -> str:
        """Apply one command; return the reply (HTML)."""
        cmd, _, arg = text.strip().partition(" ")
        cmd = cmd.split("@")[0].lower()     # "/pause@MyJobBot" in groups
        arg = arg.strip()
        d = self.data
        e = html.escape
        if cmd == "/pause":
            d["paused"] = True
            d["paused_at"] = int(time.time())
            return "⏸ Paused. New jobs will be collected silently and sent as one list when you /resume."
        if cmd == "/resume":
            d["paused"] = False
            n = len(d["paused_jobs"])
            return "▶️ Resumed." + (f" The {n} jobs found while paused will come as one list." if n else "")
        if cmd == "/mute":
            words = [w.strip().lower() for w in arg.split(",") if w.strip()]
            if not words:
                return "Usage: /mute php, wordpress"
            d["muted"] = sorted(set(d["muted"]) | set(words))
            return "🔇 Muted: " + e(", ".join(d["muted"]))
        if cmd == "/unmute":
            if arg.lower() == "all":
                d["muted"] = []
            else:
                gone = {w.strip().lower() for w in arg.split(",") if w.strip()}
                d["muted"] = [w for w in d["muted"] if w not in gone]
            return "🔈 Muted: " + (e(", ".join(d["muted"])) or "nothing")
        if cmd in ("/status", "/muted"):
            state = "⏸ paused" if d["paused"] else "▶️ running"
            return (f"Status: {state}\nMuted: {e(', '.join(d['muted'])) or 'nothing'}\n"
                    f"Last run: {e(str(d.get('last_run', '?')))} ({d.get('last_sent', 0)} jobs sent)")
        if cmd == "/health":
            d["health_requested"] = True
            return "🩺 OK, the health report will come with the next run."
        if cmd == "/openings":
            d["openings_requested"] = True
            return "📋 OK, the next run will send every matching job that is open right now, as a list."
        if cmd in ("/help", "/start"):
            return HELP
        return "Unknown command.\n\n" + HELP

    async def read_commands(self, tg, chat_id: str) -> list[str]:
        """Fetch new Telegram messages, apply commands from our chat, reply to each. Returns the commands applied."""
        if tg.dry_run:
            return []
        res = await tg.call("getUpdates", data={"offset": self.data["update_offset"], "timeout": 0,
                                                 "allowed_updates": '["message"]'})
        if not res or not isinstance(res.get("result"), list):
            return []
        applied = []
        for u in res["result"]:
            self.data["update_offset"] = max(self.data["update_offset"], int(u.get("update_id", 0)) + 1)
            msg = u.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) != str(chat_id):
                continue                     # ignore anyone else who finds the bot
            text = (msg.get("text") or "").strip()
            if not text.startswith("/"):
                continue
            reply = self.apply(text)
            applied.append(text.split()[0])
            await tg.send_text(reply)
        return applied

    # ------------------------------------------------------------------ paused jobs

    def keep_paused(self, jobs: list[Job]) -> None:
        self.data["paused_jobs"] = (self.data["paused_jobs"] + [j.as_dict() for j in jobs])[-MAX_PAUSED_JOBS:]

    def take_paused(self) -> list[Job]:
        items = self.data["paused_jobs"]
        self.data["paused_jobs"] = []
        return [Job(title=d["title"], company=d.get("company", ""), url=d["url"], location=d.get("location", ""),
                    source=d.get("source", ""), posted=d.get("posted", ""), tags=d.get("tags", []))
                for d in items]

    # ------------------------------------------------------------------ pins

    async def pin(self, tg, message_id: int | None) -> None:
        if not message_id:
            return
        if await tg.call("pinChatMessage", data={"chat_id": tg.chat_id, "message_id": message_id,
                                                 "disable_notification": "true"}):
            self.data["pins"].append({"id": message_id, "t": int(time.time())})

    async def unpin_old(self, tg, days: int) -> None:
        cutoff = time.time() - days * 86400
        keep = []
        for p in self.data["pins"]:
            if p["t"] < cutoff:
                await tg.call("unpinChatMessage", data={"chat_id": tg.chat_id, "message_id": p["id"]})
            else:
                keep.append(p)
        self.data["pins"] = keep
