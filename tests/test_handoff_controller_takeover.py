"""Takeover (always `--keep-source`), retries, release and the failure path (never compaction): a real isolated Herdr server, a real herdr-handoff 0.5.0 CLI, real git repos.

The composer-shaped fixture program is both the source harness and the child the takeover launches (herdr-handoff
resolves the harness binary with `which`, and the CLI's PATH starts with the fixture's bin directory). herdr-handoff
gets the isolated server's environment and working directory, so no call reaches the user's own Herdr.
"""
from __future__ import annotations

import itertools
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from herdr_engineering.handoff_adapters import adapter_for
from herdr_engineering.handoff_adapters.base import ExitPlan, Harness, SessionRef, TypedInput
from herdr_engineering.handoff_controller import kept as kept_store
from herdr_engineering.handoff_controller.config import ControllerConfig
from herdr_engineering.handoff_controller.events import (
    Colour,
    EventLog,
    HandoffEvent,
    StuckReason,
    source_is_handed_off,
)
from herdr_engineering.handoff_controller.handoff_cli import (
    HandoffCli,
    HandoffCliResult,
    takeover_args,
)
from herdr_engineering.handoff_controller.herdr_cli import HerdrCli
from herdr_engineering.handoff_controller.qa import ask_source, release_source, service_kept
from herdr_engineering.handoff_controller.takeover import (
    Action,
    Outcome,
    RecordView,
    classify,
    next_action,
    next_after_attempts,
    record_view,
    retry_can_help,
    run_takeover,
    stuck_reason,
)
from herdr_engineering.handoff_subagent_registry import record as record_subagent
from herdr_engineering.handoff_subagent_registry import status as subagent_status
from tests.handoff_controller_herdr import IsolatedHerdr, isolated_herdr, wait_for
from tests.test_handoff_controller_briefing import _cli_prefix

ADAPTER = adapter_for(Harness.CLAUDE)
herdr_server = pytest.mark.herdr_server
FAST = {"ready": lambda: True, "confirm_timeout_s": 60.0, "retry_delay_s": 0.0}  # a ceiling: the wait ends when the child is confirmed
CHILD_ID = "handoff_" + "a" * 32


# --- decisions and argv, no Herdr needed -----------------------------------------------------------------------------

def test_takeover_args_pass_the_exit_plan_to_herdr_handoff_and_never_type_it() -> None:
    args = takeover_args(Path("/store"), CHILD_ID, parent_pane="w1:p2", worktree=Path("/work"),
                         exit_plan=ExitPlan("/exit", ("Enter",), 15.0), allow_dirty=False, confirm_timeout_s=25.0)
    assert args == ["--root", "/store", "takeover", CHILD_ID, "--parent-pane", "w1:p2", "--direction", "down",
                    "--cwd", "/work", "--source-cwd", "/work", "--confirm-timeout", "25",
                    "--source-exit-text", "/exit", "--source-exit-key", "enter", "--source-exit-timeout", "15"]


def test_a_kept_source_is_not_asked_to_exit_and_the_flag_is_passed() -> None:
    args = takeover_args(Path("/store"), CHILD_ID, parent_pane="w1:p2", worktree=Path("/work"),
                         exit_plan=ExitPlan("/exit", ("Enter",), 15.0), allow_dirty=False, confirm_timeout_s=25.0,
                         keep_source=True)
    assert "--keep-source" in args and not [a for a in args if a.startswith("--source-exit")]


def test_takeover_args_allow_dirty_only_when_asked_and_keys_only_plans_have_no_text() -> None:
    plan = ExitPlan(None, ("ctrl+c", "ctrl+c"), 5.0)
    args = takeover_args(Path("/s"), CHILD_ID, parent_pane="p", worktree=Path("/w"), exit_plan=plan,
                         allow_dirty=True, confirm_timeout_s=1.5)
    assert "--allow-dirty-source" in args and "--source-exit-text" not in args
    assert args.count("--source-exit-key") == 2 and args[args.index("--confirm-timeout") + 1] == "1.5"
    clean = takeover_args(Path("/s"), CHILD_ID, parent_pane="p", worktree=Path("/w"), exit_plan=plan,
                          allow_dirty=False, confirm_timeout_s=1.0)
    assert "--allow-dirty-source" not in clean and "--keep-source" not in clean


def test_a_plan_with_nothing_to_send_passes_no_exit_flags() -> None:
    args = takeover_args(Path("/s"), CHILD_ID, parent_pane="p", worktree=Path("/w"),
                         exit_plan=ExitPlan(None, (), 1.0), allow_dirty=False, confirm_timeout_s=1.0)
    assert not [a for a in args if a.startswith("--source-exit")]


def test_a_fresh_record_is_launched_and_a_closed_one_is_done() -> None:
    assert next_action(record_view({"takeover": None})) is Action.LAUNCH
    assert next_action(record_view(None)) is Action.LAUNCH
    closed = record_view({"takeover": {"phase": "source_closed", "child_pane": "w1:p9"}})
    assert next_action(closed) is Action.DONE


@pytest.mark.parametrize("phase", ["launched", "confirmed", "unconfirmed", "source_exit_failed"])
def test_a_recorded_child_is_reused_by_running_takeover_again_never_a_second_launch(phase: str) -> None:
    view = record_view({"takeover": {"phase": phase, "child_pane": "w1:p9"}})
    assert view.child_pane == "w1:p9"
    assert next_action(view) is Action.LAUNCH  # herdr-handoff reuses `child_pane` from the same record


