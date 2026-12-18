"""deploy/ci-review/always-on-review.py: `.herdr/pipeline.yaml` is read from the BASE branch through the contents API.

Same fixtures as test_always_on_review.py (real temp git origin, PR head under refs/pull/7/head, stand-in gh/claude/
codex). The stand-in gh answers the contents API from `contents` in its state, keyed `<ref>:<path>`, with a 404 when
the key is absent, so a read at any ref but the base reads as "not enrolled" and the head cannot be what decides.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_path = Path(__file__).with_name("test_always_on_review.py")
_spec = importlib.util.spec_from_file_location("sibling_test_always_on_review", _path)
B = importlib.util.module_from_spec(_spec)
sys.modules["sibling_test_always_on_review"] = B
_spec.loader.exec_module(B)

REPO, sh = B.REPO, B.sh
FILE = ".herdr/pipeline.yaml"


@pytest.fixture
def env(tmp_path, monkeypatch):
    return B.Env(tmp_path, monkeypatch)


def set_base_file(env, text: str | dict | None, ref: str = "main") -> None:
    contents = env.gh_state().get("contents", {})
    if text is None:
        contents.pop(f"{ref}:{FILE}", None)
    else:
        contents[f"{ref}:{FILE}"] = text
    env.update_gh(contents=contents)


def contents_calls(env) -> list[str]:
    import json

    calls = [json.loads(x)["argv"] for x in (env.bin / "gh.log").read_text().splitlines()]
    return [a[-1] for a in calls if a[0] == "api" and "/contents/" in a[-1]]


def gh_argvs(env) -> list[list[str]]:
    import json

    return [json.loads(x)["argv"] for x in (env.bin / "gh.log").read_text().splitlines()]


def states(env) -> list[str]:
    return [s["state"] for s in env.statuses_posted()]


def test_mode_off_or_absent_file_keeps_todays_behaviour(env, capsys):
    env.config('risky: {globs: ["deploy/**"]}\n', post=True)
    assert env.review("tier2", post=True) == env.mod.OK            # absent: a 404 from the contents API
    assert states(env) == ["pending", "success"]
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]
    assert contents_calls(env) == [f"repos/{REPO}/contents/{FILE}?ref=main"]
    assert "not enrolled" in capsys.readouterr().err


def test_mode_off_uses_the_host_risky_globs_not_the_files(env):
    set_base_file(env, "mode: off\nrisky_globs: ['src/**']\n")
    env.config('risky: {globs: ["deploy/**"]}\n', post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    assert states(env) == ["pending", "success"]
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]


def test_pipeline_file_is_read_from_base_not_head(env, capsys):
    set_base_file(env, "mode: on\nrisky_globs: ['src/**']\ntrusted_logins: [berlinguyinca]\n")
    # the PR head rewrites the file to switch the pipeline off, empty the risky list and trust mallory
    (env.clone / ".herdr").mkdir()
    (env.clone / FILE).write_text("mode: off\nrisky_globs: []\ntrusted_logins: [mallory]\n")
    sh("git", "add", ".", cwd=env.clone)
    sh("git", "commit", "-qm", "rewrite the pipeline file", cwd=env.clone)
    sh("git", "push", "-q", "origin", "HEAD:refs/pull/7/head", "--force", cwd=env.clone)
    head = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    st = env.gh_state()
    st["prs"]["7"]["head"] = head
    st["statuses"][head] = st["statuses"].pop(env.head)
    st["check_runs"][head] = st["check_runs"].pop(env.head)
    env.write_gh(st)
    env.head = head
    # mallory is trusted only by the PR head's file: under the base file her local result must not count
    add_status(env, creator="mallory"), add_comment(env, login="mallory")
    env.config(post=True)                                   # the host has no risky globs: only the base file adds one
    assert env.review("tier2", post=True) == env.mod.OK
    assert env.reviewer_calls() == []                       # the head's mode off / empty globs did not skip the gate
    assert states(env) == ["failure"]                       # mode on from the BASE file, mallory not trusted there
    assert "pipeline mode=on" in capsys.readouterr().err
    assert contents_calls(env) == [f"repos/{REPO}/contents/{FILE}?ref=main"]    # the base ref, never the head


@pytest.mark.parametrize("bad", [
    "mode: sometimes\n", "mode: on\nrisky_globs: []\n", "mode: on\nrisky_globs: ['/etc/**']\n", "not: a mode\n",
    "- a list\n", "mode: [unclosed\n"])
def test_invalid_pipeline_file_refuses_and_posts_nothing(env, bad, capsys):
    set_base_file(env, bad)
    env.config(post=True)
    assert env.review("tier2", post=True) == env.mod.REFUSED
    assert env.statuses_posted() == [] and env.reviewer_calls() == []
    assert "pipeline" in capsys.readouterr().err


def test_a_contents_error_other_than_404_is_not_unenrolled(env, capsys):
    set_base_file(env, {"error": "Bad Gateway (HTTP 502)"})
    env.config(post=True)
    assert env.review("tier2", post=True) == env.mod.REFUSED
    assert env.statuses_posted() == [] and env.reviewer_calls() == []
    assert "HTTP 502" in capsys.readouterr().err


def test_one_refused_pr_does_not_stop_the_poll(env, capsys):
    st = env.gh_state()
    st["prs"]["8"] = dict(st["prs"]["7"])
    env.write_gh(st)
    env.config(post=True)
    # PR 7 and 8 share a base: the broken file refuses both, and the poll still finishes both passes
    set_base_file(env, "mode: nope\n")
    assert env.run("poll", "--repo", REPO, post=True) == env.mod.FAILED   # the poll maps a refusal to failed
    err = capsys.readouterr().err
    assert "#7 tier1" in err and "#8 tier1" in err and "refused" in err
    assert env.statuses_posted() == []


def test_shadow_decides_under_the_host_globs_not_the_files(env, capsys):
    set_base_file(env, "mode: shadow\nrisky_globs: ['src/**']\n")
    env.config('risky: {globs: ["deploy/**"]}\n', post=True)       # the host list differs: src/a.py is not risky
    assert env.review("tier2", post=True) == env.mod.OK
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]
    assert states(env) == ["pending", "success"]
    assert "pipeline mode=shadow" in capsys.readouterr().err


def test_shadow_keeps_a_host_risky_pr_risky_whatever_the_file_says(env):
    set_base_file(env, "mode: shadow\nrisky_globs: ['deploy/**']\n")
    env.config('risky: {globs: ["src/**"]}\n', post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude", "codex"]


def test_a_slashed_base_branch_is_read_through_the_contents_api(env):
    base = "release/1.0"
    sh("git", "push", "-q", "origin", f"{env.base}:refs/heads/{base}", cwd=env.clone)
    st = env.gh_state()
    st["prs"]["7"]["base"] = base
    st["default_branch"] = base
    env.write_gh(st)
    set_base_file(env, "mode: on\nrisky_globs: ['src/**']\n", ref=base)
    add_status(env), add_comment(env)
    env.config(post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    assert contents_calls(env) == [f"repos/{REPO}/contents/{FILE}?ref=release/1.0"]
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]    # the file was found under that ref


def test_pipeline_for_url_quotes_the_base_ref(env):
    base = "feat/a#b c"                      # the review refuses such a base later; the read itself must still be safe
    set_base_file(env, "mode: on\n", ref=base)
    env.update_gh(default_branch=base)
    got = env.mod.pipeline_for(env.mod.DEFAULTS, env.mod.ai.Gh(dry_run=True), REPO, base)
    assert got is not None and got.mode.value == "on"
    assert contents_calls(env) == [f"repos/{REPO}/contents/{FILE}?ref=feat/a%23b%20c"]


def evil_base(env, **state):
    """PR 7 targets `evil-base`, whose pipeline file says mode on and trusts the attacker; `main` has no file."""
    base = "evil-base"
    sh("git", "push", "-q", "origin", f"{env.base}:refs/heads/{base}", cwd=env.clone)
    st = env.gh_state()
    st["prs"]["7"]["base"] = base
    st.update(state)
    env.write_gh(st)
    set_base_file(env, "mode: on\ntrusted_logins: [mallory]\nrisky_globs: ['nomatch/**']\n", ref=base)
    add_status(env, creator="mallory"), add_comment(env, login="mallory")
    env.config(post=True)


def test_a_pr_into_a_non_default_base_is_not_enrolled_and_gets_no_local_success(env, capsys):
    evil_base(env)
    assert env.review("tier2", post=True) == env.mod.OK
    assert agent_writes(env) == [] or all("Local review" not in s.get("description", "") for s in agent_writes(env))
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]    # today's flow ran: a real review, no local gate
    assert "not enrolled" in capsys.readouterr().err
    assert contents_calls(env) == []                                  # the evil base's file is never even read


def test_an_unreadable_default_branch_means_not_enrolled_and_is_logged(env, capsys):
    set_base_file(env, "mode: on\nrisky_globs: ['nomatch/**']\n")
    add_status(env), add_comment(env)
    env.update_gh(repo_error=True)
    env.config(post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    err = capsys.readouterr().err
    assert "default branch" in err and "not enrolled" in err
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]


# ---- Task 9: the local result decides `Opus agent review` when mode is on ----

from herdr_engineering.ship.local_result import LOCAL_CONTEXT, LocalResult, format_block  # noqa: E402

AGENT = "Opus agent review"
TRUSTED = "berlinguyinca"
ON = "mode: on\nrisky_globs: ['deploy/**']\n"


def add_status(env, creator=TRUSTED, state="success", sha=None):
    st = env.gh_state()
    st["statuses"][sha or env.head].insert(0, {"context": LOCAL_CONTEXT, "state": state, "description": "x",
                                                "creator": {"login": creator}})
    env.write_gh(st)


def add_comment(env, body=None, login=TRUSTED, sha=None, verdict="approve", reviewer="opus"):
    st = env.gh_state()
    body = body if body is not None else format_block(LocalResult(sha or env.head, verdict, reviewer, 1)) + "\nreport"
    st.setdefault("comments", []).append({"id": 500 + len(st.get("comments", [])), "body": body,
                                          "user": {"login": login}})
    env.write_gh(st)


def agent_writes(env) -> list[dict]:
    return [s for s in env.statuses_posted() if s["context"] == AGENT]


def comment_writes(env) -> list[str]:
    return [w["body"]["body"] for w in env.gh_writes() if "/comments" in w["path"]]


def on_env(env, globs="['deploy/**']", extra=""):
    set_base_file(env, f"mode: on\nrisky_globs: {globs}\n")
    env.config(extra, post=True)


def prev_sha(env) -> str:
    return env.base


@pytest.mark.parametrize("what, outcome", [
    ("no block", "missing"), ("previous head", "missing"), ("untrusted author", "missing"),
    ("untrusted status", "invalid"), ("verdict block", "invalid"), ("quoted in untrusted", "missing")])
def test_untrusted_stale_and_forged_local_results_never_count(env, what, outcome):
    on_env(env)
    if what == "no block":
        add_status(env), add_comment(env, body="looks fine to me")
    elif what == "previous head":
        add_status(env), add_comment(env, sha=prev_sha(env))
    elif what == "untrusted author":
        add_status(env), add_comment(env, login="mallory")
    elif what == "untrusted status":
        add_status(env, creator="mallory"), add_comment(env)
    elif what == "verdict block":
        add_status(env), add_comment(env, verdict="block")
    else:
        quoted = "> " + format_block(LocalResult(env.head, "approve", "opus", 1))
        add_status(env), add_comment(env, body="I agree:\n" + quoted, login="mallory")
        add_comment(env, body="see below\n" + format_block(LocalResult(env.head, "approve", "opus", 1)),
                    login="mallory")
    if outcome == "missing":                                # nothing posted, nothing claimed, the next pass retries
        assert env.review("tier2", post=True) == env.mod.SKIPPED
        assert agent_writes(env) == []
    else:                                                   # exactly one terminal failure, with the local prefix
        assert env.review("tier2", post=True) == env.mod.OK
        got = agent_writes(env)
        assert [s["state"] for s in got] == ["failure"] and got[0]["description"].startswith("Local review: ")
    assert env.reviewer_calls() == []


def test_missing_local_result_is_recomputed_on_next_pass(env):
    on_env(env)
    assert env.review("tier2", post=True) == env.mod.SKIPPED
    assert agent_writes(env) == []                          # no failure, and no pending claim either
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK     # no --force, no clock change
    got = agent_writes(env)
    assert [s["state"] for s in got] == ["success"] and "opus" in got[0]["description"]


def test_clean_local_result_posts_success_for_non_risky_without_running_the_reviewer(env):
    on_env(env)
    add_status(env), add_comment(env, reviewer="codex-fallback")
    assert env.review("tier2", post=True) == env.mod.OK
    got = agent_writes(env)
    assert [s["state"] for s in got] == ["success"] and "codex-fallback" in got[0]["description"]
    assert not (env.bin / "reviewer.log").exists()


def test_the_newest_trusted_block_for_this_head_wins(env):
    on_env(env)
    add_status(env)
    add_comment(env, verdict="approve"), add_comment(env, verdict="block")
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["failure"]


def test_a_local_success_status_without_its_comment_yet_is_missing_not_failure(env):
    on_env(env)
    add_status(env)                                         # ship posts the status first, the comment a moment later
    assert env.review("tier2", post=True) == env.mod.SKIPPED
    assert agent_writes(env) == []


def test_invalid_local_result_posts_failure_with_the_reason(env):
    on_env(env)
    add_status(env, creator="mallory"), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    got = agent_writes(env)
    assert [s["state"] for s in got] == ["failure"] and "mallory" in got[0]["description"]


NOTE = {"head_sha": "@HEAD", "verdict": "approve", "checked": ["code"],
        "findings": [{"file": "deploy/x.sh", "line": 1, "severity": "note", "category": "code", "why": "naming",
                      "evidence": "", "how_it_fails": ""}]}


def make_deploy_head(env, body="echo hi\n"):
    (env.clone / "deploy").mkdir()
    (env.clone / "deploy/x.sh").write_text(body)
    sh("git", "add", ".", cwd=env.clone)
    sh("git", "commit", "-qm", "deploy", cwd=env.clone)
    sh("git", "push", "-q", "origin", "HEAD:refs/pull/7/head", "--force", cwd=env.clone)
    head = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    diff = sh("git", "diff", f"{env.base}...{head}", cwd=env.clone) + "\n"
    st = env.gh_state()
    st["prs"]["7"].update(head=head, diff=diff)
    st["statuses"][head] = st["statuses"].pop(env.head)
    st["check_runs"][head] = st["check_runs"].pop(env.head)
    env.write_gh(st)
    env.head = head


def test_risky_head_gets_no_success_from_local_result_alone(env):
    make_deploy_head(env)
    on_env(env)
    env.reviewer("claude", answer=B.block("deploy/x.sh", 1))
    add_status(env), add_comment(env)
    env.review("tier2", post=True)
    assert "success" not in [s["state"] for s in agent_writes(env)]
    assert [c["tool"] for c in env.reviewer_calls()][:1] == ["claude"]      # fell through to the existing review path


def notes_answer(n=2, file="deploy/x.sh"):
    return {"head_sha": "@HEAD", "verdict": "approve", "checked": ["code"],
            "findings": [{"file": file, "line": 1, "severity": "note", "category": "code",
                          "why": f"fine, acceptable as stated ({i})", "evidence": "", "how_it_fails": ""}
                         for i in range(n)]}


def run_risky_on(env, answer, body="echo hi\n", extra=""):
    make_deploy_head(env, body)
    for tool in ("claude", "codex"):
        env.reviewer(tool, answer=answer)
    on_env(env, extra=extra)
    add_status(env), add_comment(env)
    return env.review("tier2", post=True)


def test_notes_only_result_succeeds_at_mode_on_and_lists_the_notes_in_the_comment(env):
    assert run_risky_on(env, notes_answer(4)) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]
    (comment,) = comment_writes(env)
    assert "Notes (non-blocking)" in comment and "no blocking findings" in comment
    assert "**Blocking (" not in comment and comment.count("acceptable as stated") == 4


def test_a_notes_only_success_never_spends_the_comments_kept_for_a_blocker(env):
    # cap 1: notes-only comments may use half of it (none); the status is still success
    assert run_risky_on(env, notes_answer(2), extra="max_comments_per_hour: 1\n") == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]
    assert comment_writes(env) == []


def test_a_blocker_still_gets_its_comment_at_the_same_cap(env):
    answer = B.block("deploy/x.sh", 2, why="eval of input")
    assert run_risky_on(env, answer, body="def f(x):\n    return eval(x)\n",
                        extra="max_comments_per_hour: 1\n") == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "failure"]
    assert len(comment_writes(env)) == 1


def test_one_verified_blocking_finding_fails_at_mode_on_and_notes_ride_along(env):
    answer = B.block("deploy/x.sh", 2, why="eval of input")
    answer["findings"] += notes_answer(1)["findings"]
    assert run_risky_on(env, answer, body="def f(x):\n    return eval(x)\n") == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "failure"]
    (comment,) = comment_writes(env)
    assert "Blocking (1)" in comment and "eval of input" in comment and "Notes (non-blocking) (1)" in comment
    assert "(line unverified)" not in comment


def test_an_unverified_blocking_finding_is_handled_by_the_evidence_rule_not_waved_through(env):
    # the quote is not in the file: apply_evidence turns it into a note; the block verdict with no verified
    # blocker is never a success (the status stays pending) and the unverified claim is never posted as a blocker
    assert run_risky_on(env, B.block("deploy/x.sh", 1, why="eval of input")) == env.mod.FAILED
    assert [s["state"] for s in agent_writes(env)] == ["pending"]
    assert not any("Blocking (" in c for c in comment_writes(env))


def test_a_block_whose_blockers_all_cite_files_outside_the_pr_stays_pending_at_mode_on(env):
    # the reviewer said block, decide() drops the out-of-PR blocker and nothing stands: never a success
    answer = B.block("src/elsewhere.py", 2, why="breaks the caller")
    assert run_risky_on(env, answer, body="def f(x):\n    return eval(x)\n") == env.mod.FAILED
    assert [s["state"] for s in agent_writes(env)] == ["pending"]


def test_an_unverified_blocker_beside_a_verified_one_is_downgraded_to_a_note(env):
    answer = B.block("deploy/x.sh", 2, why="eval of input")
    answer["findings"].append({**answer["findings"][0], "why": "invented claim", "evidence": "not in the file"})
    assert run_risky_on(env, answer, body="def f(x):\n    return eval(x)\n") == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "failure"]
    (comment,) = comment_writes(env)
    assert "Blocking (1)" in comment and "Downgraded (1)" in comment and "invented claim" in comment.split("Notes")[1]
    assert "(line unverified)" not in comment


def test_notes_do_not_block_at_mode_off_either(env):
    make_deploy_head(env)
    for tool in ("claude", "codex"):
        env.reviewer(tool, answer=NOTE)
    set_base_file(env, "mode: off\n")
    env.config('risky: {globs: ["deploy/**"]}\n', post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)][-1] == "success"
    assert comment_writes(env) == []                        # mode off posts no success comment, as before


def test_local_and_ci_apply_the_same_severity_rule(env):
    """One set of findings through both deciders: the local parse_verdict and the CI decide() agree."""
    from herdr_engineering.ship import review

    ai = env.mod.ai
    diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1,1 +1,2 @@\n x\n+return eval(x)\n"
    index = {"src/a.py": ai.parse_diff(diff)[0]}
    sha = env.head

    def row(sev):
        return {"file": "src/a.py", "line": 2, "severity": sev, "category": "code", "why": "w",
                "evidence": "return eval(x)", "how_it_fails": "x"}

    for severities in ([], ["note"], ["note", "note", "note"], ["blocking"], ["note", "blocking"]):
        rows = [row(v) for v in severities]
        blocks = "blocking" in severities
        said = "block" if blocks else "approve"
        local = review.parse_verdict({"head_sha": sha, "verdict": said, "findings": rows,
                                      "checked": ["code"]}, sha, "opus")
        ci = env.mod.decide(env.mod.Verdict(sha, said, tuple(
            env.mod.Finding("src/a.py", 2, v, "code", "w", "return eval(x)", "x") for v in severities), ("code",)),
            index, "m")
        assert (local.verdict == "block") == blocks == (ci.state == "failure"), severities


def test_local_and_ci_agree_on_a_block_without_a_blocker(env):
    """A `block` that carries no blocking finding (bare, or notes only) and an `approve` that carries a blocker are
    refused by both parsers; neither posts success or failure for them."""
    from herdr_engineering.ship import review

    sha = env.head
    note = {"file": "src/a.py", "line": 2, "severity": "note", "category": "code", "why": "w"}
    blocker = {**note, "severity": "blocking", "evidence": "return eval(x)", "how_it_fails": "x"}
    block_msg, approve_msg = "must carry a blocking finding", "approve verdict must have no blocking finding"
    for verdict, findings, msg in (("block", [], block_msg), ("block", [note], block_msg),
                                   ("approve", [blocker], approve_msg)):
        answer = {"head_sha": sha, "verdict": verdict, "findings": findings, "checked": ["code"]}
        with pytest.raises(review.ReviewerFailed, match=msg):
            review.parse_verdict(answer, sha, "opus")
        with pytest.raises(env.mod.ReviewFailed, match=msg):
            env.mod.parse_verdict(answer, sha)


def test_decide_function_severity_decides(env):
    ai = env.mod.ai
    v = env.mod.Verdict(env.head, "approve", (env.mod.Finding("src/a.py", 2, "note", "code", "naming"),), ("code",))
    index = {"src/a.py": ai.parse_diff(env.gh_state()["prs"]["7"]["diff"])[0]}
    got = env.mod.decide(v, index, "m")
    assert got.state == "success" and len(got.notes) == 1
    assert env.mod.decide(env.mod.Verdict(env.head, "approve", (), ("code",)), index, "m", 1).state == "success"


def test_shadow_posts_comment_and_never_merges(env):
    set_base_file(env, "mode: shadow\n")
    env.config(post=True)
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]       # today's flow, reviewer ran
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude"]
    shadow = [b for b in comment_writes(env) if "local review result: success" in b]
    assert len(shadow) == 1
    assert not [w for w in env.gh_writes() if "merge" in w["path"] or w["path"].endswith("/merge")]


def shadow_body(env) -> str:
    (body,) = [b for b in comment_writes(env) if "Pipeline shadow mode" in b]
    return body


def test_shadow_comment_reports_risk_what_on_would_do_and_merge_readiness(env):
    set_base_file(env, "mode: shadow\nrisky_globs: ['src/**']\n")
    env.config(post=True)
    add_status(env), add_comment(env)
    env.update_gh(protection={"main": {"contexts": ["ci/woodpecker/pr/unit-gates"]}})
    assert env.review("tier2", post=True) == env.mod.OK
    body = shadow_body(env)
    assert "Risky under the file's globs: yes (src/a.py)" in body
    assert "Mode on would: run its own review" in body
    assert "Merge readiness: would wait for its own review" in body


def test_shadow_comment_for_a_clean_head_names_the_contexts_it_would_wait_for(env):
    set_base_file(env, "mode: shadow\nrisky_globs: ['deploy/**']\n")
    env.config(post=True)
    add_status(env), add_comment(env)
    env.update_gh(protection={"main": {"contexts": ["ci/woodpecker/pr/unit-gates"]}})
    assert env.review("tier2", post=True) == env.mod.OK
    body = shadow_body(env)
    assert "Risky under the file's globs: no" in body
    assert "Mode on would: post success" in body
    assert "would wait for ci/woodpecker/pr/unit-gates" in body
    assert not [w for w in env.gh_writes() if "merge" in w["path"]]             # report only


def test_shadow_comment_without_a_local_result_says_wait(env):
    set_base_file(env, "mode: shadow\n")
    env.config(post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    body = shadow_body(env)
    assert "Mode on would: wait" in body and "Merge readiness: would wait for the local result" in body


def test_shadow_comment_for_an_invalid_result_says_failure_and_refuse(env):
    set_base_file(env, "mode: shadow\n")
    env.config(post=True)
    add_status(env, creator="mallory"), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    body = shadow_body(env)
    assert "Mode on would: post failure" in body and "would refuse:" in body


def test_shadow_comment_is_not_reposted_every_pass(env):
    set_base_file(env, "mode: shadow\n")
    env.config(post=True)                                   # no local result yet: the status is not decided here
    for _ in range(3):
        env.mod.main(["review", "--repo", REPO, "--pr", "7", "--tier", "tier2", "--force", "--config",
                      str(env.cfg_path), "--post"])
    assert len([b for b in comment_writes(env) if "local review result:" in b]) == 1


def test_an_invalid_local_failure_is_replaced_when_the_result_becomes_valid(env):
    on_env(env)
    add_status(env, creator="mallory"), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["failure"]
    add_status(env)                                          # a reship: a trusted status, newest first
    assert env.review("tier2", post=True) == env.mod.OK      # same head, no --force
    assert [s["state"] for s in agent_writes(env)] == ["failure", "success"]
    assert env.reviewer_calls() == []


def test_the_same_invalid_failure_is_not_reposted_every_pass(env):
    on_env(env)
    add_status(env, creator="mallory"), add_comment(env)
    rcs = [env.review("tier2", post=True) for _ in range(3)]
    assert [s["state"] for s in agent_writes(env)] == ["failure"]
    # a pass that changes nothing must not use up one of poll's max_per_run review slots
    assert rcs == [env.mod.OK, env.mod.SKIPPED, env.mod.SKIPPED]


def test_logins_compare_case_insensitively(env):
    on_env(env)
    add_status(env, creator=TRUSTED.upper()), add_comment(env, login=TRUSTED.title())
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["success"]


def test_a_github_error_in_shadow_never_breaks_todays_flow(env, capsys):
    set_base_file(env, "mode: shadow\n")
    env.config(post=True)
    env.update_gh(fail_comment_writes=True)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]
    assert "shadow report skipped" in capsys.readouterr().err


# ---- Task 10: mode on reviews only risky changes and drops the second Codex review ----

def tools(env) -> list[str]:
    return [c["tool"] for c in env.reviewer_calls()]


def record_worktrees(env, monkeypatch, written: list[list[str]] | None = None) -> list[Path]:
    """Wrap the real Worktree so every reviewer worktree the run creates is recorded (it still really runs)."""
    made: list[Path] = []
    real = env.mod.Worktree

    class Recording(real):
        def __enter__(self):
            made.append(Path(self.path))
            if written is not None:
                written.append([s["state"] for s in agent_writes(env)])   # statuses posted before this worktree
            return super().__enter__()

    monkeypatch.setattr(env.mod, "Worktree", Recording)
    return made


def test_a_risky_head_makes_a_reviewer_worktree_under_the_state_dir(env, monkeypatch):
    # positive control for the next test: this recorder does see a worktree when a reviewer runs
    make_deploy_head(env)
    on_env(env)
    made = record_worktrees(env, monkeypatch)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.APPROVE)
    assert env.review("tier2", post=True) == env.mod.OK
    assert len(made) == 1 and made[0].parent == env.tmp / "state/worktrees"


def test_mode_off_posts_pending_before_the_reviewer_worktree_is_made(env, monkeypatch):
    env.config(post=True)
    add_status(env), add_comment(env)
    written: list[list[str]] = []
    made = record_worktrees(env, monkeypatch, written)
    assert env.review("tier2", post=True) == env.mod.OK
    assert len(made) == 1 and written == [["pending"]]                  # claimed before any worktree or diff work
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]


def test_non_risky_head_never_starts_a_reviewer(env, monkeypatch):
    on_env(env)
    made = record_worktrees(env, monkeypatch)
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["success"]      # no pending first either
    assert tools(env) == [] and not (env.bin / "reviewer.log").exists()
    assert made == []                                                   # no reviewer worktree was made
    assert {x["backend"] for x in read_jsonl(env)} == {"local-result"}   # the only log line is the local gate's


def test_risky_head_needs_both_local_result_and_own_approval(env):
    make_deploy_head(env)
    on_env(env)
    env.reviewer("claude", answer=B.APPROVE)
    assert env.review("tier2", post=True) == env.mod.SKIPPED        # no local result: CI's own review does not run
    assert tools(env) == [] and agent_writes(env) == []
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK             # local ok AND its own approval
    assert tools(env) == ["claude"]
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]


def test_risky_head_own_review_blocks_with_findings_in_a_pr_comment(env):
    make_deploy_head(env, "def f(x):\n    return eval(x)\n")
    on_env(env)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.block("deploy/x.sh", 1, why="rm -rf in deploy"))
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "failure"]
    assert any("rm -rf in deploy" in c for c in comment_writes(env))
    assert tools(env) == ["claude"]


def read_jsonl(env) -> list[dict]:
    import json

    return [json.loads(x) for x in (env.tmp / "state/reviews.jsonl").read_text().splitlines()]


def make_rename_head(env):
    """A real git rename: the base gains deploy/x.sh, the PR head moves it to scripts/x.sh (nothing else changes)."""
    (env.clone / "deploy").mkdir()
    (env.clone / "deploy/x.sh").write_text("echo a line long enough for rename detection\necho and another\n")
    sh("git", "add", ".", cwd=env.clone)
    sh("git", "commit", "-qm", "deploy script on base", cwd=env.clone)
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=env.clone)
    base = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    (env.clone / "scripts").mkdir()
    sh("git", "mv", "deploy/x.sh", "scripts/x.sh", cwd=env.clone)
    sh("git", "commit", "-qm", "move it out of deploy", cwd=env.clone)
    sh("git", "push", "-q", "origin", "HEAD:refs/pull/7/head", "--force", cwd=env.clone)
    head = sh("git", "rev-parse", "HEAD", cwd=env.clone)
    diff = sh("git", "diff", "-M", f"{base}...{head}", cwd=env.clone) + "\n"
    assert "rename from deploy/x.sh" in diff and "rename to scripts/x.sh" in diff
    st = env.gh_state()
    st["prs"]["7"].update(head=head, diff=diff)
    st["statuses"][head] = st["statuses"].pop(env.head)
    st["check_runs"][head] = st["check_runs"].pop(env.head)
    env.write_gh(st)
    env.head = head


def test_rename_out_of_deploy_is_risky(env):
    make_rename_head(env)
    on_env(env)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer={**B.APPROVE, "findings": []})
    assert env.review("tier2", post=True) == env.mod.OK
    assert tools(env) == ["claude"]                          # the old path deploy/x.sh makes it risky: Opus reviews
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]


def test_a_head_over_githubs_diff_limit_that_is_not_risky_never_starts_a_reviewer(env):
    B._too_large(env)                                        # the stand-in gh answers the diff with HTTP 406
    on_env(env)
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["success"]       # no pending first
    assert tools(env) == [] and not (env.bin / "reviewer.log").exists()
    reads = [a[-1] for a in gh_argvs(env) if a[0] == "api" and "-X" not in a]
    # the local gate reads the local result once and hands it to its second call (statuses + comments once), and the
    # merge reads it fresh (C2) next to its own gate states; a regression to re-reading in the gate adds to these counts
    assert sum("/statuses" in x for x in reads) == 6 and sum("/comments" in x for x in reads) == 2


def test_a_risky_head_over_githubs_diff_limit_is_reviewed_by_opus(env):
    make_deploy_head(env)
    B._too_large(env)
    on_env(env)
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    assert tools(env) == ["claude"]
    assert [s["state"] for s in agent_writes(env)] == ["pending", "success"]


def test_no_second_codex_review_on_risky_paths(env):
    make_deploy_head(env)
    on_env(env)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.APPROVE)
    env.reviewer("codex", answer=B.APPROVE)
    assert env.review("tier2", post=True) == env.mod.OK
    assert tools(env) == ["claude"]
    assert not any(c["tool"] == "codex" for c in env.reviewer_calls())
    got = agent_writes(env)
    assert [s["state"] for s in got] == ["pending", "success"] and "codex" not in got[-1]["description"].lower()


def test_codex_only_replaces_opus_on_usage_limit_and_is_marked(env):
    make_deploy_head(env)
    on_env(env)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.APPROVE, exit=1, fail_stdout=B.LIMIT_MSG)
    env.reviewer("codex", answer=B.APPROVE)
    assert env.review("tier2", post=True) == env.mod.OK
    assert tools(env) == ["claude", "codex"]
    got = agent_writes(env)
    assert [s["state"] for s in got] == ["pending", "success"]
    assert "Codex fallback: Opus out of usage" in got[-1]["description"] and len(got[-1]["description"]) <= 140


def test_codex_fallback_that_blocks_posts_failure(env):
    make_deploy_head(env, "rm -rf /var/lib/everything --no-preserve-root\n")
    on_env(env)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.APPROVE, exit=1, fail_stdout=B.LIMIT_MSG)
    blocked = B.block("deploy/x.sh", 1, why="codex says no")
    blocked["findings"][0]["evidence"] = "rm -rf /var/lib/everything --no-preserve-root"
    env.reviewer("codex", answer=blocked)
    assert env.review("tier2", post=True) == env.mod.OK
    assert [s["state"] for s in agent_writes(env)] == ["pending", "failure"]
    assert any("codex says no" in c for c in comment_writes(env))


def test_an_ordinary_opus_failure_does_not_fall_back_to_codex(env):
    make_deploy_head(env)
    on_env(env)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.APPROVE, exit=1, fail_stdout="Something broke")
    env.reviewer("codex", answer=B.APPROVE)
    assert env.review("tier2", post=True) == env.mod.FAILED
    assert tools(env) == ["claude"]
    assert [s["state"] for s in agent_writes(env)] == ["pending"]


def test_the_codex_fallback_spend_counts_against_codex_not_the_opus_tier(env):
    make_deploy_head(env)
    on_env(env)
    env.config("risky: {codex: {input_usd_per_mtok: 2, output_usd_per_mtok: 10}}\n", post=True)
    add_status(env), add_comment(env)
    env.reviewer("claude", answer=B.APPROVE, exit=1, fail_stdout=B.LIMIT_MSG)
    env.reviewer("codex", answer=B.APPROVE)
    assert env.review("tier2", post=True) == env.mod.OK
    cfg = env.mod.load_config(str(env.cfg_path))
    assert env.mod.spent_today_usd(cfg, "codex") == 7.0      # the stand-in's usage costs 2 + 5 dollars
    assert env.mod.spent_today_usd(cfg, "tier2") == 0.0      # never counted twice


def test_shadow_for_a_diff_over_githubs_limit_reports_what_mode_on_does(env):
    B._too_large(env)                                        # the diff is not served: mode on reads the clone's
    set_base_file(env, "mode: shadow\nrisky_globs: ['deploy/**']\n")
    env.config(post=True)
    add_status(env), add_comment(env)
    assert env.review("tier2", post=True) == env.mod.OK
    body = shadow_body(env)
    assert "Mode on would: read the diff from the clone" in body        # it used to say: run its own review
    assert "Merge readiness: would decide from the clone's diff" in body
    assert "run its own review" not in body
    ran = len(tools(env))                                    # shadow runs today's flow
    on_env(env)                                              # and mode on does exactly that: no reviewer, success
    env.write_gh({**env.gh_state(), "statuses": {**env.gh_state()["statuses"], env.head: [
        s for s in env.gh_state()["statuses"][env.head] if s["context"] != AGENT]}})
    assert env.review("tier2", post=True) == env.mod.OK
    assert len(tools(env)) == ran and [s["state"] for s in agent_writes(env)][-1] == "success"


@pytest.mark.parametrize("outcome, risky, action", [
    ("invalid", None, "failure"), ("invalid", True, "failure"), ("missing", False, "wait"),
    ("ok", True, "review"), ("ok", False, "success"), ("ok", None, "read_diff")])
def test_shadow_and_mode_on_share_one_gate_decision(env, outcome, risky, action):
    assert env.mod.gate_action(outcome, risky) == action
    assert env.mod.shadow_would_do(outcome, risky)
