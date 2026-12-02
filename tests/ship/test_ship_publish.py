# ruff: noqa: F811
"""`herdr-eng ship` publish half: a real bare origin behind the GitHub-URL rewrite, and a stand-in `gh` script
(owner-approved) that keeps GitHub state in a JSON file and logs every call."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering.ship import approval
from herdr_engineering.ship.command import ShipExit, push_approved
from herdr_engineering.ship.local_result import parse_block
from tests.ship.test_github_client import STAND_IN
from tests.ship.test_review import commit, git, make_stand_in, note, verdict
from tests.ship.test_ship_command import ROOT, repo  # noqa: F401  (fixture)


class Gh:
    def __init__(self, tmp_path: Path) -> None:
        tmp_path.mkdir(exist_ok=True)
        self.script = tmp_path / "gh-stand-in"
        self.script.write_text(STAND_IN.replace("__PY__", sys.executable).replace("'acme'", "'o'"))
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)
        self.state = tmp_path / "gh-state.json"
        self.state.write_text(
            json.dumps({"login": "dev", "statuses": {}, "prs": [], "comments": []})
        )
        self.log = tmp_path / "gh-log.jsonl"
        self.env = {"STAND_IN_STATE": str(self.state), "STAND_IN_LOG": str(self.log)}

    def calls(self) -> list[dict]:
        return (
            [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
        )

    def data(self) -> dict:
        return json.loads(self.state.read_text())


@pytest.fixture
def gh(tmp_path: Path) -> Gh:
    return Gh(tmp_path)


def ship(repo: Path, claude: Path, gh: Gh, *extra: str, env: dict | None = None):
    argv = [
        sys.executable,
        "-m",
        "herdr_engineering.cli",
        "ship",
        "--claude-cmd",
        str(claude),
        "--gh-cmd",
        str(gh.script),
        *extra,
    ]
    return subprocess.run(
        argv,
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT), **gh.env, **(env or {})},
    )


def origin_tip(repo: Path, branch: str = "feat/x") -> str:
    return git(repo.parent / "origin.git", "rev-parse", f"refs/heads/{branch}")


def test_later_commit_does_not_ride_along(repo: Path) -> None:
    approved = git(repo, "rev-parse", "HEAD")
    commit(repo, "c.txt")  # a racing commit after the review
    push_approved(repo, "feat/x", approved, None)
    assert origin_tip(repo) == approved


def test_amend_pushes_with_lease_and_never_overwrites_a_foreign_push(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    first = git(repo, "rev-parse", "HEAD")
    assert origin_tip(repo) == first

    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
    git(other, "checkout", "-q", "feat/x")
    foreign = commit(other, "foreign.txt")
    git(other, "push", "-q", "origin", "feat/x")

    git(repo, "commit", "-q", "--amend", "-m", "amended")
    good2, _ = make_stand_in(tmp_path, "good2", {"answer": verdict()})
    done = ship(repo, good2, gh)
    assert done.returncode == ShipExit.PUBLISH_FAILED, done.stdout
    assert "push" in done.stderr
    assert origin_tip(repo) == foreign


def test_wip_pushes_without_review_and_posts_nothing(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    hook = repo.parent / "hook-env"
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-push").write_text(f'#!/bin/sh\necho "$HERDR_SHIP_WIP" > {hook}\n')
    (hooks / "pre-push").chmod(0o755)
    done = ship(repo, script, gh, "--wip")
    assert done.returncode == ShipExit.OK, done.stderr
    assert not log.exists() and not gh.log.exists()
    assert origin_tip(repo) == git(repo, "rev-parse", "HEAD")
    assert approval.read_approval(repo, git(repo, "rev-parse", "HEAD")) is None
    assert approval.rounds_used(repo, "feat/x") == 0
    assert hook.read_text().strip() == "1"


def test_wip_still_applies_refusal(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    git(repo, "checkout", "-q", "main")
    assert ship(repo, script, gh, "--wip").returncode == ShipExit.REFUSED


def test_publish_posts_status_and_report_comment_for_the_head(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    sha = git(repo, "rev-parse", "HEAD")
    assert origin_tip(repo) == sha
    assert approval.read_pushed(repo, "feat/x") == sha
    st = gh.data()
    assert [(s["context"], s["state"]) for s in st["statuses"][sha]] == [
        ("Opus local review", "success")
    ]
    assert len(st["prs"]) == 1 and st["prs"][0]["base"] == {"ref": "main"}
    assert st["prs"][0]["title"] == git(repo, "log", "-1", "--format=%s")
    (comment,) = st["comments"]
    result = parse_block(comment["body"])
    assert result is not None and (result.head_sha, result.reviewer, result.round) == (
        sha,
        "opus",
        1,
    )


def test_base_flag_sets_the_pr_base(tmp_path: Path, repo: Path, gh: Gh) -> None:
    git(repo, "branch", "develop", "main")
    git(repo, "push", "-q", "origin", "develop")
    git(repo, "fetch", "-q", "origin")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh, "--base", "origin/develop").returncode == ShipExit.OK
    assert gh.data()["prs"][0]["base"] == {"ref": "develop"}


def test_gh_failure_exits_5(tmp_path: Path, repo: Path, gh: Gh) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh, env={"STAND_IN_FAIL": "user"})
    assert done.returncode == ShipExit.PUBLISH_FAILED
    assert "stand-in gh" in done.stderr or "gh" in done.stderr


def test_findings_post_nothing_and_push_nothing(tmp_path: Path, repo: Path, gh: Gh) -> None:
    bad, _ = make_stand_in(tmp_path, "bad", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(repo, bad, gh)
    assert done.returncode == ShipExit.FINDINGS
    assert not gh.log.exists()
    ls = git(repo, "ls-remote", "origin", "refs/heads/feat/x")
    assert ls == ""