def test_a_successor_without_a_child_is_never_launched_again() -> None:
    assert next_action(record_view({"successor_id": CHILD_ID})) is Action.STUCK
    assert next_action(record_view({"successor_id": CHILD_ID, "takeover": {"phase": "confirmed", "child_pane": "p"}})) \
        is Action.LAUNCH


def test_a_takeover_killed_between_placing_the_pane_and_recording_it_is_not_launched_again() -> None:
    """herdr-handoff 0.5.0 records `launching` before it places the pane and `launched` (with `child_pane`) after: a
    record stuck in `launching` has no child_pane, and a child may or may not exist."""
    assert next_action(record_view({"takeover": {"phase": "launching", "source_pane": "w1:p1"}})) \
        is Action.LAUNCH_UNKNOWN
    assert next_after_attempts(record_view({"takeover": {"phase": "launching"}})) is Action.LAUNCH_UNKNOWN


def test_malformed_records_read_as_absent() -> None:
    assert record_view({"takeover": "x", "target": [], "successor_id": 3}) == RecordView(None, None, None, None)


def test_only_a_confirmed_child_makes_the_handoff_a_fact() -> None:
    def view(phase: str) -> RecordView:
        return record_view({"takeover": {"phase": phase, "child_pane": "w1:p9"}, "target": {"session_id": "s-9"}})

    assert next_after_attempts(view("confirmed")) is Action.SUCCESSOR_LIVE
    assert next_after_attempts(view("source_exit_failed")) is Action.SUCCESSOR_LIVE
    assert next_after_attempts(view("unconfirmed")) is Action.FAILED  # launch_unconfirmed: the source keeps running untouched
    assert next_after_attempts(view("launched")) is Action.FAILED
    assert next_after_attempts(view("source_closed")) is Action.DONE
    assert next_after_attempts(record_view(None)) is Action.FAILED  # nothing was ever launched
    assert view("confirmed").child_session_id == "s-9"


def test_source_dirty_is_not_retried_and_every_other_refusal_is() -> None:
    for status in ("launch_unconfirmed", "launch_failed", "source_close_failed", "subagents_running",
                   "source_exit_failed"):
        assert retry_can_help(classify(_result(1, {"status": status})))
    assert not retry_can_help(classify(_result(1, {"status": "source_dirty"})))
    assert retry_can_help(classify(_result(124, "")))


@pytest.mark.parametrize("harness", list(Harness))
def test_every_adapter_types_the_slash_compact_command_and_submits_it(harness: Harness) -> None:
    assert adapter_for(harness).compact_input() == TypedInput("/compact", ("Enter",))


def _event(name: str, reason: str | None = None, colour: Colour | None = None, pane: str = "w1:p1") -> HandoffEvent:
    return HandoffEvent(name, "t", "c", pane, None, Harness.CLAUDE, None, None, None, colour, reason, None)


def test_a_source_with_a_live_successor_is_never_drained_again() -> None:
    live = stuck_reason(StuckReason.SOURCE_NOT_CLOSED_SUCCESSOR_LIVE, "w1:p9", "source_dirty")
    assert source_is_handed_off([_event("handoff.stuck", live, Colour.RED)])
    assert source_is_handed_off([_event("handoff.succeeded", None, Colour.GREEN)])
    assert not source_is_handed_off([])
    assert not source_is_handed_off([_event("handoff.takeover_started")])
    assert not source_is_handed_off([_event("handoff.failed_compacted", "source_dirty", Colour.ORANGE)])
    other = stuck_reason(StuckReason.TAKEOVER_REFUSED_AND_COMPACTION_FAILED, StuckReason.BLOCKED, "source_dirty")
    assert not source_is_handed_off([_event("handoff.stuck", other, Colour.RED)])
    assert not source_is_handed_off([_event("handoff.stuck", StuckReason.LAUNCH_STATE_UNKNOWN.value, Colour.RED)])


def _result(code: int, body: object, err: str = "") -> HandoffCliResult:
    return HandoffCliResult(code, body if isinstance(body, str) else json.dumps(body), err)


def test_classify_reads_the_status_of_the_json_reply() -> None:
    closed = classify(_result(0, {"status": "source_closed", "source_closed": True, "pane_id": "w1:p5"}))
    assert (closed.outcome, closed.child_pane) == (Outcome.CLOSED, "w1:p5")
    dirty = classify(_result(1, {"status": "source_dirty", "reason": "worktree_dirty: x", "pane_id": "w1:p5"}))
    assert dirty.outcome is Outcome.REFUSED and dirty.reason == "source_dirty: worktree_dirty: x"
    assert classify(_result(1, {"status": "subagents_running"})).reason == "subagents_running"


def test_a_failing_programs_multiline_coloured_stderr_is_one_plain_short_line_in_the_reason_and_whole_in_the_log(
        caplog: pytest.LogCaptureFixture) -> None:
    script = "printf '\\033[31mboom\\033[0m %0300d\\nsecond line\\n\\033[1;32mthird\\033[0m\\n' 0 >&2; exit 3"
    ran = subprocess.run(["sh", "-c", script], capture_output=True, text=True)  # a real process, not a canned string
    with caplog.at_level("WARNING", logger="herdr_engineering.handoff_controller"):
        result = classify(HandoffCliResult(ran.returncode, ran.stdout, ran.stderr))
    assert result.outcome is Outcome.FAILED and result.reason.startswith("herdr-handoff exit 3: boom 000")
    assert "\n" not in result.reason and "\x1b" not in result.reason and len(result.reason) <= 160
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "second line" in logged and "third" in logged


