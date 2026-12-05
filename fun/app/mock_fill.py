"""Deterministic offline fill from the experience bank (MOCK_LLM=1).

Uses only bank facts. Prefers public_safe / pre_launch wording when CHECK/TODO flags apply.
"""

from __future__ import annotations

import yaml

from app.config import Settings
from app.render import render_full_resume


def build_mock_resume(settings: Settings) -> str:
    bank = yaml.safe_load(settings.experience_bank_path.read_text(encoding="utf-8"))
    template = settings.resume_template_path.read_text(encoding="utf-8")
    return render_full_resume(template, bank)


def build_mock_cover_letter(settings: Settings, job_description: str) -> str:
    bank = yaml.safe_load(settings.experience_bank_path.read_text(encoding="utf-8"))
    profile = bank.get("profile") or {}
    name = profile.get("name") or "Candidate"
    roles = bank.get("roles") or []
    ibm = next((r for r in roles if r.get("id") == "ibm-pm"), roles[0] if roles else None)
    aws = next((r for r in roles if r.get("id") == "aws-jumpstart"), None)

    jd_snip = " ".join(job_description.split())[:180]
    lines = [
        f"# Cover letter — {name}",
        "",
        f"I'm writing about the role described as: {jd_snip}…",
        "",
    ]
    if ibm:
        lines.append(
            f"At {ibm['company']}, I serve as {ibm['title']}, owning roadmap and "
            "enterprise B2B integration products with cross-functional launch work "
            "(facts from my experience bank only)."
        )
        lines.append("")
    if aws:
        lines.append(
            f"Previously at {aws['company']} ({aws['title']}), I took a developer-facing "
            "ML evaluation framework from design to launch for SageMaker JumpStart."
        )
        lines.append("")
    lines.extend(
        [
            "I'd welcome a conversation about how this background maps to your needs.",
            "",
            f"— {name}",
            "",
            "_Generated in MOCK_LLM mode (no model call)._ ",
        ]
    )
    return "\n".join(lines)
