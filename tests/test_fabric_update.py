"""herdr-eng update (herdr_engineering/fabric_update.py): the fabric inventory, the live-mode play, the report, and the
guarantee that nothing it runs can kill a running session.

The herdr stand-in is a real executable on disk (``HERDR_BIN_PATH``) that prints a fixed ``machine list --json``: the
real herdr would answer with this machine's own fabric. The play output is a real run captured from
``fleet-update.yml`` in check mode (tests/fixtures/fleet_update_live_check.txt: this machine plus an unresolvable host).
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import fabric_update as fu

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "fleet_update_live_check.txt"
MACHINES = [
    {"id": "a", "label": "beast", "target": "beast", "enabled": True},
    {"id": "b", "label": "macbook-pro", "target": "gw@mbp.lan:2222", "enabled": True},
    {"id": "c", "label": "off", "target": "off", "enabled": False},
    {"id": "d", "label": "-oProxyCommand=x", "target": "x", "enabled": True},
    {"id": "e", "label": "evil", "target": "-oProxyCommand=sh", "enabled": True},
    {"id": "f", "label": "local", "target": "elsewhere", "enabled": True},
    {"id": "g", "label": "beast", "target": "beast2", "enabled": True},
]


def fake_herdr(tmp_path: Path, machines=MACHINES, rc: int = 0) -> str:
    exe = tmp_path / "herdr"
    exe.write_text("#!/bin/sh\n"
                   f"echo \"$@\" >> {tmp_path / 'argv.log'}\n"
                   f"cat <<'JSON'\n{json.dumps(machines)}\nJSON\n"
                   f"exit {rc}\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


def test_the_fabric_is_every_enabled_saved_machine_and_unsafe_names_are_dropped(tmp_path):
    got = fu.fabric_machines(fake_herdr(tmp_path))
    assert got == [{"name": "beast", "target": "beast"}, {"name": "macbook-pro", "target": "gw@mbp.lan:2222"}]
    assert (tmp_path / "argv.log").read_text().split() == ["machine", "list", "--json"]


def test_a_failing_herdr_is_an_error_not_an_empty_fabric(tmp_path):
    with pytest.raises(fu.UpdateError, match="machine list failed"):
        fu.fabric_machines(fake_herdr(tmp_path, rc=3))


def test_this_machine_runs_locally_and_the_others_over_their_saved_ssh_target(tmp_path):
    inv = fu.build_inventory(fu.fabric_machines(fake_herdr(tmp_path)))
    hosts = inv["all"]["children"]["herdr_fleet"]["hosts"]
    assert list(hosts) == ["local", "beast", "macbook-pro"]
    assert hosts["local"]["ansible_connection"] == "local" and "ansible_host" not in hosts["local"]
    assert hosts["macbook-pro"] == {"ansible_host": "gw@mbp.lan:2222"}


def test_host_narrows_the_run_and_an_unknown_name_is_refused(tmp_path):
    machines = fu.fabric_machines(fake_herdr(tmp_path))
    inv = fu.build_inventory(machines, ["beast"])
    assert list(inv["all"]["children"]["herdr_fleet"]["hosts"]) == ["beast"]
    with pytest.raises(fu.UpdateError, match="not a fabric machine: nope"):
        fu.build_inventory(machines, ["nope"])


def test_live_mode_skips_os_packages_and_sudo_unless_asked():
    assert fu.play_vars(os_packages=False, become=False) == {
        "fleet_update_live": True, "fleet_update_os_packages": False, "herdr_platform_packages": False,
        "herdr_engineering_become": False, "fleet_update_stop_on_failure": False}
    v = fu.play_vars(os_packages=True, become=True)
    assert v["fleet_update_os_packages"] and v["herdr_platform_packages"] and v["herdr_engineering_become"]


def test_a_real_play_run_is_read_back_per_host_including_an_unreachable_one():
    out = FIXTURE.read_text()
    results, down = fu.parse_results(out), fu.unreachable_hosts(out)
    assert results["local"]["check"] is True and results["local"]["outcome"] == "updated"
    assert down == {"nohost"} and "nohost" not in results
    rows = [fu.host_row(n, results.get(n), n in down) for n in ("local", "nohost")]
    assert [r["status"] for r in rows] == ["planned", "unreachable"]
    assert "would stage new code" in rows[0]["detail"]              # local was busy in that run: live mode went on


@pytest.mark.parametrize("result,status,pending", [
    ({"outcome": "updated", "restart_pending": True, "live_busy": True}, "staged", True),
    ({"outcome": "updated", "restart_pending": False, "live_busy": True}, "updated", False),
    ({"outcome": "updated", "restart_pending": False, "live_busy": False}, "updated", False),
    ({"outcome": "deferred", "reason": "agents running"}, "deferred", False),
    ({"outcome": "failed", "reason": "Install build-gate.ts", "check": True}, "failed", False),
])
def test_each_play_outcome_maps_to_one_status(result, status, pending):
    row = fu.host_row("h", {"host": "h", **result}, False)
    assert row["status"] == status and row["restart_pending"] is pending
    if status == "failed":
        assert row["detail"] == "failed at: Install build-gate.ts"     # a failure in check mode is never "planned"


def test_herdr_drift_is_reported_and_never_acted_on():
    row = fu.host_row("h", {"host": "h", "outcome": "updated",
                            "herdr_drift": "DRIFT: herdr 0.9 is not installed (missing or another version)"}, False)
    assert row["herdr_restart_pending"] and "herdr 0.9 is not installed" in row["detail"]
    text = fu.render({"check": False, "revision": "a" * 40, "hosts": [row]})
    assert "⟳herdr" in text and "never restarted for you" in text and "/pie update" in text


# ---- the guarantee: nothing this command runs can kill a running session -------------------------------------------
_INCLUDE = re.compile(r"include_(?:tasks|role):\s*(?:name:\s*)?([^\n]+)")
_DISRUPTIVE = re.compile(
    r"herdr\b[^\n]*\bserver\s+(?:stop|restart|kill)|pane\.close|\bpane\s+close\b|\bpkill\b|\bkillall\b|"
    r"\bkill\s+-|agent\.stop|\bherdr\s+(?:quit|exit)\b|systemctl[^\n]*\b(?:stop|restart)\b[^\n]*herdr(?!-eng)",
    re.I)
_RESTARTABLE = {"herdr-eng-fabric-agent.service", "herdr-eng-fabric-enroll-sync.service",
                "com.herdr-engineering.fabric-agent"}


def _play_files() -> list[Path]:
    """fleet-update.yml and every task file / role it includes, transitively (Jinja choices expand to all branches)."""
    ans = ROOT / "ansible"
    todo, seen = [ans / "playbooks" / "fleet-update.yml"], []
    while todo:
        f = todo.pop()
        if f in seen or not f.is_file():
            continue
        seen.append(f)
        text = f.read_text()
        for ref in _INCLUDE.findall(text):
            ref = ref.strip().strip("\"'")
            names = re.findall(r"'([a-z_]+)'", ref) if "{{" in ref and "if" in ref else [ref]
            for name in names:
                name = re.sub(r"\{\{\s*playbook_dir\s*\}\}/", "", name)
                cands = [ans / "roles" / name / "tasks" / "main.yml", ans / "playbooks" / name, ans / name,
                         f.parent / name, ans / name.removeprefix("../")]
                todo += [c.resolve() for c in cands if c.is_file()]
    return seen


def test_the_play_includes_what_this_scan_follows():
    names = {p.name for p in _play_files()} | {p.parent.parent.name for p in _play_files()}
    for expected in ("fleet-update.yml", "herdr_fleet_update", "busy-probe.yml", "os-packages.yml", "herdr_macos",
                     "herdr_linux", "fabric-agent.yml", "gh-app-shim.yml", "pi-build-gate.yml", "fabric-systemd.yml"):
        assert expected in names, expected


def test_nothing_in_the_command_or_its_play_stops_herdr_closes_a_pane_or_kills_an_agent():
    # plus the scripts the play runs on each host (fabric-agent.yml, gh-app-shim.yml)
    scripts = [ROOT / "scripts" / n for n in ("fabric-agent.sh", "fabric-agent-macos.sh", "install-gh-app-shim.sh")]
    assert all(p.is_file() for p in scripts)
    files = _play_files() + scripts + [ROOT / "herdr_engineering" / "fabric_update.py"]
    for f in files:
        code = "\n".join(ln for ln in f.read_text().splitlines() if not ln.lstrip().startswith("#"))
        hit = _DISRUPTIVE.search(code)
        assert hit is None, f"{f.relative_to(ROOT)}: {hit.group(0)!r}"


def test_the_only_services_the_play_may_restart_are_fabric_services_never_herdr():
    for f in _play_files():
        text = f.read_text()
        for m in re.finditer(r"name:\s*(\S+)\s*\n\s*state:\s*restarted", text):
            assert m.group(1) in _RESTARTABLE, (f.name, m.group(1))
        for m in re.finditer(r"kickstart[^\n]*?/(com\.[\w.-]+)", text):
            assert m.group(1) in _RESTARTABLE, (f.name, m.group(1))


def test_live_mode_updates_a_busy_host_and_keeps_os_packages_and_the_restart_gated():
    role = (ROOT / "ansible/roles/herdr_fleet_update/tasks/main.yml").read_text()
    live = role[role.index("live mode updates a busy host"):role.index("report the decision")]
    assert "fleet_update_live | bool" in live and "fleet_update_decision.action == 'defer'" in live
    assert "'action': 'update', 'forced': false" in live                # not forced: the restart re-checks busy
    os_task = role[role.index('name: "Fleet update: OS packages"'):][:400]
    assert "fleet_update_os_packages | bool" in os_task and "fleet_update_live_busy" in os_task
    assert "not (fleet_update_decision.forced" in role                   # busy re-check before any agent restart


# ---- the CLI end to end, up to the point where it would touch the fleet --------------------------------------------
def test_cli_refuses_an_unknown_host_without_running_ansible(tmp_path):
    env = {**os.environ, "HERDR_BIN_PATH": fake_herdr(tmp_path), "HERDR_ENGINEERING_REPO": str(ROOT)}
    done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "update", "--host", "nope", "--json"],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 1
    report = json.loads(done.stdout)
    assert report["ok"] is False and "not a fabric machine: nope" in report["error"] and report["hosts"] == []
    text = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "update", "--host", "nope"],
                          capture_output=True, text=True, env=env, timeout=60).stdout
    assert "error: not a fabric machine: nope" in text


def test_cli_help_names_every_flag():
    done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "update", "--help"],
                          capture_output=True, text=True, timeout=60)
    for flag in ("--check", "--os", "--host", "--json", "--wait"):
        assert flag in done.stdout
