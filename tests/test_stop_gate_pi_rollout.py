"""Emergency STOP and Pi rollout, on a real herdr in an isolated session: nothing is quit or resumed without a
released STOP, and a batch stops after the pane it is on."""

from __future__ import annotations

import time

import pytest

from herdr_engineering import pi_rollout as pr
from herdr_engineering.stop_gate import StopGate
from tests.stop_plane import REFUSING, stop_plane
from tests.test_pi_rollout_herdr_session import FAST, OLD, T, rig  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(__import__("shutil").which("herdr") is None, reason="herdr is not installed")


@pytest.fixture
def home(tmp_path):  # given to the gate directly: herdr finds its sessions through HOME
    path = tmp_path / "home"
    path.mkdir()
    return path


def second_pane(rig, tmp_path):  # noqa: F811
    """A second stand-in pi in the isolated session, with its own script and start log."""
    import json
    pane = json.loads(rig.herdr("pane", "split", rig.pane, "--direction", "down", "--no-focus"))["result"]["pane"]["pane_id"]
    ctl, log = tmp_path / "ctl2", tmp_path / "log2"
    ctl.write_text(f"{OLD} - idle 0 0\n{T} - idle 0 0\n")
    log.write_text("")
    rig.herdr("pane", "run", pane, f"export PATH={rig.dir / 'bin'}:$PATH PI_STANDIN_CONTROL={ctl} PI_STANDIN_LOG={log}")
    rig.herdr("pane", "run", pane, "pi --session sess-two")
    deadline = time.monotonic() + 30
    while not ((p := rig.h.pane(pane)) and p.pi_eng_rev and p.status == "idle"):
        assert time.monotonic() < deadline, "the second pane never reported"
        time.sleep(0.3)
    return pane, log


def run(rig, home):  # noqa: F811
    return pr.run_restart([None], T, None, time.time(), FAST, canary=rig.pane, herdrs={None: rig.h},
                          gate=StopGate("pi-rollout", home))


@pytest.mark.parametrize("mode", REFUSING)
def test_no_pane_is_restarted(rig, home, mode):  # noqa: F811
    rig.launch("sess-stop", [f"{OLD} - idle 0 0", f"{T} - idle 0 0"])
    old_pid = rig.h.foreground_pid(rig.pane)
    with stop_plane(home, mode):
        out = run(rig, home)
    assert "STOP gate" in out["stopped"]
    assert [p["result"] for p in out["panes"]] == ["stop_refused"]
    assert rig.h.foreground_pid(rig.pane) == old_pid and len(rig.starts()) == 1


def test_with_the_gate_off_the_restart_is_unchanged(rig, home):  # noqa: F811
    rig.launch("sess-off", [f"{OLD} - idle 0 0", f"{T} - idle 0 0"])
    with stop_plane(home, "stopped", setting="off") as plane:
        out = run(rig, home)
    assert [p["result"] for p in out["panes"]] == ["restarted"] and plane.requests == []


def test_the_batch_stops_after_the_current_pane(rig, home, tmp_path):  # noqa: F811
    rig.launch("sess-one", [f"{OLD} - idle 0 0", f"{T} - idle 0 0"])
    other, log = second_pane(rig, tmp_path)
    with stop_plane(home) as plane:
        plane.after = (1, "stopped")
        out = run(rig, home)
    assert [(p["pane"], p["result"]) for p in out["panes"]] == [(rig.pane, "restarted"), (other, "stop_refused")]
    assert "engaged" in out["stopped"] and len(log.read_text().splitlines()) == 1  # never restarted


def test_a_single_restart_asks_the_gate_given_to_it(rig, home):  # noqa: F811
    before = rig.launch("sess-gate", [f"{OLD} - idle 0 0", f"{T} - idle 0 0"])
    with stop_plane(home, "stopped"):
        res = pr.restart_pane(rig.h, before, T, time.time(), FAST, gate=StopGate("pi-rollout", home))
    assert res["result"] == "stop_refused" and len(rig.starts()) == 1
