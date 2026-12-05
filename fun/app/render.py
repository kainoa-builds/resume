"""Turn the master resume (experience bank) into LaTeX, without any AI.

Used for:
- the PDF preview of the master resume on the Tailor page,
- filling the template's heading, education, skills and projects from the
  bank (so a different person's uploaded resume shows their own name), and
- the offline MOCK_LLM resume.

Bullets with check / send_after_ga flags use their safer alternate wording,
the same way the mock resume always has.
"""

from __future__ import annotations

import re
from typing import Any

HEADING_MARK = "% --- TAILOR: heading ---"
EDUCATION_MARK = "% --- TAILOR: education ---"
SKILLS_MARK = "% --- TAILOR: skills ---"
PROJECTS_MARK = "% --- TAILOR: projects ---"
EXPERIENCE_MARK = "% --- TAILOR: emit selected \\resumeSubheading blocks here ---"


def escape_tex(text: Any) -> str:
    repl = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
        "|": r"\textbar{}",
        "<": r"\textless{}",
        ">": r"\textgreater{}",
    }
    return "".join(repl.get(ch, ch) for ch in str(text or ""))


def _escape_url(url: str) -> str:
    return url.replace("\\", "").replace("%", r"\%").replace("#", r"\#").replace("{", "").replace("}", "")


def _display_url(url: str) -> str:
    shown = re.sub(r"^(https?://)?(www\.)?", "", url.strip(), flags=re.I)
    return shown.rstrip("/")


def _dates(item: dict[str, Any]) -> str:
    start = str(item.get("start") or "").strip()
    end = str(item.get("end") or "").strip()
    if start and end:
        return f"{start} -- {end}"
    return start or end


def pick_bullet_text(bullet: dict[str, Any]) -> str | None:
    """Safest usable wording for a bullet, or None to leave it out."""
    if isinstance(bullet, str):
        return bullet
    flags = set(bullet.get("flags") or [])
    alternates = bullet.get("alternates") or []

    if "send_after_ga" in flags or "check" in flags:
        for alt in alternates:
            alt_flags = set(alt.get("flags") or [])
            if "pre_launch" in alt_flags or "public_safe" in alt_flags:
                return alt.get("text")
        if "send_after_ga" in flags:
            return None
    return bullet.get("text")


def _items(bullets: list[Any]) -> list[str]:
    out = []
    for bullet in bullets or []:
        text = pick_bullet_text(bullet)
        if text and str(text).strip():
            out.append(f"    \\resumeItem{{{escape_tex(str(text).strip())}}}")
    return out


def role_block(role: dict[str, Any]) -> str:
    extra = role.get("extra") or {}
    dates = _dates(role)
    if extra.get("latex_company_line"):
        # Hand-written LaTeX lines (e.g. a role with a link in its title).
        company_arg = extra["latex_company_line"]
        location_arg = extra.get("latex_date_line") or escape_tex(dates)
        title_arg = extra.get("latex_title_line") or escape_tex(role.get("title"))
        date_arg = ""
    else:
        company_arg = escape_tex(role.get("company"))
        location_arg = escape_tex(role.get("location"))
        title_arg = escape_tex(role.get("title"))
        date_arg = escape_tex(dates)

    items = _items(role.get("bullets") or [])
    if not items:
        return ""
    return (
        "\\resumeSubheading\n"
        f"  {{{company_arg}}}{{{location_arg}}}\n"
        f"  {{{title_arg}}}{{{date_arg}}}\n"
        "  \\resumeItemListStart\n"
        + "\n".join(items)
        + "\n  \\resumeItemListEnd"
    )


def heading_block(bank: dict[str, Any]) -> str:
    person = bank.get("profile") if isinstance(bank.get("profile"), dict) else {}
    name = escape_tex(person.get("name") or "Your Name")
    parts: list[str] = []
    if person.get("phone"):
        parts.append(escape_tex(person["phone"]))
    if person.get("location"):
        parts.append(escape_tex(person["location"]))
    if person.get("email"):
        email = str(person["email"]).strip()
        parts.append(f"\\href{{mailto:{_escape_url(email)}}}{{\\underline{{{escape_tex(email)}}}}}")
    for link in person.get("links") or []:
        if not isinstance(link, dict) or not link.get("url"):
            continue
        url = str(link["url"]).strip()
        if not re.match(r"^[a-z]+://", url, re.I):
            url = "https://" + url
        parts.append(f"\\href{{{_escape_url(url)}}}{{\\underline{{{escape_tex(_display_url(url))}}}}}")
    contact = " $|$\n    ".join(parts)
    return (
        "\\begin{center}\n"
        f"    \\textbf{{\\Huge \\scshape {name}}} \\\\ \\vspace{{1pt}}\n"
        f"    \\small {contact}\n"
        "\\end{center}"
    )


