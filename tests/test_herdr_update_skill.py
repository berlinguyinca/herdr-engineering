"""The /herdr::update skill: valid, packaged, installed to every harness, and every command it names exists."""
import re
import subprocess
import sys
from pathlib import Path

from herdr_engineering import session_summary as ss

SKILL = ss.UPDATE_SOURCE / "SKILL.md"
ROOT = Path(ss.__file__).resolve().parents[1]
LINKS = (".claude/skills", ".codex/skills", ".pi/agent/skills", ".config/opencode/skills")


def test_skill_source_is_valid_symlinked_and_packaged():
    head, body = SKILL.read_text().split("\n---", 1)
    assert "\nname: herdr-update\n" in head + "\n" and "description:" in head
    assert (ROOT / "skills/herdr-update").resolve() == ss.UPDATE_SOURCE.resolve()
    assert "skill_data/herdr-update/*.md" in (ROOT / "pyproject.toml").read_text()
    for needle in ("herdr-eng update --check", "never restarted", "/pie update", "prefix+u", "staged", "unreachable"):
        assert needle in body, needle


def test_every_flag_the_skill_documents_is_a_real_cli_flag():
    body = SKILL.read_text()
    flags = set(re.findall(r"herdr-eng update((?: --[a-z]+(?: [a-z]+)?)*)", body))
    used = {f for chunk in flags for f in re.findall(r"--[a-z]+", chunk)}
    assert used >= {"--check", "--host", "--os", "--json"}
    help_text = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "update", "--help"],
                               capture_output=True, text=True, timeout=60).stdout
    for flag in used:
        assert flag in help_text, flag


def test_install_reaches_every_harness_including_pi_and_is_idempotent(tmp_path):
    assert "herdr-update" in ss.SKILLS
    results = ss.install(home=tmp_path, skill="herdr-update")
    assert {r.action for r in results} == {"installed"}
    for d in LINKS:
        link = tmp_path / d / "herdr-update"
        assert link.is_symlink() and (link / "SKILL.md").read_bytes() == SKILL.read_bytes()
    assert (tmp_path / ".config/opencode/commands/herdr-update.md").is_file()
    assert not (tmp_path / ".config/opencode/commands/update.md").exists()       # no top-level alias
    assert {r.action for r in ss.install(home=tmp_path, skill="herdr-update")} == {"unchanged"}
    assert ss.verify(home=tmp_path, skill="herdr-update")[0]
