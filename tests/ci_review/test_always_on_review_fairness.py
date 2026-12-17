"""deploy/ci-review/always-on-review.py `poll`: longest-waiting head first across ALL repos, and a head that can never
be reviewed (empty diff) neither uses a max_per_run slot, nor is retried every run, nor fails the run.

Same real fixtures as test_always_on_review.py (temp git origin, stand-in gh/claude). The stand-in gh lists the PRs in
`lists[<repo>]` (default: all) and keeps one PR table, so each repo gets its own PR numbers here.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_path = Path(__file__).with_name("test_always_on_review.py")
_spec = importlib.util.spec_from_file_location("sibling_test_always_on_review_fair", _path)
B = importlib.util.module_from_spec(_spec)
sys.modules["sibling_test_always_on_review_fair"] = B
_spec.loader.exec_module(B)

REPO, sh = B.REPO, B.sh
OTHER = "metabolomics-us/other-repo"


@pytest.fixture
def env(tmp_path, monkeypatch):
    return B.Env(tmp_path, monkeypatch)


def add_pr(env, n: int, updated: str, empty: bool = False, salt: str = "") -> str:
    """PR n with its own head commit (so its statuses are its own), refs/pull/n/head pushed, updatedAt as given."""
    sh("git", "checkout", "-q", "-B", f"pr{n}", env.base, cwd=env.clone)
    (env.clone / "src/a.py").write_text(f"def f(x):\n    return eval(x) + {n}{salt}\n")
    sh("git", "commit", "-qam", f"pr {n} {salt}", cwd=env.clone)
    head = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    sh("git", "push", "-q", "origin", f"+{head}:refs/pull/{n}/head", cwd=env.clone)
    diff = "" if empty else sh("git", "diff", f"{env.base}...{head}", cwd=env.clone) + "\n"
    st = env.gh_state()
    st["prs"][str(n)] = {"head": head, "diff": diff, "updated_at": updated}
    st["statuses"][head] = [{"context": "ci/woodpecker/pr/lint", "state": "success"},
                            {"context": "verify", "state": "success"}]
    st["check_runs"][head] = [{"name": "GitGuardian Security Checks", "conclusion": "success"}]
    env.write_gh(st)
    return head


def run_poll(env, *repos):
    args = ["poll"]
    for r in repos:
        args += ["--repo", r]
    return env.run(*args, post=True)


def status_repos(env) -> list[str]:
    return [w["path"].split("/statuses/")[0].removeprefix("repos/") for w in env.gh_writes()
            if "/statuses/" in w["path"] and w["body"]["state"] == "success"]


def only_tier2(env, max_per_run: int):
    env.config(f"backfill: true\npoll: {{max_per_run: {max_per_run}}}\ntiers: {{tier1: {{enabled: false}}}}\n", post=True, wait=False)


def test_the_longest_waiting_head_goes_first_whatever_its_repo(env, capsys):
    only_tier2(env, 1)
    env.update_gh(prs={})
    add_pr(env, 7, "2026-12-16T12:00:00Z")                 # repo A, first in the list, updated recently
    add_pr(env, 8, "2026-12-15T01:00:00Z")                 # repo B, later in the list, waiting far longer
    st = env.gh_state()
    st["lists"] = {REPO: ["7"], OTHER: ["8"]}
    env.write_gh(st)
    assert run_poll(env, REPO, OTHER) == env.mod.OK
    assert status_repos(env) == [OTHER]                    # B#8 took the only slot; A#7 waits for the next run
    err = capsys.readouterr().err
    assert "2 head(s) in scope" in err and f"{OTHER}#8" in err and "max_per_run reached; 1 head(s) wait" in err


def test_a_busy_first_repo_cannot_starve_the_next_one_over_runs(env):
    only_tier2(env, 2)
    env.update_gh(prs={})
    for n in (1, 2, 3):
        add_pr(env, n, f"2026-12-16T0{n}:00:00Z")          # repo A: three PRs
    add_pr(env, 9, "2026-12-14T00:00:00Z")                 # repo B: one PR, the oldest
    st = env.gh_state()
    st["lists"] = {REPO: ["1", "2", "3"], OTHER: ["9"]}
    env.write_gh(st)
    assert run_poll(env, REPO, OTHER) == env.mod.OK
    assert status_repos(env).count(OTHER) == 1             # reached in the very first run (was: starved behind A)
    assert len(status_repos(env)) == 2


def test_stuck_heads_still_go_after_the_others(env):
    only_tier2(env, 1)
    env.update_gh(prs={})
    head = add_pr(env, 7, "2026-12-10T00:00:00Z")          # the oldest, but its tier 2 hit a usage limit for this head
    add_pr(env, 8, "2026-12-15T00:00:00Z")
    st = env.gh_state()
    st["lists"] = {REPO: ["7", "8"]}
    env.write_gh(st)
    env.mod.State(env.mod.load_config(str(env.cfg_path))).put(f"{REPO}#7#tier2", limit_sha=head)
    assert run_poll(env, REPO) == env.mod.OK
    assert status_repos(env) == [REPO]
    posted = [w["path"] for w in env.gh_writes() if "/statuses/" in w["path"]]
    assert all(env.gh_state()["prs"]["8"]["head"] in p for p in posted)


def test_an_empty_diff_takes_no_slot_does_not_fail_the_run_and_is_not_retried(env, capsys):
    only_tier2(env, 1)
    env.update_gh(prs={})
    add_pr(env, 7, "2026-12-01T00:00:00Z", empty=True)     # the oldest, can never be reviewed
    add_pr(env, 8, "2026-12-15T00:00:00Z")
    assert run_poll(env, REPO) == env.mod.OK               # not FAILED
    assert status_repos(env) == [REPO]                     # #8 still got the single slot
    assert "cannot be reviewed (the diff is empty)" in capsys.readouterr().err
    diffs = lambda: [a for a in (json.loads(x)["argv"] for x in (env.bin / "gh.log").read_text().splitlines())
                     if a[:3] == ["pr", "diff", "7"]]
    assert len(diffs()) == 1
    assert run_poll(env, REPO) == env.mod.OK
    assert len(diffs()) == 1                               # parked for this head: GitHub's diff is not read again


def test_a_parked_head_is_reviewed_again_once_it_moves(env):
    only_tier2(env, 5)
    env.update_gh(prs={})
    add_pr(env, 7, "2026-12-01T00:00:00Z", empty=True)
    assert run_poll(env, REPO) == env.mod.OK
    state = env.mod.State(env.mod.load_config(str(env.cfg_path)))
    assert state.get(f"{REPO}#7#tier2")["permanent_sha"] == env.gh_state()["prs"]["7"]["head"]
    assert env.reviewer_calls() == []
    add_pr(env, 7, "2026-12-02T00:00:00Z", salt="v2")               # a new head for #7 with a real diff
    assert run_poll(env, REPO) == env.mod.OK
    assert status_repos(env) == [REPO]                      # reviewed now: the park was for the old head only


def test_a_transient_failure_still_fails_the_run_and_counts(env):
    only_tier2(env, 5)
    env.update_gh(prs={})
    add_pr(env, 7, "2026-12-01T00:00:00Z")
    env.reviewer("claude", exit=1)
    assert run_poll(env, REPO) == env.mod.FAILED
    assert env.mod.State(env.mod.load_config(str(env.cfg_path))).get(f"{REPO}#7#tier2")["failures"] == 1


def test_force_reviews_a_parked_head_and_a_new_base_unparks_it(env):
    only_tier2(env, 5)
    env.update_gh(prs={})
    add_pr(env, 7, "2026-12-01T00:00:00Z", empty=True)
    assert run_poll(env, REPO) == env.mod.OK
    assert env.review("tier2", post=True) == env.mod.SKIPPED            # parked: skipped before any read of the diff
    n_diffs = lambda: sum(1 for x in (env.bin / "gh.log").read_text().splitlines()
                          if json.loads(x)["argv"][:3] == ["pr", "diff", "7"])
    assert n_diffs() == 1
    env.review("tier2", "--force", post=True)                           # forced: it really tries again
    assert n_diffs() == 2
    st = env.gh_state()
    st["prs"]["7"]["base"] = "release"                                  # retargeted: same head, another base
    env.write_gh(st)
    env.update_gh(contents={})
    run_poll(env, REPO)
    assert n_diffs() == 3
