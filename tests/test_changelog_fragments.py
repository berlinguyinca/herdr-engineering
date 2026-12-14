"""Changelog fragments (scripts/changelog.py): real files in a temporary repo layout, the script run as a subprocess."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "changelog.py"
BASE = "# Changelog\n\nIntro.\n\n## [Unreleased]\n\n### Fix: already merged\n\n- old bullet\n\n## [0.1.0] - 2026-09-24\n\n- first\n"


def layout(tmp_path: Path, **frags: str) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "changelog.py").write_text(SCRIPT.read_text())
    (tmp_path / "CHANGELOG.md").write_text(BASE)
    d = tmp_path / "changelog.d"
    d.mkdir()
    (d / "README.md").write_text("# not a fragment\n")
    for name, text in frags.items():
        (d / f"{name}.md").write_text(text)
    return tmp_path


def run(root: Path, cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(root / "scripts" / "changelog.py"), cmd], capture_output=True, text=True)


def test_render_puts_fragments_first_under_unreleased_in_name_order(tmp_path: Path) -> None:
    root = layout(tmp_path, **{"b-two": "### Add: two\n\n- b\n", "a-one": "### Fix: one\n\n- a\n"})
    done = run(root, "render")
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert out.index("### Fix: one") < out.index("### Add: two") < out.index("### Fix: already merged")
    assert out.index("## [Unreleased]") < out.index("### Fix: one") and "# not a fragment" not in out
    assert "### Add: two\n\n- b\n\n### Fix: already merged" in out  # a blank line between entries
    assert (root / "CHANGELOG.md").read_text() == BASE  # render writes nothing


def test_collect_folds_and_deletes_fragments_but_keeps_the_readme(tmp_path: Path) -> None:
    root = layout(tmp_path, **{"feat-x": "### Add: x\n\n- x\n"})
    rendered = run(root, "render").stdout
    done = run(root, "collect")
    assert done.returncode == 0 and "folded 1 fragment" in done.stdout
    assert (root / "CHANGELOG.md").read_text() == rendered
    assert sorted(p.name for p in (root / "changelog.d").iterdir()) == ["README.md"]
    assert run(root, "render").stdout == rendered  # nothing left to fold: idempotent


def test_check_refuses_a_fragment_without_a_heading_or_with_a_release_heading(tmp_path: Path) -> None:
    for i, bad in enumerate(("- just a bullet\n", "   \n", "### Add: x\n\n## [0.2.0]\n")):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        root = layout(sub, bad=bad)
        for cmd in ("check", "collect"):
            done = run(root, cmd)
            assert done.returncode == 1 and "changelog.d/bad.md" in done.stderr, (bad, cmd)
        assert (root / "CHANGELOG.md").read_text() == BASE  # collect refused before writing


def test_the_repository_fragments_pass_the_check() -> None:
    done = subprocess.run([sys.executable, str(SCRIPT), "check"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_agents_md_tells_agents_to_add_a_fragment() -> None:
    text = (ROOT / "AGENTS.md").read_text()
    assert "changelog.d/" in text and "scripts/changelog.py" in text
