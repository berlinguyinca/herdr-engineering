"""Approval store: real git repos and linked worktrees under tmp_path."""

from __future__ import annotations

import subprocess
from pathlib import Path

from herdr_engineering.ship.approval import (
    MAX_ROUNDS,
    Approval,
    read_approval,
    read_pushed,
    record_round,
    reset_rounds,
    rounds_used,
    store_dir,
    write_approval,
    write_pushed,
)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


def make_repo(path: Path, branch: str = "feat/x") -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "checkout", "-q", "-b", branch)
    commit(path, "a.txt")
    return path


def approval(sha: str, rnd: int = 1) -> Approval:
    return Approval(sha=sha, verdict="approve", reviewer="codex", round=rnd, report_path="r.md")


def test_approval_roundtrip_and_other_sha_is_absent(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    sha = git(repo, "rev-parse", "HEAD")
    assert read_approval(repo, sha) is None
    write_approval(repo, approval(sha, 2))
    assert read_approval(repo, sha) == approval(sha, 2)
    assert read_approval(repo, "0" * 40) is None
    assert git(repo, "status", "--porcelain") == ""  # never committed or even untracked


def test_worktrees_share_the_store(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    sha = git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "feat/y", str(wt))
    assert store_dir(wt) == store_dir(repo)
    write_approval(repo, approval(sha))
    assert read_approval(wt, sha) == approval(sha)


def test_rounds_count_and_reset_on_clean_approval(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    assert rounds_used(repo, "feat/x") == 0
    assert [record_round(repo, "feat/x") for _ in range(MAX_ROUNDS)] == [1, 2, 3, 4, 5]
    assert rounds_used(repo, "feat/x") == MAX_ROUNDS
    reset_rounds(repo, "feat/x")
    assert rounds_used(repo, "feat/x") == 0
    assert record_round(repo, "feat/x") == 1


def test_pushed_sha_roundtrip_per_branch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    assert read_pushed(repo, "feat/x") is None
    write_pushed(repo, "feat/x", "a" * 40)
    write_pushed(repo, "feat/z", "b" * 40)
    assert read_pushed(repo, "feat/x") == "a" * 40
    assert read_pushed(repo, "feat/z") == "b" * 40
    write_pushed(repo, "feat/x", "c" * 40)
    assert read_pushed(repo, "feat/x") == "c" * 40


def test_delete_and_recreate_branch_resets_rounds(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    record_round(repo, "feat/x")
    record_round(repo, "feat/x")
    git(repo, "checkout", "-q", "-b", "other")
    git(repo, "branch", "-D", "feat/x")
    commit(repo, "b.txt")
    git(repo, "checkout", "-q", "-b", "feat/x")
    assert rounds_used(repo, "feat/x") == 0
    assert record_round(repo, "feat/x") == 1


def test_force_push_style_rewrite_does_not_reset(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    record_round(repo, "feat/x")
    record_round(repo, "feat/x")
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@e.x",
        "commit",
        "-q",
        "--amend",
        "-m",
        "again",
    )
    assert rounds_used(repo, "feat/x") == 2
    assert record_round(repo, "feat/x") == 3
