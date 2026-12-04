"""Merge cadence of the herdr-always-on-review timer: it must run often enough that merges follow green gates."""

from __future__ import annotations

import configparser
import json
import re
from pathlib import Path

import pytest

TIMER = (
    Path(__file__).resolve().parents[2] / "deploy" / "ci-review" / "herdr-always-on-review.timer"
)

_UNITS = {
    "us": 1e-6,
    "usec": 1e-6,
    "ms": 1e-3,
    "msec": 1e-3,
    "": 1,
    "s": 1,
    "sec": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "week": 604800,
    "weeks": 604800,
}


def systemd_seconds(span: str) -> float:
    """Convert a systemd time span such as `5min`, `1h`, `300`, `1h 30min` to seconds."""
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]*)", span.strip().lower())
    assert parts and "".join(f"{n}{u}" for n, u in parts) == re.sub(
        r"\s+", "", span.strip().lower()
    ), span
    for _, unit in parts:
        assert unit in _UNITS, f"unsupported systemd time unit {unit!r} in {span!r}"
    return sum(float(n) * _UNITS[u] for n, u in parts)


def test_systemd_seconds_forms() -> None:
    assert systemd_seconds("5min") == 300
    assert systemd_seconds("1h") == 3600
    assert systemd_seconds("300") == 300
    assert systemd_seconds("300s") == 300


def test_systemd_seconds_unknown_unit_is_named() -> None:
    with pytest.raises(AssertionError, match="unsupported systemd time unit 'month' in '2month'"):
        systemd_seconds("2month")


def test_timer_interval_is_short_enough_for_merging() -> None:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # systemd keys are case-sensitive
    parser.read_string(TIMER.read_text())
    interval = systemd_seconds(parser["Timer"]["OnUnitActiveSec"])
    assert 0 < interval <= 600


# ---------------- the merge step: the review host is the only merger of enrolled pull requests ----------------

REPO = "acme/widget"
AGENT = "Opus agent review"


@pytest.fixture
def env(review_env, pipeline_helpers):
    review_env.pl = pipeline_helpers                    # set_base_file, on_env, add_status, add_comment
    return review_env


def agent_status(env, state="success", sha=None):
    st = env.gh_state()
    st["statuses"][sha or env.head].insert(0, {"context": AGENT, "state": state, "description": "x"})
    env.write_gh(st)


def sweep(env, post=True):
    return env.run("poll", "--repo", REPO, post=post)


def merge_step(env) -> str:
    """Only the merge step, with no review pass before it."""
    mod = env.mod
    return mod.merge_when_green(mod.load_config(str(env.cfg_path)), mod.ai.Gh(dry_run=False), REPO, 7, env.head)


def merge_argvs(env) -> list[list[str]]:
    calls = [json.loads(x)["argv"] for x in (env.bin / "gh.log").read_text().splitlines()]
    return [a for a in calls if a[:2] == ["pr", "merge"]]


def host_record(env, sha=None, base="main", mode="on", n=7):
    """What the host writes at the moment it posts `Opus agent review` success in mode on."""
    cfg = env.mod.load_config(str(env.cfg_path))
    env.mod.State(cfg).put(f"{REPO}#{n}#tier2", agent_success={"sha": sha or env.head, "base": base, "mode": mode})


def ready(env, mode="on", record=True, local=True):
    """An enrolled head the host approved itself: the agent status, the host's record, and a trusted local result."""
    env.pl.set_base_file(env, f"mode: {mode}\nrisky_globs: ['deploy/**']\n")
    env.config(post=True)
    agent_status(env)
    if record:
        host_record(env)
    if local:
        env.pl.add_status(env), env.pl.add_comment(env)


def set_pr(env, **kw):
    st = env.gh_state()
    st["prs"]["7"].update(kw)
    env.write_gh(st)


def test_merge_uses_exact_flags(env):
    ready(env)
    sweep(env)        # nothing to review: the head is already approved
    assert merge_argvs(env) == [["pr", "merge", "7", "--repo", REPO, "--squash", "--delete-branch",
                                 "--match-head-commit", env.head]]
    assert env.gh_state()["prs"]["7"]["merged"] is True


