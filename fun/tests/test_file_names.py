"""Readable download names: First-Last-Resume-Company.pdf."""

from __future__ import annotations

from app.config import Settings
from app.store import download_name, download_name_for, file_name_base


def _settings(tmp_path, name="Christopher Aqui"):
    (tmp_path / "experience_bank.yaml").write_text(f"profile:\n  name: {name}\nroles: []\n", encoding="utf-8")
    return Settings(data_dir=tmp_path)


def test_resume_with_company(tmp_path):
    s = _settings(tmp_path)
    assert file_name_base(s) == "Christopher-Aqui"
    assert download_name(s, "resume", ".pdf", "Acme, Inc.") == "Christopher-Aqui-Resume-Acme-Inc.pdf"
    assert download_name(s, "cover", ".md", "Acme") == "Christopher-Aqui-Cover-Letter-Acme.md"


def test_without_company_or_name(tmp_path):
    assert download_name(_settings(tmp_path), "resume", ".tex") == "Christopher-Aqui-Resume.tex"
    assert download_name(_settings(tmp_path, '""'), "resume", ".pdf", "Acme") == "Resume-Acme.pdf"


def test_odd_characters_are_dropped(tmp_path):
    s = _settings(tmp_path, "José O'Neil")
    assert download_name(s, "resume", ".pdf", "../etc/passwd") == "Jose-O-Neil-Resume-etc-passwd.pdf"


def test_picks_kind_from_generated_file(tmp_path):
    s = _settings(tmp_path)
    assert download_name_for(s, "resume-20261207-101500.pdf", "Acme") == "Christopher-Aqui-Resume-Acme.pdf"
    assert download_name_for(s, "cover-letter-20261207-101500.md") == "Christopher-Aqui-Cover-Letter.md"
    assert download_name_for(s, "master-preview-abc.pdf") == "master-preview-abc.pdf"
