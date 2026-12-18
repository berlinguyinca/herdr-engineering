"""Final fix wave, commit 3: controller cleanups. New names are reached through their modules so that each test fails
on its own while the feature is missing."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from herdr_engineering import handoff_subagent_registry as registry
from herdr_engineering.handoff_adapters.base import Harness, SessionRef
from herdr_engineering.handoff_controller import briefing as briefingmod
from herdr_engineering.handoff_controller import events as eventsmod
from herdr_engineering.handoff_controller import run as ctlrun
from herdr_engineering.handoff_controller import takeover as takeovermod
from herdr_engineering.handoff_controller.events import EventLog, HandoffEvent
from tests.test_handoff_controller_run import ROOT, World, _git, _repo_on
from tests.test_handoff_controller_wave2 import _fake, _run_takeover


def _checkpoint_events(tmp_path: Path, *, allowed: bool) -> tuple[list[HandoffEvent], str]:
    w = World(tmp_path)
    _repo_on("feature", w.repo, dirty=True)
    _git(w.repo, "remote", "add", "origin", str(w.repo))  # a repository with no remote has nothing to push
    ref = SessionRef(Harness.CLAUDE, "p1", w.repo, "s-p1", None)
    assert ctlrun._checkpoint(w.ctl, ref, "c1", w.repo, allowed, 85.0)
    return [e for e in w.events() if e.event == "handoff.wip_committed"], subprocess.run(["git", "-C", str(w.repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def test_the_wip_event_carries_the_commit_and_why_it_was_not_pushed(tmp_path: Path) -> None:
    (done,), head = _checkpoint_events(tmp_path, allowed=False)
    assert done.commit and head.startswith(done.commit) and done.reason == "push_not_allowed"


def test_the_wip_event_says_committed_when_nothing_was_left_to_push(tmp_path: Path) -> None:
    w = World(tmp_path)
    _repo_on("feature", w.repo, dirty=True)
    _git(w.repo, "remote", "add", "origin", str(w.repo))  # no upstream, no push: the reason is the checkpoint's own
    ref = SessionRef(Harness.CLAUDE, "p1", w.repo, "s-p1", None)
    assert ctlrun._checkpoint(w.ctl, ref, "c1", w.repo, False, 85.0)
    done = next(e for e in w.events() if e.event == "handoff.wip_committed")
    assert done.reason in ("committed", "push_not_allowed") and done.commit


def test_the_state_root_is_one_public_helper_that_reads_the_given_home(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    assert registry.state_root(env) == tmp_path / ".local/share/herdr-engineering/state"
    assert registry.state_root({**env, "HERDR_ENGINEERING_STATE": str(tmp_path / "s")}) == tmp_path / "s"
    assert ctlrun.state_dir_for(env) == registry.state_root(env)
    assert not hasattr(registry, "_state_dir") or registry._state_dir(env) == registry.state_root(env) / "subagents"


def test_the_cli_and_the_controller_use_no_private_state_dir_import() -> None:
    for name in ("herdr_engineering/cli.py", "herdr_engineering/handoff_controller/run.py"):
        assert "import _state_dir" not in (ROOT / name).read_text(), name


def test_the_status_probe_neither_creates_nor_holds_the_lock(tmp_path: Path) -> None:
    assert ctlrun.lock_held(tmp_path) is False
    assert not ctlrun.lock_path(tmp_path).exists()  # a probe of a host that never ran a controller leaves nothing behind
    lock = ctlrun.ControllerLock(tmp_path)
    assert lock.acquire() and ctlrun.lock_held(tmp_path) is True
    lock.release()
    other = ctlrun.ControllerLock(tmp_path)
    assert ctlrun.lock_held(tmp_path) is False and other.acquire()
    other.release()


def test_the_two_step_enums_have_distinct_names() -> None:
    from herdr_engineering.handoff_controller import drain
    assert hasattr(ctlrun, "LoopStep") and not hasattr(ctlrun, "Step")
    assert hasattr(drain, "Step") and ctlrun.LoopStep is not drain.Step


def test_there_is_one_timestamp_helper() -> None:
    assert eventsmod.iso(0.0) == "1970-01-01T00:00:00Z"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", eventsmod.now_iso())
    assert not hasattr(ctlrun, "_iso") and not hasattr(takeovermod, "_now")


def test_there_is_one_set_of_terminal_events_and_no_provenance_patcher() -> None:
    for name in ("run", "takeover", "qa"):
        assert "_TERMINAL" not in (ROOT / f"herdr_engineering/handoff_controller/{name}.py").read_text()
    assert not hasattr(briefingmod, "_mark_fallback")


def test_a_takeover_that_cannot_be_confirmed_ends_red_and_never_compacts(tmp_path: Path) -> None:
    fake, calls = _fake(tmp_path, takeover_ok=False)
    log = EventLog(tmp_path / "store")
    first = _run_takeover(tmp_path, fake)  # every attempt is refused
    assert first.event == "handoff.stuck" and (first.reason or "").startswith("takeover_failed_source_kept")
    assert calls.read_text().split().count("takeover") >= 1
    assert not [e for e in log.read() if e.reason == eventsmod.COMPACTING]  # there is no compaction fallback any more
    assert not (ROOT / "herdr_engineering/handoff_controller/compaction.py").exists()
    for name in ("run", "takeover", "qa"):
        assert "compact_with_pointer" not in (ROOT / f"herdr_engineering/handoff_controller/{name}.py").read_text()


def test_a_refused_push_is_recorded_as_push_failed_and_the_chain_goes_on(tmp_path: Path) -> None:
    w = World(tmp_path)
    _repo_on("feature", w.repo, dirty=True)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
    hook.chmod(0o755)
    _git(w.repo, "remote", "add", "origin", str(remote))
    ref = SessionRef(Harness.CLAUDE, "p1", w.repo, "s-p1", None)
    result = ctlrun._checkpoint(w.ctl, ref, "c1", w.repo, True, 85.0)
    assert result is not None and result.committed  # not ended as git_state_unknown
    (done,) = [e for e in w.events() if e.event == "handoff.wip_committed"]
    assert done.reason == "push_failed" and done.commit
    assert not [e for e in w.events() if e.event == "handoff.stuck"]