def education_block(bank: dict[str, Any]) -> str:
    entries = []
    for ed in bank.get("education") or []:
        if not isinstance(ed, dict):
            continue
        block = (
            "    \\resumeSubheading\n"
            f"      {{{escape_tex(ed.get('school'))}}}{{{escape_tex(ed.get('location'))}}}\n"
            f"      {{{escape_tex(ed.get('degree'))}}}{{{escape_tex(_dates(ed))}}}"
        )
        items = _items(ed.get("details") or [])
        if items:
            block += "\n  \\resumeItemListStart\n" + "\n".join(items) + "\n  \\resumeItemListEnd"
        entries.append(block)
    if not entries:
        return ""
    return (
        "\\section{Education}\n"
        "  \\resumeSubHeadingListStart\n"
        + "\n".join(entries)
        + "\n  \\resumeSubHeadingListEnd"
    )


def projects_block(bank: dict[str, Any]) -> str:
    entries = []
    for proj in bank.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        items = _items(proj.get("bullets") or [])
        title = f"\\textbf{{{escape_tex(proj.get('name'))}}}"
        if proj.get("tech"):
            title += f" $|$ \\emph{{{escape_tex(proj['tech'])}}}"
        block = f"    \\resumeProjectHeading\n      {{{title}}}{{{escape_tex(_dates(proj))}}}"
        if items:
            block += "\n  \\resumeItemListStart\n" + "\n".join(items) + "\n  \\resumeItemListEnd"
        entries.append(block)
    if not entries:
        return ""
    return (
        "\\section{Projects}\n"
        "  \\resumeSubHeadingListStart\n"
        + "\n".join(entries)
        + "\n  \\resumeSubHeadingListEnd"
    )


def skills_block(bank: dict[str, Any]) -> str:
    lines = []
    for group in bank.get("skills") or []:
        if not isinstance(group, dict) or not group.get("items"):
            continue
        items = group["items"]
        if isinstance(items, list):
            items = ", ".join(str(i) for i in items)
        label = escape_tex(group.get("category") or "Skills")
        lines.append(f"     \\textbf{{{label}}}{{: {escape_tex(items)}}}")
    if not lines:
        return ""
    return (
        "\\section{Skills}\n"
        " \\begin{itemize}[leftmargin=0.15in, label={}]\n"
        "    \\small{\\item{\n"
        + " \\\\\n".join(lines)
        + "\n    }}\n"
        " \\end{itemize}"
    )


def fill_template(template: str, bank: dict[str, Any]) -> str:
    """Put the person's heading, education, skills and projects into the template.

    Templates without the markers are returned unchanged (older custom templates
    keep working; the AI still fills them as before).
    """
    out = template
    for mark, block in (
        (HEADING_MARK, heading_block(bank)),
        (EDUCATION_MARK, education_block(bank)),
        (SKILLS_MARK, skills_block(bank)),
        (PROJECTS_MARK, projects_block(bank)),
    ):
        if mark in out:
            # Function replacement so backslashes in LaTeX aren't treated as escapes.
            out = out.replace(mark, block)
    return out


def render_full_resume(template: str, bank: dict[str, Any]) -> str:
    """Whole master resume as LaTeX: every role, safe wording."""
    filled = fill_template(template, bank)
    blocks = [b for b in (role_block(r) for r in bank.get("roles") or [] if isinstance(r, dict)) if b]
    # Drop the EXAMPLE ROLE SHAPE comment block before inserting roles.
    filled = re.sub(
        r"\n\s*% EXAMPLE ROLE SHAPE.*?(?=\n\s*% --- TAILOR)",
        "\n",
        filled,
        count=1,
        flags=re.S,
    )
    if EXPERIENCE_MARK not in filled:
        raise RuntimeError("resume_template.tex is missing the TAILOR experience marker")
    return filled.replace(EXPERIENCE_MARK, "\n\n".join(blocks))
