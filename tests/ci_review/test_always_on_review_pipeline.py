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
    env.config(post=True)                                   # the host has no risky globs: only the base file adds one
    assert env.review("tier2", post=True) == env.mod.OK
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude", "codex"]     # risky under the BASE file's globs
    assert states(env) == ["pending", "success"]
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
    env.write_gh(st)
    set_base_file(env, "mode: on\nrisky_globs: ['src/**']\n", ref=base)
    env.config(post=True)
    assert env.review("tier2", post=True) == env.mod.OK
    assert contents_calls(env) == [f"repos/{REPO}/contents/{FILE}?ref=release/1.0"]
    assert [c["tool"] for c in env.reviewer_calls()] == ["claude", "codex"]    # the file was found under that ref


def test_pipeline_for_url_quotes_the_base_ref(env):
    base = "feat/a#b c"                      # the review refuses such a base later; the read itself must still be safe
    set_base_file(env, "mode: on\n", ref=base)
    got = env.mod.pipeline_for(env.mod.DEFAULTS, env.mod.ai.Gh(dry_run=True), REPO, base)
    assert got is not None and got.mode.value == "on"
    assert contents_calls(env) == [f"repos/{REPO}/contents/{FILE}?ref=feat/a%23b%20c"]
