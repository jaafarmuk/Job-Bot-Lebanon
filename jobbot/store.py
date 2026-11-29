"""Persistent state (JSON files committed back to the repo by GitHub Actions) and duplicate detection.

A job is a duplicate if ANY of these match a job already sent (or already seen earlier in this run):
  1. same URL
  2. same company + same normalised title            (same job on LinkedIn AND on the company site)
  3. same normalised title + very similar description  (confidential/agency re-posts on several boards)
  4. text-only posts (Telegram channels): very similar text to any recent text-only post
Entries expire after `ttl_days`, so a role genuinely re-opened months later is sent again.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from .models import Job
from .text import jaccard, norm_company, norm_title, shingles

DAY = 86400
SKETCH = 80  # number of description fingerprints kept per job (keeps the state file small)


def _load(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def _save(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]


def fingerprint(text: str) -> set[str]:
    """Bottom-k MinHash sketch of the description's 3-word shingles."""
    return set(sorted(_h(x) for x in shingles(text))[:SKETCH])


class SeenStore:
    def __init__(self, path: Path, ttl_days: int = 60, sim_threshold: float = 0.5):
        self.path = path
        self.ttl = ttl_days * DAY
        self.sim = sim_threshold
        raw = _load(path, {})
        self.meta: dict = raw.get("meta", {})
        now = time.time()
        self.jobs: dict[str, dict] = {
            k: v for k, v in raw.get("jobs", {}).items() if now - v.get("t", now) < self.ttl
        }
        self.by_url: set[str] = set()
        self.by_ct: set[str] = set()
        self.by_title: dict[str, list[str]] = {}
        self.text_only: list[str] = []
        for k, v in self.jobs.items():
            self._index(k, v)

    def _index(self, k: str, v: dict) -> None:
        self.by_url.add(v["u"])
        if v.get("r"):
            return
        if v.get("c"):
            self.by_ct.add(v["c"] + "|" + v["n"])
        self.by_title.setdefault(v["n"], []).append(k)
        if v.get("x"):
            self.text_only.append(k)

    @property
    def empty(self) -> bool:
        return not self.jobs

    @staticmethod
    def url_key(url: str) -> str:
        u = url if "#job-" in url else url.split("#")[0]   # "#job-<title>" tells apart jobs sharing one page
        if "linkedin.com/jobs/view/" in u or "smartrecruiters.com" in u or "lever.co" in u:
            u = u.split("?")[0]
        return u.rstrip("/").lower()

    def is_dup(self, job: Job) -> bool:
        if self.url_key(job.url) in self.by_url:
            return True
        n = norm_title(job.title)
        c = norm_company(job.company)
        if c and f"{c}|{n}" in self.by_ct:
            return True
        if job.description:
            cands = list(self.by_title.get(n, []))
            if job.text_only:
                cands += self.text_only
            if cands:
                mine = fingerprint(job.description)
                for k in cands:
                    s = self.jobs[k].get("s")
                    if s and jaccard(mine, set(s)) >= self.sim:
                        return True
        return False

    def add(self, job: Job) -> None:
        u = self.url_key(job.url)
        entry: dict = {"u": u, "n": norm_title(job.title), "c": norm_company(job.company), "t": int(time.time())}
        if job.description:
            entry["s"] = sorted(fingerprint(job.description))
        if job.text_only:
            entry["x"] = 1
        key = _h(u)
        self.jobs[key] = entry
        self._index(key, entry)

    def add_rejected(self, job: Job) -> None:
        """Remember jobs rejected after their description was fetched, so we don't re-fetch them every run."""
        u = self.url_key(job.url)
        entry = {"u": u, "n": "", "c": "", "t": int(time.time()), "r": 1}
        key = _h(u)
        self.jobs[key] = entry
        self.by_url.add(u)

    def save(self) -> None:
        _save(self.path, {"meta": self.meta, "jobs": self.jobs})


class JsonState:
    """Small helper for the other state files (company resolution cache, health report)."""

    def __init__(self, path: Path, default: Any):
        self.path = path
        self.data = _load(path, default)

    def save(self) -> None:
        _save(self.path, self.data)
