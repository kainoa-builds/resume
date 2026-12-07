"""Compare a tailored resume (LaTeX) with the master resume, without any AI.

Feeds the "What changed" box on the Tailor page. Everything here is plain text
matching: each tailored bullet is paired with the closest master bullet, and
the rest falls out of that (kept, reworded, dropped, not in the master).

It also flags things worth a second look before sending: bullets that don't
come from the master resume, numbers that appear in no source, and skills or
job titles the master resume doesn't have.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from app.render import pick_bullet_text

KEPT = 0.97  # word-for-word (or near enough)
REWORDED = 0.5  # same bullet, different wording
FROM_PROFILE = 0.6  # share of a new bullet's words found in the profile


# ---------- LaTeX -> plain text ----------


def _read_group(s: str, i: int) -> tuple[str, int] | None:
    """Read a {...} group starting at s[i] (after spaces). Returns (inside, end)."""
    while i < len(s) and s[i] in " \t\r\n":
        i += 1
    if i >= len(s) or s[i] != "{":
        return None
    depth = 0
    j = i
    while j < len(s):
        ch = s[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1 : j], j + 1
        j += 1
    return s[i + 1 :], len(s)


def _strip_comments(tex: str) -> str:
    return "\n".join(re.sub(r"(?<!\\)%.*", "", line) for line in tex.splitlines())


def _unwrap(tex: str, command: str, keep: int) -> str:
    """Replace \\command{a}{b}... with its argument number `keep` (0-based)."""
    out, i = [], 0
    pattern = re.compile(r"\\" + command + r"\b\*?")
    while True:
        m = pattern.search(tex, i)
        if not m:
            out.append(tex[i:])
            return "".join(out)
        out.append(tex[i : m.start()])
        j, args = m.end(), []
        for _ in range(keep + 1):
            g = _read_group(tex, j)
            if g is None:
                break
            args.append(g[0])
            j = g[1]
        out.append(args[keep] if len(args) > keep else "")
        i = j


def plain(tex: str) -> str:
    """Readable text from a bit of LaTeX (a bullet, a heading line)."""
    t = tex
    for cmd, keep in (("href", 1), ("textcolor", 1), ("color", 0)):
        t = _unwrap(t, cmd, keep)
    t = t.replace("$|$", "|")
    t = re.sub(r"\\(textbackslash)\{\}", r"\\", t)
    t = re.sub(r"\\textasciitilde\{\}", "~", t)
    t = t.replace("\\$", "\x00")  # keep real dollar signs; bare $ is math mode
    t = re.sub(r"\\([&%#_{}])", r"\1", t)
    t = t.replace("---", "—").replace("--", "–").replace("~", " ")
    t = re.sub(r"\\[a-zA-Z]+\*?", " ", t)  # \textbf, \emph, \small, ...
    t = t.replace("{", "").replace("}", "").replace("$", "").replace("\x00", "$")
    return re.sub(r"\s+", " ", t).strip()


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9$%+.]+", text.lower().replace(",", ""))


def _norm(text: str) -> str:
    return " ".join(_words(text))


def similarity(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    return SequenceMatcher(None, wa, wb, autojunk=False).ratio()


def word_diff(before: str, after: str) -> list[list[str]]:
    """Word-level diff: [["=", "same words"], ["-", "removed"], ["+", "added"]]."""
    a, b = before.split(), after.split()
    key = lambda w: re.sub(r"[^\w$%+]", "", w.lower())  # noqa: E731
    sm = SequenceMatcher(None, [key(w) for w in a], [key(w) for w in b], autojunk=False)
    ops: list[list[str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            ops.append(["=", " ".join(b[j1:j2])])
            continue
        if i2 > i1:
            ops.append(["-", " ".join(a[i1:i2])])
        if j2 > j1:
            ops.append(["+", " ".join(b[j1:j2])])
    return ops


# ---------- Reading the tailored resume ----------

_TOKEN = re.compile(r"\\(section|resumeSubheading|resumeProjectHeading|resumeItem|resumeSubItem)\b(\*?)")
_ARGS = {"section": 1, "resumeSubheading": 4, "resumeProjectHeading": 2, "resumeItem": 1, "resumeSubItem": 1}


def parse_tailored(tex: str) -> dict[str, Any]:
    """Sections, roles/projects with their bullets, and skills from tailored LaTeX."""
    body = _strip_comments(tex)
    start = body.find("\\begin{document}")
    if start >= 0:
        body = body[start:]

    sections: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    section = ""
    current: dict[str, Any] | None = None
    for m in _TOKEN.finditer(body):
        cmd = m.group(1)
        j, args = m.end(), []
        for _ in range(_ARGS[cmd]):
            g = _read_group(body, j)
            if g is None:
                break
            args.append(g[0])
            j = g[1]
        if not args:
            continue
        if cmd == "section":
            section = plain(args[0])
            sections.append({"name": section, "start": m.start()})
            current = None
        elif cmd in ("resumeSubheading", "resumeProjectHeading"):
            if "education" in section.lower():
                current = None
                continue
            kind = "project" if cmd == "resumeProjectHeading" or "project" in section.lower() else "role"
            current = {"kind": kind, "head": [plain(a) for a in args], "bullets": []}
            groups.append(current)
        elif current is not None:
            raw = args[0]
            bold = [plain(b) for b in _bold_phrases(raw)]
            current["bullets"].append({"text": plain(raw), "bold": [b for b in bold if b]})

    return {
        "sections": [s["name"] for s in sections],
        "groups": groups,
        "skills": _parse_skills(body, sections),
    }


def _bold_phrases(tex: str) -> list[str]:
    out, i = [], 0
    while True:
        k = tex.find("\\textbf", i)
        if k < 0:
            return out
        g = _read_group(tex, k + len("\\textbf"))
        if g is None:
            return out
        out.append(g[0])
        i = g[1]


def _section_text(body: str, sections: list[dict[str, Any]], word: str) -> str | None:
    for n, s in enumerate(sections):
        if word in s["name"].lower():
            end = sections[n + 1]["start"] if n + 1 < len(sections) else body.find("\\end{document}")
            return body[s["start"] : end if end > 0 else len(body)]
    return None


def _parse_skills(body: str, sections: list[dict[str, Any]]) -> list[str] | None:
    text = _section_text(body, sections, "skill")
    if text is None:
        return None
    text = text.split("}", 1)[1] if "}" in text else text  # drop "\section{Skills}"
    items: list[str] = []
    i = 0
    while True:
        k = text.find("\\textbf", i)
        if k < 0:
            break
        label = _read_group(text, k + len("\\textbf"))
        if label is None:
            break
        nxt = _read_group(text, label[1])
        if nxt is not None:
            chunk, i = nxt
        else:
            stop = re.search(r"\\\\|\\textbf|\n\s*\n|\}", text[label[1] :])
            end = label[1] + (stop.start() if stop else len(text) - label[1])
            chunk, i = text[label[1] : end], end
        items.extend(_split_items(plain(chunk)))
    if not items:  # no "Label: a, b" lines; take whatever text is there
        items = _split_items(plain(text))
    return items


def _split_items(text: str) -> list[str]:
    text = text.lstrip(":").strip()
    return [p.strip(" .;:") for p in re.split(r"[,;|•]", text) if p.strip(" .;:")]


# ---------- Reading the master resume ----------


def _variants(bullet: Any) -> list[str]:
    if isinstance(bullet, str):
        return [bullet]
    if not isinstance(bullet, dict):
        return []
    texts = [bullet.get("text")] + [a.get("text") for a in bullet.get("alternates") or [] if isinstance(a, dict)]
    return [" ".join(str(t).split()) for t in texts if t and str(t).strip()]


def master_groups(bank: dict[str, Any]) -> list[dict[str, Any]]:
    groups = []
    for kind, key in (("role", "roles"), ("project", "projects")):
        for item in bank.get(key) or []:
            if not isinstance(item, dict):
                continue
            label = item.get("company") if kind == "role" else item.get("name")
            bullets = []
            for b in item.get("bullets") or []:
                variants = _variants(b)
                if variants:
                    shown = pick_bullet_text(b) if isinstance(b, dict) else b
                    bullets.append({"variants": variants, "shown": " ".join(str(shown or variants[0]).split())})
            groups.append(
                {
                    "kind": kind,
                    "label": str(label or item.get("title") or "Untitled"),
                    "title": str(item.get("title") or ""),
                    "bullets": bullets,
                }
            )
    return groups


def master_skills(bank: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for group in bank.get("skills") or []:
        if not isinstance(group, dict):
            continue
        items = group.get("items") or []
        if isinstance(items, str):
            out.extend(_split_items(items))
        else:
            out.extend(str(i).strip() for i in items if str(i).strip())
    return out


# ---------- Comparing ----------

_NUM = re.compile(r"\$?\d[\d,.]*\s?(?:%|\+|[kmb]\b|million|billion)?", re.I)


def _numbers(text: str) -> set[str]:
    found = set()
    for m in _NUM.finditer(text):
        n = re.sub(r"[\s,]", "", m.group(0).lower()).rstrip(".")
        if n:
            found.add(n)
    return found


def _head_score(head: str, group: dict[str, Any]) -> int:
    h = _norm(head)
    score = 0
    if _norm(group["label"]) and _norm(group["label"]) in h:
        score += 2
    if group["title"] and _norm(group["title"]) in h:
        score += 1
    return score


def compare(bank: dict[str, Any], tailored_tex: str, profile_text: str = "", template_tex: str = "") -> dict[str, Any]:
    """Everything the "What changed" box shows. Pure function, no AI."""
    import yaml

    source_text = f" {_norm(yaml.safe_dump(bank, allow_unicode=True))} {_norm(profile_text)} "
    tailored = parse_tailored(tailored_tex)
    masters = master_groups(bank)

    # 1) Pair each tailored bullet with its closest master bullet (one-to-one).
    t_bullets = [(gi, bi, b) for gi, g in enumerate(tailored["groups"]) for bi, b in enumerate(g["bullets"])]
    m_bullets = [(mi, bi, b) for mi, g in enumerate(masters) for bi, b in enumerate(g["bullets"])]
    pairs = []
    for ti, (_, _, tb) in enumerate(t_bullets):
        for mj, (_, _, mb) in enumerate(m_bullets):
            best = max((similarity(v, tb["text"]), v) for v in mb["variants"])
            if best[0] >= REWORDED:
                pairs.append((best[0], ti, mj, best[1]))
    pairs.sort(key=lambda p: -p[0])
    t_match: dict[int, tuple[int, float, str]] = {}
    m_used: set[int] = set()
    for score, ti, mj, variant in pairs:
        if ti in t_match or mj in m_used:
            continue
        t_match[ti] = (mj, score, variant)
        m_used.add(mj)

    # 2) Which master role/project is each tailored heading?
    g_match: dict[int, int | None] = {}
    taken: set[int] = set()
    for gi, g in enumerate(tailored["groups"]):
        head = " ".join(g["head"])
        scored = [(_head_score(head, mg), mi) for mi, mg in enumerate(masters) if mg["kind"] == g["kind"] and mi not in taken]
        scored.sort(reverse=True)
        pick = scored[0][1] if scored and scored[0][0] > 0 else None
        if pick is None:  # fall back to where most of its bullets came from
            votes: dict[int, int] = {}
            for ti, (tgi, _, _) in enumerate(t_bullets):
                if tgi == gi and ti in t_match:
                    mi = m_bullets[t_match[ti][0]][0]
                    votes[mi] = votes.get(mi, 0) + 1
            if votes:
                pick = max(votes, key=votes.get)
                if pick in taken:
                    pick = None
        g_match[gi] = pick
        if pick is not None:
            taken.add(pick)

    profile_words = set(_words(profile_text))
    source_numbers = _numbers(" ".join(v for g in masters for b in g["bullets"] for v in b["variants"]))
    source_numbers |= _numbers(profile_text)

    bullets_out: list[dict[str, Any]] = []
    numbers_to_check: list[str] = []
    bold: list[str] = []
    totals = {"kept": 0, "reworded": 0, "dropped": 0, "new": 0, "used": len(t_bullets)}
    totals["master"] = len(m_bullets)
    groups_out: list[dict[str, Any]] = []

    def tailored_label(g: dict[str, Any]) -> str:
        head = [h for h in g["head"] if h]
        return head[0] if head else "Untitled"

    # 3) Walk the tailored resume in order.
    for gi, g in enumerate(tailored["groups"]):
        mi = g_match[gi]
        mg = masters[mi] if mi is not None else None
        label = mg["label"] if mg else tailored_label(g)
        row = {
            "label": label,
            "kind": g["kind"],
            "status": "kept" if mg else "added",
            "kept": 0,
            "reworded": 0,
            "new": 0,
            "dropped": 0,
            "of": len(mg["bullets"]) if mg else 0,
            "reordered": False,
            "title": None,
        }
        if mg and mg["kind"] == "role" and mg["title"]:
            head = _norm(" ".join(g["head"]))
            if _norm(mg["title"]) not in head:
                shown = g["head"][2] if len(g["head"]) > 2 else ""
                row["title"] = {"before": mg["title"], "after": shown}
        order: list[int] = []
        for ti, (tgi, _, tb) in enumerate(t_bullets):
            if tgi != gi:
                continue
            bold.extend(tb["bold"])
            for n in sorted(_numbers(tb["text"]) - source_numbers):
                if n not in numbers_to_check:
                    numbers_to_check.append(n)
            if ti in t_match:
                mj, score, variant = t_match[ti]
                m_gi, m_bi, _ = m_bullets[mj]
                if m_gi == mi:
                    order.append(m_bi)
                kind = "kept" if score >= KEPT else "reworded"
                row[kind] += 1
                totals[kind] += 1
                entry = {"group": label, "kind": kind, "after": tb["text"]}
                if kind == "reworded":
                    entry["before"] = variant
                    entry["diff"] = word_diff(variant, tb["text"])
                if m_gi != mi:
                    entry["moved_from"] = masters[m_gi]["label"]
                bullets_out.append(entry)
            else:
                words = [w for w in _words(tb["text"]) if len(w) > 3]
                hits = sum(1 for w in words if w in profile_words)
                source = "profile" if words and hits / len(words) >= FROM_PROFILE else "unknown"
                row["new"] += 1
                totals["new"] += 1
                bullets_out.append({"group": label, "kind": "new", "source": source, "after": tb["text"]})
        row["reordered"] = order != sorted(order)
        groups_out.append(row)

    # 4) Master bullets and roles that didn't make it.
    for mj, (mi, _, mb) in enumerate(m_bullets):
        if mj in m_used:
            continue
        totals["dropped"] += 1
        bullets_out.append({"group": masters[mi]["label"], "kind": "dropped", "before": mb["shown"]})
        for gi, pick in g_match.items():
            if pick == mi:
                groups_out[gi]["dropped"] += 1
    used_groups = {v for v in g_match.values() if v is not None}
    for mi, mg in enumerate(masters):
        if mi not in used_groups:
            groups_out.append(
                {"label": mg["label"], "kind": mg["kind"], "status": "dropped", "of": len(mg["bullets"]),
                 "kept": 0, "reworded": 0, "new": 0, "dropped": len(mg["bullets"]), "reordered": False, "title": None}
            )

    roles_order = [g_match[gi] for gi, g in enumerate(tailored["groups"]) if g["kind"] == "role" and g_match[gi] is not None]
    roles_reordered = roles_order != sorted(roles_order)

    # 5) Skills and sections.
    skills = None
    before_skills = master_skills(bank)
    if tailored["skills"] is not None or before_skills:
        after_skills = tailored["skills"] or []
        b_keys = {s.lower(): s for s in before_skills}
        a_keys = {s.lower(): s for s in after_skills}
        skills = {
            "added": [a_keys[k] for k in a_keys if k not in b_keys],
            "removed": [b_keys[k] for k in b_keys if k not in a_keys],
            "count": len(after_skills),
        }
        # Skills that appear nowhere in the master resume or profile.
        skills["unsupported"] = [s for s in skills["added"] if f" {_norm(s)} " not in source_text]

    sections = None
    if template_tex:
        expected = parse_tailored(template_tex)["sections"]
        exp_keys = {s.lower() for s in expected}
        got_keys = {s.lower() for s in tailored["sections"]}
        added = [s for s in tailored["sections"] if s.lower() not in exp_keys]
        removed = [s for s in expected if s.lower() not in got_keys]
        if added or removed:
            sections = {"added": added, "removed": removed}

    seen: set[str] = set()
    bold_unique = [b for b in bold if not (b.lower() in seen or seen.add(b.lower()))]

    return {
        "ok": True,
        "totals": totals,
        "groups": groups_out,
        "roles_reordered": roles_reordered,
        "skills": skills,
        "sections": sections,
        "bold": bold_unique,
        "numbers_to_check": numbers_to_check,
        "bullets": bullets_out,
    }
