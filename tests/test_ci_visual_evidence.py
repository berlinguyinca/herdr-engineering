"""Run visual evidence collection against a real Git checkout with a small PNG."""
import base64
import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PNG = base64.b64decode(  # one black pixel
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==")


def test_main_push_checks_ui():
    triggers = yaml.safe_load((ROOT / ".woodpecker/ui-gates.yml").read_text())["when"]
    assert {"event": "push", "branch": "main"} in triggers


def test_visual_archive_contains_only_failed_views(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.name", "UI test")
    git("config", "user.email", "ui@example.org")
    git("commit", "-qm", "base", "--allow-empty", "--no-gpg-sign")
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages/sessions-view.js").write_text("export const value = 1;")
    git("add", "packages")
    git("commit", "-qm", "session view", "--no-gpg-sign")
    reports = tmp_path / "reports"
    reports.mkdir()
    files = ("dashboard-agents__desktop.actual.png", "collab-chat--logo__desktop-dark.diff.png")
    for name in (*files, "baseline.png"):
        (reports / name).write_bytes(PNG)
    (reports / "evil__mobile.actual.png").symlink_to(reports / "baseline.png")
    result = subprocess.run(
        ["python3", str(ROOT / "scripts/ci/visual-evidence.py"), str(reports), str(tmp_path / "archive")],
        env={**os.environ, "CI_PIPELINE_EVENT": "push"}, cwd=tmp_path, text=True, capture_output=True, check=True,
    )
    assert "matching changed path" in result.stdout and "no matching changed path" in result.stdout
    assert {p.name for p in (tmp_path / "archive").iterdir()} == set(files)
    for name in files:
        assert (tmp_path / "archive" / name).read_bytes() == PNG
        assert str(tmp_path / "archive" / name) in result.stdout


def test_deliberate_css_defects_do_not_write_evidence():
    suite = (ROOT / "tests/visual/ui-gates-visual.test.mjs").read_text()
    intentional, real = suite.split("// ---- the compare itself:")
    calls = [line for line in intentional.splitlines() if "await checkAgainstBaseline(" in line or "await checkRegion(" in line]
    assert len(calls) == 2
    assert all("report: false" in call for call in calls)
    assert "report: false" not in real
