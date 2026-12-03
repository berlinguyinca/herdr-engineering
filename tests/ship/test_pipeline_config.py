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
        "mode: on\ntrusted_logins: ['']\n",
        "mode: on\nrisky_globs: []\n",
        "mode: yes\n",
        "mode: no\n",
        "mode: true\n",
        "mode: [\n",
        "- a\n",
        "",
    ],
)
def test_invalid_pipeline_files_are_refused(bad: str):
    with pytest.raises(PipelineConfigError):
        parse_pipeline_config(bad)


def test_risky_matching_is_case_insensitive():
    assert risky_paths(DEFAULT_RISKY_GLOBS, ["Deploy/a.yml", "src/AUTH_x.py", "README.md"]) == [
        "Deploy/a.yml",
        "src/AUTH_x.py",
    ]


def test_a_real_git_rename_out_of_a_risky_dir_is_caught_by_the_old_name(tmp_path: Path):
    repo = tmp_path / "r"
    (repo / "deploy").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "deploy" / "old.yml").write_text("a: 1\nb: 2\nc: 3\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    (repo / "docs").mkdir()
    _git(repo, "mv", "deploy/old.yml", "docs/x.md")
    _git(repo, "commit", "-qm", "move")
    out = subprocess.run(
        ["git", "diff", "-M", "--name-status", "main~1", "main"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    (line,) = out.splitlines()
    status, old, new = line.split("\t")
    assert status.startswith("R")
    assert risky_paths(DEFAULT_RISKY_GLOBS, [old, new]) == ["deploy/old.yml"]
    assert risky_paths(DEFAULT_RISKY_GLOBS, [new]) == []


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


def test_a_bad_ref_or_a_non_repo_is_an_error_not_unenrolled(tmp_path: Path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    with pytest.raises(PipelineConfigError):
        read_pipeline_config(repo, "no-such-ref")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(PipelineConfigError):
        read_pipeline_config(plain, "main")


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


@pytest.mark.parametrize(
    "login", [" mallory", "mal lory", "mallory ", ""], ids=["lead", "inner", "trail", "empty"]
)
def test_a_trusted_login_with_whitespace_is_refused(login: str) -> None:
    with pytest.raises(PipelineConfigError):
        parse_pipeline_config(f"mode: on\ntrusted_logins: [{login!r}]\n")
