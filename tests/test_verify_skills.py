"""Verification skill set: installer semantics and the bundled checkers on real inputs."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install-verify-skills.py"
SKILLS = ("spec-contract", "verify-web", "verify-functional", "verify-deploy", "evidence-report")
STUB_SCAN = ROOT / "skills" / "verify-functional" / "scripts" / "stub_scan.sh"


def run(*args):
    return subprocess.run([sys.executable, str(INSTALL), *args], capture_output=True, text=True, check=False)


def test_every_skill_has_frontmatter_naming_itself():
    for s in SKILLS:
        text = (ROOT / "skills" / s / "SKILL.md").read_text()
        assert text.startswith(f"---\nname: {s}\ndescription: "), s


def test_installs_all_skills_into_all_harnesses_and_is_idempotent(tmp_path):
    first = run("--home", str(tmp_path))
    assert first.returncode == 0, first.stdout + first.stderr
    for d in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".config/opencode/skills"):
        for s in SKILLS:
            link = tmp_path / d / s
            assert link.is_symlink() and (link / "SKILL.md").is_file()
    again = json.loads(run("--home", str(tmp_path)).stdout)
    assert {row["status"] for row in again["links"].values()} == {"unchanged"}


def test_never_replaces_a_foreign_skill(tmp_path):
    own = tmp_path / ".codex/skills/verify-web"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine")
    r = run("--home", str(tmp_path))
    assert r.returncode == 1
    assert (own / "SKILL.md").read_text() == "mine"
    assert not (tmp_path / ".claude/skills/verify-web").exists()  # all-or-nothing


def test_activation_block_is_managed_and_preserves_user_text(tmp_path):
    agents = tmp_path / ".pi/agent/AGENTS.md"
    agents.parent.mkdir(parents=True)
    agents.write_text("# my rules\n- keep me\n")
    assert run("--home", str(tmp_path), "--harness", "pi", "--activate").returncode == 0
    assert run("--home", str(tmp_path), "--harness", "pi", "--activate").returncode == 0
    text = agents.read_text()
    assert text.startswith("# my rules\n- keep me\n")
    assert text.count("<!-- HERDR:VERIFY:START -->") == 1
    assert "~/.pi/agent/skills/evidence-report/SKILL.md" in text


def test_stub_scan_flags_a_stand_in_module_and_passes_clean_code(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "engine.py").write_text("def denoise(mz):\n    return [m for m in mz if m < 100]\n")
    (clean / "tests").mkdir()
    (clean / "tests" / "test_engine.py").write_text("# a mock here is fine, tests are excluded\n")
    assert subprocess.run(["bash", str(STUB_SCAN), str(clean)], capture_output=True).returncode == 0

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "denoise.py").write_text('"""Stub denoise module for Python 3.9"""\ndef denoise(mz):\n    return mz\n')
    r = subprocess.run(["bash", str(STUB_SCAN), str(dirty)], capture_output=True, text=True)
    assert r.returncode == 2
    assert "denoise.py:1" in r.stdout