def test_a_refusal_detail_is_one_plain_short_line() -> None:
    refused = classify(_result(1, {"status": "source_dirty", "reason": "\x1b[31mdirty\x1b[0m\nsecond line " + "x" * 300}))
    assert refused.reason.startswith("source_dirty: dirty") and "\n" not in refused.reason and len(refused.reason) <= 160


@pytest.mark.parametrize("done", [_result(124, ""), _result(127, "", "no such file"), _result(1, "", "boom\nmore"),
                                  _result(0, "[]"), _result(0, {"no": "status"})])
def test_classify_never_reads_silence_or_noise_as_success(done: HandoffCliResult) -> None:
    assert classify(done).outcome is Outcome.FAILED


def test_a_confirmed_successor_with_the_source_open_is_a_kept_source_never_a_close() -> None:
    assert classify(_result(0, {"status": "confirmed", "source_closed": False, "pane_id": "w1:p5"})).outcome is Outcome.KEPT
    assert classify(_result(1, {"status": "confirmed", "source_closed": False})).outcome is Outcome.REFUSED
    assert classify(_result(1, {"status": "source_closed", "source_closed": True})).outcome is Outcome.REFUSED
    assert classify(_result(0, {"status": "source_closed", "source_closed": False})).outcome is Outcome.REFUSED


def test_stuck_reasons_name_what_failed_and_what_came_before() -> None:
    text = stuck_reason(StuckReason.TAKEOVER_REFUSED_AND_COMPACTION_FAILED, StuckReason.WRONG_AGENT, "source_dirty")
    assert text == "takeover_refused_and_compaction_failed: wrong_agent; last takeover result: source_dirty"
    assert stuck_reason(StuckReason.NO_BRIEFING, None, None) == "no_briefing"
    assert {r.value for r in StuckReason} >= {"takeover_refused_and_compaction_failed", "blocked", "wrong_agent",
                                              "git_state_unknown", "on_main_with_changes", "no_briefing"}


def test_the_cli_runs_in_the_environment_and_directory_it_was_given(tmp_path: Path) -> None:
    """herdr-handoff passes its environment on to every `herdr` it runs, so this is what keeps it off the user's socket."""
    probe = HandoffCli([sys.executable, "-c", "import os; print(os.environ['HERDR_SOCKET_PATH'], os.getcwd())"],
                       env={"HERDR_SOCKET_PATH": "s.sock"}, cwd=tmp_path)
    done = probe.run([], timeout_s=30)
    assert done.stdout.split() == ["s.sock", str(tmp_path.resolve())], done


# --- the real thing --------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def _server() -> Iterator[IsolatedHerdr]:
    with isolated_herdr("handoff_controller_takeover") as herdr:
        yield herdr


@pytest.fixture
def server(_server: IsolatedHerdr) -> IsolatedHerdr:
    _server.submitted.unlink(missing_ok=True)
    _server.program.with_name("start_delay_s").unlink(missing_ok=True)
    for pane in panes(_server):
        subprocess.run(["herdr", "pane", "close", pane], env=_server.env, cwd=_server.root, capture_output=True,
                       timeout=30, check=False)
    return _server


@pytest.fixture(scope="module")
def prefix() -> list[str]:
    found, why = _cli_prefix()
    if found is None:
        pytest.skip(why)
    return found


@pytest.fixture
def handoff(server: IsolatedHerdr, prefix: list[str]) -> HandoffCli:
    env = dict(server.env)
    env["PATH"] = f"{server.root / 'bin'}:{env.get('PATH', '')}"  # `which claude` is the fixture program
    return HandoffCli(prefix, env=env, cwd=server.root)


