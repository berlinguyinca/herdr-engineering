from __future__ import annotations

from pathlib import Path

AGENTS_MD = Path(__file__).resolve().parents[2] / "AGENTS.md"


def test_agents_md_push_rule_points_to_ship():
    text = AGENTS_MD.read_text()
    assert "herdr-eng ship" in text
    for line in text.splitlines():
        if "gh pr merge --auto" in line:
            assert line.lstrip("- ").startswith(
                "Where `.herdr/pipeline.yaml` is at `mode: on`, never arm"
            ), line
            assert "Elsewhere" in line
