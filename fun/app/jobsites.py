"""Find a job's full description on the company's own careers site.

LinkedIn has no public job API, so we take the company name and job title
from the alert and look for the same job on the company's own job board.
Most companies use a hiring system that publishes its job list for free:

- Greenhouse: boards-api.greenhouse.io/v1/boards/<company>/jobs
- Lever:      api.lever.co/v0/postings/<company>
- Ashby:      api.ashbyhq.com/posting-api/job-board/<company>

We don't know which one a company uses, or the exact name it registered, so we
try a few spellings of the company name on each and pick the job whose title
is closest. Workday and custom career sites have no shared public list, so
those jobs come back as "not found" and keep their LinkedIn link.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser

import httpx

log = logging.getLogger("tailor.jobsites")

TIMEOUT = httpx.Timeout(15.0, connect=8.0)
HEADERS = {"User-Agent": "Tailor personal job tracker"}

# Words that don't help tell companies apart.
_COMPANY_NOISE = {
    "inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co",
    "company", "plc", "gmbh", "group", "holdings", "the", "technologies",
    "technology", "labs", "hq", "ai", "io", "usa", "us",
}
# Words that don't help tell job titles apart.
_TITLE_NOISE = {"and", "of", "the", "a", "an", "for", "to", "in", "at", "with", "&", "-", "/"}
_TITLE_ALIASES = {"sr": "senior", "jr": "junior", "eng": "engineer", "engineering": "engineer",
                  "swe": "software engineer", "mgr": "manager", "ii": "2", "iii": "3", "iv": "4"}


@dataclass
class FoundJob:
    source: str  # "greenhouse" | "lever" | "ashby"
    board: str  # the company's name on that system
    title: str
    url: str
    location: str
    description: str
    score: float

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "board": self.board,
            "title": self.title,
            "url": self.url,
            "location": self.location,
            "description": self.description,
            "score": round(self.score, 2),
        }


# ------------------------------------------------------------- text helpers


class _TextOut(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(raw: str) -> str:
    """HTML (possibly entity-escaped, like Greenhouse sends it) -> readable text."""
    if not raw:
        return ""
    if "&lt;" in raw and "<" not in raw:
        raw = html.unescape(raw)
    p = _TextOut()
    p.feed(raw)
    text = "".join(p.parts).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if ln in ("", "-"):
            if out and out[-1] != "":
                out.append("")
        else:
            out.append(ln)
    return "\n".join(out).strip()


def board_names(company: str) -> list[str]:
    """Likely names a company registered on a job board ("Acme Labs, Inc." -> acmelabs, acme-labs, acme)."""
    words = re.findall(r"[a-z0-9]+", company.lower().replace("&", " and "))
    core = [w for w in words if w not in _COMPANY_NOISE] or words
    names: list[str] = []
    for cand in ("".join(core), "-".join(core), "".join(words), core[0] if core else ""):
        if cand and cand not in names:
            names.append(cand)
    return names[:4]


def _title_words(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9+#]+", title.lower())
    out: set[str] = set()
    for w in words:
        if w in _TITLE_NOISE:
            continue
        out.update(_TITLE_ALIASES.get(w, w).split())
    return out


def title_score(wanted: str, candidate: str) -> float:
    """0..1: how much two job titles share. 1.0 = same words."""
    a, b = _title_words(wanted), _title_words(candidate)
    if not a or not b:
        return 0.0
    shared = len(a & b)
    score = shared / len(a | b)
    if wanted.strip().lower() == candidate.strip().lower():
        score = 1.0
    return score


MIN_SCORE = 0.5


# -------------------------------------------------------------- the boards


def _greenhouse(board: str, data: dict) -> list[FoundJob]:
    jobs = []
    for j in data.get("jobs") or []:
        jobs.append(FoundJob(
            source="greenhouse", board=board, title=j.get("title") or "",
            url=j.get("absolute_url") or "",
            location=((j.get("location") or {}).get("name") or ""),
            description=html_to_text(j.get("content") or ""), score=0.0,
        ))
    return jobs


def _lever(board: str, data: list) -> list[FoundJob]:
    jobs = []
    for j in data if isinstance(data, list) else []:
        parts = [j.get("openingPlain"), j.get("descriptionBodyPlain") or j.get("descriptionPlain")]
        for lst in j.get("lists") or []:
            parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content') or '')}")
        parts.append(j.get("additionalPlain"))
        jobs.append(FoundJob(
            source="lever", board=board, title=j.get("text") or "",
            url=j.get("hostedUrl") or j.get("applyUrl") or "",
            location=((j.get("categories") or {}).get("location") or ""),
            description="\n\n".join(p.strip() for p in parts if p and p.strip()), score=0.0,
        ))
    return jobs


def _ashby(board: str, data: dict) -> list[FoundJob]:
    jobs = []
    for j in data.get("jobs") or []:
        if j.get("isListed") is False:
            continue
        desc = j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or "")
        jobs.append(FoundJob(
            source="ashby", board=board, title=j.get("title") or "",
            url=j.get("jobUrl") or j.get("applyUrl") or "",
            location=j.get("location") or "", description=desc.strip(), score=0.0,
        ))
    return jobs


BOARDS = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{name}/jobs?content=true", _greenhouse),
    "lever": ("https://api.lever.co/v0/postings/{name}?mode=json", _lever),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{name}", _ashby),
}


async def _fetch_board(client: httpx.AsyncClient, source: str, name: str) -> list[FoundJob]:
    url_tpl, parse = BOARDS[source]
    try:
        res = await client.get(url_tpl.format(name=name))
    except httpx.HTTPError as exc:
        log.info("jobsites: %s/%s unreachable: %s", source, name, exc)
        return []
    if res.status_code != 200:
        return []
    try:
        return parse(name, res.json())
    except (ValueError, AttributeError, TypeError):
        return []


async def find_job(company: str, title: str, client: httpx.AsyncClient | None = None) -> FoundJob | None:
    """Best match for this company + title on Greenhouse, Lever or Ashby, or None."""
    if not company.strip() or not title.strip():
        return None
    own = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True)
    try:
        tasks = [
            _fetch_board(client, source, name)
            for name in board_names(company)
            for source in BOARDS
        ]
        results = await asyncio.gather(*tasks)
    finally:
        if own:
            await client.aclose()
    best: FoundJob | None = None
    for jobs in results:
        for job in jobs:
            job.score = title_score(title, job.title)
            if job.score >= MIN_SCORE and (best is None or job.score > best.score):
                best = job
    return best