def panes(server: IsolatedHerdr) -> list[str]:
    done = subprocess.run(["herdr", "pane", "list"], env=server.env, cwd=server.root, capture_output=True, text=True,
                          timeout=30, check=True)
    return [p["pane_id"] for p in json.loads(done.stdout)["result"]["panes"]]


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def make_repo(tmp_path: Path, *, dirty: bool) -> Path:
    """A feature-branch worktree whose only commit is on a real bare remote; `dirty` adds an uncommitted tracked change."""
    bare, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "feat/x", str(work)], check=True)
    for key, value in (("user.name", "T"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        git(work, "config", key, value)
    (work / "a.txt").write_text("one\n")
    git(work, "add", "a.txt")
    git(work, "commit", "-q", "-m", "init")
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "-u", "origin", "feat/x")
    if dirty:
        (work / "a.txt").write_text("two\n")
    return work


def new_record(handoff: HandoffCli, store: Path, pane: str, work: Path) -> str:
    done = handoff.run(["--root", str(store), "create", "--goal", "carry on", "--source-pane", pane,
                        "--source-harness", "claude", "--target-harness", "claude", "--worktree", str(work),
                        "--workspace-cwd", str(work)], timeout_s=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["handoff_id"]


def make_ref(pane: str, work: Path) -> SessionRef:
    return SessionRef(Harness.CLAUDE, pane, work, None, None)


def submitted(server: IsolatedHerdr) -> list[str]:
    return server.submitted.read_text().splitlines() if server.submitted.exists() else []


def start_idle(server: IsolatedHerdr, extra_env: str = "") -> str:
    pane = server.start(extra_env=extra_env)
    assert wait_for(lambda: server.cli.agent_status(pane) == "idle", 15.0), "the source pane never became idle"
    return pane


def kept_of(store: Path, handoff_id: str) -> kept_store.KeptSource:
    found = kept_store.read(store, handoff_id)
    assert found is not None, "no kept-source record was written"
    return found


@herdr_server
def test_success_closes_the_source_at_end_of_turn(server: IsolatedHerdr, handoff: HandoffCli, tmp_path: Path) -> None:
    """With keep_source=False, the source pane is asked to exit at the end of the turn that requested the handoff."""
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env, **FAST)
    # The source is closed (not kept), so reason is None
    assert (done.event, done.colour, done.reason) == ("handoff.succeeded", Colour.GREEN, None), done
    assert [e.event for e in log.read()] == ["handoff.takeover_started"] * 2 + ["handoff.succeeded"]
    left = panes(server)
    # The source pane should be gone (exited at end of turn), only the successor remains
    assert source not in left and len(left) == 1
    (child,) = left
    assert done.successor_pane_id == child and source_is_handed_off(log.read())
    record = json.loads((store / "outbox" / f"{handoff_id}.json").read_text())
    # With keep_source=False, the phase becomes source_closed (successor confirmed + source closed)
    assert record["takeover"]["phase"] == "source_closed" and record["takeover"]["close_options"]["keep_source"] is False


@herdr_server
def test_a_failed_takeover_keeps_the_source_untouched_and_never_compacts(server: IsolatedHerdr, handoff: HandoffCli,
                                                                         tmp_path: Path) -> None:
    """The child is launched but never confirmed (herdr-handoff is given a confirm timeout shorter than the child's
    start-up): the chain ends red with the reason, the source keeps running, nothing is typed into it."""
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server, "FAKE_TUI_COMPACT_S=6.0")
    server.start_delay(30.0)  # the child starts far later than the 0.5 s confirmation, however loaded the machine is
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(max_attempts=2), log, handoff,
                        server.cli, store_root=store, worktree=work, push_allowed=True, env=server.env,
                        **{**FAST, "confirm_timeout_s": 0.5})
    assert (done.event, done.colour) == ("handoff.stuck", Colour.RED), done
    assert done.reason and done.reason.startswith("takeover_failed_source_kept"), done.reason
    assert "last takeover result: launch_unconfirmed" in done.reason
    assert [e.event for e in log.read()] == ["handoff.takeover_started"] * 3 + ["handoff.stuck"]  # the chain's, two attempts
    assert submitted(server) == []  # no /compact, no pointer, no /exit
    assert source in panes(server) and not source_is_handed_off(log.read())
    assert kept_store.read(store, handoff_id) is None


@herdr_server
def test_release_honours_the_dirty_worktree_guard_and_force_closes(server: IsolatedHerdr, handoff: HandoffCli,
                                                                  tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=True), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(max_attempts=3), log, handoff,
                        server.cli, store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST)
    assert done.event == "handoff.succeeded"  # keeping the source is not blocked by a dirty worktree
    refused = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=server.env, log=log,
                             idle_wait_s=30.0)
    assert (refused.ok, refused.status) == (False, "source_dirty"), refused
    assert source in panes(server) and kept_store.read(store, handoff_id) is not None and submitted(server) == []
    forced = release_source(store, handoff_id, force=True, handoff=handoff, herdr=server.cli, env=server.env, log=log,
                            idle_wait_s=30.0)
    assert (forced.ok, forced.status) == (True, "source_closed"), forced
    assert source not in panes(server) and len(panes(server)) == 1
    assert submitted(server)[0] == "/exit"  # herdr-handoff typed the exit plan, on release only
    assert kept_store.read(store, handoff_id) is None
    assert [e.event for e in log.read()][-1] == "handoff.released"


@herdr_server
def test_release_of_a_clean_source_closes_it_and_purges_the_gate_registry(server: IsolatedHerdr, handoff: HandoffCli,
                                                                         tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    state = {**server.env, "HERDR_ENGINEERING_STATE": str(tmp_path / "state"), "HERDR_PANE_ID": source}
    record_subagent("start", json.dumps({"agent_id": "a1", "agent_type": "x"}), state)
    record_subagent("stop", json.dumps({"agent_id": "a1", "agent_type": "x"}), state)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=state, keep_source=True, **FAST)
    assert (done.event, done.colour) == ("handoff.succeeded", Colour.GREEN), done
    assert subagent_status(source, state).known  # a kept source may still run subagents: its record stays
    released = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=state, log=log,
                              idle_wait_s=30.0)
    assert released.ok, released
    assert source not in panes(server)
    assert not subagent_status(source, state).known  # a reused pane id starts clean


@herdr_server
def test_a_dirty_source_is_released_without_force_when_the_controller_could_not_push(
        server: IsolatedHerdr, handoff: HandoffCli, tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=True), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=False, env=server.env, keep_source=True, **FAST)
    assert done.event == "handoff.succeeded" and kept_of(store, handoff_id).dirty_allowed
    # an uncommitted edit is never waived, even when the controller could not push
    edited = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=server.env, log=log,
                            idle_wait_s=30.0)
    assert (edited.ok, edited.status) == (False, "source_dirty"), edited
    git(work, "commit", "-q", "-am", "the edit, committed but not pushed")
    idle_style = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=server.env,
                                log=log, honour_recorded=False, idle_wait_s=30.0)
    assert (idle_style.ok, idle_style.status) == (False, "source_dirty")  # the idle timeout closes only a clean source
    assert release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=server.env, log=log,
                          idle_wait_s=30.0).ok  # unpushed commits are in the briefing: a release asked for waives them
    assert source not in panes(server)