def test_merge_never_uses_admin_or_auto(env):
    ready(env)
    sweep(env)
    flat = " ".join(merge_argvs(env)[0])
    assert "--admin" not in flat and "--auto" not in flat


def test_merge_refused_when_head_moved(env):
    ready(env)
    set_pr(env, head_at_merge="f" * 40)                              # the head advances between the check and the merge
    sweep(env)                                                        # a refused merge never breaks the poll
    assert merge_argvs(env)[0][-1] == env.head                        # the old SHA is what the merge command carried
    assert not env.gh_state()["prs"]["7"].get("merged")
    assert [w for w in env.gh_writes() if w["body"].get("context") == AGENT or "/comments" in w["path"]] == []


def test_merge_when_green_reports_refused_not_an_exception(env):
    ready(env)
    set_pr(env, head_at_merge="f" * 40)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    assert mod.merge_when_green(cfg, mod.ai.Gh(dry_run=False), REPO, 7, env.head) == "refused"


def test_merge_when_green_returns_merged_and_waiting(env):
    ready(env)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    gh = mod.ai.Gh(dry_run=False)
    assert mod.merge_when_green(cfg, gh, REPO, 7, env.head) == "merged"
    env2 = None
    del env2
    st = env.gh_state()
    st["prs"]["7"]["merged"] = False
    st["statuses"][env.head] = [s for s in st["statuses"][env.head] if s["context"] != AGENT]
    env.write_gh(st)
    assert mod.merge_when_green(cfg, gh, REPO, 7, env.head) == "waiting"      # no Opus status: not merged


def test_draft_pr_is_never_merged(env):
    ready(env)
    set_pr(env, draft=True)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    assert mod.merge_when_green(cfg, mod.ai.Gh(dry_run=False), REPO, 7, env.head) != "merged"
    assert merge_argvs(env) == []


@pytest.mark.parametrize("state", ["pending", "failure"])
def test_opus_status_not_success_does_not_merge(env, state):
    env.pl.set_base_file(env, "mode: on\nrisky_globs: ['deploy/**']\n")
    env.config(post=True)
    agent_status(env, state=state)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    assert mod.merge_when_green(cfg, mod.ai.Gh(dry_run=False), REPO, 7, env.head) == "waiting"
    assert merge_argvs(env) == []


def test_one_pending_required_check_waits(env):
    ready(env)
    st = env.gh_state()
    st["statuses"][env.head] = [s if s["context"] != "verify" else {**s, "state": "pending"}
                                for s in st["statuses"][env.head]]
    env.write_gh(st)
    sweep(env)
    assert merge_argvs(env) == []


def test_neutral_required_check_is_not_green(env):
    ready(env)
    st = env.gh_state()
    st["check_runs"][env.head] = [{"name": "GitGuardian Security Checks", "conclusion": "neutral"}]
    env.write_gh(st)
    sweep(env)
    assert merge_argvs(env) == []


def test_ruleset_required_checks_decide_when_readable(env):
    ready(env)
    env.update_gh(rules={"main": [{"type": "deletion"}, {"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": "ci/extra"}]}}]})
    sweep(env)
    assert merge_argvs(env) == []                                     # ci/extra is required by the ruleset and absent
    st = env.gh_state()
    st["statuses"][env.head].insert(0, {"context": "ci/extra", "state": "success"})
    env.write_gh(st)
    sweep(env)
    assert len(merge_argvs(env)) == 1


def test_required_checks_reads_the_ruleset(env):
    env.update_gh(rules={"release/1": [{"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": "a"}, {"context": "b"}]}}, {"type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": "a"}, {"context": "c"}]}}]})
    mod = env.mod
    assert mod.required_checks(mod.ai.Gh(dry_run=False), REPO, "release/1") == ["a", "b", "c"]


