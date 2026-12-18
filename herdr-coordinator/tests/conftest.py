from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import lanes


@pytest.fixture(autouse=True)
def no_installed_skill(tmp_path, monkeypatch):
    # A lane with no skill-read record is flagged as changed, so tests that do not exercise the
    # skill check must not see the real SKILL.md. Skill tests patch SKILL_ROOT themselves.
    monkeypatch.setattr(lanes, "SKILL_ROOT", tmp_path / "no-skill")
