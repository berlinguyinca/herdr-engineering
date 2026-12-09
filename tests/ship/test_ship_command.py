"""`herdr-eng ship` review half: real git repos with a real bare origin, the CLI run as a subprocess, and stand-in
`claude`/`codex` scripts (the owner approved these) that log every run so tests can count reviewer runs."""

from __future__ import annotations

from pathlib import Path

from herdr_engineering.ship import approval
from herdr_engineering.ship.command import ShipExit, refusal
from tests.ship.shiphelp import Gh, git, ship
from tests.ship.test_review import log_of, make_stand_in, note, verdict


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def test_refuses_on_default_branch_dirty_tree_and_without_github_remote(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})

    git(repo, "checkout", "-q", "main")
    assert "default branch" in (refusal(repo) or "")
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.REFUSED and "default branch" in done.stdout + done.stderr
    git(repo, "checkout", "-q", "feat/x")

    (repo / "b.txt").write_text("dirty\n")
    assert "uncommitted" in (refusal(repo) or "")
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.REFUSED and "uncommitted" in done.stdout + done.stderr
    git(repo, "checkout", "--", "b.txt")

    git(repo, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    git(repo, "config", "--unset", f"url.{tmp_path / 'origin.git'}.insteadOf")
    assert "GitHub" in (refusal(repo) or "")
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.REFUSED and "GitHub" in done.stdout + done.stderr

    assert not log.exists()  # the reviewer never ran


def test_finding_prints_findings_and_exits_2_without_approval(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, _ = make_stand_in(
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[note()])}
    )
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.FINDINGS, done.stderr
    assert "- b.txt:1: a nit" in done.stdout and "round 1" in done.stdout
    assert approval.read_approval(repo, head(repo)) is None
    assert approval.rounds_used(repo, "feat/x") == 1


