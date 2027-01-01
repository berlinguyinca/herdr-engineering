"""Emergency STOP and the fleet watcher's self-restart, driving the real `fleet-watch loop` subprocess."""

from __future__ import annotations

import json
import threading
import time

import pytest

from herdr_engineering.fleet_watch import selfrestart
from tests.stop_plane import REFUSING, stop_plane
from tests.test_fleet_watch_run import fleet  # noqa: F401  (fixture)
from tests.test_fleet_watch_selfrestart import as_beast, loop, seam, wait_for


def point_gate_at(fleet, url: str) -> None:  # noqa: F811
    """Keep the watcher's own host.json (closed port); the gate's settings name the STOP server."""
    config = fleet.runner_home / ".config/herdr-engineering"
    settings = json.loads((config / "stop-gate.json").read_text())
    (config / "stop-gate.json").write_text(json.dumps({**settings, "control_plane_url": url}))


def gated(fleet) -> None:  # noqa: F811
    """Call inside stop_plane, which has just written host.json with the STOP server's URL."""
    url = json.loads((fleet.runner_home / ".config/herdr-engineering/host.json").read_text())["control_plane_url"]
    point_gate_at(fleet, url)
    fleet.identify("beast")


@pytest.mark.parametrize("mode", REFUSING)
def test_the_loop_does_not_restart_itself(fleet, monkeypatch, mode):  # noqa: F811
    as_beast(fleet)
    marker, seam_path = seam(fleet, "restart.marker")
    monkeypatch.setenv(selfrestart.SEAM, str(seam_path))
    with stop_plane(fleet.runner_home, mode):
        gated(fleet)
        out = loop(fleet, "--enable-rollouts", "--max-passes", "2")
    assert out.returncode == 0, out.stderr
    assert "STOP gate" in out.stderr and "self-restart held" in out.stdout
    assert out.stdout.count("pass ") == 2 and not marker.exists()


def test_a_held_restart_happens_after_release(fleet, monkeypatch):  # noqa: F811
    as_beast(fleet)
    marker, seam_path = seam(fleet, "restart.marker")
    monkeypatch.setenv(selfrestart.SEAM, str(seam_path))
    with stop_plane(fleet.runner_home, "stopped") as plane:
        gated(fleet)

        def release() -> None:
            while not plane.requests:
                time.sleep(0.1)
            plane.mode, plane.generation = "allow", 3

        threading.Thread(target=release, daemon=True).start()
        out = loop(fleet, "--enable-rollouts", "--max-passes", "60")
    assert out.returncode == selfrestart.RESTART_EXIT_CODE, out.stderr
    assert wait_for(marker)


def test_with_the_gate_off_the_restart_is_unchanged(fleet, monkeypatch):  # noqa: F811
    as_beast(fleet)
    marker, seam_path = seam(fleet, "restart.marker")
    monkeypatch.setenv(selfrestart.SEAM, str(seam_path))
    with stop_plane(fleet.runner_home, "stopped", setting="off") as plane:
        gated(fleet)
        out = loop(fleet, "--enable-rollouts", "--max-passes", "1")
    assert out.returncode == selfrestart.RESTART_EXIT_CODE, out.stderr
    assert plane.requests == []
