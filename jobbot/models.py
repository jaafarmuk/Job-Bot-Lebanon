from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional


@dataclass
class Job:
    title: str
    company: str
    url: str
    location: str = ""
    description: str = ""          # plain text
    source: str = ""               # e.g. "lever", "linkedin", "remotive"
    posted: str = ""               # ISO date if known
    remote: bool = False
    # Set by the pipeline
    tags: list[str] = field(default_factory=list)
    note: str = ""
    # Lazy description loader (used by sources where the listing has no description)
    fetch_description: Optional[Callable[[], Awaitable[str]]] = field(default=None, repr=False)
    # True when the role filter should look at the whole text (e.g. Telegram channel posts with no real title)
    text_only: bool = False
    # Set by the filters: title only matched through a vague word, so the description must show it's a tech role
    needs_context: bool = False
    score: int = 0                 # relevance (higher = closer to your niches)
    niche: str = ""                # e.g. "Odoo" when the title is squarely in one of your niches (if stars are on)
    domain: str = ""               # e.g. "Software", "BA / Analyst" (filters.categories); jobs are grouped by it
    from_company_site: bool = False   # found on the company's own careers page / job system

    def as_dict(self) -> dict:
        return {
            "title": self.title,
            "company": self.company,
            "url": self.url,
            "location": self.location,
            "source": self.source,
            "posted": self.posted,
            "tags": self.tags,
        }


@dataclass
class Company:
    name: str
    website: str = ""
    careers: str = ""      # careers page URL (optional)
    ats: str = ""          # "<platform>:<slug>" e.g. "lever:toters", or "generic"
    tags: list[str] = field(default_factory=lambda: ["lebanon"])
    link_regex: str = ""   # for generic pages: regex a job link must match

    @property
    def scope(self) -> str:
        # "lebanon": keep Lebanon + remote-eligible jobs. "remote": keep only remote jobs open to Lebanon/MENA/worldwide.
        return "remote" if "remote" in self.tags and "lebanon" not in self.tags else "lebanon"
