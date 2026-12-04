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


PIPELINE_YAML = AGENTS_MD.parent / ".herdr" / "pipeline.yaml"

DESIGN_RISKY_GLOBS = (
    "deploy/**",
    "**/migrations/**",
    "**/*.sql",
    "**/*security*/**",
    "**/*auth*",
    "**/*auth*/**",
    "**/secrets*",
    "herdr_engineering/review_gate/**",
)


def test_repo_pipeline_file_parses_and_defaults_are_the_design_list():
    from herdr_engineering.ship.pipeline_config import (
        DEFAULT_RISKY_GLOBS,
        DEFAULT_TRUSTED_LOGINS,
        Mode,
        parse_pipeline_config,
    )

    config = parse_pipeline_config(PIPELINE_YAML.read_text())
    assert config.mode is Mode.SHADOW
    assert config.risky_globs == DESIGN_RISKY_GLOBS
    assert config.trusted_logins == ("berlinguyinca",)
    assert config.risky_globs == DEFAULT_RISKY_GLOBS
    assert config.trusted_logins == DEFAULT_TRUSTED_LOGINS
