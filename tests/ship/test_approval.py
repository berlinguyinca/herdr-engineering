"""Approval store: real git repos and linked worktrees under tmp_path."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from herdr_engineering.ship.approval import (
    MAX_ROUNDS,
    Approval,
    ApprovalStoreError,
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


def test_corrupt_or_mismatched_approval_file_is_absent(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    sha = git(repo, "rev-parse", "HEAD")
    write_approval(repo, approval(sha))
    path = store_dir(repo) / f"{sha}.json"
    path.write_text('{"sha": "abc", "verd')
    assert read_approval(repo, sha) is None
    other = approval("f" * 40)
    write_approval(repo, other)
    (store_dir(repo) / f"{sha}.json").write_text((store_dir(repo) / f"{'f' * 40}.json").read_text())
    assert read_approval(repo, sha) is None


def test_corrupt_rounds_file_raises_and_is_not_overwritten(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    record_round(repo, "feat/x")
    path = store_dir(repo) / "rounds.json"
    path.write_text("{truncated")
    with pytest.raises(ApprovalStoreError):
        rounds_used(repo, "feat/x")
    with pytest.raises(ApprovalStoreError):
        record_round(repo, "feat/x")
    assert path.read_text() == "{truncated"
    path.write_text('{"feat/x": {"count": "many"}}')
    with pytest.raises(ApprovalStoreError):
        rounds_used(repo, "feat/x")
    (store_dir(repo) / "pushed.json").write_text("[1]")
    with pytest.raises(ApprovalStoreError):
        read_pushed(repo, "feat/x")


def test_no_reflog_resets_only_on_clean_approval(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    record_round(repo, "feat/x")
    log = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (log / "logs" / "refs" / "heads" / "feat" / "x").unlink()
    git(repo, "checkout", "-q", "-b", "other")
    git(repo, "branch", "-D", "feat/x")
    git(repo, "checkout", "-q", "-b", "feat/x")
    (log / "logs" / "refs" / "heads" / "feat" / "x").unlink()
    assert rounds_used(repo, "feat/x") == 1
    assert record_round(repo, "feat/x") == 2
    reset_rounds(repo, "feat/x")
    assert rounds_used(repo, "feat/x") == 0


def test_reads_create_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    sha = git(repo, "rev-parse", "HEAD")
    assert read_approval(repo, sha) is None
    assert rounds_used(repo, "feat/x") == 0
    assert read_pushed(repo, "feat/x") is None
    assert not store_dir(repo).exists()


def test_concurrent_record_round_loses_no_update(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    repo = make_repo(tmp_path / "r")
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: record_round(repo, "feat/x"), range(8)))
    assert rounds_used(repo, "feat/x") == 8


def test_a_pushed_sha_from_an_older_branch_of_the_same_name_is_forgotten(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    write_pushed(repo, "feat/x", "a" * 40)
    assert read_pushed(repo, "feat/x") == "a" * 40
    git(repo, "checkout", "-q", "-b", "other")
    commit(repo, "b.txt")
    git(repo, "branch", "-D", "feat/x")
    git(repo, "checkout", "-q", "-b", "feat/x")  # recreated at another commit
    assert read_pushed(repo, "feat/x") is None


def test_a_plain_string_pushed_entry_still_reads(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    store = store_dir(repo)
    store.mkdir(parents=True, exist_ok=True)
    (store / "pushed.json").write_text(json.dumps({"feat/x": "b" * 40}))
    assert read_pushed(repo, "feat/x") == "b" * 40


@pytest.mark.parametrize(
    "text",
    ['{"feat/x": ["a"]}', '{"feat/x": "3"}', '{"feat/x": {"count": -2}}'],
    ids=["list", "string", "negative"],
)
def test_a_malformed_rounds_entry_raises_instead_of_resetting(tmp_path: Path, text: str) -> None:
    repo = make_repo(tmp_path / "r")
    store = store_dir(repo)
    store.mkdir(parents=True)
    (store / "rounds.json").write_text(text)
    with pytest.raises(ApprovalStoreError):
        rounds_used(repo, "feat/x")
    with pytest.raises(ApprovalStoreError):
        record_round(repo, "feat/x")
    assert (store / "rounds.json").read_text() == text


def test_an_unreadable_state_file_raises_the_store_error(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    store = store_dir(repo)
    store.mkdir(parents=True)
    (
        store / "rounds.json"
    ).mkdir()  # reading a directory is an OSError that is not FileNotFoundError
    with pytest.raises(ApprovalStoreError):
        rounds_used(repo, "feat/x")


def test_the_base_the_review_ran_against_is_recorded(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "r")
    sha = git(repo, "rev-parse", "HEAD")
    write_approval(repo, Approval(sha, "approve", "opus", 1, "r.md", base="origin/main"))
    found = read_approval(repo, sha)
    assert found is not None and found.base == "origin/main"
