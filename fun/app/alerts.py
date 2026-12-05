"""Read LinkedIn job alert emails from a Gmail label and pull out the jobs.

Gmail shows each label as a mail folder over IMAP, so with an "app password"
(Google account > Security > App passwords) we can read just the "Job Alerts"
label and nothing else. We only read; nothing is deleted or marked.

LinkedIn's alert email lists jobs like this (plain-text part):

    Software Engineer
    Acme Corp
    San Francisco, CA (Hybrid)
    View job: https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=...

The layout changes now and then, so the parser is forgiving: it looks for each
LinkedIn job link and reads the few lines just before it.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html.parser import HTMLParser

from app.config import Settings

log = logging.getLogger("tailor.alerts")

JOB_LINK = re.compile(r"https?://(?:[a-z]+\.)?linkedin\.com/(?:comm/)?jobs/view/(?:[^/\s?\"'<>]*?-)?(\d{6,})[^\s\"'<>)]*", re.I)

# Lines in an alert that are never a title, company or location.
_JUNK = re.compile(
    r"^(?:view job|apply|easy apply|actively recruiting|promoted|be an early applicant|new|"
    r"see all jobs|unsubscribe|learn why|search other jobs|"
    r"fast growing|in your network|responses managed off linkedin|viewed|"
    r"[-=_*]{3,})\.?$"
    r"|^(?:your job alert|job alert|jobs? (?:you|similar)|top job picks|manage (?:job )?alerts|"
    r"this email was|you are receiving|you're receiving|linkedin|\d+\+? new jobs?|"
    r"\d+ (?:company |school )?alumni|\d+ connections?|\d+ applicants?|\$[\d,.]+)"
    r"|(?:\bago|results?)$",
    re.I,
)
_SEP = re.compile(r"\s+[·•|]\s+")


class AlertError(RuntimeError):
    """Reading Gmail failed. The message is written for a person to read."""


@dataclass
class AlertJob:
    title: str
    company: str
    location: str
    linkedin_url: str
    linkedin_id: str
    alert_subject: str = ""
    alert_date: str = ""


# ------------------------------------------------------------------ parsing


class _LinkText(HTMLParser):
    """HTML -> lines. Each LinkedIn job link starts a line "[[job 123]]" so we know where jobs begin."""

    BLOCK = {"p", "div", "br", "tr", "td", "li", "table", "h1", "h2", "h3", "h4"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self.skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a":
            m = JOB_LINK.search(dict(attrs).get("href") or "")
            if m:
                self.parts.append(f"\n[[job {m.group(1)}]]\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self.skip = max(0, self.skip - 1)
        if tag in self.BLOCK or tag == "a":
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _clean_lines(lines: list[str]) -> list[str]:
    out = []
    for ln in lines:
        ln = re.sub(r"\s+", " ", ln.replace("\xa0", " ")).strip()
        if ln:
            out.append(ln)
    return out


def _is_junk(line: str) -> bool:
    low = line.lower()
    return bool(_JUNK.search(line)) or "linkedin.com" in low or low.startswith("http") or len(line) > 200


def _make_job(job_id: str, info: list[str], subject: str, date: str) -> AlertJob | None:
    """info = the job's text lines (title first). "Company · Location" may share a line."""
    fields: list[str] = []
    for ln in info:
        fields.extend(x.strip() for x in _SEP.split(ln) if x.strip())
    if len(fields) < 2:
        return None
    return AlertJob(
        title=fields[0][:200],
        company=fields[1][:120],
        location=(fields[2] if len(fields) > 2 else "")[:120],
        linkedin_url=f"https://www.linkedin.com/jobs/view/{job_id}/",
        linkedin_id=job_id,
        alert_subject=subject,
        alert_date=date,
    )


def parse_alert_text(lines: list[str], subject: str = "", date: str = "") -> list[AlertJob]:
    """Plain text: each job is a few lines, then its "View job: <link>" line."""
    jobs: dict[str, AlertJob] = {}
    block: list[str] = []
    for line in _clean_lines(lines):
        m = JOB_LINK.search(line)
        if not m:
            if not _is_junk(line):
                block.append(line)
            continue
        info, block = block, []
        if m.group(1) in jobs or len(info) < 2:
            continue
        # Use the lines nearest the link: older text above belongs to the header.
        if _SEP.search(info[-1]):
            info = info[-2:]  # Title / "Company · Location"
        else:
            info = info[-3:] if len(info) >= 3 else info[-2:]  # Title / Company / Location
        job = _make_job(m.group(1), info, subject, date)
        if job:
            jobs[job.linkedin_id] = job
    return list(jobs.values())