@herdr_server
def test_release_refuses_a_pane_that_no_longer_holds_the_kept_session(server: IsolatedHerdr, handoff: HandoffCli,
                                                                      tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST)
    assert done.event == "handoff.succeeded"
    kept_store.update(store, handoff_id, harness=Harness.PI.value)  # the record is of a pi session; the pane runs claude
    refused = release_source(store, handoff_id, force=True, handoff=handoff, herdr=server.cli, env=server.env, log=log,
                             idle_wait_s=30.0)
    assert (refused.ok, refused.status) == (False, "source_replaced"), refused
    asked = ask_source(store, kept_of(store, handoff_id), "q", herdr=server.cli, env=server.env, timeout_s=2.0, poll_s=0.2)
    assert not asked.ok and "not the kept pi session" in asked.error  # no question is typed into it either
    assert source in panes(server) and submitted(server) == [] and kept_store.read(store, handoff_id) is not None
    service_kept(store, ControllerConfig(), server.cli, handoff, log, server.cli.agents() or [], server.env, time.time(), {})
    assert kept_store.read(store, handoff_id) is None and log.read()[-1].reason == "source_replaced"
    assert submitted(server) == []  # the controller told it nothing


@herdr_server
def test_release_refuses_while_subagents_of_the_source_run(server: IsolatedHerdr, handoff: HandoffCli,
                                                           tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    state = {**server.env, "HERDR_ENGINEERING_STATE": str(tmp_path / "state"), "HERDR_PANE_ID": source}
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=state, keep_source=True, **FAST)
    assert done.event == "handoff.succeeded"
    record_subagent("start", json.dumps({"agent_id": "a1", "agent_type": "x"}), state)
    running = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=state, log=log,
                             idle_wait_s=30.0)
    assert (running.ok, running.status) == (False, "subagents_running"), running
    assert source in panes(server) and submitted(server) == []
    record_subagent("stop", json.dumps({"agent_id": "a1", "agent_type": "x"}), state)
    assert release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=state, log=log,
                          idle_wait_s=30.0).ok


@herdr_server
def test_release_waits_for_a_working_source_and_types_nothing_into_it(server: IsolatedHerdr, handoff: HandoffCli,
                                                                      tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server, "FAKE_TUI_COMPACT_S=60.0")
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST)
    assert done.event == "handoff.succeeded"
    server.cli.prompt(source, "/compact")  # the source is now working for a minute
    assert wait_for(lambda: server.cli.agent_status(source) == "working", 15.0)
    busy = release_source(store, handoff_id, force=True, handoff=handoff, herdr=server.cli, env=server.env, log=log,
                          idle_wait_s=1.0)
    assert (busy.ok, busy.status) == (False, "source_busy"), busy
    assert source in panes(server) and submitted(server) == ["/compact"]  # no /exit was typed mid-answer


_SEQ = itertools.count(1)


def report_session(server: IsolatedHerdr, pane: str, session: str) -> None:
    """What a harness integration does: tell the real herdr which conversation a pane's agent is in."""
    subprocess.run(["herdr", "pane", "release-agent", pane, "--source", "herdr:claude", "--agent", "claude"], env=server.env,
                   cwd=server.root, capture_output=True, text=True, timeout=30, check=False)  # a replaced session starts fresh
    for command, extra in (("report-agent", ["--state", "idle"]), ("report-agent-session", ["--session-start-source", "clear"])):  # `clear`: a replaced conversation
        done = subprocess.run(["herdr", "pane", command, pane, "--source", "herdr:claude", "--agent", "claude", *extra,
                               "--seq", str(next(_SEQ)), "--agent-session-id", session], env=server.env, cwd=server.root,
                              capture_output=True, text=True, timeout=30, check=False)
        assert done.returncode == 0, done.stderr
    assert wait_for(lambda: next((a.session for a in server.cli.agents() or [] if a.pane_id == pane), None) == session, 15.0)


@herdr_server
def test_the_kept_source_session_is_the_one_that_asked_not_one_that_replaced_it_meanwhile(
        server: IsolatedHerdr, handoff: HandoffCli, tmp_path: Path) -> None:
    """Review of #1082: the session was read after the takeover, so a replacement could be recorded as the source to close."""
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    report_session(server, source, "asked-for-handoff")
    handoff_id = new_record(handoff, store, source, work)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), EventLog(store), handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env,
                        keep_source=True, **{**FAST, "ready": lambda: report_session(server, source, "replacement") or True})  # replaced after the look
    assert done.event == "handoff.succeeded"
    assert kept_of(store, handoff_id).source_agent_session is None  # unknown, never the replacement's
    work2, store2 = make_repo(tmp_path / "again", dirty=False), tmp_path / "store2"
    source2 = start_idle(server)
    report_session(server, source2, "asked-for-handoff")
    second = new_record(handoff, store2, source2, work2)
    assert run_takeover(make_ref(source2, work2), ADAPTER, second, ControllerConfig(), EventLog(store2), handoff, server.cli,
                        store_root=store2, worktree=work2, push_allowed=True, env=server.env, keep_source=True, **FAST).event == "handoff.succeeded"
    assert kept_of(store2, second).source_agent_session == "asked-for-handoff"  # unchanged: recorded


