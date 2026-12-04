"""Decide whether a job is relevant: role (title), seniority, location eligibility, required years,
and how relevant it is to your niches (relevance score)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import Job
from .text import strip_accents


NEVER = re.compile(r"(?!x)x")   # matches nothing, not even an empty string (unlike "$^")


def _rx(words: list[str]) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])(" + "|".join(words) + r")(?![a-z0-9])", re.I) if words else NEVER


_LATIN = re.compile(r"[A-Za-z]")
_LETTER = re.compile(r"[^\W\d_]")


def latin_ratio(text: str) -> float:
    letters = _LETTER.findall(text or "")
    return len(_LATIN.findall(text or "")) / len(letters) if letters else 0.0


@dataclass
class Niche:
    name: str
    weight: int
    rx: re.Pattern


@dataclass
class Filters:
    include: re.Pattern
    exclude: re.Pattern
    seniority: re.Pattern
    allow_despite_seniority: re.Pattern
    lebanon: re.Pattern
    not_lebanon: re.Pattern
    remote_ok: re.Pattern
    remote_word: re.Pattern
    max_years: int
    accept_unspecified_remote: bool
    categories: list[tuple[str, re.Pattern]]
    ambiguous: re.Pattern = field(default_factory=lambda: _rx([]))
    tech_context: re.Pattern = field(default_factory=lambda: _rx([]))
    min_latin_ratio: float = 0.0
    niches: list[Niche] = field(default_factory=list)
    junior: re.Pattern = field(default_factory=lambda: _rx([]))
    junior_bonus: int = 0
    lebanon_bonus: int = 0
    star_score: int = 10
    stars: bool = False
    other_domain: str = "Other"
    muted: re.Pattern = field(default_factory=lambda: _rx([]))
    foreign_title: re.Pattern = field(default_factory=lambda: _rx([]))
    bad_company: re.Pattern = field(default_factory=lambda: _rx([]))
    match_first: list[str] = field(default_factory=list)
    local_only: bool = False

    @classmethod
    def from_config(cls, c: dict) -> "Filters":
        rel = c.get("relevance") or {}
        return cls(
            include=_rx(c["role_keywords"]),
            exclude=_rx(c["exclude_keywords"]),
            seniority=_rx(c["seniority_exclude"]),
            allow_despite_seniority=_rx(c.get("seniority_allow", [])),
            lebanon=_rx(c["lebanon_locations"]),
            not_lebanon=_rx(c.get("lebanon_false_matches", [])),
            remote_ok=_rx(c["remote_regions_ok"]),
            remote_word=_rx(["remote", "work from home", "wfh", "telecommute", "anywhere", "distributed"]),
            max_years=int(c.get("max_required_years", 4)),
            accept_unspecified_remote=bool(c.get("accept_unspecified_remote", False)),
            categories=[(name, _rx(words)) for name, words in c.get("categories", {}).items()],
            ambiguous=_rx(c.get("ambiguous_title_keywords", [])),
            tech_context=_rx(c.get("tech_context_keywords", [])),
            min_latin_ratio=float(c.get("min_latin_ratio_text_posts", 0.0)),
            niches=[Niche(name, int(v.get("weight", 10)), _rx(v["keywords"]))
                    for name, v in (rel.get("niches") or {}).items()],
            junior=_rx((rel.get("junior") or {}).get("keywords", [])),
            junior_bonus=int((rel.get("junior") or {}).get("weight", 0)),
            lebanon_bonus=int(rel.get("lebanon_bonus", 0)),
            star_score=int(rel.get("star_score", 10)),
            stars=bool(rel.get("stars", False)),
            other_domain=str(c.get("other_category", "Other")),
            foreign_title=_rx(c.get("foreign_title_places", [])),
            bad_company=_rx(c.get("exclude_companies", [])),
            match_first=list(c.get("categories_matched_first", [])),
            local_only=bool(c.get("local_only", False)),
        )

    def set_muted(self, words: list[str]) -> None:
        """Words muted from Telegram (/mute). Matched as whole words on title and company."""
        self.muted = _rx([re.escape(w) for w in words if w.strip()])

    # ------------------------------------------------------------------ role

    @staticmethod
    def _head(job: Job) -> str:
        """For text-only posts (Telegram), the first few lines play the role of the title."""
        lines = [ln for ln in job.description.splitlines() if ln.strip()][:4]
        return strip_accents(" \n".join(lines))[:500]

    def role_ok(self, job: Job) -> bool:
        title = strip_accents(job.title)
        if job.text_only:
            if latin_ratio(job.description) < self.min_latin_ratio:
                return False          # Arabic-only post: no reliable title to match
            title = self._head(job)
        if not self.include.search(title):
            return False
        if self.exclude.search(title) or self.muted.search(title) or self.muted.search(job.company or ""):
            return False
        if self.bad_company.search(strip_accents(job.company or "")):
            return False
        if self.seniority.search(title) and not self.allow_despite_seniority.search(title):
            return False
        # matched only through a vague word ("Product Specialist", "CRM Executive", "AI Trainer")?
        job.needs_context = not self.include.search(self.ambiguous.sub(" ", title))
        if job.text_only:
            # use the line that names the role as the title ("WE ARE HIRING!" -> "Junior PHP Developer ...")
            for ln in title.split(" \n"):
                if self.include.search(ln):
                    job.title = ln.strip("*#•-–—:🚀📢🔔📌✨ ").strip()[:120] or job.title
                    break
        return True

    def context_ok(self, job: Job) -> bool:
        """Vague titles are kept only if the description shows it's a tech role. Without a description we can't
        tell, so the job is kept."""
        if not job.needs_context or not job.description:
            return True
        return bool(self.tech_context.search(strip_accents(job.title + "\n" + job.description[:3000])))

    # ------------------------------------------------------------------ location

    def location_ok(self, job: Job, scope: str) -> bool:
        """scope='lebanon': Lebanon-based or remote-eligible. scope='remote': only remote jobs open to us.
        scope='any': already location-filtered by the source (e.g. LinkedIn search for Lebanon)."""
        # "Odoo Developer (Remote, Egypt/Syria)", "Intern 2027 (USA)": the title names a place that isn't us
        title = strip_accents(job.title if not job.text_only else self._head(job))
        if self.foreign_title.search(title) and not (self.lebanon.search(title) or self.remote_ok.search(title)):
            return False
        if scope == "any" and not self.local_only:
            return True
        raw = strip_accents(job.location or "")
        loc = self.not_lebanon.sub(" ", raw)          # "Lebanon, PA" is not Lebanon
        if loc != raw and not loc.strip(" ,;-()"):
            return False
        if self.lebanon.search(loc):
            return True
        if self.local_only:
            # only jobs in Lebanon: a blank location is kept from Lebanese sources (local careers pages, LinkedIn
            # searched in Lebanon, local boards) unless the job says it's remote; remote-only sources never pass
            if scope == "remote" or job.remote or self.remote_word.search(loc):
                return False
            return not loc.strip(" ,;-()")
        is_remote = job.remote or bool(self.remote_word.search(loc))
        if is_remote or scope == "remote":
            if self.remote_ok.search(loc):
                return True
            # Remote with no region named ("Remote", "", "Anywhere")
            stripped = self.remote_word.sub("", loc)
            stripped = re.sub(r"[\s,;()/|\-–]+", "", stripped)
            if not stripped:
                if self.accept_unspecified_remote:
                    job.note = "Remote, eligible countries not stated, so check before applying"
                    return True
                return False
            return False
        # Lebanon-based company with blank location: keep (most local career pages omit it)
        return scope == "lebanon" and not loc.strip()

    # ------------------------------------------------------------------ experience

    _YEARS = re.compile(
        r"(?:minimum|min\.?|at least|over|more than)?\s*(\d{1,2})\s*(?:\+|-|–|to)?\s*(?:\d{1,2})?\s*\+?\s*"
        r"(?:years?|yrs?)\b[^.\n]{0,60}?(?:experience|exp\b|in\s|of\s|working)",
        re.I,
    )

    def required_years(self, text: str) -> int | None:
        nums = []
        for m in self._YEARS.finditer(text or ""):
            n = int(m.group(1))
            if 0 < n < 25:
                nums.append(n)
        return min(nums) if nums else None

    def years_ok(self, job: Job) -> bool:
        y = self.required_years(job.description)
        if y is not None:
            job.tags.append(f"{y}+ yrs")
        return y is None or y <= self.max_years

    def categorize(self, job: Job) -> None:
        # the title decides; the description is only a fallback (ads say "Requirements:", "developers", ...)
        job.domain = self.other_domain
        title = strip_accents(job.title if not job.text_only else self._head(job))
        desc = strip_accents(job.description[:600])
        first = [(n, rx) for n, rx in self.categories if n in self.match_first]
        rest = [(n, rx) for n, rx in self.categories if n not in self.match_first]
        # match_first groups (e.g. "Internships") come from the title only; the field is kept as a second tag
        hit = next((n for n, rx in first if rx.search(title)), None)
        if hit:
            job.domain = hit
            field_ = next((n for text in (title, desc) for n, rx in rest if rx.search(text)), None)
            for t in reversed([hit] + ([field_] if field_ else [])):
                if t not in job.tags:
                    job.tags.insert(0, t)
            return
        for text in (title, desc):
            hit = next((name for name, rx in rest if rx.search(text)), None)
            if hit:
                job.domain = hit
                if hit not in job.tags:
                    job.tags.insert(0, hit)
                return

    def domain_order(self) -> list[str]:
        return [name for name, _ in self.categories] + [self.other_domain]

    def order(self, jobs: list[Job]) -> list[Job]:
        """Group by domain (in the order of filters.categories); within a domain, jobs from company careers pages
        first, then newest first."""
        rank = {d: i for i, d in enumerate(self.domain_order())}
        out = sorted(jobs, key=lambda j: j.posted or "", reverse=True)
        return sorted(out, key=lambda j: (rank.get(j.domain or self.other_domain, len(rank)), not j.from_company_site))

    # ------------------------------------------------------------------ relevance

    def score(self, job: Job) -> int:
        """Rank jobs within a run: your niches first. A niche word in the title counts fully, in the description
        a third. Sets job.score and job.niche (the best niche found in the title, if any)."""
        title = strip_accents(job.title if not job.text_only else self._head(job))
        desc = strip_accents(job.description[:2500])
        s, best = 0, ("", 0)
        for n in self.niches:
            if n.rx.search(title):
                s += n.weight
                if n.weight > best[1]:
                    best = (n.name, n.weight)
            elif n.rx.search(desc):
                s += n.weight // 3
        if self.junior.search(title):
            s += self.junior_bonus
        if self.lebanon.search(self.not_lebanon.sub(" ", strip_accents(job.location or ""))):
            s += self.lebanon_bonus
        y = self.required_years(job.description)
        if y is not None and y >= 3:
            s -= 2
        job.score = s
        job.niche = best[0] if self.stars and best[1] and s >= self.star_score else ""
        return s
