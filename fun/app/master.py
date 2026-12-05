"""Master resume: PDF preview, saved versions, and importing a PDF / Word file.

Plain-words overview:
- The active master resume is still data/experience_bank.yaml. Everything that
  builds resumes reads that file, so nothing else had to change.
- data/master_versions.json keeps every saved master resume (the original one
  plus any you upload). Switching versions copies the chosen one into
  experience_bank.yaml. Nothing is thrown away until you delete it.
- An upload is first turned into a *draft* (data/master_draft.json). You look
  it over, then choose to use it, keep it for later, or discard it.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import yaml

from app import cloud
from app.config import Settings
from app.llm import complete
from app.render import render_full_resume
from app.store import MasterError, master_summary, save_master

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
KNOWN_FLAGS = ["public_safe", "check", "todo", "pre_launch", "send_after_ga"]
SENSITIVE_FLAGS = ("pre_launch", "send_after_ga")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(text: str, fallback: str = "item") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s[:40].strip("-") or fallback


# ------------------------------------------------------------ reading files


class ImportError_(ValueError):
    """Shown to the person as-is."""


def extract_text(filename: str, data: bytes) -> str:
    """Plain text (plus any web links) from a PDF or Word file."""
    name = (filename or "").lower()
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImportError_("That file is over 8 MB. Try a smaller PDF or Word file.")
    if name.endswith(".pdf") or data[:5] == b"%PDF-":
        text, links = _pdf_text(data)
    elif name.endswith(".docx") or data[:2] == b"PK":
        text, links = _docx_text(data)
    elif name.endswith(".doc"):
        raise ImportError_("Old .doc files aren't supported. In Word, use Save As → .docx (or PDF) and upload that.")
    else:
        raise ImportError_("Upload a PDF (.pdf) or Word (.docx) file.")

    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(re.sub(r"\s", "", text)) < 80:
        raise ImportError_(
            "Couldn't find text in that file. If it's a scan or a picture of a resume, "
            "export it from Word or Google Docs as a PDF instead."
        )
    extra = [u for u in dict.fromkeys(links) if u.lower().replace("mailto:", "") not in text.lower()]
    if extra:
        text += "\n\nLinks found in the file:\n" + "\n".join(extra)
    return text


def _pdf_text(data: bytes) -> tuple[str, list[str]]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:  # noqa: BLE001
                raise ImportError_("That PDF is password-protected. Remove the password and try again.") from exc
        pages, links = [], []
        for page in reader.pages:
            pages.append(page.extract_text() or "")
            for annot in page.get("/Annots") or []:
                try:
                    uri = annot.get_object().get("/A", {}).get("/URI")
                except Exception:  # noqa: BLE001
                    uri = None
                if uri:
                    links.append(str(uri))
        return "\n\n".join(pages), links
    except ImportError_:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ImportError_(f"Couldn't read that PDF ({exc.__class__.__name__}).") from exc


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(data: bytes) -> tuple[str, list[str]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        root = ElementTree.fromstring(zf.read("word/document.xml"))
    except Exception as exc:  # noqa: BLE001
        raise ImportError_("Couldn't read that Word file. Make sure it's a .docx.") from exc
    lines = []
    for para in root.iter(_W + "p"):
        bits = []
        for node in para.iter():
            if node.tag == _W + "t" and node.text:
                bits.append(node.text)
            elif node.tag == _W + "tab":
                bits.append("\t")
            elif node.tag in (_W + "br", _W + "cr"):
                bits.append("\n")
        line = "".join(bits).strip()
        style = para.find(f"{_W}pPr/{_W}pStyle")
        is_list = para.find(f"{_W}pPr/{_W}numPr") is not None or (
            style is not None and "list" in (style.get(_W + "val") or "").lower()
        )
        if line:
            lines.append(("• " if is_list else "") + line)
    links = []
    try:
        rels = ElementTree.fromstring(zf.read("word/_rels/document.xml.rels"))
        for rel in rels:
            if rel.get("TargetMode") == "External" and rel.get("Target", "").startswith(("http", "mailto")):
                links.append(rel.get("Target"))
    except KeyError:
        pass
    return "\n".join(lines), links


# ----------------------------------------------------- converting with the AI

CONVERT_SYSTEM = """You convert a resume into a YAML "experience bank" for a resume tool.

