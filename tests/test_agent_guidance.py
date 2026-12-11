"""Guidance hooks, piped through the real `herdr-eng workflow hook <event>` entry point.

Payload shapes follow the Claude Code hooks reference (code.claude.com/docs/en/hooks): common
fields session_id/cwd/hook_event_name, tool_name, tool_input, tool_use_id; PostToolUse adds
tool_response (Bash: stdout/stderr/interrupted/isImage); PostToolUseFailure adds error
("Exit code N\\n<output>") and is_interrupt.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from herdr_engineering import agent_guidance as ag


def hook(event, payload, state):
    env = {**os.environ, "XDG_STATE_HOME": str(state)}
    done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "workflow", "hook", event],
                          input=json.dumps(payload), capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None


def pre(command, **extra):
    return {"session_id": "s1", "cwd": os.getcwd(), "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "tool_input": {"command": command, "description": "x", **extra}, "tool_use_id": "toolu_01"}


@pytest.mark.parametrize("command", [
    "sleep 30; gh pr checks 12",
    "sleep 60 && cargo test",
    "while ! curl -sf localhost:8080/health; do sleep 10; done",
    "until [ -f build.done ]; do sleep 5; done",
    "for i in 1 2 3; do gh run list | head -1; sleep 20; done",
    "watch -n 30 gh pr checks 12",
    "gh pr checks 12 | tail -3; sleep 2m; gh pr checks 12",
])
def test_sleep_and_poll_gets_waiting_guidance_without_a_decision(command, tmp_path):
    out = hook("PreToolUse", pre(command), tmp_path)
    assert out == {"hookEventName": "PreToolUse", "additionalContext": ag.WAIT_GUIDANCE}
    assert "permissionDecision" not in out


@pytest.mark.parametrize("command", ["sleep 2; ls", "sleep 30", "ls -la", "git status && echo done",
                                     "cat <<EOF\nsleep 30; echo hi\nEOF"])
def test_other_commands_get_no_guidance(command, tmp_path):
    assert hook("PreToolUse", pre(command), tmp_path) is None


def test_background_sleep_loop_is_the_recommended_pattern(tmp_path):
    assert hook("PreToolUse", pre("until [ -f x ]; do sleep 5; done", run_in_background=True), tmp_path) is None


def test_guard_decisions_still_win_over_guidance(tmp_path):
    out = hook("PreToolUse", pre("git push origin main; sleep 30; ls"), tmp_path)
    assert out["permissionDecision"] == "deny" and "additionalContext" not in out


def post(event, command, session="s1", **extra):
    base = {"session_id": session, "cwd": os.getcwd(), "hook_event_name": event, "tool_name": "Bash",
            "tool_input": {"command": command}, "tool_use_id": "toolu_02", "duration_ms": 12}
    return {**base, **extra}


def ok_result(text="same\n"):
    return {"tool_response": {"stdout": text, "stderr": "", "interrupted": False, "isImage": False}}


def test_third_identical_call_gets_repeat_guidance_and_state_lives_under_the_state_dir(tmp_path):
    outs = [hook("PostToolUse", post("PostToolUse", "ls  -la", **ok_result()), tmp_path) for _ in range(3)]
    assert outs[0] is None and outs[1] is None
    assert outs[2] == {"hookEventName": "PostToolUse", "additionalContext": ag.REPEAT_GUIDANCE}
    state = tmp_path / "herdr-engineering" / "hooks" / "s1.json"
    assert state.is_file() and "ls" not in state.read_text()  # hashes only, no command text
    # a different call and a different session count separately
    assert hook("PostToolUse", post("PostToolUse", "ls -l", **ok_result()), tmp_path) is None
    assert hook("PostToolUse", post("PostToolUse", "ls -la", session="s2", **ok_result()), tmp_path) is None


def test_repeat_counts_failures_and_other_tools_too(tmp_path):
    fail = post("PostToolUseFailure", "make", error="Exit code 2\nmake: *** No rule", is_interrupt=False)
    outs = [hook("PostToolUseFailure", fail, tmp_path) for _ in range(3)]
    assert outs[2]["additionalContext"] == ag.REPEAT_GUIDANCE
    read = {"session_id": "s3", "hook_event_name": "PostToolUse", "tool_name": "Read",
            "tool_input": {"file_path": "/etc/hosts"}, "tool_response": {"type": "text"}}
    outs = [hook("PostToolUse", read, tmp_path) for _ in range(3)]
    assert outs[2]["additionalContext"] == ag.REPEAT_GUIDANCE


@pytest.mark.parametrize("text", ["gh: invalid choice: 'prs'", "error: unrecognized arguments: --foo",
                                  "Error: No such option: --bar", "error: unknown option `x'"])
def test_unknown_flag_output_points_at_help(text, tmp_path):
    p = post("PostToolUseFailure", "gh prs list --limit 5", error=f"Exit code 2\n{text}", is_interrupt=False)
    assert hook("PostToolUseFailure", p, tmp_path)["additionalContext"] == "Read `gh prs list --help` before retrying."
    ok = post("PostToolUse", "mytool --foo", **ok_result(text))
    assert hook("PostToolUse", ok, tmp_path)["additionalContext"] == "Read `mytool --help` before retrying."


def test_gh_pr_checks_exit_8_means_pending(tmp_path):
    p = post("PostToolUseFailure", "gh pr checks 1082", error="Exit code 8\nbuild\tpending\t0\t", is_interrupt=False)
    assert hook("PostToolUseFailure", p, tmp_path) == {"hookEventName": "PostToolUseFailure",
                                                       "additionalContext": ag.PENDING_GUIDANCE}
    failed = post("PostToolUseFailure", "gh pr checks 1082", error="Exit code 1\nbuild\tfail", is_interrupt=False)
    assert hook("PostToolUseFailure", failed, tmp_path) is None
    other = post("PostToolUseFailure", "false", error="Exit code 8\n", is_interrupt=False)
    assert hook("PostToolUseFailure", other, tmp_path) is None


def test_malformed_or_foreign_input_is_silent(tmp_path):
    assert hook("PostToolUse", [], tmp_path) is None
    assert hook("PostToolUse", {"tool_name": "Bash"}, tmp_path) is None
    assert ag.post_tool_guidance("junk") is None and ag.pre_tool_guidance(None) is None


def test_installed_hooks_cover_all_four_events(tmp_path):
    from herdr_engineering.workflow_hooks import WorkflowInstaller
    (tmp_path / ".claude").mkdir()
    assert WorkflowInstaller(tmp_path, command=["/opt/herdr-eng"]).install().ok
    hooks = json.loads((tmp_path / ".claude" / "settings.json").read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure"}
    assert "matcher" not in hooks["PostToolUse"][0] and "matcher" not in hooks["PostToolUseFailure"][0]


def test_concurrent_hook_processes_do_not_lose_counts(tmp_path):
    """Real processes hammering one session file: every increment must land (needs the flock)."""
    code = ("import sys\nfrom pathlib import Path\nfrom herdr_engineering import agent_guidance as ag\n"
            "for _ in range(int(sys.argv[2])):\n    ag.count_call('s1', 'sig', Path(sys.argv[1]))\n")
    procs, per_proc, rounds = 8, 40, 3
    for _ in range(rounds):
        root = tmp_path / f"state{_}"
        ps = [subprocess.Popen([sys.executable, "-c", code, str(root), str(per_proc)]) for _ in range(procs)]
        assert [p.wait(timeout=120) for p in ps] == [0] * procs
        counts = json.loads((root / "s1.json").read_text())
        assert counts == {"sig": procs * per_proc}
        assert not list(root.glob("*.tmp"))