def parse_alert_html(raw: str, subject: str = "", date: str = "") -> list[AlertJob]:
    """HTML: a job's link (logo, then title) comes first, company and place follow."""
    p = _LinkText()
    p.feed(raw)
    lines = _clean_lines("".join(p.parts).splitlines())
    marker = re.compile(r"^\[\[job (\d+)\]\]$")
    blocks: dict[str, list[str]] = {}
    order: list[str] = []
    current: str | None = None
    for line in lines:
        m = marker.match(line)
        if m:
            current = m.group(1)
            if current not in blocks:
                blocks[current] = []
                order.append(current)
            continue
        if current and not _is_junk(line) and len(blocks[current]) < 3:
            blocks[current].append(line)
    jobs = []
    for job_id in order:
        info = blocks[job_id]
        if info and _SEP.search(info[1] if len(info) > 1 else ""):
            info = info[:2]
        job = _make_job(job_id, info, subject, date)
        if job:
            jobs.append(job)
    return jobs


def parse_alert_email(msg: EmailMessage) -> list[AlertJob]:
    """Jobs in one alert email. Prefers the plain-text part, falls back to HTML."""
    subject = str(msg.get("Subject") or "")
    try:
        when = email.utils.parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        when = ""
    plain = msg.get_body(preferencelist=("plain",))
    jobs: list[AlertJob] = []
    if plain is not None:
        jobs = parse_alert_text(plain.get_content().splitlines(), subject, when)
    if not jobs:
        html_part = msg.get_body(preferencelist=("html",))
        if html_part is not None:
            jobs = parse_alert_html(html_part.get_content(), subject, when)
    return jobs


# ------------------------------------------------------------------ Gmail


def gmail_ready(settings: Settings) -> bool:
    return bool(settings.gmail_address and settings.gmail_app_password)


def _imap_folder(label: str) -> str:
    # Labels with spaces must be quoted; nested labels use "/" like Gmail does.
    return '"' + label.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fetch_alert_jobs(settings: Settings, since_days: int = 3, seen_ids: set[str] | None = None) -> tuple[list[AlertJob], int]:
    """Read recent emails in the alerts label. Returns (jobs, emails read). Runs in a thread."""
    if not gmail_ready(settings):
        raise AlertError("Gmail isn't set up yet. Add GMAIL_ADDRESS and GMAIL_APP_PASSWORD to fun/.env and restart.")
    seen_ids = seen_ids or set()
    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
    try:
        imap = imaplib.IMAP4_SSL(settings.gmail_imap_host, timeout=30)
    except OSError as exc:
        raise AlertError(f"Couldn't reach Gmail: {exc}") from exc
    try:
        try:
            imap.login(settings.gmail_address, settings.gmail_app_password.replace(" ", ""))
        except imaplib.IMAP4.error as exc:
            raise AlertError(
                "Gmail refused the sign-in. Check GMAIL_ADDRESS, and that GMAIL_APP_PASSWORD is an "
                "app password (16 letters from Google), not your normal password."
            ) from exc
        status, _ = imap.select(_imap_folder(settings.gmail_label), readonly=True)
        if status != "OK":
            raise AlertError(
                f'Gmail has no label called "{settings.gmail_label}". Create it with a filter, '
                "or set GMAIL_LABEL in fun/.env to the label's exact name."
            )
        status, data = imap.search(None, "SINCE", since)
        if status != "OK":
            raise AlertError("Gmail search failed. Try again in a minute.")
        ids = (data[0] or b"").split()
        jobs: dict[str, AlertJob] = {}
        for num in ids[-200:]:
            status, parts = imap.fetch(num, "(BODY.PEEK[])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            msg = email.message_from_bytes(parts[0][1], policy=email.policy.default)
            for job in parse_alert_email(msg):
                if job.linkedin_id not in seen_ids:
                    jobs.setdefault(job.linkedin_id, job)
        return list(jobs.values()), len(ids)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
