from __future__ import annotations

from pathlib import Path

AGENTS_MD = Path(__file__).resolve().parents[2] / "AGENTS.md"


def test_agents_md_push_rule_points_to_ship():
    text = AGENTS_MD.read_text()
    assert "herdr-eng ship" in text
    auto_lines = [line for line in text.splitlines() if "gh pr merge --auto" in line]
    assert auto_lines, "the Elsewhere auto-merge clause is missing"
    for line in auto_lines:
        assert "Elsewhere, after opening a PR, arm `gh pr merge --auto" in line
        assert "never arm auto-merge" in line.split("Elsewhere")[0]
