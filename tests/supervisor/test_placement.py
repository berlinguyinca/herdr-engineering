"""Capacity-aware placement: probe parsing from real captured command output, pure ranking, CLI, one live probe."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.models import LOCAL_MACHINE, Harness
from herdr_engineering.supervisor.placement import (
    PROBE_SCRIPT,
    MachineCapacity,
    MemoryPressure,
    Requirement,
    ShellProbeRunner,
    choose_machine,
    collect,
    parse_probe,
)
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures" / "placement"


def probe(name):
    return parse_probe((FIX / name).read_text())


def cap(machine, *, disk=500.0, panes=3, builds=0, slots=4, memory=MemoryPressure.NORMAL, reachable=True,
        quarantined=False):
    return MachineCapacity(machine, reachable, disk, memory, {Harness.PI: panes} if panes is not None else None,
                           builds, slots, quarantined)


# --- probe parsing: real captured output -------------------------------------------------------------------
def test_parse_a_real_linux_probe_with_build_history():
    p = probe("probe_bender_linux.txt")
    assert p.free_disk_gb == pytest.approx(74281600 / 1024 / 1024, rel=1e-6)
    assert p.memory_free_pct == pytest.approx(329585160192 / 540687351808 * 100, rel=1e-6)
    assert p.builds_running == 0 and p.build_slots == 4


def test_parse_a_real_macos_probe():
    p = probe("probe_local_darwin.txt")
    assert p.free_disk_gb == pytest.approx(34405712 / 1024 / 1024, rel=1e-6)
    assert p.memory_free_pct == 66.0
    assert probe("probe_bigmac_darwin.txt").memory_free_pct == 92.0


def test_a_host_without_a_build_gate_reports_unknown_builds():
    p = probe("probe_futurama_linux_nobuilds.txt")
    assert p.builds_running is None and p.build_slots is None
    assert p.free_disk_gb == pytest.approx(27405604 / 1024 / 1024, rel=1e-6)


def test_running_builds_are_the_held_slots():
    p = probe("synthetic_probe_two_builds_running.txt")
    assert p.builds_running == 2 and p.build_slots == 4


@pytest.mark.parametrize("text", ["", "garbage", "##uname\nLinux\n##df\n##mem\n##builds\n##end\n"])
def test_unparseable_output_is_unknown_not_an_error(text):
    p = parse_probe(text)
    assert p.free_disk_gb is None and p.memory_free_pct is None and p.builds_running is None


@pytest.mark.parametrize(("pct", "level"), [(66.0, MemoryPressure.NORMAL), (15.0, MemoryPressure.WARN),
                                            (4.0, MemoryPressure.CRITICAL), (None, MemoryPressure.UNKNOWN)])
def test_memory_pressure_levels(pct, level):
    assert MemoryPressure.from_free_pct(pct) is level


# --- pure ranking ------------------------------------------------------------------------------------------
REQ = Requirement(min_free_gb=30.0, max_panes=10)


def test_best_machine_has_headroom_fewest_panes_and_idle_builds():
    result = choose_machine([cap("bender", panes=6), cap("beast", panes=2), cap("bigmac", panes=4)], REQ)
    assert result.best == "beast" and "beast" in result.reason
    assert [r.machine for r in result.ranked if r.eligible] == ["beast", "bigmac", "bender"]


def test_ineligible_machines_say_why():
    result = choose_machine([
        cap("a", disk=5.0), cap("b", panes=10), cap("c", quarantined=True), cap("d", reachable=False),
        cap("e", memory=MemoryPressure.CRITICAL), cap("f", builds=4), cap("ok", panes=9)], REQ)
    assert result.best == "ok"
    why = {r.machine: r.reason for r in result.ranked}
    assert "disk" in why["a"] and "pane cap" in why["b"] and "quarantined" in why["c"]
    assert "unreachable" in why["d"] and "memory" in why["e"] and "build slots" in why["f"]


def test_an_unknown_machine_is_never_ranked_first():
    unknown = MachineCapacity("mystery", None, None, MemoryPressure.UNKNOWN, None, None, None, False)
    result = choose_machine([unknown, cap("bender", panes=9)], REQ)
    assert result.best == "bender" and result.ranked[0].machine == "bender"
    assert next(r for r in result.ranked if r.machine == "mystery").reason.startswith("unknown")


def test_only_unknown_machines_means_no_recommendation():
    unknown = MachineCapacity("mystery", None, None, MemoryPressure.UNKNOWN, None, None, None, False)
    partial = MachineCapacity("half", True, 400.0, MemoryPressure.NORMAL, None, 0, 4, False)  # pane count unknown
    result = choose_machine([unknown, partial], REQ)
    assert result.best is None and "no machine" in result.reason
    assert all(not r.eligible for r in result.ranked)


def test_unknown_builds_or_memory_do_not_disqualify_but_known_good_wins_ties():
    no_builds = MachineCapacity("futurama", True, 100.0, MemoryPressure.NORMAL, {Harness.PI: 1}, None, None, False)
    known = cap("bigmac", panes=1, disk=100.0)
    result = choose_machine([no_builds, known], REQ)
    assert result.best == "bigmac" and [r.machine for r in result.ranked if r.eligible] == ["bigmac", "futurama"]


def test_busy_builds_rank_below_idle_ones():
    result = choose_machine([cap("busy", panes=1, builds=3), cap("idle", panes=5)], REQ)
    assert result.best == "idle"


def test_empty_candidates():
    assert choose_machine([], REQ).best is None


# --- collection with the real shell ------------------------------------------------------------------------
def test_probe_script_is_read_only():
    for word in ("rm ", "mv ", ">", "kill", "sudo", "mkdir", "touch", "tee "):
        assert word not in PROBE_SCRIPT.replace("2>/dev/null", "").replace("2>&1", ""), word


def test_collect_local_with_the_real_shell_and_in_memory_fleet():
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi"), "x")
    fleet.add(make_pane("w1:p2", agent="claude"), "x")
    [local] = collect(fleet, ShellProbeRunner({}), [LOCAL_MACHINE], quarantined=frozenset())
    assert local.reachable is True and local.free_disk_gb and local.free_disk_gb > 0
    assert local.panes_by_harness == {Harness.PI: 1, Harness.CLAUDE: 1}


def test_an_unreachable_machine_is_unknown(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", machine="gone"), "x")
    fleet.broken.add("gone")
    runner = ShellProbeRunner({"gone": "gone-target"}, ssh_bin=str(tmp_path / "no-such-ssh"))
    [c] = collect(fleet, runner, ["gone"], quarantined=frozenset())
    assert c.reachable is False and c.free_disk_gb is None and c.panes_by_harness is None
    assert choose_machine([c], REQ).best is None


def test_quarantined_label_is_carried():
    fleet = MemoryFleet()
    [c] = collect(fleet, ShellProbeRunner({}), [LOCAL_MACHINE], quarantined=frozenset({LOCAL_MACHINE}))
    assert c.quarantined is True and choose_machine([c], REQ).best is None


# --- CLI ---------------------------------------------------------------------------------------------------
def test_cli_placement_json(tmp_path, capsys):
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi"), "x")
    args = _build_parser().parse_args(["supervisor", "placement", "--json", "--machine", "local",
                                       "--min-free-gb", "0.001"])
    services = Services(fleet=fleet, state=tmp_path, load_context=lambda p: None, probe_runner=ShellProbeRunner({}))
    assert execute(args, services) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["best"] == "local" and data["machines"][0]["machine"] == "local"
    assert data["machines"][0]["panes_by_harness"] == {"pi": 1}
    assert set(data["machines"][0]) >= {"free_disk_gb", "memory_pressure", "builds_running", "build_slots", "eligible", "reason"}


def test_cli_placement_text(tmp_path, capsys):
    fleet = MemoryFleet()
    args = _build_parser().parse_args(["supervisor", "placement", "--machine", "local"])
    services = Services(fleet=fleet, state=tmp_path, load_context=lambda p: None, probe_runner=ShellProbeRunner({}))
    assert execute(args, services) == 0
    assert "local" in capsys.readouterr().out


def test_quarantine_file_in_state_dir(tmp_path, capsys):
    (tmp_path / "quarantined.txt").write_text("# beast is being redeployed\nlocal\n")
    args = _build_parser().parse_args(["supervisor", "placement", "--json", "--machine", "local"])
    execute(args, Services(fleet=MemoryFleet(), state=tmp_path, load_context=lambda p: None,
                           probe_runner=ShellProbeRunner({})))
    assert json.loads(capsys.readouterr().out)["machines"][0]["quarantined"] is True


# --- one read-only live probe ------------------------------------------------------------------------------
@pytest.mark.skipif(shutil.which("herdr") is None, reason="needs a live herdr")
def test_live_machine_list_and_local_probe():
    out = subprocess.run(["herdr", "machine", "list", "--json"], capture_output=True, text=True, timeout=30, check=False)
    assert out.returncode == 0 and isinstance(json.loads(out.stdout), list)
    parsed = parse_probe(ShellProbeRunner({}).run(LOCAL_MACHINE))
    assert parsed.free_disk_gb is not None and parsed.free_disk_gb > 0