HONESTY (non-negotiable):
- Copy facts only from the resume text. Never invent or "improve" employers,
  titles, dates, locations, metrics, tools, degrees or links.
- Keep each bullet's wording as close to the original as possible (fix only
  broken line-wrapping or hyphenation from the PDF).
- If something is unclear (a garbled date, a bullet that may belong to another
  job, a number you can't read), still include it but add `check` to its flags
  and a short `notes:` saying what to confirm.
- Leave a field as "" rather than guessing.

OUTPUT: only YAML, no code fences, no commentary. Use exactly this shape
(omit `projects` / `skills` if the resume has none):

profile:
  name: Full Name
  email: name@example.com
  phone: ""
  location: ""
  links:
    - label: LinkedIn
      url: https://linkedin.com/in/...
education:
  - school: School Name
    location: City, ST
    degree: Degree and major
    start: ""
    end: May 2024
    details: []            # e.g. GPA, honors, coursework lines, as written
roles:
  - id: company-short-title     # lowercase-with-dashes, unique
    company: Company
    location: City, ST
    title: Job Title
    start: Jan 2023
    end: Present
    bullets:
      - id: company-short-topic # unique
        text: >-
          Bullet text as written.
        flags: [public_safe]     # or [check] with notes when unsure
projects:
  - id: project-name
    name: Project Name
    tech: Tools listed with it, if any
    start: ""
    end: ""
    bullets:
      - id: project-topic
        text: >-
          Bullet text.
        flags: [public_safe]
skills:
  - category: Languages
    items: Python, SQL

Use `public_safe` for bullets copied cleanly. Use only the flags public_safe
and check. Volunteer work, research and internships go under roles."""


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
        t = re.sub(r"\n?```\s*$", "", t)
    return t.strip()


async def convert_text(settings: Settings, text: str, filename: str) -> dict[str, Any]:
    """Resume text -> experience bank dict (not yet saved)."""
    if settings.mock_llm:
        bank = mock_convert(text)
    else:
        raw = (
            await complete(
                settings,
                CONVERT_SYSTEM,
                f"## Resume text (from {Path(filename).name})\n\n{text}",
                max_tokens=16000,
            )
        ).text
        try:
            bank = yaml.safe_load(_strip_fences(raw))
        except yaml.YAMLError as exc:
            raise ImportError_("The AI's answer wasn't readable. Try the upload again.") from exc
    bank = normalize_bank(bank)
    flag_unsupported(bank, text)
    if not bank["roles"] and not bank.get("projects"):
        raise ImportError_("Couldn't find any jobs in that file. Is it a resume?")
    return bank


_BULLET_RE = re.compile(r"^\s*([•●▪◦‣∙·\-\*–]|\d+\.)\s+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:linkedin\.com|github\.com)/[^\s|,]+|https?://[^\s|,]+", re.I)
_SECTION_RE = re.compile(r"^(experience|work experience|professional experience|education|skills|projects|technical skills)\b", re.I)


def mock_convert(text: str) -> dict[str, Any]:
    """Offline stand-in for the AI (MOCK_LLM=1): a simple, literal reading.

    Everything it finds is marked `check`, since it only guesses structure.
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    name = lines[0] if lines else "Your Name"
    email = (_EMAIL_RE.search(text) or [""])[0]
    links = []
    seen: set[str] = set()
    for url in dict.fromkeys(m.group(0).rstrip(".") for m in _URL_RE.finditer(text)):
        key = re.sub(r"^(https?://)?(www\.)?", "", url.lower()).rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        label = "LinkedIn" if "linkedin" in url.lower() else "GitHub" if "github" in url.lower() else "Website"
        links.append({"label": label, "url": url if url.startswith("http") else "https://" + url})

    roles: list[dict[str, Any]] = []
    section = ""
    header: list[str] = []
    for line in lines[1:]:
        if _SECTION_RE.match(line) and len(line) < 40:
            section = line.lower()
            header = []
            continue
        if "education" in section or "skill" in section:
            continue
        if _BULLET_RE.match(line):
            if not roles or header:
                company = header[0] if header else "Imported role"
                title = header[1] if len(header) > 1 else ""
                roles.append({"company": company, "title": title, "bullets": []})
                header = []
            roles[-1]["bullets"].append(_BULLET_RE.sub("", line))
        elif roles and roles[-1]["bullets"] and not header and line[:1].islower():
            # Wrapped continuation of the previous bullet.
            roles[-1]["bullets"][-1] += " " + line
        else:
            header.append(line)

    bank_roles = []
    for i, r in enumerate(roles):
        rid = _slug(r["company"], f"role-{i + 1}")
        bank_roles.append(
            {
                "id": rid,
                "company": r["company"],
                "location": "",
                "title": r["title"],
                "start": "",
                "end": "",
                "bullets": [
                    {"id": f"{rid}-{j + 1}", "text": b, "flags": ["check"],
                     "notes": "Offline test import: confirm this bullet belongs to this job."}
                    for j, b in enumerate(r["bullets"])
                ],
            }
        )
    return {
        "profile": {"name": name, "email": email, "links": links},
        "education": [],
        "roles": bank_roles,
    }


def _str(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _flags(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [f for f in (v or []) if f in KNOWN_FLAGS]


def _bullets(raw: Any, prefix: str, used: set[str]) -> list[dict[str, Any]]:
    out = []
    for i, b in enumerate(raw or []):
        if isinstance(b, str):
            b = {"text": b}
        if not isinstance(b, dict) or not _str(b.get("text")):
            continue
        bid = _unique(_slug(b.get("id") or f"{prefix}-{i + 1}"), used)
        item: dict[str, Any] = {"id": bid, "text": " ".join(_str(b["text"]).split())}
        item["flags"] = _flags(b.get("flags")) or ["check"]
        if _str(b.get("notes")):
            item["notes"] = _str(b["notes"])
        alts = _bullets(b.get("alternates"), bid + "-alt", used)
        if alts:
            item["alternates"] = alts
        out.append(item)
    return out


def _unique(base: str, used: set[str]) -> str:
    candidate, n = base, 2
    while candidate in used:
        candidate = f"{base}-{n}"
        n += 1
    used.add(candidate)
    return candidate


def normalize_bank(raw: Any) -> dict[str, Any]:
    """Coerce an AI answer into the bank shape, dropping anything unexpected."""
    if not isinstance(raw, dict):
        raise ImportError_("The AI's answer wasn't in the expected shape. Try the upload again.")
    used: set[str] = set()
    person = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
    profile: dict[str, Any] = {"name": _str(person.get("name"))}
    for key in ("email", "phone", "location"):
        if _str(person.get(key)):
            profile[key] = _str(person[key])
    links = [
        {"label": _str(l.get("label")) or "Link", "url": _str(l.get("url"))}
        for l in person.get("links") or []
        if isinstance(l, dict) and _str(l.get("url"))
    ]
    if links:
        profile["links"] = links

    education = []
    for ed in raw.get("education") or []:
        if not isinstance(ed, dict) or not (_str(ed.get("school")) or _str(ed.get("degree"))):
            continue
        entry = {k: _str(ed.get(k)) for k in ("school", "location", "degree", "start", "end")}
        entry = {k: v for k, v in entry.items() if v or k in ("school", "degree")}
        details = [_str(d.get("text") if isinstance(d, dict) else d) for d in ed.get("details") or []]
        if any(details):
            entry["details"] = [d for d in details if d]
        education.append(entry)

    def entries(items: Any, kind: str, fields: tuple[str, ...]) -> list[dict[str, Any]]:
        out = []
        for i, r in enumerate(items or []):
            if not isinstance(r, dict):
                continue
            label = _str(r.get("company") or r.get("name"))
            rid = _unique(_slug(r.get("id") or label, f"{kind}-{i + 1}"), used)
            entry: dict[str, Any] = {"id": rid}
            for f in fields:
                entry[f] = _str(r.get(f))
            entry["bullets"] = _bullets(r.get("bullets"), rid, used)
            if label or entry["bullets"]:
                out.append(entry)
        return out

    bank: dict[str, Any] = {
        "profile": profile,
        "education": education,
        "roles": entries(raw.get("roles"), "role", ("company", "location", "title", "start", "end")),
    }
    projects = entries(raw.get("projects"), "project", ("name", "tech", "start", "end"))
    if projects:
        bank["projects"] = projects
    skills = []
    for s in raw.get("skills") or []:
        if isinstance(s, dict) and s.get("items"):
            items = s["items"]
            items = ", ".join(_str(i) for i in items) if isinstance(items, list) else _str(items)
            skills.append({"category": _str(s.get("category")) or "Skills", "items": items})
    if skills:
        bank["skills"] = skills
    return bank


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9%$.]+", "", s.lower())


def flag_unsupported(bank: dict[str, Any], source: str) -> None:
    """Safety net: mark anything the AI may have made up so you check it.

    - a bullet with a number that isn't in the uploaded file
    - a company or title that isn't in the uploaded file
    """
    src = _norm(source)
    src_numbers = {n.rstrip(".") for n in re.findall(r"\d[\d.]*", source.replace(",", ""))}

    def mark(item: dict[str, Any], why: str) -> None:
        flags = [f for f in item.get("flags") or [] if f != "public_safe"]
        if "check" not in flags:
            flags.insert(0, "check")
        item["flags"] = flags
        item["notes"] = (item.get("notes", "") + " " + why).strip()

    for group in ("roles", "projects"):
        for entry in bank.get(group) or []:
            entry.pop("check_note", None)
            for field in ("company", "title", "name"):
                val = entry.get(field)
                if val and _norm(val) and _norm(val) not in src:
                    entry["check_note"] = (entry.get("check_note", "") + f" {field.title()} wasn't found word-for-word in the file.").strip()
            for b in entry.get("bullets") or []:
                nums = {n.rstrip(".") for n in re.findall(r"\d[\d.]*", b["text"].replace(",", ""))}
                missing = sorted(n for n in nums if n and n not in src_numbers)
                if missing:
                    mark(b, f"Number(s) {', '.join(missing)} not found in the uploaded file.")


def bank_to_yaml(bank: dict[str, Any], header: str = "") -> str:
    body = yaml.safe_dump(bank, sort_keys=False, allow_unicode=True, width=88)
    return (header.rstrip() + "\n\n" if header else "") + body


def flag_counts(text: str) -> dict[str, int]:
    try:
        bank = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}
    counts = {f: 0 for f in KNOWN_FLAGS}

    def walk(bullets: Any) -> None:
        for b in bullets or []:
            if isinstance(b, dict):
                for f in _flags(b.get("flags")):
                    counts[f] += 1
                walk(b.get("alternates"))

    for group in ("roles", "projects"):
        for entry in bank.get(group) or [] if isinstance(bank, dict) else []:
            if isinstance(entry, dict):
                walk(entry.get("bullets"))
    return counts


def parse(text: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


# ------------------------------------------------------------- saved versions


def _versions_path(settings: Settings) -> Path:
    return settings.data_dir / "master_versions.json"


def _draft_path(settings: Settings) -> Path:
    return settings.data_dir / "master_draft.json"


def _bank_text(settings: Settings) -> str:
    p = settings.experience_bank_path
    return p.read_text(encoding="utf-8") if p.exists() else ""


def load_versions(settings: Settings) -> dict[str, Any]:
    """All saved master resumes. The active one always matches experience_bank.yaml."""
    path = _versions_path(settings)
    try:
        store = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(store, dict) or not isinstance(store.get("versions"), list):
            raise ValueError
    except (OSError, ValueError):
        store = {"active": "", "versions": []}
    current = _bank_text(settings)
    versions = [v for v in store["versions"] if isinstance(v, dict) and v.get("id")]
    active = next((v for v in versions if v["id"] == store.get("active")), None)
    if active is None and current:
        match = next((v for v in versions if v.get("text") == current), None)
        if match:
            active = match
        else:
            active = {
                "id": _unique("original", {v["id"] for v in versions}),
                "name": "Original",
                "source": "experience_bank.yaml",
                "created": _now(),
                "text": current,
            }
            versions.insert(0, active)
    if active is not None and current:
        active["text"] = current
    return {"active": active["id"] if active else "", "versions": versions}


def _write_versions(settings: Settings, store: dict[str, Any]) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    _versions_path(settings).write_text(
        json.dumps(store, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    cloud.in_background(settings, cloud.push_json, "master_versions")


def remember_active(settings: Settings) -> None:
    """Call after the bank was edited by hand, so its saved version matches."""
    _write_versions(settings, load_versions(settings))


def version_summaries(settings: Settings) -> list[dict[str, Any]]:
    store = load_versions(settings)
    out = []
    for v in store["versions"]:
        s = master_summary(v.get("text", ""))
        flags = flag_counts(v.get("text", ""))
        out.append(
            {
                "id": v["id"],
                "name": v.get("name") or v["id"],
                "source": v.get("source", ""),
                "created": v.get("created", ""),
                "active": v["id"] == store["active"],
                "roles": s["roles"],
                "bullets": s["bullets"],
                "check": flags.get("check", 0),
                "sensitive": sum(flags.get(f, 0) for f in SENSITIVE_FLAGS),
            }
        )
    return out


def get_version_text(settings: Settings, version_id: str) -> str | None:
    store = load_versions(settings)
    v = next((v for v in store["versions"] if v["id"] == version_id), None)
    return v.get("text") if v else None


def activate_version(settings: Settings, version_id: str) -> dict[str, Any]:
    store = load_versions(settings)
    target = next((v for v in store["versions"] if v["id"] == version_id), None)
    if target is None:
        raise MasterError("That saved version doesn't exist anymore.")
    # The current one is already safe in the list (load_versions copied it in).
    _write_versions(settings, store)
    save_master(settings, target["text"])
    store["active"] = target["id"]
    _write_versions(settings, store)
    return {"name": target.get("name")}


def delete_version(settings: Settings, version_id: str) -> None:
    store = load_versions(settings)
    if version_id == store["active"]:
        raise MasterError("That's the one in use. Switch to another version first.")
    before = len(store["versions"])
    store["versions"] = [v for v in store["versions"] if v["id"] != version_id]
    if len(store["versions"]) == before:
        raise MasterError("That saved version doesn't exist anymore.")
    _write_versions(settings, store)


def rename_version(settings: Settings, version_id: str, name: str) -> None:
    store = load_versions(settings)
    for v in store["versions"]:
        if v["id"] == version_id:
            v["name"] = name.strip()[:80] or v["name"]
            _write_versions(settings, store)
            return
    raise MasterError("That saved version doesn't exist anymore.")


# --------------------------------------------------------------- drafts


def save_draft(settings: Settings, bank: dict[str, Any], filename: str) -> dict[str, Any]:
    header = (
        f"# Master resume imported from {Path(filename).name} on {_now()[:10]}.\n"
        "# Items flagged `check` need a look before you send anything.\n"
        "# Flags: public_safe, check, todo, pre_launch, send_after_ga (see the original bank for meanings)."
    )
    draft = {"filename": Path(filename).name, "created": _now(), "text": bank_to_yaml(bank, header)}
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    _draft_path(settings).write_text(json.dumps(draft, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return draft


def load_draft(settings: Settings) -> dict[str, Any] | None:
    try:
        draft = json.loads(_draft_path(settings).read_text(encoding="utf-8"))
        return draft if isinstance(draft, dict) and draft.get("text") else None
    except (OSError, ValueError):
        return None


def discard_draft(settings: Settings) -> None:
    _draft_path(settings).unlink(missing_ok=True)


def accept_draft(settings: Settings, name: str, activate: bool, text: str | None = None) -> dict[str, Any]:
    draft = load_draft(settings)
    if draft is None:
        raise MasterError("Nothing to save: upload a resume first.")
    text = text if text is not None else draft["text"]
    if not isinstance(parse(text).get("roles"), list):
        raise MasterError("Not saved: the master resume needs a 'roles:' list.")
    store = load_versions(settings)
    vid = _unique(_slug(name or Path(draft["filename"]).stem, "upload"), {v["id"] for v in store["versions"]})
    store["versions"].append(
        {
            "id": vid,
            "name": (name or Path(draft["filename"]).stem).strip()[:80],
            "source": draft["filename"],
            "created": _now(),
            "text": text,
        }
    )
    _write_versions(settings, store)
    discard_draft(settings)
    if activate:
        activate_version(settings, vid)
    return {"id": vid}


def review_info(settings: Settings, text: str) -> dict[str, Any]:
    """What to show on the review screen: the parsed resume plus warnings."""
    bank = parse(text)
    current = flag_counts(_bank_text(settings))
    new = flag_counts(text)
    warnings = []
    if new.get("check"):
        warnings.append(
            f"{new['check']} item{'s' if new['check'] != 1 else ''} marked “check”: the importer wasn't sure. "
            "They're highlighted below. Fix them later under Advanced."
        )
    lost = sum(current.get(f, 0) for f in SENSITIVE_FLAGS)
    if lost:
        warnings.append(
            f"Your current master resume has {lost} confidentiality note{'s' if lost != 1 else ''} "
            "(pre-launch / send-after-GA wording). An uploaded file can't carry those, so the new "
            "version won't have them. Your current version stays saved and you can switch back any time."
        )
    flagged_entries = [
        e for g in ("roles", "projects") for e in bank.get(g) or [] if isinstance(e, dict) and e.get("check_note")
    ]
    if flagged_entries:
        warnings.append(f"{len(flagged_entries)} job/project name{'s' if len(flagged_entries) != 1 else ''} didn't match the file exactly.")
    return {"bank": bank, "warnings": warnings, **master_summary(text)}


# ------------------------------------------------------------- PDF preview


def preview_tex_name(settings: Settings, text: str) -> str:
    template = settings.resume_template_path.read_text(encoding="utf-8")
    digest = hashlib.sha256((text + "\0" + template).encode("utf-8")).hexdigest()[:12]
    return f"master-preview-{digest}.tex"


def write_preview_tex(settings: Settings, text: str) -> Path:
    """LaTeX for a master resume (all roles, safe wording) under data/output/."""
    bank = parse(text)
    if not bank:
        raise MasterError("The master resume's format is broken, so it can't be previewed. Open Advanced to fix it.")
    template = settings.resume_template_path.read_text(encoding="utf-8")
    tex = render_full_resume(template, bank)
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    path = settings.output_dir / preview_tex_name(settings, text)
    path.write_text(tex, encoding="utf-8")
    # Keep the output folder tidy: only the few newest previews stay.
    old = sorted(settings.output_dir.glob("master-preview-*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in old[6:]:
        stale.unlink(missing_ok=True)
        stale.with_suffix(".tex").unlink(missing_ok=True)
    return path