def test_clean_review_writes_approval_for_exact_head(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, _ = make_stand_in(
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[note()])}
    )
    assert ship(repo, script, gh).returncode == ShipExit.FINDINGS
    clean, _ = make_stand_in(tmp_path, "opus2", {"answer": verdict()})
    done = ship(repo, clean, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "opus" and found.verdict == "approve"
    assert approval.rounds_used(repo, "feat/x") == 0


def test_a_blocking_re_review_invalidates_a_prior_approval(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    assert ship(repo, opus, gh).returncode == ShipExit.OK          # approved and published
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(repo, opus, gh, "--reviewer", "codex", codex=codex)
    assert done.returncode == ShipExit.FINDINGS, done.stdout
    assert approval.read_approval(repo, head(repo)).verdict == "block"   # the old approval is gone
    blocking, _ = make_stand_in(tmp_path, "opus2", {"answer": verdict(verdict="block", findings=[note()])})
    done2 = ship(repo, blocking, gh)
    assert done2.returncode == ShipExit.FINDINGS, done2.stdout     # auto re-reviewed; did not publish the block
    assert "already approved" not in done2.stdout


def test_a_blocking_re_review_voids_the_published_status(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    assert ship(repo, opus, gh).returncode == ShipExit.OK          # approved and published
    sha = head(repo)
    assert gh.data()["statuses"][sha][0]["state"] == "success"     # the pipeline merges on this status
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(repo, opus, gh, "--reviewer", "codex", codex=codex)
    assert done.returncode == ShipExit.FINDINGS, done.stdout
    assert gh.data()["statuses"][sha][0]["state"] == "failure"     # a blocked head is no longer mergeable
    assert "Voided the published approval" in done.stdout


def test_a_blocking_re_review_voids_a_status_published_from_another_branch(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    # The status belongs to the SHA, the push record to the branch: the same commit shipped from another branch
    # leaves the published status reachable for the first branch's PR even though this branch never pushed it.
    opus, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    assert ship(repo, opus, gh).returncode == ShipExit.OK          # approved and published from feat/x
    sha = head(repo)
    git(repo, "checkout", "-q", "-b", "feat/y")                    # same commit, a branch with no push record
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(repo, opus, gh, "--reviewer", "codex", codex=codex)
    assert done.returncode == ShipExit.FINDINGS, done.stdout
    assert gh.data()["statuses"][sha][0]["state"] == "failure"     # the feat/x PR can no longer merge this commit


def test_an_explicit_reviewer_is_not_bypassed_by_a_cached_approval(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    assert ship(repo, opus, gh).returncode == ShipExit.OK  # auto: Opus approves and the approval is cached
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    done = ship(repo, opus, gh, "--reviewer", "codex", codex=codex)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "already approved" not in done.stdout          # the cache did not publish: the chosen reviewer ran
    assert len(log_of(codex_log)) == 1


def test_report_file_is_written_and_its_path_printed(tmp_path: Path, repo: Path, gh: Gh) -> None:
    bad, _ = make_stand_in(tmp_path, "bad", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(repo, bad, gh)
    report = approval.store_dir(repo) / "reports" / f"{head(repo)}.md"
    assert report.is_file() and str(report) in done.stdout
    assert "a nit" in report.read_text()
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert report.is_file() and str(report) in done.stdout
    assert "a nit" not in report.read_text()
    assert approval.read_approval(repo, head(repo)).report_path == str(report)  # type: ignore[union-attr]


def test_sixth_round_stops_with_owner_message(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, log = make_stand_in(
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[note()])}
    )
    for _ in range(5):
        assert ship(repo, script, gh).returncode == ShipExit.FINDINGS
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.ROUND_LIMIT
    assert "owner" in done.stdout + done.stderr
    assert len(log_of(log)) == 5


def test_reviewer_failure_exits_3_without_a_round(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, _ = make_stand_in(tmp_path, "opus", {"stdout": "this is not json at all"})
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.REVIEWER_FAILED
    assert "no verdict" in done.stderr and "no verdict" not in done.stdout
    assert approval.rounds_used(repo, "feat/x") == 0
    assert approval.read_approval(repo, head(repo)) is None
    assert git(repo, "ls-remote", "origin", "refs/heads/feat/x") == ""  # nothing was pushed
    assert gh.data()["statuses"] == {}  # and nothing posted


def test_codex_fallback_is_marked_in_output_and_record(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, _ = make_stand_in(
        tmp_path, "opus", {"exit": 1, "stdout": "You've hit your weekly limit", "answer": None}
    )
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    done = ship(repo, opus, gh, codex=codex)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "Codex fallback: Opus out of usage" in done.stdout
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "codex-fallback"
    (status,) = gh.data()["statuses"][found.sha]
    assert status["description"] == "Codex fallback: Opus out of usage, round 1"


def test_reviewer_codex_makes_codex_the_primary_end_to_end(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    opus, opus_log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    done = ship(repo, opus, gh, "--reviewer", "codex", codex=codex)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "review was done by Codex" in done.stdout
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "codex" and found.verdict == "approve"
    assert not opus_log.exists() and len(log_of(codex_log)) == 1  # Opus never ran
    (status,) = gh.data()["statuses"][found.sha]
    assert status["description"] == "approved by codex, round 1"


def test_the_reviewer_env_var_switches_the_primary(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, opus_log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    done = ship(repo, opus, gh, codex=codex, env={"HERDR_REVIEWER": "codex"})
    assert done.returncode == ShipExit.OK, done.stderr
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "codex"
    assert not opus_log.exists() and len(log_of(codex_log)) == 1


def test_an_invalid_reviewer_is_rejected_before_any_reviewer_runs(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    done = ship(repo, script, gh, "--reviewer", "gemini")  # argparse rejects the choice
    assert done.returncode == 2 and "gemini" in done.stderr
    done = ship(repo, script, gh, env={"HERDR_REVIEWER": "gemini"})  # the env value needs its own check
    assert done.returncode == 2 and "auto, opus or codex" in done.stderr
    assert not log.exists() and not gh.log.exists()


def test_a_stray_positional_argument_is_rejected(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    done = ship(repo, opus, gh, "feat/x")
    assert done.returncode == 2 and "unexpected argument(s): feat/x" in done.stderr
    assert not log.exists() and not gh.log.exists()


def test_ship_help_says_what_wip_and_the_command_do(repo: Path) -> None:
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-m", "herdr_engineering.cli", "ship", "--help"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
    )
    flat = " ".join(done.stdout.split())
    assert "WITHOUT review" in flat and "pull request" in flat


def test_a_remote_url_only_mentioning_github_is_not_a_github_remote(repo: Path) -> None:
    from herdr_engineering.ship.command import GITHUB_URL

    good = ("git@github.com:o/r.git", "https://github.com/o/r", "https://github.com/o/r/")
    for url in (*good, "ssh://git@github.com/o/r.git"):
        assert GITHUB_URL.search(url), url
    for url in (
        "https://evil.example/github.com/o/r/extra",
        "/srv/github.com:o/r/x.git",
        "https://example.com/github.com/a/b",
        "https://notgithub.com/a/b",
        "http://github.com/o/r",
    ):
        assert not GITHUB_URL.search(url), url


def test_the_repo_slug_is_read_only_from_a_github_remote(repo: Path) -> None:
    from herdr_engineering.ship.command import REPO_SLUG

    for url in ("git@github.com:o/r.git", "https://github.com/o/r", "https://github.com/o/r/", "ssh://git@github.com/o/r.git"):
        slug = REPO_SLUG.search(url)
        assert slug and slug.group(1) == "o/r", url
    for url in ("https://evil.example/github.com/o/r", "/srv/github.com:o/r.git", "https://notgithub.com/a/b"):
        assert not REPO_SLUG.search(url), url


def test_a_blocking_re_review_voids_a_status_published_from_a_fresh_clone(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    # The approval cache lives in the worktree's git dir; a fresh clone of the same commit has none. The status
    # belongs to the SHA on GitHub, so a blocking re-review there must revoke it even with no local approval at all.
    opus, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    assert ship(repo, opus, gh).returncode == ShipExit.OK          # approved and published from feat/x
    sha = head(repo)
    assert gh.data()["statuses"][sha][0]["state"] == "success"
    clone = tmp_path / "fresh-clone"
    git(tmp_path, "init", "-q", str(clone))                        # a checkout that never reviewed anything
    git(clone, "remote", "add", "origin", "https://github.com/o/r.git")
    git(clone, "config", f"url.{repo}.insteadOf", "https://github.com/o/r.git")
    git(clone, "fetch", "-q", "origin", "main:refs/remotes/origin/main")
    git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")  # what a real clone sets
    git(clone, "fetch", "-q", "origin", "feat/x")
    git(clone, "checkout", "-q", "-b", "feat/x", "FETCH_HEAD")     # same commit, empty approval cache
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict(verdict="block", findings=[note()])})
    done = ship(clone, opus, gh, "--reviewer", "codex", codex=codex)
    assert done.returncode == ShipExit.FINDINGS, done.stdout
    assert gh.data()["statuses"][sha][0]["state"] == "failure"     # revoked on the strength of the SHA alone
    assert approval.read_approval(clone, sha) is None or approval.read_approval(clone, sha).verdict == "block"
