"""`herdr-eng ship` publish half: a real bare origin behind the GitHub-URL rewrite and the recording `gh`
stand-in (owner-approved) from shiphelp."""

from __future__ import annotations

import json
from pathlib import Path

from herdr_engineering.ship import approval
from herdr_engineering.ship.command import ShipExit
from herdr_engineering.ship.local_result import parse_block
from tests.ship.shiphelp import Gh, commit, git, origin_tip, ship
from tests.ship.test_review import blocker, log_of, make_stand_in, verdict


def test_a_commit_made_during_the_review_does_not_ride_along(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    """A real `ship` run whose stand-in reviewer commits to the repository while it reviews."""
    reviewed = git(repo, "rev-parse", "HEAD")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    racing = tmp_path / "racing-reviewer"
    racing.write_text(
        "#!/bin/sh\n"
        f"echo racing > {repo}/racing.txt\n"
        f"git -C {repo} add racing.txt\n"
        f"git -C {repo} -c user.name=t -c user.email=t@e.x commit -q -m racing\n"
        f'exec {good} "$@"\n'
    )
    racing.chmod(0o755)
    done = ship(repo, racing, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    assert git(repo, "rev-parse", "HEAD") != reviewed  # the racing commit did land locally
    assert origin_tip(repo) == reviewed
    assert approval.read_approval(repo, reviewed) is not None
    assert approval.read_approval(repo, git(repo, "rev-parse", "HEAD")) is None
    assert list(gh.data()["statuses"]) == [reviewed]  # the status is for the reviewed commit only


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
        "amended",
    )
    good2, _ = make_stand_in(tmp_path, "good2", {"answer": verdict()})
    done = ship(repo, good2, gh)
    assert done.returncode == ShipExit.PUBLISH_FAILED, done.stdout
    assert "ship failed: git push of" in done.stderr and "to feat/x failed:" in done.stderr
    assert "stale info" in done.stderr
    assert origin_tip(repo) == foreign


def test_a_merged_and_deleted_remote_branch_ships_again(tmp_path: Path, repo: Path, gh: Gh) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    origin = tmp_path / "origin.git"
    git(
        origin, "update-ref", "-d", "refs/heads/feat/x"
    )  # the PR merged and GitHub deleted the branch
    second = commit(repo, "after-merge.txt")
    good2, _ = make_stand_in(tmp_path, "good2", {"answer": verdict()})
    done = ship(repo, good2, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    assert origin_tip(repo) == second
    assert approval.read_pushed(repo, "feat/x") == second


def _pipeline_file(repo: Path, branch: str, mode: str) -> None:
    git(repo, "checkout", "-q", branch)
    (repo / ".herdr").mkdir(exist_ok=True)
    (repo / ".herdr" / "pipeline.yaml").write_text(f"mode: {mode}\n")
    git(repo, "add", ".herdr/pipeline.yaml")
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@e.x",
        "commit",
        "-q",
        "-m",
        f"pipeline {mode}",
    )


def test_the_next_step_comes_from_the_base_file_at_mode_on(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    _pipeline_file(
        repo, "main", "on"
    )  # only the BASE says on; the shipped branch does not carry the file
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "feat/x")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "Native auto-merge is armed" in done.stdout
    # Issue #1093: ship arms GitHub's native auto-merge itself at mode on. Arming is the GraphQL
    # mutation, addressed by the pull request's node id; REST has no write for it.
    prs = gh.data()["prs"]
    assert prs and prs[0]["auto_merge"] == {"merge_method": "squash"}
    mutations = [
        json.loads(c["stdin"]) for c in gh.calls() if c["argv"][:2] == ["api", "graphql"]
    ]
    assert len(mutations) == 1
    assert "enablePullRequestAutoMerge" in mutations[0]["query"]
    assert "mergeMethod: SQUASH" in mutations[0]["query"]
    assert mutations[0]["variables"] == {"id": prs[0]["node_id"]}


def test_arming_that_github_accepts_but_does_not_apply_is_reported_not_claimed(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    """The earlier REST PATCH answered 200 and armed nothing, and ship printed "armed". The arming is
    now read back from the pull request, so an accepted request that left it un-armed is a warning."""
    _pipeline_file(repo, "main", "on")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "feat/x")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh, env={"STAND_IN_AUTO_MERGE_NOOP": "1"})
    assert done.returncode == ShipExit.OK, done.stderr
    assert "could not arm auto-merge" in done.stderr and "is not armed" in done.stderr
    assert "Native auto-merge is armed" not in done.stdout
    assert not gh.data()["prs"][0]["auto_merge"]


