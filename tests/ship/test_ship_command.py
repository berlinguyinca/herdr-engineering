"""`herdr-eng ship` review half: real git repos with a real bare origin, the CLI run as a subprocess, and stand-in
`claude`/`codex` scripts (the owner approved these) that log every run so tests can count reviewer runs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering.ship import approval
from herdr_engineering.ship.command import ShipExit, refusal
from tests.ship.test_review import commit, git, log_of, make_stand_in, note, verdict

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit(path, "a.txt")
    git(path, "remote", "add", "origin", "https://github.com/o/r.git")
    git(path, "config", f"url.{bare}.insteadOf", "https://github.com/o/r.git")
    git(path, "push", "-q", "origin", "main")
    git(path, "fetch", "-q", "origin")
    git(path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(path, "checkout", "-q", "-b", "feat/x")
    commit(path, "b.txt")
    return path


def ship(repo: Path, claude: Path, codex: Path | None = None) -> subprocess.CompletedProcess[str]:
    from tests.ship.test_ship_publish import Gh

    gh = Gh(repo.parent / "gh-dir")
    argv = [sys.executable, "-m", "herdr_engineering.cli", "ship", "--claude-cmd", str(claude),
            "--gh-cmd", str(gh.script)]
    if codex is not None:
        argv += ["--codex-cmd", str(codex)]
    return subprocess.run(
        argv, cwd=repo, capture_output=True, text=True, timeout=120, env={**_env(), **gh.env}
    )


def _env() -> dict[str, str]:
    import os

    return {**os.environ, "PYTHONPATH": str(ROOT)}


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def test_refuses_on_default_branch_dirty_tree_and_without_github_remote(
    tmp_path: Path, repo: Path
) -> None:
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})

    git(repo, "checkout", "-q", "main")
    assert "default branch" in (refusal(repo) or "")
    done = ship(repo, script)
    assert done.returncode == ShipExit.REFUSED and "default branch" in done.stdout + done.stderr
    git(repo, "checkout", "-q", "feat/x")

    (repo / "b.txt").write_text("dirty\n")
    assert "uncommitted" in (refusal(repo) or "")
    done = ship(repo, script)
    assert done.returncode == ShipExit.REFUSED and "uncommitted" in done.stdout + done.stderr
    git(repo, "checkout", "--", "b.txt")

    git(repo, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    git(repo, "config", "--unset", f"url.{tmp_path / 'origin.git'}.insteadOf")
    assert "GitHub" in (refusal(repo) or "")
    done = ship(repo, script)
    assert done.returncode == ShipExit.REFUSED and "GitHub" in done.stdout + done.stderr

    assert not log.exists()  # the reviewer never ran


def test_finding_prints_findings_and_exits_2_without_approval(tmp_path: Path, repo: Path) -> None:
    script, _ = make_stand_in(
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[note()])}
    )
    done = ship(repo, script)
    assert done.returncode == ShipExit.FINDINGS, done.stderr
    assert "- b.txt:1: a nit" in done.stdout and "round 1" in done.stdout
    assert approval.read_approval(repo, head(repo)) is None
    assert approval.rounds_used(repo, "feat/x") == 1


def test_clean_review_writes_approval_for_exact_head(tmp_path: Path, repo: Path) -> None:
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict(verdict="block", findings=[note()])})
    assert ship(repo, script).returncode == ShipExit.FINDINGS
    clean, _ = make_stand_in(tmp_path, "opus2", {"answer": verdict()})
    done = ship(repo, clean)
    assert done.returncode == ShipExit.OK, done.stderr
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "opus" and found.verdict == "approve"
    assert approval.rounds_used(repo, "feat/x") == 0


def test_report_file_is_written_and_its_path_printed(tmp_path: Path, repo: Path) -> None:
    bad, _ = make_stand_in(tmp_path, "bad", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(repo, bad)
    report = approval.store_dir(repo) / "reports" / f"{head(repo)}.md"
    assert report.is_file() and str(report) in done.stdout
    assert "a nit" in report.read_text()
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good)
    assert report.is_file() and str(report) in done.stdout
    assert "a nit" not in report.read_text()
    assert approval.read_approval(repo, head(repo)).report_path == str(report)  # type: ignore[union-attr]


def test_sixth_round_stops_with_owner_message(tmp_path: Path, repo: Path) -> None:
    script, log = make_stand_in(
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[note()])}
    )
    for _ in range(5):
        assert ship(repo, script).returncode == ShipExit.FINDINGS
    done = ship(repo, script)
    assert done.returncode == ShipExit.ROUND_LIMIT
    assert "owner" in done.stdout + done.stderr
    assert len(log_of(log)) == 5


def test_reviewer_failure_exits_3_without_a_round(tmp_path: Path, repo: Path) -> None:
    script, _ = make_stand_in(tmp_path, "opus", {"stdout": "this is not json at all"})
    done = ship(repo, script)
    assert done.returncode == ShipExit.REVIEWER_FAILED
    assert "no verdict" in done.stderr and "no verdict" not in done.stdout
    assert approval.rounds_used(repo, "feat/x") == 0


def test_codex_fallback_is_marked_in_output_and_record(tmp_path: Path, repo: Path) -> None:
    opus, _ = make_stand_in(
        tmp_path, "opus", {"exit": 1, "stdout": "You've hit your weekly limit", "answer": None}
    )
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    done = ship(repo, opus, codex)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "Codex fallback: Opus out of usage" in done.stdout
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "codex-fallback"
