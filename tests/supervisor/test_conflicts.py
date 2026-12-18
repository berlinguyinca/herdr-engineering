"""Conflict detection over real git repos and worktrees created in tmp_path; the CLI over the in-memory fleet."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from herdr_engineering.supervisor.cli import Services, execute, register
from herdr_engineering.supervisor.conflicts import (
    ConflictAction,
    ConflictKind,
    pane_git,
    render_conflicts,
    scan_conflicts,
)
from herdr_engineering.supervisor.digest import build_digest, render_markdown
from herdr_engineering.supervisor.scan import ScanResult
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
       "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": "/nonexistent"}


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=ENV)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("a\n")
    (path / "b.txt").write_text("b\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "init")
    git(path, "remote", "add", "origin", "git@github.com:acme/widgets.git")
    return path


def worktree(repo: Path, name: str, branch: str) -> Path:
    path = repo.parent / name
    git(repo, "worktree", "add", "-q", "-b", branch, str(path))
    return path


def pane(pid: str, cwd: Path, status: str = "idle", fg: Path | None = None):
    p = make_pane(pid, cwd=str(cwd), status=status)
    return p if fg is None else type(p)(**{**p.__dict__, "foreground_cwd": str(fg)})


def kinds(conflicts) -> list[ConflictKind]:
    return [c.kind for c in conflicts]


def test_two_panes_in_one_worktree_serialize_when_one_works(repo: Path) -> None:
    found = scan_conflicts([pane("w1:p1", repo, "working"), pane("w1:p2", repo, "idle")])
    assert kinds(found) == [ConflictKind.SAME_WORKTREE]
    assert found[0].recommendation is ConflictAction.SERIALIZE
    assert found[0].panes == ("local/w1:p1", "local/w1:p2")


def test_two_working_panes_in_one_worktree_need_a_separate_worktree(repo: Path) -> None:
    found = scan_conflicts([pane("w1:p1", repo, "working"), pane("w1:p2", repo / "." , "working")])
    assert found[0].recommendation is ConflictAction.SEPARATE_WORKTREE


def test_subdirectory_panes_share_the_worktree(repo: Path) -> None:
    sub = repo / "pkg"
    sub.mkdir()
    assert kinds(scan_conflicts([pane("w1:p1", repo), pane("w1:p2", sub)])) == [ConflictKind.SAME_WORKTREE]


def test_foreground_cwd_wins_over_the_start_directory(repo: Path, tmp_path: Path) -> None:
    other = worktree(repo, "wt-other", "feat/y")
    facts = pane_git(pane("w1:p1", repo, fg=other))
    assert facts is not None and facts.toplevel == str(other.resolve()) and facts.branch == "feat/y"


def test_separate_worktrees_on_separate_branches_do_not_conflict(repo: Path) -> None:
    one, two = worktree(repo, "wt1", "feat/a"), worktree(repo, "wt2", "feat/b")
    assert scan_conflicts([pane("w1:p1", one), pane("w1:p2", two)]) == []


def test_same_repo_and_branch_from_different_checkouts(repo: Path, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, capture_output=True, env=ENV)
    git(clone, "remote", "set-url", "origin", "git@github.com:acme/widgets.git")
    git(repo, "checkout", "-q", "-b", "feat/x")
    git(clone, "checkout", "-q", "-b", "feat/x")
    found = scan_conflicts([pane("w1:p1", repo, "working"), pane("w1:p2", clone, "idle")])
    assert ConflictKind.SAME_BRANCH in kinds(found)
    same = next(c for c in found if c.kind is ConflictKind.SAME_BRANCH)
    assert same.recommendation is ConflictAction.SERIALIZE and same.where == "acme/widgets@feat/x"
    busy = scan_conflicts([pane("w1:p1", repo, "working"), pane("w1:p2", clone, "working")])
    assert next(c for c in busy if c.kind is ConflictKind.SAME_BRANCH).recommendation is ConflictAction.ESCALATE


def test_main_in_two_checkouts_is_not_a_same_branch_conflict(repo: Path, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, capture_output=True, env=ENV)
    assert ConflictKind.SAME_BRANCH not in kinds(scan_conflicts([pane("w1:p1", repo), pane("w1:p2", clone)]))


def test_branch_mismatch_against_the_recorded_branch(repo: Path) -> None:
    wt = worktree(repo, "wt1", "feat/now")
    found = scan_conflicts([pane("w1:p1", wt)], {"local/w1:p1": "feat/was"})
    assert kinds(found) == [ConflictKind.BRANCH_MISMATCH]
    assert found[0].recommendation is ConflictAction.ESCALATE
    assert "feat/was" in found[0].detail and "feat/now" in found[0].detail


def test_branch_mismatch_in_a_shared_worktree_recommends_separation(repo: Path) -> None:
    wt = worktree(repo, "wt1", "feat/now")
    found = scan_conflicts([pane("w1:p1", wt), pane("w1:p2", wt)], {"local/w1:p1": "feat/was"})
    mismatch = next(c for c in found if c.kind is ConflictKind.BRANCH_MISMATCH)
    assert mismatch.recommendation is ConflictAction.SEPARATE_WORKTREE


def test_matching_recorded_branch_is_quiet(repo: Path) -> None:
    wt = worktree(repo, "wt1", "feat/now")
    assert scan_conflicts([pane("w1:p1", wt)], {"local/w1:p1": "feat/now"}) == []


def test_overlapping_dirty_files_in_two_worktrees(repo: Path) -> None:
    one, two = worktree(repo, "wt1", "feat/a"), worktree(repo, "wt2", "feat/b")
    (one / "a.txt").write_text("one\n")
    (two / "a.txt").write_text("two\n")
    (one / "b.txt").write_text("only one\n")
    found = scan_conflicts([pane("w1:p1", one, "working"), pane("w1:p2", two, "working")])
    assert kinds(found) == [ConflictKind.DIRTY_OVERLAP]
    assert found[0].files == ("a.txt",) and found[0].recommendation is ConflictAction.SERIALIZE


def test_disjoint_dirty_files_do_not_conflict(repo: Path) -> None:
    one, two = worktree(repo, "wt1", "feat/a"), worktree(repo, "wt2", "feat/b")
    (one / "a.txt").write_text("one\n")
    (two / "b.txt").write_text("two\n")
    assert scan_conflicts([pane("w1:p1", one), pane("w1:p2", two)]) == []


def test_non_git_missing_and_remote_panes_are_skipped(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    remote = make_pane("w1:p3", machine="box", cwd=str(tmp_path))
    assert scan_conflicts([pane("w1:p1", plain), pane("w1:p2", tmp_path / "gone"), remote]) == []


def test_scanning_never_changes_the_repo(repo: Path) -> None:
    before = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v2", "--branch"], capture_output=True,
                            text=True, env=ENV).stdout
    scan_conflicts([pane("w1:p1", repo), pane("w1:p2", repo)])
    after = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v2", "--branch"], capture_output=True,
                           text=True, env=ENV).stdout
    assert before == after and not (repo / ".git" / "index.lock").exists()


def test_command_and_digest_section(repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fleet = MemoryFleet()
    fleet.add(pane("w1:p1", repo, "working"), "idle")
    fleet.add(pane("w1:p2", repo, "idle"), "idle")
    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None)
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    assert execute(parser.parse_args(["supervisor", "conflicts", "--json"]), svc) == 0
    out = json.loads(capsys.readouterr().out)
    assert [c["kind"] for c in out["conflicts"]] == ["same_worktree"]
    assert execute(parser.parse_args(["supervisor", "conflicts"]), svc) == 0
    assert "recommend serialize" in capsys.readouterr().out
    text = render_markdown(build_digest(result=ScanResult(), findings=[], rows=[], contexts=[], breakers=[], now=1.0,
                                        since_s=60.0, conflicts=out["conflicts"]))
    assert "Conflicts (recommendations only; nothing is changed)" in text
    assert render_conflicts(out["conflicts"])[0] in text
