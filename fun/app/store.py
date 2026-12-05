"""Local storage for the Profile (structured roles) and saved applications.

Everything lives under data/ (bind-mounted in Docker, git-ignored), so it stays
on this computer and survives rebuilds.
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import Settings

# ---------------------------------------------------------------- profile


def _clean_str(value: Any) -> str:
    return str(value or "").strip()


def normalize_profile(raw: Any) -> dict[str, Any]:
    """Coerce untrusted JSON into {notes, roles: [{company,title,start,end,location,projects:[{name,details}]}]}."""
    raw = raw if isinstance(raw, dict) else {}
    roles: list[dict[str, Any]] = []
    for r in raw.get("roles") or []:
        if not isinstance(r, dict):
            continue
        projects = []
        for p in r.get("projects") or []:
            if not isinstance(p, dict):
                continue
            proj = {"name": _clean_str(p.get("name")), "details": _clean_str(p.get("details"))}
            if proj["name"] or proj["details"]:
                projects.append(proj)
        role = {
            "company": _clean_str(r.get("company")),
            "title": _clean_str(r.get("title")),
            "start": _clean_str(r.get("start")),
            "end": _clean_str(r.get("end")),
            "location": _clean_str(r.get("location")),
            "projects": projects,
        }
        if role["company"] or role["title"] or projects:
            roles.append(role)
    return {"notes": _clean_str(raw.get("notes")), "roles": roles}


def load_profile(settings: Settings) -> dict[str, Any]:
    path = settings.profile_json_path
    if path.exists():
        try:
            return normalize_profile(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            pass
    # Older versions saved free text to profile.md: carry it over as general notes.
    legacy = settings.profile_path
    notes = legacy.read_text(encoding="utf-8").strip() if legacy.exists() else ""
    return {"notes": notes, "roles": []}


def save_profile(settings: Settings, raw: Any) -> dict[str, Any]:
    profile = normalize_profile(raw)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.profile_json_path.write_text(
        json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return profile


def profile_to_markdown(profile: dict[str, Any]) -> str:
    """Neat, predictable text for the LLM prompt."""
    parts: list[str] = []
    for role in profile.get("roles", []):
        head = " — ".join(x for x in (role["title"], role["company"]) if x) or "Role"
        dates = " – ".join(x for x in (role["start"], role["end"]) if x)
        extra = ", ".join(x for x in (dates, role["location"]) if x)
        parts.append(f"### {head}" + (f" ({extra})" if extra else ""))
        for proj in role["projects"]:
            parts.append(f"#### {proj['name'] or 'Project'}")
            if proj["details"]:
                parts.append(proj["details"])
        parts.append("")
    if profile.get("notes"):
        parts.append("### General notes")
        parts.append(profile["notes"])
    return "\n".join(parts).strip()


# ----------------------------------------------------------- applications

_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9-]{0,40}$")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:40].strip("-")


def valid_app_id(app_id: str) -> bool:
    return bool(_ID_RE.match(app_id))


def save_application(
    settings: Settings,
    *,
    company: str,
    role: str,
    url: str,
    job_description: str,
    output_files: list[str],
) -> dict[str, Any]:
    url = url.strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    now = datetime.now(timezone.utc)
    app_id = f"{now.strftime('%Y%m%d-%H%M%S')}-{_slug(company + ' ' + role)}"
    folder = settings.applications_dir / app_id
    folder.mkdir(parents=True, exist_ok=False)

    # Copy the exact files used, so later edits to outputs don't change the record.
    copied: list[str] = []
    for name in output_files:
        src = settings.output_dir / name
        if name and Path(name).name == name and src.is_file():
            shutil.copy2(src, folder / name)
            copied.append(name)

    (folder / "job-description.txt").write_text(job_description.strip() + "\n", encoding="utf-8")
    meta = {
        "id": app_id,
        "company": company.strip(),
        "role": role.strip(),
        "url": url,
        "applied_on": now.strftime("%Y-%m-%d"),
        "files": copied,
    }
    (folder / "application.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return meta


def list_applications(settings: Settings) -> list[dict[str, Any]]:
    root = settings.applications_dir
    if not root.is_dir():
        return []
    apps = []
    for folder in sorted(root.iterdir(), reverse=True):
        meta_path = folder / "application.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        jd_path = folder / "job-description.txt"
        files = meta.get("files") or []
        pick = lambda pre, ext: next((f for f in files if f.startswith(pre) and f.endswith(ext)), "")
        meta["resume_pdf"] = pick("resume-", ".pdf")
        meta["resume_tex"] = pick("resume-", ".tex")
        meta["cover"] = pick("cover-letter-", ".md")
        meta["job_description"] = jd_path.read_text(encoding="utf-8") if jd_path.exists() else ""
        apps.append(meta)
    return apps


def delete_application(settings: Settings, app_id: str) -> bool:
    """Remove a saved application's folder. Returns False if it doesn't exist."""
    if not valid_app_id(app_id):
        raise ValueError("Invalid application id")
    root = settings.applications_dir.resolve()
    folder = (root / app_id).resolve()
    if folder.parent != root or not folder.is_dir():
        return False
    shutil.rmtree(folder)
    return True
