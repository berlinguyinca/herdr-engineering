"""Handoff instead of compaction: per-harness triggers, pi's control socket, `handoff ask`, the notices, the health findings.

Real dependencies only: a real unix-socket server speaking pi's control contract (the same newline-delimited JSON that
pi-engineering's `SessionControl` speaks), the real `herdr` binary on a private socket and HOME, real files.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from herdr_engineering import handoff_integrations as hi
from herdr_engineering.handoff_adapters import pi_control
from herdr_engineering.handoff_adapters.base import ContextReading, Harness, SessionRef
from herdr_engineering.handoff_adapters.pi import (
    PiAdapter,
    compaction_reserve_tokens,
    handoff_at_tokens,
)
from herdr_engineering.handoff_controller import kept as kept_store
from herdr_engineering.handoff_controller import qa
from herdr_engineering.handoff_controller.config import ControllerConfig, config_from_env
from herdr_engineering.handoff_controller.events import EventLog, HandoffEvent
from herdr_engineering.handoff_controller.herdr_cli import AgentPane, HerdrCli
from herdr_engineering.handoff_controller.run import read_reading
from herdr_engineering.handoff_controller.trigger import Decision, decide
from tests.test_handoff_controller_run import World

ROOT = Path(__file__).resolve().parents[1]
SESSION = "01a25cd2-c2a6-7518-bd61-02c1b6f59f0c"
CFG = ControllerConfig()


def reading(used: int, window: int, **extra: object) -> ContextReading:
    return ContextReading(used, window, "test", "recorded", 0.0, **extra)  # type: ignore[arg-type]


# --- thresholds ------------------------------------------------------------------------------------------------------

def test_claude_hands_off_at_its_absolute_token_count_not_at_a_percentage_of_the_catalogue_window() -> None:
    window = 1_000_000  # the catalogue's window; Claude Code compacted at 238k and 374k of it
    assert decide(reading(179_999, window), CFG, Harness.CLAUDE) is Decision.NONE
    assert decide(reading(180_000, window), CFG, Harness.CLAUDE) is Decision.DRAIN
    assert decide(reading(240_000, window), CFG, Harness.CLAUDE) is Decision.OVER_CEILING  # 180k + 60k: before 238k compacts it
    assert decide(reading(150_000, window), ControllerConfig(claude_handoff_tokens=120_000), Harness.CLAUDE) is Decision.DRAIN
    assert decide(reading(179_999, window), CFG) is Decision.NONE  # a harness without its own point still follows the percentage
    assert decide(reading(800_000, window), CFG) is Decision.DRAIN


def test_claude_never_waits_past_eighty_percent_of_a_small_window() -> None:
    assert decide(reading(160_000, 200_000), CFG, Harness.CLAUDE) is Decision.DRAIN  # min(80% of 200k, 180k)
    assert decide(reading(159_999, 200_000), CFG, Harness.CLAUDE) is Decision.NONE


def test_pi_hands_off_before_its_compaction_point_from_the_reading_it_was_given() -> None:
    at = 90_112  # 131072 - 32768 - 8192
    assert decide(reading(at - 1, 131_072, handoff_at_tokens=at), CFG, Harness.PI) is Decision.NONE
    assert decide(reading(at, 131_072, handoff_at_tokens=at), CFG, Harness.PI) is Decision.DRAIN
    assert decide(reading(at + 4096, 131_072, handoff_at_tokens=at), CFG, Harness.PI) is Decision.OVER_CEILING
    assert decide(reading(1000, 131_072, handoff_at_tokens=at, handoff_due=True), CFG, Harness.PI) is Decision.DRAIN  # pi says so
    assert decide(reading(85_000, 131_072), CFG, Harness.PI) is Decision.NONE  # no trigger known: the 80% rule (104857) holds


def test_pi_trigger_formula_is_pi_engineerings_compaction_point_minus_the_margin() -> None:
    assert compaction_reserve_tokens(131_072, 32_768) == 32_768  # the figure the owner measured
    assert compaction_reserve_tokens(131_072, None) == 16_384  # window x 0.125 = 16384: the clamp floor
    assert compaction_reserve_tokens(1_000_000, 8_000) == 65_536  # clamped above
    assert handoff_at_tokens(131_072, 32_768) == 131_072 - 32_768 - 8_192 == 90_112
    assert handoff_at_tokens(131_072, 32_768) < 131_072 * 0.75  # before pi's 75% compaction


def test_the_pi_adapter_computes_the_trigger_from_models_json_when_no_socket_answers(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".pi/agent").mkdir(parents=True)
    (home / ".pi/agent/models.json").write_text(json.dumps({"providers": {"local": {"models": [
        {"id": "m", "contextWindow": 131072, "maxTokens": 32768}]}}}))
    record = tmp_path / "s.jsonl"
    record.write_text(json.dumps({"type": "message", "message": {"role": "assistant", "provider": "local", "model": "m",
                                                                 "usage": {"totalTokens": 95_000}}}) + "\n")
    got = PiAdapter(home=home).read_context(SessionRef(Harness.PI, "p1", tmp_path, SESSION, record))
    assert got is not None and (got.window_tokens, got.compaction_tokens) == (131_072, 98_304)  # pi compacts at 75%
    assert decide(got, CFG, Harness.PI) is Decision.OVER_CEILING  # 95k: past the trigger (90112) and its 4096 margin
    below = ContextReading(91_000, 131_072, "t", "recorded", 0.0, compaction_tokens=98_304)
    assert decide(below, CFG, Harness.PI) is Decision.DRAIN and decide(
        ContextReading(90_000, 131_072, "t", "recorded", 0.0, compaction_tokens=98_304), CFG, Harness.PI) is Decision.NONE
    assert decide(below, ControllerConfig(pi_handoff_margin_tokens=2000), Harness.PI) is Decision.NONE  # configurable margin


def test_limits_are_configurable_from_the_environment() -> None:
    cfg = config_from_env({"HERDR_HANDOFF_CLAUDE_TOKENS": "120000", "HERDR_HANDOFF_SOURCE_KEEP_HOURS": "2.5"})
    assert (cfg.claude_handoff_tokens, cfg.source_keep_hours) == (120_000, 2.5)
    bad = config_from_env({"HERDR_HANDOFF_CLAUDE_TOKENS": "nope", "HERDR_HANDOFF_SOURCE_KEEP_HOURS": "-1"})
    assert (bad.claude_handoff_tokens, bad.source_keep_hours) == (180_000, 24.0)


# --- a real server speaking pi's control contract --------------------------------------------------------------------

class PiSocket:
    """A unix-socket server speaking the pi control contract: one JSON line in, one JSON line out. `answers` is consumed in
    order by `ask` requests (a dict is a reply, a callable gets the request)."""

    def __init__(self, directory: Path, *, context: dict[str, object] | None, answers: list[object] | None = None) -> None:
        self.directory = directory
        self.context = context
        self.answers = list(answers or [])
        self.requests: list[dict[str, object]] = []
        self.sock_path = directory / "pi.sock"
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.sock_path))
        self.server.listen(8)
        self.stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        (directory / "11111111-1111-1111-1111-111111111111.json").write_text(json.dumps({
            "version": 1, "instanceId": "11111111-1111-1111-1111-111111111111", "sessionId": SESSION, "cwd": "/w",
            "pid": os.getpid(), "startedAt": "x", "heartbeatAt": "x", "socketPath": str(self.sock_path)}))

    def _serve(self) -> None:
        while not self.stop:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                line = b""
                while not line.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    line += chunk
                request = json.loads(line)
                self.requests.append(request)
                conn.sendall(json.dumps(self._reply(request)).encode() + b"\n")

    def _reply(self, request: dict[str, object]) -> dict[str, object]:
        op = request.get("op")
        if op == "status":
            data: dict[str, object] = {"sessionId": SESSION, "pid": os.getpid()}
            if self.context is not None:
                data["context"] = self.context
                data["handoff"] = {"state": "active", "successor": None, "since": None}
            return {"version": 1, "ok": True, "data": data}
        if op == "handoff":
            return {"version": 1, "ok": True, "data": {"handoff": {"state": request.get("state")}}}
        if op == "ask":
            nxt = self.answers.pop(0) if self.answers else {"version": 1, "ok": False, "error": "busy"}
            return nxt(request) if callable(nxt) else nxt  # type: ignore[no-any-return]
        return {"version": 1, "ok": False, "error": "unknown_op"}

    def close(self) -> None:
        self.stop = True
        self.server.close()


@contextmanager
def pi_socket(*, context: dict[str, object] | None, answers: list[object] | None = None) -> Iterator[tuple[PiSocket, dict[str, str]]]:
    with tempfile.TemporaryDirectory(prefix="pic") as short:  # unix socket paths are length-limited: not under tmp_path
        server = PiSocket(Path(short), context=context, answers=answers)
        try:
            yield server, {"PI_ENGINEERING_CONTROL_DIR": short}
        finally:
            server.close()


GOOD = {"tokens": 91_000, "window": 131_072, "handoffAtTokens": 90_112, "handoffDue": True, "inHerdrPane": True,
        "compactionSuppressed": True}
OK = {"version": 1, "ok": True, "data": {}, "answer": "the answer"}
BUSY = {"version": 1, "ok": False, "error": "busy"}


def test_the_pi_threshold_comes_from_the_status_of_its_control_socket(tmp_path: Path) -> None:
    world = World(tmp_path)
    with pi_socket(context=GOOD) as (server, env):
        world.ctl.env = {**world.ctl.env, **env}
        ref = SessionRef(Harness.PI, "p1", tmp_path, SESSION, None)
        got = read_reading(world.ctl, Harness.PI, ref)
        assert got is not None and (got.used_tokens, got.window_tokens, got.handoff_at_tokens, got.handoff_due) == \
            (91_000, 131_072, 90_112, True)
        assert got.source == "pi-control" and decide(got, CFG, Harness.PI) is Decision.DRAIN
        assert server.requests[0]["op"] == "status"


def test_pi_status_without_the_context_field_is_an_older_pi_and_the_adapter_reading_stands(tmp_path: Path) -> None:
    world = World(tmp_path)
    with pi_socket(context=None) as (_, env):
        world.ctl.env = {**world.ctl.env, **env}
        ref = SessionRef(Harness.PI, "p1", tmp_path, SESSION, None)
        assert pi_control.parse_context(pi_control.status(SESSION, env)) is None
        assert not pi_control.supports_handoff_ops(pi_control.status(SESSION, env))
        assert read_reading(world.ctl, Harness.PI, ref) is None  # no record, no socket context: nothing to decide on


def test_a_dead_or_missing_descriptor_is_none_not_an_error(tmp_path: Path) -> None:
    assert pi_control.status(SESSION, {"PI_ENGINEERING_CONTROL_DIR": str(tmp_path)}) is None
    (tmp_path / "x.json").write_text(json.dumps({"sessionId": SESSION, "socketPath": str(tmp_path / "no.sock"), "pid": 99999999}))
    assert pi_control.find_descriptor(SESSION, {"PI_ENGINEERING_CONTROL_DIR": str(tmp_path)}) is None  # its process is gone
    assert pi_control.mark_handoff(SESSION, "handed_off", {"PI_ENGINEERING_CONTROL_DIR": str(tmp_path)}).error == "unreachable"


def test_handoff_op_puts_the_source_in_answer_only_mode() -> None:
    with pi_socket(context=GOOD) as (server, env):
        done = pi_control.mark_handoff(SESSION, "handed_off", env, successor={"paneId": "w1:p2", "handoffId": "handoff_x"})
        assert done.ok
        sent = next(r for r in server.requests if r["op"] == "handoff")
        assert sent["state"] == "handed_off" and sent["successor"] == {"paneId": "w1:p2", "handoffId": "handoff_x"}
        assert sent["version"] == 1 and sent["messageId"]


# --- ask -------------------------------------------------------------------------------------------------------------

def kept_pi(tmp_path: Path, handoff_id: str = "handoff_" + "a" * 32) -> tuple[kept_store.KeptSource, Path]:
    store = tmp_path / "store"
    kept = kept_store.KeptSource(handoff_id, "chain1", "w1:p1", SESSION, "pi", "w1:p2", "child-session", str(tmp_path),
                                 time.time() - 100)
    kept_store.write(store, kept)
    return kept, store


def test_ask_retries_while_the_source_is_busy_then_returns_the_answer(tmp_path: Path) -> None:
    kept, store = kept_pi(tmp_path)
    with pi_socket(context=GOOD, answers=[BUSY, BUSY, OK]) as (server, env):
        done = qa.ask_source(store, kept, "which branch?", herdr=HerdrCli("/nonexistent/herdr"), env=env, timeout_s=20.0,
                             backoff_s=0.01, log=EventLog(store))
        asks = [r for r in server.requests if r["op"] == "ask"]
    assert (done.ok, done.answer, done.via) == (True, "the answer", "pi_socket")
    assert len(asks) == 3 and asks[0]["text"] == "which branch?" and len({r["messageId"] for r in asks}) == 3
    assert (kept_store.read(store, kept.handoff_id) or kept).last_ask_at is not None  # an ask restarts the idle timeout
    assert [e.event for e in EventLog(store).read()] == ["handoff.asked"]


def test_ask_gives_up_when_the_source_stays_busy_until_the_timeout(tmp_path: Path) -> None:
    kept, store = kept_pi(tmp_path)
    with pi_socket(context=GOOD) as (server, env):  # no answers: busy for ever
        started = time.monotonic()
        done = qa.ask_source(store, kept, "q", herdr=HerdrCli("/nonexistent/herdr"), env=env, timeout_s=0.6, backoff_s=0.05)
        busy_requests = len([r for r in server.requests if r["op"] == "ask"])
    assert not done.ok and done.error.startswith("busy") and 1 <= busy_requests < 20
    assert time.monotonic() - started < 10


def test_ask_reports_the_sockets_own_timeout_and_other_errors_without_retrying(tmp_path: Path) -> None:
    kept, store = kept_pi(tmp_path)
    with pi_socket(context=GOOD, answers=[{"version": 1, "ok": False, "error": "timeout"}]) as (server, env):
        done = qa.ask_source(store, kept, "q", herdr=HerdrCli("/nonexistent/herdr"), env=env, timeout_s=30.0, backoff_s=0.01)
        assert (done.ok, done.error, len([r for r in server.requests if r["op"] == "ask"])) == (False, "timeout", 1)


def test_an_oversized_question_is_refused_before_anything_is_sent(tmp_path: Path) -> None:
    kept, store = kept_pi(tmp_path)
    with pi_socket(context=GOOD) as (server, env):
        done = qa.ask_source(store, kept, "x" * 9000, herdr=HerdrCli("/nonexistent/herdr"), env=env, timeout_s=1.0)
    assert not done.ok and "8192" in done.error and not [r for r in server.requests if r["op"] == "ask"]


def test_the_ask_command_prints_the_answer_and_exits_by_outcome(tmp_path: Path) -> None:
    kept, store = kept_pi(tmp_path)
    code = "import sys; from herdr_engineering import cli; sys.exit(cli.main(sys.argv[1:]))"

    def run(env: dict[str, str], *argv: str) -> subprocess.CompletedProcess[str]:
        base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(ROOT), "HERDR_HANDOFF_STORE": str(store)}
        return subprocess.run([sys.executable, "-c", code, "handoff", "ask", *argv], capture_output=True, text=True, cwd=ROOT,
                              env={**base, **env}, timeout=120)

    with pi_socket(context=GOOD, answers=[BUSY, OK]) as (_, env):
        done = run(env, kept.handoff_id, "which branch?", "--timeout", "30", "--json")
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == {"ok": True, "answer": "the answer", "via": "pi_socket"}
    with pi_socket(context=GOOD) as (_, env):
        busy = run(env, kept.handoff_id, "q", "--timeout", "1", "--json")
        assert busy.returncode == 1 and json.loads(busy.stdout)["error"].startswith("busy")
    unknown = run({}, "handoff_" + "f" * 32, "q", "--json")
    assert unknown.returncode == 2 and json.loads(unknown.stdout)["error"] == "not_found"


def test_the_pane_path_reads_the_answer_between_the_marker_lines() -> None:
    text = qa.question_text("ab12cd34", "what is left?")
    assert text.startswith("HANDOFF QUESTION ab12cd34") and "what is left?" in text
    screen = (f"{text}\n● thinking\nANSWER-BEGIN ab12cd34\nThe tests for X.\nSecond line.\nANSWER-END ab12cd34\n❯ \n")
    assert qa.parse_answer(screen, "ab12cd34") == "The tests for X.\nSecond line."
    assert qa.parse_answer(text, "ab12cd34") is None  # the echo of the question names the markers in a sentence, not on lines
    assert qa.parse_answer(screen, "other") is None
    assert qa.tail_after_question("HANDOFF QUESTION ab12cd34 from the successor: q\n──────\n● plain answer\n", "ab12cd34") == "● plain answer"


# --- notices ---------------------------------------------------------------------------------------------------------

def test_the_successor_is_told_the_ids_and_the_exact_ask_and_release_commands() -> None:
    kept = kept_store.KeptSource("handoff_" + "a" * 32, "c", "w1:p1", "src-session-9", "claude", "w1:p2", "kid", "/w", 1.0)
    text = qa.successor_notice(kept)
    for needle in (kept.handoff_id, "w1:p1", "src-session-9", f'herdr-eng handoff ask {kept.handoff_id} "<question>"',
                   f"herdr-eng handoff release {kept.handoff_id}", "Read the briefing", "ask it anything unclear",
                   "as many questions as you need"):
        assert needle in text, needle
    assert "only answers questions" in text
    notice = qa.source_notice(kept)
    assert "HANDOFF DONE" in notice and "w1:p2" in notice and "answer" in notice and qa.QUESTION_TAG in notice


# --- health: sessions the controller cannot see ----------------------------------------------------------------------

def _skipped(pane: str, harness: Harness = Harness.CLAUDE, reason: str = "no_session", name: str = "handoff.skipped") -> HandoffEvent:
    return HandoffEvent(name, "2026-12-09T00:00:00Z", f"skipped:{pane}", pane, None, harness, None, None, None, None,
                        reason if name == "handoff.skipped" else None, None)


def _pane(pane: str, name: str) -> AgentPane:
    return AgentPane(pane, "t1", name, "idle", Path("/w"), None)


def test_a_live_pane_skipped_as_no_session_is_a_failure_with_the_fix_command() -> None:
    items = hi.findings([_skipped("w3:p1"), _skipped("w4:p1", Harness.PI)], [_pane("w3:p1", "claude"), _pane("w4:p1", "pi")],
                        {"claude": "installed", "pi": "installed"})
    (row,) = items
    assert row.action == "missing" and "w3:p1 (claude)" in row.detail and "w4:p1 (pi)" in row.detail
    assert "herdr-eng handoff auto install" in row.detail


def test_a_pane_that_closed_or_whose_session_was_found_is_not_reported() -> None:
    status = {"claude": "installed"}
    assert hi.findings([_skipped("w3:p1")], [], status)[0].action == "ok"  # the pane is gone
    found = [_skipped("w3:p1"), _skipped("w3:p1", name="handoff.session_found")]
    assert hi.findings(found, [_pane("w3:p1", "claude")], status)[0].action == "ok"
    assert hi.no_session_panes([_skipped("w3:p1", reason="no_record")], [_pane("w3:p1", "claude")]) == []


def test_a_running_harness_without_its_integration_names_the_install_command() -> None:
    items = hi.findings([], [_pane("w1:p1", "pi"), _pane("w1:p2", "claude")], {"pi": "not installed", "claude": "installed"})
    (row,) = items
    assert row.action == "missing" and row.target == "herdr integration pi" and "herdr integration install pi" in row.detail
    quiet = hi.findings([], [_pane("w1:p2", "claude")], {"pi": "not installed", "claude": "installed"})
    assert quiet[0].action == "ok"  # pi is not running: its missing integration is not a finding
    assert hi.findings([], None, {})[0].action == "skipped"  # Herdr did not answer: neither ok nor missing


def test_the_status_text_of_herdr_is_parsed() -> None:
    text = ("pi: not installed (/h/.pi/agent/extensions/herdr-agent-state.ts)\n"
            "claude: current (v11) (/h/.claude/hooks/herdr-agent-state.sh)\n"
            "codex: outdated (v9 < v10) (/h/.codex/herdr-agent-state.sh)\nopencode: installed (/x)\n")
    assert hi.parse_status(text) == {"pi": "not installed", "claude": "installed", "codex": "outdated", "opencode": "installed"}


@pytest.mark.skipif(shutil.which("herdr") is None, reason="herdr is not installed")
def test_install_runs_the_real_herdr_integrations_under_the_given_home_only(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for sub in (".pi/agent/extensions", ".claude", ".codex", ".config/opencode"):
        (home / sub).mkdir(parents=True)
    items = hi.install(home)
    assert [i.action for i in items] == ["installed"] * 4, [i.to_dict() for i in items]
    assert (home / ".claude/hooks/herdr-agent-state.sh").is_file() and (home / ".pi/agent/extensions/herdr-agent-state.ts").is_file()
    env = {**os.environ, "HOME": str(home)}
    assert hi.integration_status(env) is not None
    assert {k: v for k, v in hi.integration_status(env).items() if k in hi.TARGETS} == dict.fromkeys(hi.TARGETS, "installed")
    assert [i.action for i in hi.install(home)] == ["unchanged"] * 4  # idempotent
    assert [i.action for i in hi.install(home, dry_run=True)] == ["unchanged"] * 4
    lonely = tmp_path / "lonely"
    lonely.mkdir()
    assert all(i.action == "skipped" for i in hi.install(lonely))  # a harness that is not there is skipped, not failed


# --- successor note in the first prompt (herdr-handoff >= 0.6.1 `takeover --successor-note`) ---

def test_takeover_args_pass_the_successor_note_only_when_given(tmp_path):
    from herdr_engineering.handoff_adapters.base import ExitPlan
    from herdr_engineering.handoff_controller.handoff_cli import takeover_args
    common = dict(parent_pane="w1:p1", worktree=tmp_path, exit_plan=ExitPlan("", (), 5.0), allow_dirty=False,
                  confirm_timeout_s=60.0, keep_source=True)
    without = takeover_args(tmp_path, "handoff_x", **common)
    assert "--successor-note" not in without
    with_note = takeover_args(tmp_path, "handoff_x", successor_note="ask me", **common)
    assert with_note[-2:] == ["--successor-note", "ask me"] and "--keep-source" in with_note


def test_successor_note_support_is_read_from_the_cli_version_once(tmp_path):
    from herdr_engineering.handoff_controller.handoff_cli import HandoffCli
    count = tmp_path / "count"
    script = ("import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(p.read_text()+'x' if p.exists() else 'x');"
              " print('0.6.1')")
    cli = HandoffCli([sys.executable, "-c", script, str(count)])
    assert cli.supports_successor_note() and cli.supports_successor_note()
    assert count.read_text() == "x"  # asked once
    for version, expected in (("0.6.0", False), ("0.7.0", True), ("1.0.0rc1", True), ("garbage", False)):
        assert HandoffCli([sys.executable, "-c", f"print({version!r})"]).supports_successor_note() is expected
    assert HandoffCli([sys.executable, "-c", "import sys; sys.exit(2)"]).supports_successor_note() is False


def test_first_prompt_note_names_the_closing_source_and_offers_no_ask_release():
    """The note must not offer ask/release: the source is taken over without --keep-source, so it exits at the end
    of its turn. Telling the successor to ask that pane anything would send it to a pane that is closing."""
    from herdr_engineering.handoff_controller.takeover import first_prompt_note
    hid = "handoff_" + "f" * 32
    note = first_prompt_note(hid, "w123:p456")
    assert hid in note and "w123:p456" in note and "\n" not in note
    assert "exits at the end of its turn" in note
    assert "handoff ask" not in note and "handoff release" not in note, "the source is closing; do not offer to ask it"
    assert len(note.encode()) <= 320  # herdr-handoff's prompt + env prefix leave roughly 300-400 bytes


def _kept(tmp_path: Path, **extra: object) -> kept_store.KeptSource:
    made = kept_store.KeptSource("handoff_" + "b" * 32, "c", "w1:p1", "s1", "claude", "w1:p2", None, str(tmp_path), 1.0,
                                 **extra)  # type: ignore[arg-type]
    kept_store.write(tmp_path, made)
    return made


def test_the_identity_check_refuses_a_missing_agent_another_harness_and_another_session(tmp_path: Path) -> None:
    from herdr_engineering.handoff_controller.qa import source_identity_problem
    kept = _kept(tmp_path, source_agent_session="conv-1")
    same = AgentPane("w1:p1", "w1", "claude", "idle", tmp_path, "conv-1")
    assert source_identity_problem(kept, same) is None
    assert source_identity_problem(kept, AgentPane("w1:p1", "w1", "claude", "idle", tmp_path, None)) is None  # unknown
    assert "runs no agent" in (source_identity_problem(kept, None) or "")
    assert "not the kept claude" in (source_identity_problem(kept, AgentPane("w1:p1", "w1", "pi", "idle", tmp_path,
                                                                             "conv-1")) or "")
    assert "another claude session" in (source_identity_problem(kept, AgentPane("w1:p1", "w1", "claude", "idle",
                                                                                tmp_path, "conv-2")) or "")


def _set_field(root: str, handoff_id: str, field: str, rounds: int) -> None:
    for i in range(rounds):
        kept_store.update(Path(root), handoff_id, **{field: float(i + 1)})


def test_concurrent_updates_of_one_kept_record_lose_nothing(tmp_path: Path) -> None:
    """Review of #1082: the controller and an `ask` command update the same record from two processes."""
    import multiprocessing
    kept = _kept(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_set_field, args=(str(tmp_path), kept.handoff_id, f, 600))
             for f in ("last_ask_at", "idle_try_at")]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(120)
        assert proc.exitcode == 0
    final = kept_store.read(tmp_path, kept.handoff_id)
    assert final is not None and (final.last_ask_at, final.idle_try_at) == (600.0, 600.0)


