"""Merge cadence of the herdr-always-on-review timer: it must run often enough that merges follow green gates."""

from __future__ import annotations

import configparser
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

import importlib.util  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402

_P = Path(__file__).with_name("test_always_on_review_pipeline.py")
_spec = importlib.util.spec_from_file_location("sibling_test_always_on_review_pipeline", _P)
PL = importlib.util.module_from_spec(_spec)
sys.modules["sibling_test_always_on_review_pipeline"] = PL
_spec.loader.exec_module(PL)
B = PL.B
REPO = B.REPO
AGENT = "Opus agent review"


@pytest.fixture
def env(tmp_path, monkeypatch):
    return B.Env(tmp_path, monkeypatch)


def agent_status(env, state="success", sha=None):
    st = env.gh_state()
    st["statuses"][sha or env.head].insert(0, {"context": AGENT, "state": state, "description": "x"})
    env.write_gh(st)


def merge_argvs(env) -> list[list[str]]:
    calls = [json.loads(x)["argv"] for x in (env.bin / "gh.log").read_text().splitlines()]
    return [a for a in calls if a[:2] == ["pr", "merge"]]


def ready(env, mode="on"):
    PL.set_base_file(env, f"mode: {mode}\nrisky_globs: ['deploy/**']\n")
    env.config(post=True)
    agent_status(env)


def set_pr(env, **kw):
    st = env.gh_state()
    st["prs"]["7"].update(kw)
    env.write_gh(st)


def test_merge_uses_exact_flags(env):
    ready(env)
    assert env.review("tier2", post=True) == env.mod.SKIPPED        # nothing to review: the head is already approved
    assert merge_argvs(env) == [["pr", "merge", "7", "--repo", REPO, "--squash", "--delete-branch",
                                 "--match-head-commit", env.head]]
    assert env.gh_state()["prs"]["7"]["merged"] is True


def test_merge_never_uses_admin_or_auto(env):
    ready(env)
    env.review("tier2", post=True)
    flat = " ".join(merge_argvs(env)[0])
    assert "--admin" not in flat and "--auto" not in flat


def test_merge_refused_when_head_moved(env):
    ready(env)
    set_pr(env, head_at_merge="f" * 40)                              # the head advances between the check and the merge
    assert env.review("tier2", post=True) == env.mod.SKIPPED         # a refused merge never breaks the pass
    assert merge_argvs(env)[0][-1] == env.head                        # the old SHA is what the merge command carried
    assert not env.gh_state()["prs"]["7"].get("merged")
    assert env.gh_writes() == []                                      # nothing else is posted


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
    PL.set_base_file(env, "mode: on\nrisky_globs: ['deploy/**']\n")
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
    assert env.review("tier2", post=True) == env.mod.SKIPPED
    assert merge_argvs(env) == []


def test_neutral_required_check_is_not_green(env):
    ready(env)
    st = env.gh_state()
    st["check_runs"][env.head] = [{"name": "GitGuardian Security Checks", "conclusion": "neutral"}]
    env.write_gh(st)
    env.review("tier2", post=True)
    assert merge_argvs(env) == []


def test_ruleset_required_checks_decide_when_readable(env):
    ready(env)
    env.update_gh(rules={"main": [{"type": "deletion"}, {"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": "ci/extra"}]}}]})
    env.review("tier2", post=True)
    assert merge_argvs(env) == []                                     # ci/extra is required by the ruleset and absent
    st = env.gh_state()
    st["statuses"][env.head].insert(0, {"context": "ci/extra", "state": "success"})
    env.write_gh(st)
    env.review("tier2", post=True)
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
    env.review("tier2", post=True)
    assert len(merge_argvs(env)) == 1                                 # the host's gates.required are all green
    st = env.gh_state()
    st["statuses"][env.head] = [s for s in st["statuses"][env.head] if s["context"] != "verify"]
    st["prs"]["7"]["merged"] = False
    env.write_gh(st)
    env.review("tier2", post=True)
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
    assert env.run("poll", "--repo", REPO, post=True) is not None
    assert merge_argvs(env) == []


def test_absent_pipeline_file_never_merges(env):
    env.config(post=True)
    agent_status(env)
    env.review("tier2", post=True)
    env.run("poll", "--repo", REPO, post=True)
    assert merge_argvs(env) == []


def test_dry_run_never_merges(env):
    ready(env)
    env.config(post=False)
    env.review("tier2")
    assert merge_argvs(env) == []


def test_a_pass_that_posts_success_merges_at_its_end(env):
    PL.on_env(env)
    PL.add_status(env), PL.add_comment(env)                           # a trusted local result approves the head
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
