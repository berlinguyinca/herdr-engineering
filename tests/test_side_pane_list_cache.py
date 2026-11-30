"""The shared list cache: `agent list` and `pane list` go to Herdr once per freshness window for the whole machine.

The Herdr here is a real executable that logs every call it gets, so the tests count real subprocesses."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

from herdr_engineering.side_pane import herdr as herdr_mod
from herdr_engineering.side_pane.herdr import SideHerdr
from herdr_engineering.side_pane.schedule import LIST_CACHE_TTL_S

PANES = json.dumps({"result": {"panes": [{"pane_id": "p1", "tab_id": "t1", "terminal_id": "x1", "focused": True}]}})
AGENTS = json.dumps({"result": {"agents": [{"pane_id": "p1", "agent": "claude"}]}})


def fake_herdr(tmp: Path, *, sleep_s: float = 0, fail: bool = False) -> tuple[Path, Path]:
    """An executable that appends its arguments to a log, optionally sleeps, then answers like Herdr (or fails)."""
    log = tmp / "calls.log"
    script = tmp / "herdr"
    reply = "exit 1" if fail else f'case "$1 $2" in "agent list") echo \'{AGENTS}\';; "pane list") echo \'{PANES}\';; *) echo \'{{"result":{{}}}}\';; esac'
    script.write_text(f'#!/bin/sh\necho "$*" >> {log}\nsleep {sleep_s}\n{reply}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


def side(tmp: Path, binary: Path, **env: str) -> SideHerdr:
    return SideHerdr(str(binary), {"PATH": os.environ["PATH"], "HERDR_ENGINEERING_STATE": str(tmp / "state"), **env})


def calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def cache_files(tmp: Path) -> list[Path]:
    return sorted((tmp / "state" / "side-pane" / "list-cache").glob("*.json"))


def test_second_caller_within_ttl_does_not_start_herdr(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    assert [a.pane_id for a in side(tmp_path, binary).agents() or []] == ["p1"]
    assert [a.pane_id for a in side(tmp_path, binary).agents() or []] == ["p1"]  # another process's instance
    assert [r.pane_id for r in side(tmp_path, binary).panes() or []] == ["p1"]
    assert [r.pane_id for r in side(tmp_path, binary).panes() or []] == ["p1"]
    assert calls(log) == ["agent list", "pane list"]


def test_other_calls_are_never_cached(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    s = side(tmp_path, binary)
    s.pane("p1"), s.pane("p1"), s.layout("p1"), s.layout("p1")
    assert len(calls(log)) == 4 and not cache_files(tmp_path)


def test_concurrent_processes_trigger_one_fetch(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path, sleep_s=0.5)
    code = ("import sys, os; from herdr_engineering.side_pane.herdr import SideHerdr; "
            "r = SideHerdr(sys.argv[1], {'PATH': os.environ['PATH'], 'HERDR_ENGINEERING_STATE': sys.argv[2]}).agents(); "
            "sys.exit(0 if r else 1)")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(binary), str(tmp_path / "state")]) for _ in range(6)]
    assert [p.wait(timeout=30) for p in procs] == [0] * 6
    assert calls(log) == ["agent list"]


def test_stale_entry_is_refetched(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    s = side(tmp_path, binary)
    assert s.panes()
    (entry,) = cache_files(tmp_path)
    data = json.loads(entry.read_text())
    data["at"] -= LIST_CACHE_TTL_S + 1
    entry.write_text(json.dumps(data))
    assert s.panes()
    assert calls(log) == ["pane list", "pane list"]


def test_failure_is_never_served_as_success(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path, fail=True)
    s = side(tmp_path, binary)
    assert s.agents() is None and s.agents() is None
    assert calls(log) == ["agent list"]  # the failure is held for the window, and stays a failure
    (tmp_path / "ok").mkdir()
    good, _ = fake_herdr(tmp_path / "ok")
    (entry,) = cache_files(tmp_path)
    data = json.loads(entry.read_text())
    data["at"] -= LIST_CACHE_TTL_S + 1
    entry.write_text(json.dumps(data))
    healed = SideHerdr(str(good), {"PATH": os.environ["PATH"], "HERDR_ENGINEERING_STATE": str(tmp_path / "state")})
    assert healed.agents() is not None  # once the window passed, a good answer replaces the failure


def test_distinct_servers_do_not_share_entries(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    assert side(tmp_path, binary, HERDR_SOCKET_PATH="a.sock").agents()
    assert side(tmp_path, binary, HERDR_SOCKET_PATH="b.sock").agents()
    assert side(tmp_path, binary, HERDR_SOCKET_PATH="a.sock", HERDR_PANE_ID="other").agents()  # a pane id picks no server
    assert len(calls(log)) == 2 and len(cache_files(tmp_path)) == 2


def test_corrupt_entry_falls_back_to_a_direct_fetch(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    s = side(tmp_path, binary)
    assert s.agents()
    (entry,) = cache_files(tmp_path)
    for junk in ("{not json", "[]", '{"at": "x"}', ""):
        entry.write_text(junk)
        assert s.agents()
    entry.write_bytes(b"\xff\xfe")
    assert s.agents()
    assert len(calls(log)) == 6


def test_unwritable_state_dir_still_answers(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    blocker = tmp_path / "blocked"
    blocker.write_text("a file where the directory should be")
    s = SideHerdr(str(binary), {"PATH": os.environ["PATH"], "HERDR_ENGINEERING_STATE": str(blocker)})
    assert s.agents() and s.agents()
    assert len(calls(log)) == 2


def test_slow_fetch_extends_freshness(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(herdr_mod, "_SLOW_S", 0.2)
    monkeypatch.setattr(herdr_mod, "LIST_CACHE_TTL_S", 0.1)
    binary, log = fake_herdr(tmp_path, sleep_s=0.5)
    assert side(tmp_path, binary).agents()
    (entry,) = cache_files(tmp_path)
    hold = json.loads(entry.read_text())["hold"]
    assert 0.5 <= hold <= herdr_mod._MAX_HOLD_S
    data = json.loads(entry.read_text())
    data["at"] -= 0.3  # past the plain window (0.1), inside the extended one
    entry.write_text(json.dumps(data))
    assert side(tmp_path, binary).agents()
    assert len(calls(log)) == 1


def test_fast_fetch_keeps_the_plain_window(tmp_path: Path) -> None:
    binary, _ = fake_herdr(tmp_path)
    assert side(tmp_path, binary).agents()
    (entry,) = cache_files(tmp_path)
    assert json.loads(entry.read_text())["hold"] == LIST_CACHE_TTL_S


def test_own_mutation_forgets_the_cached_lists(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    s = side(tmp_path, binary)
    assert s.panes()
    s.close("p1")
    assert s.panes()
    assert calls(log) == ["pane list", "pane close p1", "pane list"]


def test_waiter_gives_up_after_its_timeout(tmp_path: Path) -> None:
    import fcntl
    binary, log = fake_herdr(tmp_path)
    s = side(tmp_path, binary)
    assert s.agents()
    (entry,) = cache_files(tmp_path)
    data = json.loads(entry.read_text())
    data["at"] -= 60
    entry.write_text(json.dumps(data))
    (lock,) = entry.parent.glob("*.lock")
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        assert s._run(["agent", "list"], 0.3) is None
        assert time.monotonic() - started < 2.0
    assert calls(log) == ["agent list"]


def test_a_relative_socket_path_names_one_server_per_directory(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    (tmp_path / "d1").mkdir(), (tmp_path / "d2").mkdir()
    env = {"PATH": os.environ["PATH"], "HERDR_ENGINEERING_STATE": str(tmp_path / "state"), "HERDR_SOCKET_PATH": "h.sock"}
    assert SideHerdr(str(binary), env, tmp_path / "d1").agents() and SideHerdr(str(binary), env, tmp_path / "d1").agents()
    assert SideHerdr(str(binary), env, tmp_path / "d2").agents()
    assert len(calls(log)) == 2


def test_a_failure_caused_by_a_short_budget_is_not_shared(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path, sleep_s=1.0)
    short = side(tmp_path, binary)
    short.deadline = time.monotonic() + 0.3  # this caller's budget times its fetch out, Herdr itself is fine
    assert short.agents() is None
    assert not cache_files(tmp_path)
    assert [a.pane_id for a in side(tmp_path, binary).agents() or []] == ["p1"]  # a caller with its own time still asks
    assert calls(log)[-1:] == ["agent list"]  # the short caller may be killed before it logs


def test_a_mutation_with_an_unwritable_state_dir_still_answers(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    blocker = tmp_path / "blocked"
    blocker.write_text("a file where the directory should be")
    s = SideHerdr(str(binary), {"PATH": os.environ["PATH"], "HERDR_ENGINEERING_STATE": str(blocker)})
    assert s.close("p1") is True
    assert calls(log) == ["pane close p1"]


def test_a_mutation_with_an_unreachable_cache_still_answers(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path)
    blocker = tmp_path / "blocked"
    blocker.write_text("a file where the directory should be")
    s = SideHerdr(str(binary), {"PATH": os.environ["PATH"], "HERDR_ENGINEERING_STATE": str(blocker)})
    assert s.close("p1") is True
    assert calls(log) == ["pane close p1"]


def test_a_timeout_on_a_short_call_timeout_is_not_shared(tmp_path: Path) -> None:
    binary, log = fake_herdr(tmp_path, sleep_s=1.0)
    s = side(tmp_path, binary)
    assert s._run(["agent", "list"], 0.2) is None  # this caller's own budget ran out
    assert not cache_files(tmp_path)
    assert s.agents()  # another caller with the usual budget still gets an answer


def test_a_timeout_on_the_full_budget_is_shared(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(herdr_mod, "_QUICK_S", 1.0)  # the full budget, shrunk so a hung Herdr times out quickly
    binary, log = fake_herdr(tmp_path, sleep_s=3.0)
    assert side(tmp_path, binary).panes() is None  # Herdr hangs past the whole budget
    (entry,) = cache_files(tmp_path)
    assert json.loads(entry.read_text())["ok"] is False
    assert side(tmp_path, binary).panes() is None  # the next side pane reads the held failure
    assert len(calls(log)) == 1