@pytest.mark.parametrize("answer", [{"error": "Resource not accessible by integration (HTTP 403)"}, None])
def test_ruleset_read_failure_falls_back_to_the_host_gates(env, answer):
    ready(env)
    if answer is not None:
        env.update_gh(rules={"main": answer})                         # None: no key at all, a 404
    sweep(env)
    assert len(merge_argvs(env)) == 1                                 # the host's gates.required are all green
    st = env.gh_state()
    st["statuses"][env.head] = [s for s in st["statuses"][env.head] if s["context"] != "verify"]
    st["prs"]["7"]["merged"] = False
    env.write_gh(st)
    sweep(env)
    assert len(merge_argvs(env)) == 1                                 # the fallback still needs `verify`


def test_required_checks_raises_on_an_unreadable_ruleset(env):
    env.update_gh(rules={"main": {"error": "Forbidden (HTTP 403)"}})
    mod = env.mod
    with pytest.raises(mod.ReviewFailed):
        mod.required_checks(mod.ai.Gh(dry_run=False), REPO, "main")


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_mode_shadow_never_merges(env, mode):
    ready(env, mode)
    assert env.review("tier2", post=True) in (env.mod.SKIPPED, env.mod.OK)
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert merge_argvs(env) == []


def test_absent_pipeline_file_never_merges(env):
    env.config(post=True)
    agent_status(env)
    sweep(env)
    env.run("poll", "--repo", REPO, post=True)
    assert merge_argvs(env) == []


def test_dry_run_never_merges(env):
    ready(env)
    env.config(post=False)
    sweep(env, post=False)
    assert merge_argvs(env) == []


def test_a_pass_that_posts_success_merges_at_its_end(env):
    env.pl.on_env(env)
    env.pl.add_status(env), env.pl.add_comment(env)                           # a trusted local result approves the head
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in env.statuses_posted() if s["context"] == AGENT] == ["success"]
    assert len(merge_argvs(env)) == 1


def test_poll_retries_merge_for_head_with_success_status(env):
    ready(env)
    set_pr(env, head_at_merge="f" * 40)                               # the first merge is refused
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert len(merge_argvs(env)) == 1 and not env.gh_state()["prs"]["7"].get("merged")
    set_pr(env, head_at_merge=env.head)                               # the cause is gone
    reviews = len(env.reviewer_calls())
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert len(merge_argvs(env)) == 2 and env.gh_state()["prs"]["7"]["merged"] is True
    assert len(env.reviewer_calls()) == reviews                       # no review: needs_review stayed false


# ---------------- poll's merge-only sweep: outside the review budget, the quota and the review slot ----------------

def add_second_pr(env, number="6"):
    """A PR on the same base, with its own head and no Opus status; the review loop reaches it first (lower number)."""
    from_sha = env.base
    (env.clone / "src/b.py").write_text("def g(x):\n    return x\n")
    B = env.pl.B.sh
    B("git", "add", ".", cwd=env.clone)
    B("git", "commit", "-qm", "second", cwd=env.clone)
    head = B("git", "rev-parse", "HEAD", cwd=env.clone)
    B("git", "push", "-q", "origin", f"{head}:refs/pull/{number}/head", cwd=env.clone)
    B("git", "reset", "-q", "--hard", env.head, cwd=env.clone)
    st = env.gh_state()
    st["prs"][number] = {**st["prs"]["7"], "head": head,
                         "diff": B("git", "diff", f"{from_sha}...{head}", cwd=env.clone) + "\n"}
    st["statuses"][head] = [s for s in st["statuses"][env.head] if s["context"] != AGENT]
    st["check_runs"][head] = st["check_runs"][env.head]
    env.write_gh(st)
    return head


def merged(env, n="7") -> bool:
    return bool(env.gh_state()["prs"][n].get("merged"))


def test_poll_merges_with_max_per_run_exhausted(env):
    ready(env)
    env.config("poll: {max_per_run: 0}\n", post=True)
    env.run("poll", "--repo", REPO, post=True)
    assert merged(env)


