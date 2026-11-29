"""Text helpers: HTML -> plain text, normalisation for de-duplication."""
from __future__ import annotations

import html as htmlmod
import re
import unicodedata

from bs4 import BeautifulSoup

_WS = re.compile(r"[ \t\r\f\v]+")
_NL = re.compile(r"\n{3,}")


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    if "&lt;" in s and "<" not in s:  # Greenhouse double-escapes its HTML
        s = htmlmod.unescape(s)
    if "<" not in s:
        return clean_ws(htmlmod.unescape(s))
    soup = BeautifulSoup(s, "lxml")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("\n• ")
    for blk in soup.find_all(["p", "div", "h1", "h2", "h3", "h4", "h5", "ul", "ol", "tr"]):
        blk.insert_after("\n")
    return clean_ws(soup.get_text())


def clean_ws(s: str) -> str:
    lines = [_WS.sub(" ", ln).strip() for ln in s.splitlines()]
    out = "\n".join(lines)
    return _NL.sub("\n\n", out).strip()


_COMPANY_NOISE = re.compile(
    r"\b(sal|sarl|sas|sa|llc|ltd|limited|inc|corp|corporation|company|co|group|holding|holdings|"
    r"international|intl|lebanon|liban|offshore|fzllc|fz llc|fze|gmbh|plc|bv)\b"
)
_PUNCT = re.compile(r"[^a-z0-9 ]+")


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def norm_company(name: str) -> str:
    s = strip_accents((name or "").lower())
    s = s.split("|")[0].replace(".", "")
    s = _PUNCT.sub(" ", s)
    s = _COMPANY_NOISE.sub(" ", s)
    return " ".join(s.split())


_TITLE_NOISE = re.compile(
    r"\b(m/f/d|m/w/d|f/m/d|h/f|f/h|full[- ]?time|part[- ]?time|remote|hybrid|on[- ]?site|onsite|urgent|"
    r"hiring|beirut|lebanon|lb|mena|emea|worldwide|contract|intern ship)\b"
)


def norm_title(title: str) -> str:
    s = strip_accents((title or "").lower())
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)          # drop bracketed noise "(Remote)", "[Beirut]"
    s = re.split(r"\s[-–—|@]\s", s)[0] if len(s) > 25 else s   # "Title - Beirut" / "Title | Company"
    s = s.replace("sr.", "senior").replace("jr.", "junior").replace("&", " and ")
    s = _PUNCT.sub(" ", s)
    s = _TITLE_NOISE.sub(" ", s)
    s = re.sub(r"\bsr\b", "senior", s)
    s = re.sub(r"\bjr\b", "junior", s)
    s = re.sub(r"\bdev\b", "developer", s)
    s = re.sub(r"\bengr?\b", "engineer", s)
    return " ".join(s.split())


_WORD = re.compile(r"[a-z0-9]{3,}")


def shingles(text: str, k: int = 3, limit: int = 1500) -> set[str]:
    words = _WORD.findall(strip_accents(text.lower())[: limit * 8])[:limit]
    return {" ".join(words[i : i + k]) for i in range(max(0, len(words) - k + 1))}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def truncate(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    cut = s[:n]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > n * 0.7 else cut) + "…"


def slug_candidates(name: str) -> list[str]:
    """Guess ATS board slugs from a company name: 'Capital Banking Solutions' -> capitalbankingsolutions, capital-banking-solutions, ..."""
    base = norm_company(name)
    if not base:
        return []
    words = base.split()
    cands = ["".join(words), "-".join(words)]
    if len(words) > 1:
        cands.append(words[0])
        cands.append("".join(w[0] for w in words))  # acronym
    seen, out = set(), []
    for c in cands:
        if len(c) >= 3 and c not in seen:
            seen.add(c)
            out.append(c)
    return out
