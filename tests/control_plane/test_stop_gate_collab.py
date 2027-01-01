# ruff: noqa: F811  (pytest fixtures are imported by name from the sibling test modules)
"""Emergency STOP and the collab host runner (fleet spawns and helpers): the real runner against the real collab
service, and a real STOP server."""
from __future__ import annotations

import shutil
import subprocess
import sys

import pytest

from tests.control_plane.test_collab_helper_runner import TASK, hr, view  # noqa: F401
from tests.control_plane.test_collab_helper_runner import ask as ask_helper
from tests.control_plane.test_collab_spawn import ROOT, RUNNER, ask, calls, rig, runner  # noqa: F401
from tests.control_plane.test_collab_tasks import svc  # noqa: F401
from tests.stop_plane import REFUSING, stop_plane


def runs(rig) -> list[str]:
    return [line for line in calls(rig) if " pane run " in f" {line} "]


def spawn(rig) -> dict:
    return rig.w.s.list_spawns(rig.w.alice)["spawns"][0]


def agents(rig) -> list[str]:
    return sorted(a["name"] for a in rig.w.s.list_my_agents(rig.w.alice)["agents"] if a["name"].startswith("fleet-"))


@pytest.mark.parametrize("mode", REFUSING)
def test_a_fleet_request_is_not_claimed(rig, mode):
    ask(rig)
    with stop_plane(rig.home, mode):
        rig.r.once()
    assert spawn(rig)["status"] == "requested"                # still there for the next cycle
    assert runs(rig) == [] and agents(rig) == []


def test_after_release_the_waiting_request_starts(rig):
    ask(rig, count=1)
    with stop_plane(rig.home, "stopped") as plane:
        rig.r.once()
        plane.mode, plane.generation = "allow", 3
        rig.r.once()
    assert spawn(rig)["status"] == "done" and len(runs(rig)) == 1


def test_a_batch_stops_after_the_current_agent(rig):
    ask(rig, count=3)
    with stop_plane(rig.home) as plane:
        plane.after = (3, "stopped")                           # claim, create, first agent; STOP before the second
        rig.r.once()
    done = spawn(rig)
    placed = sorted(done["placements"], key=lambda p: p["name"])
    assert [p["status"] for p in placed] == ["started", "failed", "failed"]
    assert all("STOP gate" in p["error"] for p in placed[1:])
    assert len(runs(rig)) == 1
    written = [*rig.home.glob("herdr-agents/fleet-*.json"), *rig.remote.glob("herdr-agents/fleet-*.json")]
    assert [f.name for f in written] == ["fleet-1.json"]       # no credential left behind for the others


def test_stop_between_claim_and_create_makes_no_agent(rig):
    ask(rig)
    with stop_plane(rig.home) as plane:
        plane.after = (1, "stopped")
        rig.r.once()
    done = spawn(rig)
    assert done["status"] == "done" and "STOP gate" in done["error"] and agents(rig) == [] and runs(rig) == []


def test_with_the_gate_off_the_runner_is_unchanged(rig):
    ask(rig, count=2)
    with stop_plane(rig.home, "stopped", setting="off") as plane:
        rig.r.once()
    assert len(runs(rig)) == 2 and plane.requests == []


@pytest.mark.parametrize("mode", REFUSING)
def test_a_helper_is_not_claimed(hr, mode):
    h = ask_helper(hr)
    with stop_plane(hr.home, mode):
        hr.mk().helpers_cycle()
    assert view(hr, h["helper_id"])["status"] == "requested"
    assert runs(hr) == [] and not list(hr.state.glob("*"))
    assert any("STOP gate" in line for line in hr.said) and all(TASK not in line for line in hr.said)


def test_a_claimed_helper_is_not_launched_when_stop_arrives_first(hr, monkeypatch):
    launched = []
    monkeypatch.setattr(runner.Runner, "launch_helper", lambda *a: launched.append(a))
    h = ask_helper(hr)
    with stop_plane(hr.home) as plane:
        plane.after = (1, "stopped")
        hr.mk().helpers_cycle()
    seen = view(hr, h["helper_id"])
    assert launched == [] and seen["status"] == "failed" and "STOP gate" in seen["error_text"]


def test_the_installed_copy_loads_the_gate_from_beside_it(tmp_path):
    for src in (RUNNER, ROOT / "herdr_engineering/stop_gate.py"):
        shutil.copy(src, tmp_path / src.name)
    done = subprocess.run([sys.executable, "-I", str(tmp_path / "collab-spawn.py"), "--help"], capture_output=True,
                          text=True, timeout=60, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert 'herdr_engineering/stop_gate.py" "$d/stop_gate.py"' in (ROOT / "deploy/control-plane/collab-sync.sh").read_text()
