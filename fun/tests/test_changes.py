"""The "What changed" box: tailored resume vs. master resume, no AI."""

from __future__ import annotations

from pathlib import Path

import yaml

from app.changes import compare, plain, word_diff
from app.config import Settings
from app.mock_fill import build_mock_resume

DATA = Path(__file__).resolve().parent.parent / "data"
SAMPLE = Path(__file__).resolve().parent / "fixtures" / "tailored_sample.tex"


def _bank():
    return yaml.safe_load((DATA / "experience_bank.yaml").read_text(encoding="utf-8"))


def test_master_resume_compared_with_itself_is_unchanged():
    master = build_mock_resume(Settings(data_dir=DATA))
    c = compare(_bank(), master)
    t = c["totals"]
    assert t["reworded"] == t["new"] == 0
    assert t["kept"] == t["used"]
    assert not c["roles_reordered"]
    assert c["numbers_to_check"] == []


def test_tailored_sample():
    master = build_mock_resume(Settings(data_dir=DATA))
    c = compare(_bank(), SAMPLE.read_text(encoding="utf-8"), "", master)
    assert c["totals"] == {"kept": 8, "reworded": 2, "dropped": 4, "new": 1, "used": 11, "master": 14}
    by_label = {g["label"]: g for g in c["groups"]}
    assert by_label["IBM"]["reworded"] == 2 and by_label["IBM"]["reordered"]
    assert by_label["National Science Foundation (NSF)"]["status"] == "dropped"
    assert c["roles_reordered"]
    assert c["numbers_to_check"] == ["35%"]  # $500M+ is in the master, 35% isn't
    assert c["skills"]["unsupported"] == ["SQL"]
    assert c["sections"] == {"added": ["Skills"], "removed": []}
    assert "product strategy and roadmap" in c["bold"]


def test_new_bullet_from_profile_is_not_flagged():
    master = build_mock_resume(Settings(data_dir=DATA))
    profile = "Improved model selection speed for developers by 35% through automated evaluation reports."
    c = compare(_bank(), SAMPLE.read_text(encoding="utf-8"), profile, master)
    new = [b for b in c["bullets"] if b["kind"] == "new"]
    assert new and new[0]["source"] == "profile"
    assert c["numbers_to_check"] == []


def test_plain_and_word_diff():
    assert plain(r"Cut cost \textbf{54\%} at \$500M+ \& more $|$ x") == "Cut cost 54% at $500M+ & more | x"
    assert word_diff("a b c", "a x c") == [["=", "a"], ["-", "b"], ["+", "x"], ["=", "c"]]