def test_a_second_ship_of_an_armed_pull_request_does_not_arm_it_again(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    _pipeline_file(repo, "main", "on")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "feat/x")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    commit(repo, "second.txt")
    again = ship(repo, good, gh)
    assert again.returncode == ShipExit.OK, again.stderr
    assert "Native auto-merge is armed" in again.stdout
    assert sum(c["argv"][:2] == ["api", "graphql"] for c in gh.calls()) == 1


def test_a_branch_that_says_on_does_not_make_the_base_on(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    _pipeline_file(repo, "feat/x", "on")  # the head file says on, the base has none
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "not at pipeline mode on" in done.stdout
    assert "arm `gh pr merge --auto --squash`" in done.stdout
    assert "Native auto-merge is armed" not in done.stdout
    assert not any(
        "merge" in c["argv"] for c in gh.calls() if c["argv"][0] != "api"
    )  # ship never arms it
    assert not any(p.get("auto_merge") for p in gh.data()["prs"])  # and never PATCHes auto-merge on


def test_an_unreadable_base_file_is_reported_and_never_advises_auto_merge(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    _pipeline_file(repo, "main", "bogus")  # the base file cannot be parsed
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "feat/x")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "could not read the base pipeline file; check its mode before merging" in done.stdout
    assert "arm `gh pr merge --auto --squash`" not in done.stdout
    assert "Native auto-merge is armed" not in done.stdout
    assert not any(p.get("auto_merge") for p in gh.data()["prs"])  # never arms it on an unreadable base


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


def test_wip_never_arms_auto_merge_even_at_mode_on(tmp_path: Path, repo: Path, gh: Gh) -> None:
    """Issue #1093: a `--wip` push is never reviewed and never gets a PR, so it never arms auto-merge,
    even when the base is enrolled at pipeline mode on."""
    _pipeline_file(repo, "main", "on")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "feat/x")
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    done = ship(repo, script, gh, "--wip")
    assert done.returncode == ShipExit.OK, done.stderr
    assert "Native auto-merge is armed" not in done.stdout
    assert not gh.log.exists()  # no GitHub call at all: no PR, no status, no auto-merge PATCH


def test_an_auto_merge_arming_failure_is_a_warning_and_the_publish_still_succeeds(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    """Issue #1093: arming is best-effort. A GitHub that refuses (no admin scope, a race) must not
    fail the ship: the review, push, status and PR comment are already published."""
    _pipeline_file(repo, "main", "on")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "feat/x")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh, env={"STAND_IN_FAIL_AUTO_MERGE": "1"})
    assert done.returncode == ShipExit.OK, done.stderr
    assert "could not arm auto-merge" in done.stderr
    assert "Native auto-merge is armed" not in done.stdout
    assert "run `herdr-eng ship` again" in done.stdout and "tell the owner" in done.stdout
    assert "gh pr merge" not in done.stdout  # never advises the merge by hand that AGENTS.md forbids
    st = gh.data()
    assert len(st["prs"]) == 1 and not st["prs"][0]["auto_merge"]  # the PR exists, un-armed
    sha = git(repo, "rev-parse", "HEAD")
    assert [(s["context"], s["state"]) for s in st["statuses"][sha]] == [
        ("Opus local review", "success")
    ]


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
    assert "ship failed: publishing to GitHub failed:" in done.stderr
    assert "stand-in gh: refused" in done.stderr