def test_poll_merges_when_the_review_loop_is_used_up_by_another_pr(env):
    ready(env)
    add_second_pr(env)
    env.config("poll: {max_per_run: 1}\n", post=True)
    env.reviewer("claude", answer=env.pl.B.APPROVE)
    env.run("poll", "--repo", REPO, post=True)
    assert merged(env)


def test_poll_merges_when_tier2_is_out_of_quota(env):
    ready(env)
    add_second_pr(env)
    env.reviewer("claude", answer=env.pl.B.APPROVE, exit=1, fail_stdout=env.pl.B.LIMIT_MSG)
    env.run("poll", "--repo", REPO, post=True)
    assert env.reviewer_calls(), "the other PR's review must have hit the quota"
    assert merged(env)


def test_poll_merges_a_pr_older_than_the_updated_cutoff(env):
    ready(env)
    set_pr(env, updated_at="2000-01-01T00:00:00Z")
    env.config('only_prs_updated_after: "2020-01-01T00:00:00Z"\n', post=True)
    env.run("poll", "--repo", REPO, post=True)
    assert merged(env)
    assert env.reviewer_calls() == []                                 # the cutoff still keeps it out of the review loop


def test_poll_merges_while_the_host_review_slot_is_held(env):
    ready(env)
    cfg = env.mod.load_config(str(env.cfg_path))
    slot = env.mod.ai.lock(cfg, "host-review")
    assert slot is not None
    try:
        env.run("poll", "--repo", REPO, post=True)
    finally:
        slot.close()
    assert merged(env)


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_the_sweep_never_merges_in_mode_off_or_shadow(env, mode):
    ready(env, mode)
    env.config("poll: {max_per_run: 0}\n", post=True)
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.OK
    assert merge_argvs(env) == [] and not merged(env)


def test_the_sweep_never_merges_in_a_dry_run(env):
    ready(env)
    env.config("poll: {max_per_run: 0}\n", post=False)
    env.run("poll", "--repo", REPO)
    assert merge_argvs(env) == []


def test_one_broken_pr_does_not_stop_the_sweep(env):
    ready(env)
    add_second_pr(env)
    env.pl.set_base_file(env, "mode: nonsense\n", ref="other")       # PR 6's base file is invalid: refused
    st = env.gh_state()
    st["prs"]["6"]["base"] = "other"
    env.write_gh(st)
    env.config("poll: {max_per_run: 0}\n", post=True)
    env.run("poll", "--repo", REPO, post=True)
    assert merged(env, "7") and not merged(env, "6")


def test_the_sweep_never_merges_a_pr_into_a_non_default_base(env):
    ready(env)                                                        # main has an on-file, a success and a record
    base = "evil-base"
    env.pl.set_base_file(env, "mode: on\nrisky_globs: ['deploy/**']\n", ref=base)
    host_record(env, base=base)
    set_pr(env, base=base)
    env.config("poll: {max_per_run: 0}\n", post=True)
    env.run("poll", "--repo", REPO, post=True)
    assert merge_argvs(env) == [] and not merged(env, "7")
    assert not any("/contents/" in a[-1] and "evil-base" in a[-1] for a in calls(env) if a[0] == "api")


def test_merge_when_green_returns_refused_for_an_empty_required_list(env):
    ready(env)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    cfg["gates"]["required"] = []                                     # no ruleset either: gates_green refuses
    assert mod.merge_when_green(cfg, mod.ai.Gh(dry_run=False), REPO, 7, env.head) == "refused"
    assert merge_argvs(env) == []


def calls(env) -> list[list[str]]:
    return [json.loads(x)["argv"] for x in (env.bin / "gh.log").read_text().splitlines()]


