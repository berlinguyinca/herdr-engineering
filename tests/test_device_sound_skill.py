"""The device-sound skill rides the same installer as /summary and /herdr-sweep."""
import re
import subprocess
import sys
from pathlib import Path

from herdr_engineering import session_summary as ss

SKILL = ss.SOUND_SOURCE / "SKILL.md"
ROOT = Path(ss.__file__).resolve().parents[1]
LINKS = (".claude/skills", ".codex/skills", ".pi/agent/skills", ".config/opencode/skills")


def test_skill_source_is_valid_symlinked_and_packaged():
    head, body = SKILL.read_text().split("\n---", 1)
    assert "\nname: device-sound\n" in head + "\n" and "description:" in head
    assert (ROOT / "skills/device-sound").resolve() == ss.SOUND_SOURCE.resolve()
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert "skill_data/device-sound/*.md" in pyproject and "skill_data/device-sound/adapters/*.md" in pyproject
    for needle in ("herdr-eng device say", "herdr-eng device play", "afplay", "paplay", "aplay", "| 3 |"):
        assert needle in body, needle


def test_every_command_the_skill_shows_is_real():
    body = SKILL.read_text()
    for action in set(re.findall(r"herdr-eng device (\w+)", body)):
        done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "device", action, "--help"],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, action


def test_install_reaches_every_harness_and_is_idempotent(tmp_path):
    assert "device-sound" in ss.SKILLS
    assert {r.action for r in ss.install(home=tmp_path, skill="device-sound")} == {"installed"}
    for folder in LINKS:
        link = tmp_path / folder / "device-sound"
        assert link.is_symlink() and (link / "SKILL.md").read_bytes() == SKILL.read_bytes()
    assert (tmp_path / ".config/opencode/commands/device-sound.md").is_file()
    assert not (tmp_path / ".pi/agent/prompts").exists()
    assert {r.action for r in ss.install(home=tmp_path, skill="device-sound")} == {"unchanged"}
    assert ss.verify(home=tmp_path, skill="device-sound")[0]
    assert all(r.action in ("removed", "missing") for r in ss.uninstall(home=tmp_path, skill="device-sound"))
