"""`herdr-eng ship` review half: real git repos with a real bare origin, the CLI run as a subprocess, and stand-in
`claude`/`codex` scripts (the owner approved these) that log every run so tests can count reviewer runs."""

from __future__ import annotations

from pathlib import Path

from herdr_engineering.ship import approval
from herdr_engineering.ship.command import ShipExit, refusal
from tests.ship.shiphelp import ROOT, Gh, git, ship
from tests.ship.test_review import blocker, log_of, make_stand_in, note, verdict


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
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.FINDINGS, done.stderr
    assert "- b.txt:1: wrong result" in done.stdout and "round 1" in done.stdout
    assert approval.read_approval(repo, head(repo)) is None
    assert approval.rounds_used(repo, "feat/x") == 1


def test_clean_review_writes_approval_for_exact_head(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, _ = make_stand_in(
        tmp_path, "opus", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    assert ship(repo, script, gh).returncode == ShipExit.FINDINGS
    clean, _ = make_stand_in(tmp_path, "opus2", {"answer": verdict()})
    done = ship(repo, clean, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    found = approval.read_approval(repo, head(repo))
    assert found is not None and found.reviewer == "opus" and found.verdict == "approve"
    assert approval.rounds_used(repo, "feat/x") == 0


def test_report_file_is_written_and_its_path_printed(tmp_path: Path, repo: Path, gh: Gh) -> None:
    bad, _ = make_stand_in(
        tmp_path, "bad", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    done = ship(repo, bad, gh)
    report = approval.store_dir(repo) / "reports" / f"{head(repo)}.md"
    assert report.is_file() and str(report) in done.stdout
    assert "wrong result" in report.read_text()
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert report.is_file() and str(report) in done.stdout
    assert "wrong result" not in report.read_text()
    assert approval.read_approval(repo, head(repo)).report_path == str(report)  # type: ignore[union-attr]


def blocking(tmp_path: Path, name: str, why: str) -> tuple[Path, Path]:
    return make_stand_in(
        tmp_path, name, {"answer": verdict(verdict="block", findings=[{**blocker(), "why": why}])}
    )


def test_cap_is_50_and_the_51st_round_is_refused_without_the_reviewer(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    assert approval.MAX_ROUNDS == 50
    for _ in range(49):
        approval.record_round(repo, "feat/x")
    script, log = blocking(tmp_path, "opus", "one")
    assert ship(repo, script, gh).returncode == ShipExit.FINDINGS  # round 50
    assert approval.rounds_used(repo, "feat/x") == 50
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.ROUND_LIMIT
    assert "50 review rounds" in done.stderr and "owner" in done.stderr
    assert len(log_of(log)) == 1  # the 51st ship never started the reviewer


def test_ledger_is_recorded_after_a_blocking_round_and_cleared_on_approval(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, _ = blocking(tmp_path, "opus", "first problem")
    assert ship(repo, script, gh).returncode == ShipExit.FINDINGS
    (entry,) = approval.read_ledger(repo, "feat/x")
    assert entry["round"] == 1 and entry["text"] == "first problem" and entry["file"] == "b.txt"
    clean, _ = make_stand_in(tmp_path, "clean", {"answer": verdict()})
    assert ship(repo, clean, gh).returncode == ShipExit.OK
    assert approval.read_ledger(repo, "feat/x") == []


def test_the_reviewer_is_shown_the_earlier_findings(tmp_path: Path, repo: Path, gh: Gh) -> None:
    first, _ = blocking(tmp_path, "one", "ZEBRA-FINDING")
    assert ship(repo, first, gh).returncode == ShipExit.FINDINGS
    second, log = blocking(tmp_path, "two", "another")
    assert ship(repo, second, gh).returncode == ShipExit.FINDINGS
    (seen,) = log_of(log)
    assert "Earlier rounds" in seen["stdin"] and "ZEBRA-FINDING" in seen["stdin"]
    assert "REGRESSION of round N:" in seen["stdin"]


def test_a_regression_round_is_marked_in_output_and_report(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    for n, why in enumerate(["problem A", "problem B"]):
        script, _ = blocking(tmp_path, f"r{n}", why)
        assert ship(repo, script, gh).returncode == ShipExit.FINDINGS
    script, _ = blocking(tmp_path, "r2", "problem A")  # A was fixed in round 2 and is back
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.FINDINGS
    assert "regression of round 1" in done.stdout
    report = approval.store_dir(repo) / "reports" / f"{head(repo)}.md"
    assert "regression of round 1" in report.read_text()


def test_a_branch_stops_after_three_regression_rounds(tmp_path: Path, repo: Path, gh: Gh) -> None:
    codes = []
    for n, why in enumerate(["A", "B", "A", "B", "A"]):  # rounds 3, 4 and 5 regress
        script, _ = blocking(tmp_path, f"r{n}", f"problem {why}")
        done = ship(repo, script, gh)
        codes.append(done.returncode)
    assert codes == [2, 2, 2, 2, ShipExit.ROUND_LIMIT]
    assert "ship stopped: review is oscillating on feat/x" in done.stderr
    assert "owner must be told; do not retry" in done.stderr
    script, log = blocking(tmp_path, "after", "problem B")
    again = ship(repo, script, gh)
    assert again.returncode == ShipExit.ROUND_LIMIT and "oscillating" in again.stderr
    assert not log.exists()  # refused without running the reviewer


def test_the_same_finding_four_rounds_in_a_row_stops_the_branch(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, log = blocking(tmp_path, "opus", "never fixed")
    codes = [ship(repo, script, gh) for _ in range(4)]
    assert [c.returncode for c in codes] == [2, 2, 2, ShipExit.ROUND_LIMIT]
    assert "oscillating on feat/x" in codes[-1].stderr and "not landing" in codes[-1].stderr
    assert len(log_of(log)) == 4
    assert ship(repo, script, gh).returncode == ShipExit.ROUND_LIMIT
    assert len(log_of(log)) == 4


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


def test_a_stray_positional_argument_is_rejected(tmp_path: Path, repo: Path, gh: Gh) -> None:
    opus, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    done = ship(repo, opus, gh, "feat/x")
    assert done.returncode == 2 and "unexpected argument(s): feat/x" in done.stderr
    assert not log.exists() and not gh.log.exists()


def test_ship_help_says_what_wip_and_the_command_do(repo: Path) -> None:
    import os
    import subprocess
    import sys

    # The checkout is put on PYTHONPATH (as shiphelp.ship does): the working directory is the test repository, so
    # without it the module resolves only where the package happens to be installed, and then to the installed copy.
    done = subprocess.run(
        [sys.executable, "-m", "herdr_engineering.cli", "ship", "--help"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert done.returncode == 0, done.stderr
    flat = " ".join(done.stdout.split())
    assert "WITHOUT review" in flat and "pull request" in flat
    assert "--reviewer {auto,codex}" in flat and "use Codex directly" in flat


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

    for url in (
        "git@github.com:o/r.git",
        "https://github.com/o/r",
        "https://github.com/o/r/",
        "ssh://git@github.com/o/r.git",
    ):
        slug = REPO_SLUG.search(url)
        assert slug and slug.group(1) == "o/r", url
    for url in (
        "https://evil.example/github.com/o/r",
        "/srv/github.com:o/r.git",
        "https://notgithub.com/a/b",
    ):
        assert not REPO_SLUG.search(url), url


def test_an_approve_with_notes_prints_the_notes(tmp_path: Path, repo: Path, gh: Gh) -> None:
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict(findings=[note()])})
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.OK and "- note: b.txt:1: a nit" in done.stdout


def test_reviewer_text_with_an_escape_character_prints_no_escape(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    hostile = {**note(), "why": "\x1b]0;pwn\x07x", "file": "b\x1b.txt"}
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict(findings=[hostile])})
    done = ship(repo, script, gh)
    assert (
        done.returncode == ShipExit.OK and "\x1b" not in done.stdout and "\x07" not in done.stdout
    )
    assert "?]0;pwn?x" in done.stdout


def test_a_blocking_why_with_an_escape_character_prints_no_escape(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, _ = make_stand_in(
        tmp_path,
        "opus",
        {"answer": verdict(verdict="block", findings=[{**blocker(), "why": "\x1b[31mred"}])},
    )
    done = ship(repo, script, gh)
    assert (
        done.returncode == ShipExit.FINDINGS
        and "\x1b" not in done.stdout
        and "?[31mred" in done.stdout
    )


def blocking_with_note(tmp_path: Path, name: str, why: str) -> tuple[Path, Path]:
    findings = [note(), {**blocker(), "why": why}]
    return make_stand_in(tmp_path, name, {"answer": verdict(verdict="block", findings=findings)})


def test_an_unchanged_note_across_blocked_rounds_never_trips_the_ledger(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    for n in range(5):  # a new blocker each round, the same note every round
        script, _ = blocking_with_note(tmp_path, f"r{n}", f"distinct problem {n}")
        done = ship(repo, script, gh)
        assert done.returncode == ShipExit.FINDINGS, done.stderr
        assert "regression" not in done.stdout and "oscillating" not in done.stderr
    assert [e["text"] for e in approval.read_ledger(repo, "feat/x")] == [
        f"distinct problem {n}" for n in range(5)
    ]


def test_a_blocked_round_counts_blockers_and_labels_notes(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    script, _ = blocking_with_note(tmp_path, "opus", "real defect")
    done = ship(repo, script, gh)
    assert done.returncode == ShipExit.FINDINGS
    assert "1 finding(s), round 1" in done.stdout
    assert "- b.txt:1: real defect" in done.stdout
    assert "- note: b.txt:1: a nit" in done.stdout
    assert done.stdout.index("real defect") < done.stdout.index("a nit")