def test_the_sweep_is_cheap_first(env):
    ready(env)
    head2 = add_second_pr(env)                                        # PR 6: same base, no Opus success
    env.config("poll: {max_per_run: 0}\n", post=True)
    env.run("poll", "--repo", REPO, post=True)
    argv = calls(env)
    assert [a[-1] for a in argv if a[0] == "api" and "/contents/" in a[-1]] == [
        f"repos/{REPO}/contents/.herdr/pipeline.yaml?ref=main"]       # once for the base, not once per PR
    assert not any(a[:3] == ["pr", "view", "6"] for a in argv)        # PR 6: only the status read
    assert [a[-1] for a in argv if "/commits/" + head2 in a[-1]] == [f"repos/{REPO}/commits/{head2}/statuses?per_page=100&page=1"]
    assert merged(env, "7") and not merged(env, "6")
    assert sum(a[:3] == ["pr", "view", "7"] for a in argv) == 1       # the one safety re-read before the merge


def test_a_draft_pr_costs_the_sweep_no_read_but_the_listing(env):
    ready(env)
    set_pr(env, draft=True)
    env.config("poll: {max_per_run: 0}\n", post=True)
    env.run("poll", "--repo", REPO, post=True)
    argv = calls(env)
    assert not any(a[:2] == ["pr", "view"] or "/commits/" in a[-1] for a in argv) and merge_argvs(env) == []


def test_review_pr_on_an_already_approved_head_merges_nothing(env):
    ready(env)
    assert env.review("tier2", post=True) == env.mod.SKIPPED          # the sweep (poll) is the merge path for such heads
    assert merge_argvs(env) == []


def test_a_failing_status_read_makes_merge_when_green_wait(env):
    ready(env)
    env.update_gh(statuses_error=True)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    assert mod.merge_when_green(cfg, mod.ai.Gh(dry_run=False), REPO, 7, env.head) == "waiting"
    assert merge_argvs(env) == [] and env.gh_writes() == []


def test_the_sweep_logs_the_pr_and_exception_type(env, capsys):
    ready(env)
    env.update_gh(statuses_error=True)
    env.config("poll: {max_per_run: 0}\n", post=True)
    env.run("poll", "--repo", REPO, post=True)
    assert f"{REPO}#7: merge sweep skipped this PR: ReviewFailed" in capsys.readouterr().err


# ---------------- C2: a merge needs the host's own record of posting success and a fresh trusted local result ----------------

def test_a_legacy_success_posted_before_mode_on_is_not_merged_by_the_merge_step(env):
    ready(env, record=False)                                          # success from today's full review, no host record
    merge_step(env)
    assert merge_argvs(env) == [] and not merged(env)


def test_a_head_recorded_for_another_base_is_not_merged(env):
    ready(env, record=False)
    host_record(env, base="release/1")                                # approved while the pull request pointed elsewhere
    merge_step(env)
    assert merge_argvs(env) == [] and not merged(env)


def test_a_forged_agent_success_by_another_creator_is_not_merged(env):
    ready(env, record=False)
    st = env.gh_state()
    st["statuses"][env.head][0]["creator"] = {"login": "mallory"}      # anyone with push access can post this context
    env.write_gh(st)
    merge_step(env)
    assert merge_argvs(env) == []


def test_a_record_for_another_head_or_mode_is_not_merged(env):
    ready(env, record=False)
    host_record(env, sha="f" * 40)
    merge_step(env)
    host_record(env, mode="shadow")
    merge_step(env)
    assert merge_argvs(env) == []


def test_the_local_result_is_rechecked_at_merge_time(env):
    ready(env, local=False)                                           # recorded, but no local result any more
    sweep(env)
    assert merge_argvs(env) == []
    env.pl.add_status(env, creator="mallory"), env.pl.add_comment(env)  # a result from an untrusted login
    sweep(env)
    assert merge_argvs(env) == []


def test_the_normal_path_still_merges(env):
    ready(env)
    sweep(env)
    assert merged(env)


# ---------------- I1: the required set is the union of the ruleset, classic branch protection and the host's gates ----------------