@herdr_server
def test_release_checks_the_source_again_after_its_wait_for_idle(server: IsolatedHerdr, handoff: HandoffCli,
                                                                 tmp_path: Path) -> None:
    """Review of #1082: the identity and subagent checks ran before a wait of up to a minute; what changed meanwhile was not seen."""
    import threading
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server, "FAKE_TUI_COMPACT_S=5.0")
    handoff_id = new_record(handoff, store, source, work)
    state = {**server.env, "HERDR_ENGINEERING_STATE": str(tmp_path / "state"), "HERDR_PANE_ID": source}
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=state, keep_source=True, **FAST)
    assert done.event == "handoff.succeeded"

    def release_while(change: threading.Timer) -> object:
        server.cli.prompt(source, "/compact")  # the source works for five seconds: the release waits for idle
        assert wait_for(lambda: server.cli.agent_status(source) == "working", 15.0)
        change.start()
        try:
            return release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=state, log=log,
                                  idle_wait_s=30.0)
        finally:
            change.join()

    started = json.dumps({"agent_id": "a1", "agent_type": "x"})
    running = release_while(threading.Timer(1.0, lambda: record_subagent("start", started, state)))
    assert (running.ok, running.status) == (False, "subagents_running"), running  # one started during the wait
    record_subagent("stop", started, state)
    assert wait_for(lambda: server.cli.agent_status(source) == "idle", 15.0)
    replaced = release_while(threading.Timer(1.0, lambda: kept_store.update(store, handoff_id, harness=Harness.PI.value)))
    assert (replaced.ok, replaced.status) == (False, "source_replaced"), replaced  # the kept session is not what the pane holds
    assert source in panes(server) and "/exit" not in submitted(server)


@herdr_server
def test_the_idle_timeout_release_refuses_an_ask_made_after_its_decision(server: IsolatedHerdr, handoff: HandoffCli,
                                                                         tmp_path: Path) -> None:
    """Review of #1082: the release compared two snapshots taken inside itself and lost the cutoff the timeout decided on."""
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    kept_store.write(store, kept_store.KeptSource(handoff_id, "c", source, None, "claude", None, None, str(work), 1.0))
    kept_store.update(store, handoff_id, last_ask_at=500.0)  # asked after the timeout looked at the record (it saw no ask)
    refused = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=server.env,
                             log=EventLog(store), idle_wait_s=30.0, honour_recorded=False, authorised_last_ask_at=None)
    assert (refused.ok, refused.status) == (False, "asked_meanwhile"), refused
    assert source in panes(server) and "/exit" not in submitted(server)
    closed = release_source(store, handoff_id, force=False, handoff=handoff, herdr=server.cli, env=server.env,
                            log=EventLog(store), idle_wait_s=30.0, honour_recorded=False, authorised_last_ask_at=500.0)
    assert closed.ok, closed  # the ask the decision was made on does not stop it


@herdr_server
def test_the_successor_notice_is_typed_only_into_the_recorded_successor_session(server: IsolatedHerdr, handoff: HandoffCli,
                                                                                tmp_path: Path) -> None:
    """Review of #1082: the notice went to whatever agent sat in the successor pane."""
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    assert run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST).event == "handoff.succeeded"
    (child,) = [p for p in panes(server) if p != source]
    assert wait_for(lambda: server.cli.agent_status(child) == "idle", 30.0), "the successor never became idle"
    report_session(server, child, "successor-1")
    kept_store.update(store, handoff_id, successor_session_id="a-session-that-is-not-in-the-pane")
    now = time.time()
    service_kept(store, ControllerConfig(), server.cli, handoff, log, server.cli.agents() or [], server.env, now, {})
    assert not kept_of(store, handoff_id).successor_told
    assert not any(t.startswith("HANDOFF Q&A") for t in submitted(server)), submitted(server)
    assert any((e.reason or "").startswith("successor_notice_skipped") for e in log.read() if e.event == "handoff.notified")
    kept_store.update(store, handoff_id, successor_session_id="successor-1")
    service_kept(store, ControllerConfig(), server.cli, handoff, log, server.cli.agents() or [], server.env, now + 60, {})
    assert kept_of(store, handoff_id).successor_told  # the recorded session is in the pane: told


@herdr_server
def test_retry_after_crash_does_not_launch_second_child(server: IsolatedHerdr, handoff: HandoffCli,
                                                       tmp_path: Path) -> None:
    """The idempotency invariant: once a child is confirmed, a rerun reports success and launches no second child.

    This was skipped when the source stopped being kept for Q&A (issue #1081), but the invariant it guards has
    nothing to do with keeping the source: a duplicate child is the failure mode that matters on a retry, so the
    test is rewritten against the closing path rather than left out.
    """
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    crashed = handoff.takeover(store, handoff_id, parent_pane=source, worktree=work, exit_plan=ADAPTER.exit_plan(),
                               allow_dirty=False, confirm_timeout_s=15.0, keep_source=False, timeout_s=90.0)
    # Asserted exactly, not loosely: a 'confirmed' status means the source did NOT close, and a rerun against an
    # open source ends stuck rather than succeeded, so accepting both would let the test pass for the wrong reason.
    first = json.loads(crashed.stdout)
    assert first["status"] == "source_closed", f"the fixture did not close the source: {first}"
    before = set(panes(server))
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env, **FAST)
    assert done.event == "handoff.succeeded", done
    assert done.successor_pane_id, "a successful handoff names its successor"
    after = set(panes(server))
    # No second child: the panes after the rerun are a subset of the ones the first takeover already produced.
    assert after <= before, f"the rerun launched a new pane: {sorted(after - before)}"
    assert done.successor_pane_id in after, f"the confirmed child {done.successor_pane_id} vanished"


@herdr_server
def test_a_repeated_takeover_of_a_kept_source_reuses_the_one_child(server: IsolatedHerdr, handoff: HandoffCli,
                                                                  tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    first = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), EventLog(store), handoff,
                         server.cli, store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST)
    assert first.event == "handoff.succeeded"
    again = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), EventLog(store), handoff,
                         server.cli, store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST)
    assert (again.event, again.successor_pane_id) == ("handoff.succeeded", first.successor_pane_id)
    assert len(panes(server)) == 2


