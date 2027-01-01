"""Emergency STOP and handoffs: no successor is launched, the source stays, and the chain goes on later.

The controller is real (real files, real git); `herdr-handoff` is a real program that records what it was asked."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

from herdr_engineering import handoff_autopilot
from herdr_engineering.handoff_controller.handoff_cli import HandoffCli
from tests.stop_plane import REFUSING, stop_plane
from tests.test_handoff_controller_run import World, _briefing_record, _repo_on, _typed_chain

PROGRAM = """
import json, sys
open({log!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
if "--version" in sys.argv:
    print("0.6.1")
elif "takeover" in sys.argv:
    print(json.dumps({{"status": "launch_unconfirmed"}})); sys.exit(1)
else:
    print("{{}}")
"""


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def ready_chain(tmp_path: Path, home: Path) -> tuple[World, Path]:
    world = World(tmp_path)
    world.env["HOME"] = str(home)
    calls = tmp_path / "handoff-calls"
    calls.write_text("")
    program = tmp_path / "herdr-handoff.py"
    program.write_text(PROGRAM.format(log=str(calls)))
    world.ctl = replace(world.controller(), handoff=HandoffCli((sys.executable, str(program))),
                        adapters=world.ctl.adapters, look=world.ctl.look, ensure_side_pane=world.ctl.ensure_side_pane)
    _repo_on("feat/x", world.repo, dirty=False)
    world.session("p1", 85.0)
    _typed_chain(world, started=world.clock[0] - 10)
    _briefing_record(world.store, "p1", "2999-01-01T00:00:00Z")
    return world, calls


def launches(calls: Path) -> list[str]:
    return [line for line in calls.read_text().splitlines() if " takeover " in line]


@pytest.mark.parametrize("mode", REFUSING)
def test_no_successor_is_launched_and_the_chain_stays_open(tmp_path, home, mode):
    world, calls = ready_chain(tmp_path, home)
    with stop_plane(home, mode) as plane:
        for _ in range(3):
            world.tick(world.pane("p1", "idle"))
        assert launches(calls) == []
        held = [e for e in world.events() if (e.reason or "").startswith("STOP gate")]
        assert [e.event for e in held] == ["handoff.waiting"]  # said once
        assert not [e for e in world.events() if e.event in ("handoff.stuck", "handoff.succeeded")]
        if mode == "stopped":  # released: the next tick carries the same chain on
            plane.mode, plane.generation = "allow", 3
            world.tick(world.pane("p1", "idle"))
            assert launches(calls)


def test_with_the_gate_off_the_launch_happens_without_a_request(tmp_path, home):
    world, calls = ready_chain(tmp_path, home)
    with stop_plane(home, "stopped", setting="off") as plane:
        world.tick(world.pane("p1", "idle"))
    assert launches(calls) and plane.requests == []


def test_stop_between_attempts_stops_the_retries(tmp_path, home):
    world, calls = ready_chain(tmp_path, home)
    with stop_plane(home) as plane:
        plane.after = (1, "stopped")
        world.tick(world.pane("p1", "idle"))
    assert len(launches(calls)) == 1
    assert not [e for e in world.events() if e.event == "handoff.stuck"]


def autopilot(tmp_path: Path):
    return handoff_autopilot.decide(session_id="s1", harness="claude", percent=95.0, cwd=tmp_path,
                                    home=tmp_path / "state-home", config={"handoff_autopilot": {"enabled": True}},
                                    ledger={"sessions": {}}, env={"HERDR_ENV": ""})


@pytest.mark.parametrize("mode", REFUSING)
def test_the_autopilot_gives_no_instruction_to_hand_off(tmp_path, home, monkeypatch, mode):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/nonexistent")  # no herdr: no controller plugin manages this session
    with stop_plane(home, mode):
        decision = autopilot(tmp_path)
    assert (decision.trigger, decision.code, decision.prompt) == (False, "stop_gate", "")
    assert "STOP gate" in decision.reason


def test_the_autopilot_is_unchanged_with_the_gate_off(tmp_path, home, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/nonexistent")
    with stop_plane(home, "stopped", setting="off") as plane:
        assert autopilot(tmp_path).trigger
    assert plane.requests == []