def test_required_set_is_the_union_of_ruleset_protection_and_host_gates(env):
    ready(env)
    env.update_gh(rules={"main": [{"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": "ci/ruleset"}]}}]},
        protection={"main": {"contexts": ["ci/protection", "ci/ruleset"]}})
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    got = mod.required_set(cfg, mod.ai.Gh(dry_run=False), REPO, "main")
    assert got[:2] == ["ci/ruleset", "ci/protection"] and set(cfg["gates"]["required"]) <= set(got)
    sweep(env)
    assert merge_argvs(env) == []                                     # ci/ruleset and ci/protection are required and absent
    st = env.gh_state()
    for ctx in ("ci/ruleset", "ci/protection"):
        st["statuses"][env.head].insert(0, {"context": ctx, "state": "success"})
    env.write_gh(st)
    sweep(env)
    assert len(merge_argvs(env)) == 1


def test_a_classic_protection_context_alone_holds_the_merge(env):
    ready(env)
    env.update_gh(protection={"main": {"contexts": ["ci/woodpecker/pr/unit-gates"]}})
    sweep(env)
    assert merge_argvs(env) == []                                     # unit-gates is not on the head yet


@pytest.mark.parametrize("protection", [{"error": "Forbidden (HTTP 403)"}, None])
def test_an_unreadable_protection_is_not_an_error(env, protection):
    ready(env)
    if protection is not None:
        env.update_gh(protection={"main": protection})                # None: no protection at all, a 404
    sweep(env)
    assert len(merge_argvs(env)) == 1


def test_a_union_of_only_the_opus_context_refuses_to_merge(env, capsys):
    ready(env)
    mod = env.mod
    cfg = mod.load_config(str(env.cfg_path))
    cfg["gates"]["required"] = [AGENT]
    env.update_gh(rules={"main": [{"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": AGENT}]}}]})
    assert mod.merge_when_green(cfg, mod.ai.Gh(dry_run=False), REPO, 7, env.head) == "refused"
    assert merge_argvs(env) == []
    assert "only the Opus agent review" in capsys.readouterr().err


# ---------------- heads that carry a success this host never recorded (cut-over, retarget) ----------------

def agent_posts(env) -> list[str]:
    return [s["state"] for s in env.statuses_posted() if s["context"] == AGENT]


def recorded(env, n=7):
    cfg = env.mod.load_config(str(env.cfg_path))
    return env.mod.State(cfg).get(f"{REPO}#{n}#tier2").get("agent_success")


def test_a_head_approved_before_mode_on_gets_a_pass_that_records_and_merges(env):
    ready(env, record=False)                                          # a legacy success plus a valid local result
    assert recorded(env) is None
    env.run("poll", "--repo", REPO, post=True)
    assert agent_posts(env) == ["success"]                            # the host posts its own success
    assert recorded(env) == {"sha": env.head, "base": "main", "mode": "on"}
    assert merged(env)


def test_a_retargeted_head_gets_a_fresh_pass_under_the_new_base(env):
    ready(env, record=False)
    host_record(env, base="release/1")                                # approved under another base
    env.run("poll", "--repo", REPO, post=True)
    assert agent_posts(env) == ["success"]
    assert recorded(env)["base"] == "main"
    assert merged(env)


def test_a_head_with_a_matching_record_is_not_reviewed_again(env):
    ready(env)
    env.run("poll", "--repo", REPO, post=True)
    assert agent_posts(env) == [] and env.reviewer_calls() == []      # needs_review stayed false: no review loop
    assert merged(env)


def test_a_legacy_success_without_a_local_result_waits_and_never_merges(env):
    ready(env, record=False, local=False)
    env.run("poll", "--repo", REPO, post=True)
    assert agent_posts(env) == [] and not merged(env)


# ---------------- a host failure on a head clears its record ----------------

def test_a_failure_posted_by_the_host_clears_the_record_so_a_forged_success_never_merges(env):
    ready(env)
    env.pl.add_status(env, state="failure")                           # the local result turns invalid on this head
    assert env.review("tier2", "--force", post=True) == env.mod.OK
    assert agent_posts(env) == ["failure"] and recorded(env) is None
    agent_status(env)                                                 # someone with push access forges a success
    env.pl.add_status(env)                                            # and the local result reads ok again
    assert merge_step(env) == "waiting"                               # no record: the forged success is not the host's
    assert not merged(env) and merge_argvs(env) == []
