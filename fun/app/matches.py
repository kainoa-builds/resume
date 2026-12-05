"""Matches: jobs from your LinkedIn alerts, with full descriptions from company sites.

Saved in data/matches.json (git-ignored, copied to Supabase when cloud backup is on).
Each match moves through: new -> tailored -> applied, or dismissed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timezone
from typing import Any

import httpx

from app import alerts, cloud, jobsites
from app.config import Settings

log = logging.getLogger("tailor.matches")

STATUSES = ("new", "tailored", "applied", "dismissed")
MAX_KEEP = 600

_lock = threading.Lock()
_checking = {"on": False}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _empty() -> dict[str, Any]:
    return {"matches": [], "last_check": "", "last_result": {}}


def load(settings: Settings) -> dict[str, Any]:
    path = settings.matches_path
    if not path.exists():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("matches"), list):
        return _empty()
    data.setdefault("last_check", "")
    data.setdefault("last_result", {})
    return data


def _save(settings: Settings, data: dict[str, Any]) -> None:
    # Keep the list from growing forever: drop the oldest dismissed jobs first.
    items = data["matches"]
    if len(items) > MAX_KEEP:
        extra = len(items) - MAX_KEEP
        dismissed = [m for m in items if m.get("status") == "dismissed"]
        dismissed.sort(key=lambda m: m.get("found_at", ""))
        drop = {m["id"] for m in dismissed[:extra]}
        data["matches"] = [m for m in items if m["id"] not in drop]
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    tmp = settings.matches_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(settings.matches_path)
    cloud.in_background(settings, cloud.push_json, "matches")


def _update(settings: Settings, fn) -> Any:
    with _lock:
        data = load(settings)
        result = fn(data)
        _save(settings, data)
        return result


def get(settings: Settings, match_id: str) -> dict[str, Any] | None:
    return next((m for m in load(settings)["matches"] if m.get("id") == match_id), None)


def counts(items: list[dict[str, Any]]) -> dict[str, int]:
    out = {s: 0 for s in STATUSES}
    for m in items:
        out[m.get("status", "new")] = out.get(m.get("status", "new"), 0) + 1
    return out


def _apply_found(match: dict[str, Any], found: jobsites.FoundJob | None) -> None:
    match["looked_up_at"] = _now()
    if found and found.description.strip():
        match.update(
            job_url=found.url,
            source=found.source,
            board=found.board,
            found_title=found.title,
            description=found.description.strip(),
            desc_status="found",
        )
        if not match.get("location") and found.location:
            match["location"] = found.location
    elif match.get("desc_status") != "pasted":
        match["desc_status"] = "missing"


def _new_match(*, title: str, company: str, location: str = "", linkedin_url: str = "",
               linkedin_id: str = "", alert_date: str = "", origin: str = "alert") -> dict[str, Any]:
    if linkedin_id:
        mid = f"li-{linkedin_id}"
    else:
        h = hashlib.sha1(f"{company}|{title}|{linkedin_url}".lower().encode()).hexdigest()[:10]
        mid = f"m-{h}"
    return {
        "id": mid,
        "title": title.strip(),
        "company": company.strip(),
        "location": location.strip(),
        "linkedin_url": linkedin_url.strip(),
        "linkedin_id": linkedin_id,
        "job_url": "",
        "source": "",
        "board": "",
        "found_title": "",
        "description": "",
        "desc_status": "missing",
        "status": "new",
        "origin": origin,
        "alert_date": alert_date,
        "found_at": _now(),
        "looked_up_at": "",
        "application_id": "",
    }


async def _lookup_many(items: list[dict[str, Any]]) -> None:
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=jobsites.TIMEOUT, headers=jobsites.HEADERS, follow_redirects=True) as client:
        async def one(m: dict[str, Any]) -> None:
            async with sem:
                try:
                    found = await jobsites.find_job(m["company"], m["title"], client)
                except Exception as exc:  # noqa: BLE001 — one bad lookup shouldn't stop the rest
                    log.warning("lookup failed for %s: %s", m["id"], exc)
                    found = None
                _apply_found(m, found)

        await asyncio.gather(*(one(m) for m in items))


def checking() -> bool:
    return _checking["on"]


async def check_now(settings: Settings) -> dict[str, Any]:
    """Read new alert emails, look each new job up, and save. Returns a summary."""
    if _checking["on"]:
        return {"ok": True, "message": "Already checking. Give it a minute.", "added": 0}
    _checking["on"] = True
    try:
        return await _check(settings)
    finally:
        _checking["on"] = False


async def _check(settings: Settings) -> dict[str, Any]:
    data = load(settings)
    known = {m.get("linkedin_id") for m in data["matches"] if m.get("linkedin_id")}
    # First check looks back a week; later checks only need the last few days.
    days = 3 if data.get("last_check") else 7
    try:
        jobs, emails = await asyncio.to_thread(alerts.fetch_alert_jobs, settings, days, known)
    except alerts.AlertError as exc:
        result = {"ok": False, "message": str(exc), "added": 0}
        _update(settings, lambda d: d.update(last_check=_now(), last_result=result))
        return result

    new_items = [
        _new_match(title=j.title, company=j.company, location=j.location, linkedin_url=j.linkedin_url,
                   linkedin_id=j.linkedin_id, alert_date=j.alert_date)
        for j in jobs
    ]
    await _lookup_many(new_items)
    found = sum(1 for m in new_items if m["desc_status"] == "found")

    if not emails:
        msg = f'No alert emails in "{settings.gmail_label}" from the last {days} days.'
    elif not new_items:
        msg = f"Read {emails} alert email{'s' if emails != 1 else ''}. No new jobs."
    else:
        msg = (f"Added {len(new_items)} new job{'s' if len(new_items) != 1 else ''}; "
               f"found the full description for {found} on the company site.")
    result = {"ok": True, "message": msg, "added": len(new_items), "emails": emails, "found": found}

    def merge(d: dict[str, Any]) -> None:
        have = {m["id"] for m in d["matches"]}
        d["matches"] = [m for m in new_items if m["id"] not in have] + d["matches"]
        d["last_check"] = _now()
        d["last_result"] = result

    _update(settings, merge)
    return result


async def add_manual(settings: Settings, company: str, title: str, url: str = "") -> dict[str, Any]:
    url = url.strip()
    li = alerts.JOB_LINK.search(url) if url else None
    match = _new_match(
        title=title, company=company,
        linkedin_url=f"https://www.linkedin.com/jobs/view/{li.group(1)}/" if li else "",
        linkedin_id=li.group(1) if li else "", origin="manual",
    )
    if url and not li:
        match["job_url"] = url if re.match(r"^https?://", url, re.I) else "https://" + url
    await _lookup_many([match])

    def add(d: dict[str, Any]) -> dict[str, Any]:
        existing = next((m for m in d["matches"] if m["id"] == match["id"]), None)
        if existing:
            return existing
        d["matches"].insert(0, match)
        return match

    return _update(settings, add)


async def retry_lookup(settings: Settings, match_id: str) -> dict[str, Any] | None:
    m = get(settings, match_id)
    if m is None:
        return None
    await _lookup_many([m])

    def put(d: dict[str, Any]) -> dict[str, Any] | None:
        for i, cur in enumerate(d["matches"]):
            if cur["id"] == match_id:
                for k in ("job_url", "source", "board", "found_title", "description",
                          "desc_status", "location", "looked_up_at"):
                    cur[k] = m.get(k, cur.get(k))
                return cur
        return None

    return _update(settings, put)


def edit(settings: Settings, match_id: str, **changes: Any) -> dict[str, Any] | None:
    """Change status / description / application link on one match."""
    allowed = {"status", "description", "application_id", "job_url"}

    def go(d: dict[str, Any]) -> dict[str, Any] | None:
        for m in d["matches"]:
            if m["id"] != match_id:
                continue
            for k, v in changes.items():
                if k not in allowed or v is None:
                    continue
                if k == "status" and v not in STATUSES:
                    raise ValueError("Unknown status")
                if k == "description":
                    v = str(v).strip()
                    m["desc_status"] = "pasted" if v else "missing"
                m[k] = v
            m["updated_at"] = _now()
            return m
        return None

    return _update(settings, go)


def mark_progress(settings: Settings, match_id: str, status: str, application_id: str = "") -> None:
    """Move a match forward (never backward) after tailoring or saving an application."""
    order = {"new": 0, "dismissed": 0, "tailored": 1, "applied": 2}
    m = get(settings, match_id)
    if not m or order.get(status, 0) <= order.get(m.get("status", "new"), 0):
        if m and application_id and not m.get("application_id"):
            edit(settings, match_id, application_id=application_id)
        return
    edit(settings, match_id, status=status, application_id=application_id or None)


def summary(settings: Settings) -> dict[str, Any]:
    data = load(settings)
    return {
        "counts": counts(data["matches"]),
        "last_check": data.get("last_check", ""),
        "last_result": data.get("last_result", {}),
        "gmail_ready": alerts.gmail_ready(settings),
        "label": settings.gmail_label,
        "checking": checking(),
        "every_hours": settings.matches_check_hours,
    }


# ---------------------------------------------------------------- schedule


def _due(settings: Settings) -> bool:
    last = load(settings).get("last_check")
    if not last:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(last)
    except ValueError:
        return True
    return age.total_seconds() >= settings.matches_check_hours * 3600


async def run_schedule(settings: Settings) -> None:
    """While the app runs, check Gmail every MATCHES_CHECK_HOURS (also catches up after sleep)."""
    if not alerts.gmail_ready(settings) or settings.matches_check_hours <= 0:
        return
    await asyncio.sleep(20)  # let start-up (and the cloud sync) finish first
    while True:
        try:
            if _due(settings):
                result = await check_now(settings)
                log.info("matches check: %s", result.get("message"))
        except Exception:  # noqa: BLE001 — never let the loop die
            log.exception("matches check failed")
        await asyncio.sleep(15 * 60)
