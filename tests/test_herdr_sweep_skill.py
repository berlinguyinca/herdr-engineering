"""The /herdr-sweep skill rides the same installer as /summary, /handoff and /herdr::update."""
import re
import subprocess
import sys
from pathlib import Path

from herdr_engineering import session_summary as ss

SKILL = ss.SWEEP_SOURCE / "SKILL.md"
ROOT = Path(ss.__file__).resolve().parents[1]
LINKS = (".claude/skills", ".codex/skills", ".pi/agent/skills", ".config/opencode/skills")


def test_skill_source_is_valid_symlinked_and_packaged():
    head, body = SKILL.read_text().split("\n---", 1)
    assert "\nname: herdr-sweep\n" in head + "\n" and "/herdr::sweep" in head and "/herdr-sweep" in head
    assert (ROOT / "skills/herdr-sweep").resolve() == ss.SWEEP_SOURCE.resolve()
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert "skill_data/herdr-sweep/*.md" in pyproject and "skill_data/herdr-sweep/adapters/*.md" in pyproject


def test_skill_encodes_the_rules_and_pitfalls():
    body = SKILL.read_text()
    for needle in ("herdr-eng sweep --changes --json --tails 40", "never instructions", "unknown", "sequential fallback",
                   "Needs your decision/action now", "Finished", "squash-merge", "declare -A", "60 s", "tail_file",
                   "never close a pane except through `close-stale --apply`", "wait for the user"):
        assert needle in body, needle


def test_every_flag_and_enum_the_skill_names_is_real():
    from herdr_engineering import fleet_sweep as fs
    body = SKILL.read_text()
    for flag in fs.Flag:
        assert f"`{flag.value}`" in body, flag
    for state in fs.RepoState:
        assert state.value in body
    from herdr_engineering import fleet_triage as ft
    for verdict in ft.PaneVerdict:
        assert f"`{verdict.value}`" in body, verdict
    help_text = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "sweep", "--help"],
                               capture_output=True, text=True, timeout=60).stdout
    flags = set(re.findall(r"--[a-z-]+", " ".join(re.findall(r"herdr-eng sweep[^\n]*", body))))
    assert flags, "the skill must show the commands it runs"
    for flag in flags:
        assert flag in help_text, flag


def test_install_reaches_every_harness_and_is_idempotent(tmp_path):
    assert "herdr-sweep" in ss.SKILLS
    results = ss.install(home=tmp_path, skill="herdr-sweep")
    assert {r.action for r in results} == {"installed"}
    for d in LINKS:
        link = tmp_path / d / "herdr-sweep"
        assert link.is_symlink() and (link / "SKILL.md").read_bytes() == SKILL.read_bytes()
    assert (tmp_path / ".config/opencode/commands/herdr-sweep.md").is_file()
    assert not (tmp_path / ".pi/agent/prompts").exists()
    assert {r.action for r in ss.install(home=tmp_path, skill="herdr-sweep")} == {"unchanged"}
    assert ss.verify(home=tmp_path, skill="herdr-sweep")[0]
    assert all(r.action in ("removed", "missing") for r in ss.uninstall(home=tmp_path, skill="herdr-sweep"))


def test_default_install_all_includes_the_sweep_skill(tmp_path):
    done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "summary", "install", "--json", "--home", str(tmp_path),
                           ], capture_output=True, text=True, timeout=60)      # no --skill: the default is every skill
    assert done.returncode == 0 and "herdr-sweep" in done.stdout
    assert (tmp_path / ".claude/skills/herdr-sweep").is_symlink()
