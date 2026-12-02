from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from herdr_engineering.ship.pipeline_config import (
    DEFAULT_RISKY_GLOBS,
    DEFAULT_TRUSTED_LOGINS,
    PIPELINE_FILE,
    Mode,
    PipelineConfigError,
    parse_pipeline_config,
    read_pipeline_config,
    risky_paths,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_defaults_when_only_mode_is_given():
    c = parse_pipeline_config("mode: shadow\n")
    assert c.mode is Mode.SHADOW and c.risky_globs == DEFAULT_RISKY_GLOBS
    assert c.trusted_logins == DEFAULT_TRUSTED_LOGINS
    assert "herdr_engineering/review_gate/**" in c.risky_globs


def test_explicit_lists_override_defaults():
    c = parse_pipeline_config("mode: on\nrisky_globs: ['a/**']\ntrusted_logins: [bob]\n")
    assert c.risky_globs == ("a/**",) and c.trusted_logins == ("bob",)


@pytest.mark.parametrize(
    "bad",
    [
        "mode: maybe\n",
        "mode: on\nrisky_globs: ['/etc/**']\n",
        "mode: on\nrisky_globs: ['../x']\n",
        "mode: on\nrisky_globs: ['**']\n",
        "mode: on\nrisky_globs: ['**/*']\n",
        "mode: on\nrisky_globs: ['']\n",
        "mode: on\nrisky_globs: [3]\n",
        "mode: on\nrisky_globs: x\n",
        "mode: on\ntrusted_logins: [3]\n",
        "mode: [\n",
        "- a\n",
        "",
    ],
)
def test_unknown_mode_and_bad_globs_are_refused(bad: str):
    with pytest.raises(PipelineConfigError):
        parse_pipeline_config(bad)


def test_risky_matching_is_case_insensitive_and_counts_both_rename_names():
    assert risky_paths(DEFAULT_RISKY_GLOBS, ["Deploy/a.yml", "src/AUTH_x.py", "README.md"]) == [
        "Deploy/a.yml",
        "src/AUTH_x.py",
    ]
    assert risky_paths(DEFAULT_RISKY_GLOBS, ["docs/x.md", "deploy/old.yml"]) == ["deploy/old.yml"]


def test_glob_semantics():
    assert risky_paths(["deploy/"], ["deploy/a/b"]) == ["deploy/a/b"]
    assert risky_paths(["**/x.py"], ["x.py", "a/b/x.py", "a/bx.py"]) == ["x.py", "a/b/x.py"]
    assert risky_paths(["a/*.py"], ["a/b.py", "a/c/b.py"]) == ["a/b.py"]
    assert risky_paths(["a?.py"], ["ab.py", "a/.py", "abc.py"]) == ["ab.py"]


def test_read_at_ref_distinguishes_absent_from_present(tmp_path: Path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    assert read_pipeline_config(repo, "main") is None
    (repo / ".herdr").mkdir()
    (repo / PIPELINE_FILE).write_text("mode: on\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "two")
    cfg = read_pipeline_config(repo, "main")
    assert cfg is not None and cfg.mode is Mode.ON
    assert read_pipeline_config(repo, "main~1") is None


def test_invalid_file_at_ref_raises(tmp_path: Path):
    repo = tmp_path / "r"
    (repo / ".herdr").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / PIPELINE_FILE).write_text("mode: maybe\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    with pytest.raises(PipelineConfigError):
        read_pipeline_config(repo, "main")


def test_unquoted_on_and_off_are_modes_not_booleans():
    assert parse_pipeline_config("mode: on\n").mode is Mode.ON
    assert parse_pipeline_config("mode: off\n").mode is Mode.OFF