def test_findings_post_nothing_and_push_nothing(tmp_path: Path, repo: Path, gh: Gh) -> None:
    bad, _ = make_stand_in(
        tmp_path, "bad", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    done = ship(repo, bad, gh)
    assert done.returncode == ShipExit.FINDINGS
    # A remote status lookup is necessary even when this clone has never published.
    assert gh.calls()
    assert all("/statuses?" in " ".join(c["argv"]) and "-X" not in c["argv"] for c in gh.calls())
    ls = git(repo, "ls-remote", "origin", "refs/heads/feat/x")
    assert ls == ""


def test_amend_then_ship_again_pushes_with_the_lease(tmp_path: Path, repo: Path, gh: Gh) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    first = git(repo, "rev-parse", "HEAD")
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
        "amended",
    )
    new = git(repo, "rev-parse", "HEAD")
    assert new != first
    trace = tmp_path / "trace.txt"
    good2, _ = make_stand_in(tmp_path, "good2", {"answer": verdict()})
    done = ship(repo, good2, gh, env={"GIT_TRACE": str(trace)})
    assert done.returncode == ShipExit.OK, done.stderr
    assert origin_tip(repo) == new
    pushes = [x for x in trace.read_text().splitlines() if " push " in x and "built-in" in x]
    assert any(f"--force-with-lease=refs/heads/feat/x:{first}" in x for x in pushes), pushes
    assert len(gh.data()["prs"]) == 1  # the second ship updated the PR