@herdr_server
def test_no_way_forward_is_red_with_reason_and_the_source_is_untouched(server: IsolatedHerdr, handoff: HandoffCli,
                                                                     tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server, "FAKE_TUI_PREFILL=half-written")  # a draft in the composer: nothing may be typed over it
    server.start_delay(30.0)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(max_attempts=2), log, handoff,
                        server.cli, store_root=store, worktree=work, push_allowed=True, env=server.env,
                        **{**FAST, "confirm_timeout_s": 0.5})
    assert (done.event, done.colour) == ("handoff.stuck", Colour.RED), done
    assert done.reason and done.reason.startswith("takeover_failed_source_kept")
    assert "last takeover result: launch_unconfirmed" in done.reason
    assert source in panes(server) and submitted(server) == []  # nothing typed, nothing closed
    assert "half-written" in server.cli.read_visible(source)
    assert done.successor_pane_id in panes(server) and not source_is_handed_off(log.read())


@herdr_server
def test_a_failed_chain_leaves_the_source_subagent_registry_alone(server: IsolatedHerdr, handoff: HandoffCli,
                                                                  tmp_path: Path) -> None:
    """A red end leaves the source pane and its subagents running; only a close may purge their record."""
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    server.start_delay(30.0)
    handoff_id = new_record(handoff, store, source, work)
    state = {**server.env, "HERDR_ENGINEERING_STATE": str(tmp_path / "state"), "HERDR_PANE_ID": source}
    record_subagent("start", json.dumps({"agent_id": "a1", "agent_type": "x"}), state)
    registry = tmp_path / "state" / "subagents"
    assert any(registry.rglob("a1"))
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(max_attempts=1), EventLog(store),
                        handoff, server.cli, store_root=store, worktree=work, push_allowed=True, env=state,
                        **{**FAST, "confirm_timeout_s": 0.5})
    assert done.event == "handoff.stuck"
    assert source in panes(server)
    assert any(registry.rglob("a1"))  # the subagent is still alive, so a later chain must still see it


@herdr_server
def test_the_controller_marks_the_source_tells_the_successor_and_times_out_a_clean_source(
        server: IsolatedHerdr, handoff: HandoffCli, tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=False), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    assert run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                        store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST).event == "handoff.succeeded"
    (child,) = [p for p in panes(server) if p != source]
    assert wait_for(lambda: server.cli.agent_status(child) == "idle", 30.0), "the successor never became idle"
    tried: dict[str, float] = {}
    now = time.time()
    service_kept(store, ControllerConfig(), server.cli, handoff, log, server.cli.agents() or [], server.env, now, tried)
    kept = kept_of(store, handoff_id)
    assert kept.source_marked and kept.successor_told
    texts = submitted(server)
    assert any(t.startswith("HANDOFF DONE") for t in texts) and any(t.startswith("HANDOFF Q&A") for t in texts), texts
    notice = next(t for t in texts if t.startswith("HANDOFF Q&A"))
    assert f"herdr-eng handoff release {handoff_id}" in notice and source in notice
    assert [e.event for e in log.read()][-1] == "handoff.source_kept"
    # nobody asked or released for source_keep_hours: the operator is told, and a clean source is closed
    later = now + ControllerConfig().source_keep_hours * 3600 + 1
    service_kept(store, ControllerConfig(), server.cli, handoff, log, server.cli.agents() or [], server.env, later, tried)
    names = [e.event for e in log.read()]
    assert "handoff.notified" in names and names[-1] == "handoff.released", names
    assert source not in panes(server) and kept_store.read(store, handoff_id) is None
    assert next(e for e in log.read() if e.event == "handoff.notified").reason.startswith("source_idle_timeout")


@herdr_server
def test_an_ask_restarts_the_idle_timeout_and_a_dirty_source_is_notified_and_kept(
        server: IsolatedHerdr, handoff: HandoffCli, tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=True), tmp_path / "store"
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    log = EventLog(store)
    run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), log, handoff, server.cli,
                 store_root=store, worktree=work, push_allowed=True, env=server.env, keep_source=True, **FAST)
    cfg = ControllerConfig()
    start = kept_of(store, handoff_id).since
    kept_store.update(store, handoff_id, last_ask_at=start + 20 * 3600)  # asked 4 hours before the timeout would have hit
    at = start + cfg.source_keep_hours * 3600 + 60
    service_kept(store, cfg, server.cli, handoff, log, server.cli.agents() or [], server.env, at, {})
    assert "handoff.notified" not in [e.event for e in log.read()]  # the ask counts: nothing happens yet
    service_kept(store, cfg, server.cli, handoff, log, server.cli.agents() or [], server.env, at + 20 * 3600, {})
    reasons = [e.reason or "" for e in log.read() if e.event == "handoff.notified"]
    assert [r.split(":")[0] for r in reasons] == ["source_idle_timeout", "source_idle_kept"], reasons
    assert "source_dirty" in reasons[1]
    assert source in panes(server) and kept_store.read(store, handoff_id) is not None  # dirty: notified, kept
    assert "handoff.released" not in [e.event for e in log.read()]