def test_a_command_waits_for_a_kept_record_that_is_being_published(tmp_path: Path) -> None:
    """Review of #1082: the successor's first prompt names `ask` and `release` before the record is written."""
    import threading

    from herdr_engineering.handoff_controller.qa import wait_for_record
    handoff_id = "handoff_" + "b" * 32
    writer = threading.Timer(1.0, lambda: _kept(tmp_path))
    writer.start()
    try:
        found = wait_for_record(tmp_path, handoff_id, wait_s=15.0)
    finally:
        writer.join()
    assert found is not None and found.handoff_id == handoff_id
    started = time.monotonic()
    assert wait_for_record(tmp_path, "w1:p9", wait_s=15.0) is None and time.monotonic() - started < 1.0  # a pane: no wait


def test_the_idle_timeout_rereads_the_record_and_an_ask_it_missed_keeps_the_source(tmp_path: Path) -> None:
    """Review of #1082: the tick's copy is stale when an ask lands meanwhile; the idle timeout decides from the fresh one."""
    from herdr_engineering.handoff_controller.handoff_cli import HandoffCli
    from herdr_engineering.handoff_controller.qa import _idle_timeout
    cfg = ControllerConfig()
    stale = _kept(tmp_path, idle_notified_at=2.0)
    now = stale.since + cfg.source_keep_hours * 3600 + 60
    kept_store.update(tmp_path, stale.handoff_id, last_ask_at=now - 5)  # an ask that the tick's copy does not have
    log = EventLog(tmp_path)
    _idle_timeout(tmp_path, HerdrCli(env={"HERDR_SOCKET_PATH": str(tmp_path / "no.sock")}), HandoffCli(env={}), log, {}, now,
                  stale, cfg)
    assert log.read() == []  # no release attempt, no notice
    assert kept_store.read(tmp_path, stale.handoff_id) is not None