def test_second_ship_of_a_new_head_updates_the_existing_pr(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    commit(repo, "c.txt")
    good2, _ = make_stand_in(tmp_path, "good2", {"answer": verdict()})
    assert ship(repo, good2, gh).returncode == ShipExit.OK
    assert len(gh.data()["prs"]) == 1
    methods = [c["argv"][2] for c in gh.calls() if "-X" in c["argv"] and "pulls" in c["argv"][3]]
    assert methods == ["POST", "PATCH"]


def test_rerun_after_a_gh_failure_publishes_without_another_review(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, log = make_stand_in(tmp_path, "good", {"answer": verdict()})
    failed = ship(repo, good, gh, env={"STAND_IN_FAIL": "user"})
    assert failed.returncode == ShipExit.PUBLISH_FAILED
    assert len(log_of(log)) == 1
    again = ship(repo, good, gh)
    assert again.returncode == ShipExit.OK, again.stderr
    assert len(log_of(log)) == 1  # no second reviewer run
    sha = git(repo, "rev-parse", "HEAD")
    assert {s["state"] for s in gh.data()["statuses"][sha]} == {"success"}
    assert len(gh.data()["comments"]) == 1


def test_a_stale_wip_variable_does_not_leak_into_a_reviewed_push(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    seen = tmp_path / "hook-env"
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-push").write_text(f'#!/bin/sh\necho "[$HERDR_SHIP_WIP]" > {seen}\n')
    (hooks / "pre-push").chmod(0o755)
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh, env={"HERDR_SHIP_WIP": "1"})
    assert done.returncode == ShipExit.OK, done.stderr
    assert seen.read_text().strip() == "[]"


def test_wip_ignores_the_round_limit(tmp_path: Path, repo: Path, gh: Gh) -> None:
    bad, _ = make_stand_in(
        tmp_path, "bad", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    for _ in range(approval.MAX_ROUNDS):
        approval.record_round(repo, "feat/x")
    assert ship(repo, bad, gh).returncode == ShipExit.ROUND_LIMIT
    done = ship(repo, bad, gh, "--wip")
    assert done.returncode == ShipExit.OK, done.stderr
    assert origin_tip(repo) == git(repo, "rev-parse", "HEAD")


def test_an_approval_whose_report_is_gone_is_reviewed_again(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh, env={"STAND_IN_FAIL": "user"}).returncode == ShipExit.PUBLISH_FAILED
    sha = git(repo, "rev-parse", "HEAD")
    (approval.store_dir(repo) / "reports" / f"{sha}.md").unlink()
    done = ship(repo, good, gh)  # the approval's report is gone: review again, then publish
    assert done.returncode == ShipExit.OK, done.stderr


def test_a_second_ship_of_the_same_head_does_not_post_the_same_success_again(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    assert ship(repo, good, gh).returncode == ShipExit.OK
    sha = git(repo, "rev-parse", "HEAD")
    assert len(gh.data()["statuses"][sha]) == 1
    assert len(gh.data()["comments"]) == 1


def test_an_approval_made_against_another_base_is_reviewed_again(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    good, log = make_stand_in(tmp_path, "good", {"answer": verdict()})
    git(repo, "branch", "other", "main")
    git(repo, "push", "-q", "origin", "other")
    assert ship(repo, good, gh).returncode == ShipExit.OK
    assert len(log_of(log)) == 1
    assert ship(repo, good, gh).returncode == ShipExit.OK
    assert len(log_of(log)) == 1  # same base: no second review
    assert ship(repo, good, gh, "--base", "origin/other").returncode == ShipExit.OK
    assert len(log_of(log)) == 2  # another base: reviewed against that one


def test_ship_warns_when_the_gh_login_is_not_trusted_by_the_pipeline_file(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    (repo / ".herdr").mkdir()
    (repo / ".herdr" / "pipeline.yaml").write_text("mode: on\ntrusted_logins: [someone-else]\n")
    git(repo, "add", ".herdr")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", "enrol")
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    done = ship(repo, good, gh)
    assert done.returncode == ShipExit.OK, done.stderr
    assert "gh login dev is not in trusted_logins" in done.stderr


def test_a_plain_push_after_ship_does_not_stale_the_lease_for_a_fast_forward(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    """ship records the commit it pushed; a later plain `git push` moves origin past it. The next ship is a
    fast-forward of origin and must push (without the stale lease) instead of failing with "stale info"."""
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    assert ship(repo, good, gh).returncode == ShipExit.OK
    first = git(repo, "rev-parse", "HEAD")
    manual = commit(repo, "manual.txt")
    git(
        repo, "push", "-q", "origin", "HEAD:refs/heads/feat/x"
    )  # outside ship: pushed.json still says `first`
    assert approval.read_pushed(repo, "feat/x") == first and origin_tip(repo) == manual
    newest = commit(repo, "newest.txt")
    trace = tmp_path / "trace.txt"
    good2, _ = make_stand_in(tmp_path, "good2", {"answer": verdict()})
    done = ship(repo, good2, gh, env={"GIT_TRACE": str(trace)})
    assert done.returncode == ShipExit.OK, done.stderr
    assert origin_tip(repo) == newest
    assert approval.read_pushed(repo, "feat/x") == newest
    pushes = [x for x in trace.read_text().splitlines() if " push " in x and "built-in" in x]
    assert pushes and not any("--force-with-lease" in x for x in pushes), pushes


def test_block_revokes_cached_and_published_success(tmp_path: Path, repo: Path, gh: Gh) -> None:
    good, _ = make_stand_in(tmp_path, "good", {"answer": verdict()})
    bad, _ = make_stand_in(
        tmp_path, "bad", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    git(repo, "branch", "other", "main")
    git(repo, "push", "-q", "origin", "other")
    assert ship(repo, good, gh).returncode == ShipExit.OK
    sha = git(repo, "rev-parse", "HEAD")
    original = approval.read_approval(repo, sha)
    assert original is not None
    assert ship(repo, bad, gh, "--base", "origin/other").returncode == ShipExit.FINDINGS
    assert approval.read_approval(repo, sha) is None
    assert gh.data()["statuses"][sha][0]["state"] == "failure"
    approval.write_approval(repo, original)
    git(repo, "push", "origin", "--delete", "feat/x")
    before = len(gh.calls())
    assert ship(repo, bad, gh).returncode != ShipExit.OK
    assert all("-X" not in c["argv"] for c in gh.calls()[before:])
    assert not git(repo, "ls-remote", "origin", "refs/heads/feat/x")
    assert gh.data()["statuses"][sha][0]["state"] == "failure"
    assert approval.read_approval(repo, sha) is None


def test_block_of_already_pushed_head_revokes_even_without_status(
    tmp_path: Path, repo: Path, gh: Gh
) -> None:
    git(repo, "push", "origin", "HEAD:refs/heads/feat/x")
    bad, _ = make_stand_in(
        tmp_path, "bad", {"answer": verdict(verdict="block", findings=[blocker()])}
    )
    assert ship(repo, bad, gh).returncode == ShipExit.FINDINGS
    sha = git(repo, "rev-parse", "HEAD")
    assert gh.data()["statuses"][sha][0]["state"] == "failure"
