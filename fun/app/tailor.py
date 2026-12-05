"""Load source files and ask the LLM to tailor resume / cover letter."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import yaml

from app.config import Settings
from app.llm import LLMResult, complete
from app.store import load_profile, master_summary, profile_summary, profile_to_markdown
from app.mock_fill import build_mock_cover_letter, build_mock_resume
from app.render import fill_template

HONESTY = """
HONESTY RULE (non-negotiable):
- You get exactly three sources: the job description, the master resume
  (experience bank), and the person's profile. Every fact about the person must
  come from the master resume or the profile. The job description only tells
  you what to emphasize; never present its requirements as the person's
  experience.
- Use nothing else: no outside or general knowledge about the person, the
  employer, the industry, products, or news. Don't add facts about the hiring
  company that the job description doesn't state.
- If you are given a personal background note, use it only for voice, tone and
  framing. It adds no facts.
- You may select, reorder, lightly rephrase, and emphasize — never invent.
- Do NOT fabricate employers, job titles, dates, metrics, tools, certifications,
  team sizes, revenue, awards, or degrees.
- Respect bullet flags in the bank:
  - Prefer public_safe wording by default.
  - If a bullet has check / todo / send_after_ga, prefer its pre_launch alternate
    when present, or omit contested claims / unfinished outcomes.
  - Never invent delivery outcomes for TODO items.
  - Never use send_after_ga claims as if products are already GA.
- If the job asks for something not supported by the sources, omit it or note
  adjacent real experience honestly. Never pad with plausible fiction.
- Do not turn a job-description keyword into a skill or tool the person has
  unless the master resume or profile shows it.
""".strip()


def load_sources(settings: Settings) -> dict[str, str]:
    bank = settings.experience_bank_path.read_text(encoding="utf-8")
    background = settings.background_path.read_text(encoding="utf-8")
    template = settings.resume_template_path.read_text(encoding="utf-8")
    # Validate YAML early so we fail clearly if the bank is broken.
    data = yaml.safe_load(bank)
    # Heading, education, skills and projects come from the master resume, so
    # an uploaded resume for someone else shows their own name and school.
    if isinstance(data, dict):
        template = fill_template(template, data)
    profile = load_profile(settings)
    return {
        "bank": bank,
        "background": background,
        "template": template,
        "profile": profile_to_markdown(profile),
        "summary": {"master": master_summary(bank), "profile": profile_summary(profile)},
    }


def _profile_block(sources: dict[str, str]) -> str:
    profile = sources.get("profile", "").strip()
    if not profile:
        return ""
    return f"""
## Profile (roles and projects the person saved, with raw notes; same honesty rules.
## Each "###" is a role, each "####" under it is a project within that role.)
{profile}
"""


SELECT = """
Pick the experiences, projects, and skills from the master resume and the
whole profile (every role, project and note) that best fit this job, and lead with the strongest
matches. Leave out what does not help for this role.
""".strip()


def _practice(text: str) -> LLMResult:
    return LLMResult(text=text, provider="mock", model="practice mode")


async def generate_resume(settings: Settings, job_description: str, sources: dict[str, str]) -> LLMResult:
    if settings.mock_llm:
        return _practice(build_mock_resume(settings))

    system = f"""You are a careful resume editor for a real person.
{HONESTY}

{SELECT}

Fill the provided LaTeX resume template (sb2nov-style).
HARD RULES FOR LATEX:
- Keep the entire preamble, \\documentclass, packages, margin tweaks, and custom
  commands (\\resumeItem, \\resumeSubheading, \\resumeProjectHeading,
  \\resumeSubHeadingListStart/End, \\resumeItemListStart/End, etc.) unchanged.
- Keep the heading/contact block, Education, Projects and Skills exactly as filled
  in (you may drop a Projects or Skills line that doesn't help this job).
- Emit tailored Experience using those macros only — do not invent a new layout.
PAGE LENGTH:
- The result must fill ONE full letter page (no more). Don't leave the bottom
  of the page empty: if you have room, include more relevant true bullets from
  the sources (or a Projects/Skills line) instead of cutting to a short list.
  As a guide, a full page with this template holds about 18-22 bullets in total
  across all roles (fewer if many run to 3 lines). Never go onto a second
  page; small spacing differences are evened out automatically.
- Use \\textbf{{...}} sparingly for emphasis, matching the template style.
- Return ONLY a complete compilable .tex document. No markdown fences, no commentary.
""".strip()

    user = f"""## Job description
{job_description}

## Experience bank (source of truth; includes flags and alternate bullets)
{sources["bank"]}
{_profile_block(sources)}
## LaTeX template to fill (preserve structure and macros)
{sources["template"]}
"""
    return await complete(settings, system, user)


async def generate_cover_letter(
    settings: Settings, job_description: str, sources: dict[str, str]
) -> LLMResult:
    if settings.mock_llm:
        return _practice(build_mock_cover_letter(settings, job_description))

    system = f"""You are a careful cover-letter writer for a real person.
{HONESTY}

{SELECT}

Write in the voice described in the personal background.
Return ONLY Markdown (no LaTeX, no code fences). Aim for ~250–400 words."""

    user = f"""## Job description
{job_description}

## Experience bank (facts only; respect flags)
{sources["bank"]}

## Personal background (voice and tone only; not a source of facts)
{sources["background"]}
{_profile_block(sources)}"""
    return await complete(settings, system, user)


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def save_outputs(
    settings: Settings,
    *,
    resume_tex: str | None,
    cover_md: str | None,
) -> dict[str, str]:
    out_dir: Path = settings.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = _stamp()
    paths: dict[str, str] = {}

    if resume_tex is not None:
        path = out_dir / f"resume-{stamp}.tex"
        cleaned = _strip_fences(resume_tex)
        path.write_text(cleaned + ("\n" if not cleaned.endswith("\n") else ""), encoding="utf-8")
        paths["resume"] = str(path.relative_to(settings.data_dir.parent))

    if cover_md is not None:
        path = out_dir / f"cover-letter-{stamp}.md"
        cleaned = _strip_fences(cover_md)
        path.write_text(cleaned + ("\n" if not cleaned.endswith("\n") else ""), encoding="utf-8")
        paths["cover_letter"] = str(path.relative_to(settings.data_dir.parent))

    return paths


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    return t