@herdr_server
def test_ask_by_pane_types_the_question_into_an_idle_source_and_reads_back_what_follows(
        server: IsolatedHerdr, tmp_path: Path) -> None:
    source = start_idle(server)
    kept = kept_store.KeptSource("", "", source, None, "claude", None, None, str(tmp_path), time.time())
    import threading

    def answer_when_asked() -> None:  # the fixture program has no brain: this plays the source's reply, typed into its own composer
        assert wait_for(lambda: any(t.startswith("HANDOFF QUESTION") for t in submitted(server)), 20.0)
        server.cli.prompt(source, "The branch is feat/answer-marker-7.")

    reply = threading.Thread(target=answer_when_asked)
    reply.start()
    try:
        done = ask_source(tmp_path / "store", kept, "which branch are you on?", herdr=server.cli, env=server.env,
                          timeout_s=30.0, poll_s=0.2)
    finally:
        reply.join()
    asked = [t for t in submitted(server) if t.startswith("HANDOFF QUESTION")]
    assert len(asked) == 1 and "which branch are you on?" in asked[0]
    assert (done.ok, done.via) == (True, "pane"), done
    assert "The branch is feat/answer-marker-7." in done.answer, done.answer  # the text the pane showed after the question (the unmarked-answer path keeps the composer's chrome)
    assert "HANDOFF QUESTION" not in done.answer
    blocked = server.start(extra_env="FAKE_TUI_BLOCKED=1")
    assert wait_for(lambda: server.cli.agent_status(blocked) == "blocked", 15.0)
    refused = ask_source(tmp_path / "store", kept_store.KeptSource("", "", blocked, None, "claude", None, None, "", 0.0),
                         "q", herdr=server.cli, env=server.env, timeout_s=1.0, poll_s=0.2)
    assert not refused.ok and "never ready" in refused.error  # a blocked source is not typed into
    assert [t for t in submitted(server) if t.startswith("HANDOFF QUESTION")] == asked


# --- no herdr server: herdr-handoff that fails or hangs ---------------------------------------------------------------

class ShortExit:
    """The claude adapter with a short wait for the source process to end (and so a short bound on one takeover call)."""

    harness = Harness.CLAUDE

    def __init__(self, process_end_s: float) -> None:
        self._end = process_end_s

    def __getattr__(self, name: str) -> object:
        return getattr(ADAPTER, name)

    def exit_plan(self) -> ExitPlan:
        return ExitPlan("/exit", ("Enter",), self._end)


@pytest.mark.parametrize("script, expected, margin_s", [
    ("import sys,time\nif 'inspect' in sys.argv: print('{}')\nif 'takeover' in sys.argv: time.sleep(30)", "exit 124", 0.5),  # the hang is cut off at the short bound, loaded or not
    ("import sys\nif 'inspect' in sys.argv: print('{}')\nif 'takeover' in sys.argv: print('boom', file=sys.stderr); sys.exit(2)", "exit 2: boom", 60.0),  # a ceiling only: the call ends at once, and a loaded interpreter start must not time it out
], ids=["timed_out", "failed"])
def test_attempts_exhausted_by_failures_end_red_without_compacting(script: str, expected: str, margin_s: float,
                                                                    tmp_path: Path) -> None:
    broken = HandoffCli([sys.executable, "-c", script], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path)
    ref = make_ref("w1:p1", tmp_path)
    log = EventLog(tmp_path / "store")
    done = run_takeover(ref, ShortExit(0.2), CHILD_ID, ControllerConfig(max_attempts=2), log, broken, HerdrCli("/nonexistent/herdr"),  # type: ignore[arg-type]
                        store_root=tmp_path / "store", worktree=tmp_path, push_allowed=True, env={}, confirm_timeout_s=0.1,
                        call_margin_s=margin_s, retry_delay_s=0.0, ready=lambda: True)
    assert (done.event, done.colour) == ("handoff.stuck", Colour.RED), done
    assert done.reason and done.reason.startswith("takeover_failed_source_kept") and expected in done.reason, done.reason
    assert [e.event for e in log.read()] == ["handoff.takeover_started"] * 3 + ["handoff.stuck"]  # the chain's, then one per attempt


def test_busy_source_deadline_preserves_confirmed_successor():
    from herdr_engineering.handoff_controller.takeover import deadline_reason
    confirmed = record_view({"takeover": {"phase": "confirmed", "child_pane": "p-child"}})
    assert deadline_reason(confirmed).startswith("source_not_closed_successor_live")
    assert deadline_reason(record_view(None)) == "source_still_working"


def test_closing_takeover_never_bypasses_the_final_dirty_check():
    from herdr_engineering.handoff_controller.takeover import allow_dirty_source

    assert not allow_dirty_source(keep_source=False, push_allowed=False)
    assert not allow_dirty_source(keep_source=False, push_allowed=True)
    assert allow_dirty_source(keep_source=True, push_allowed=False)


@herdr_server
def test_unpushed_checkpoint_closes_after_confirmation(server: IsolatedHerdr, handoff: HandoffCli,
                                                       tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=True), tmp_path / "store"
    git(work, "commit", "-am", "local checkpoint")
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), EventLog(store),
                        handoff, server.cli, store_root=store, worktree=work, push_allowed=False,
                        env=server.env, **FAST)
    assert done.event == "handoff.succeeded", done
    assert source not in panes(server)
    assert set(panes(server)) == {done.successor_pane_id}


@herdr_server
def test_unpushed_checkpoint_waits_if_source_becomes_busy(server: IsolatedHerdr, handoff: HandoffCli,
                                                          tmp_path: Path) -> None:
    work, store = make_repo(tmp_path, dirty=True), tmp_path / "store"
    git(work, "commit", "-am", "local checkpoint")
    source = start_idle(server)
    handoff_id = new_record(handoff, store, source, work)
    # Read the live server on each attempt. Once a new pane exists the source is no longer ready.
    def alone():
        return set(panes(server)) == {source}

    done = run_takeover(make_ref(source, work), ADAPTER, handoff_id, ControllerConfig(), EventLog(store),
                        handoff, server.cli, store_root=store, worktree=work, push_allowed=False,
                        env=server.env, ready=alone, confirm_timeout_s=60.0, retry_delay_s=0.0)
    assert done is None
    assert source in panes(server) and len(panes(server)) == 2
