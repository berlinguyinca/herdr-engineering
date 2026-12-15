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
    {"id": "h", "label": "v6", "target": "fe80::1", "enabled": True},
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
    assert hosts["macbook-pro"] == {"ansible_host": "mbp.lan", "ansible_user": "gw", "ansible_port": 2222}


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
    ({"outcome": "updated", "restart_pending": True, "live_busy": False, "reason": "agent restart deferred"}, "staged",
     True),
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
                "herdr-eng-ai-sync-feed.service", "com.herdr-engineering.fabric-agent"}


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


def _tasks(node):
    """Every task dict in a parsed task file, inside block/rescue/always too."""
    if isinstance(node, list):
        for item in node:
            yield from _tasks(item)
    elif isinstance(node, dict):
        yield node
        for key in ("block", "rescue", "always"):
            yield from _tasks(node.get(key))


def test_the_only_services_the_play_may_restart_are_fabric_services_never_herdr():
    """Any systemd/service module whose state can be 'restarted' (literal or templated, in any key order), and any
    launchctl kickstart, may only name a fabric service."""
    import yaml
    checked = 0
    for f in _play_files():
        if f.suffix != ".yml":
            continue
        for task in _tasks(yaml.safe_load(f.read_text())):
            for mod in ("ansible.builtin.systemd", "ansible.builtin.systemd_service", "ansible.builtin.service",
                        "systemd", "service"):
                args = task.get(mod)
                if isinstance(args, dict) and "restarted" in str(args.get("state", "")):
                    checked += 1
                    assert args.get("name") in _RESTARTABLE, (f.name, args.get("name"))
            argv = ((task.get("ansible.builtin.command") or {}).get("argv") if isinstance(
                task.get("ansible.builtin.command"), dict) else None) or []
            if "kickstart" in argv:
                checked += 1
                assert any(str(a).endswith(tuple(_RESTARTABLE)) for a in argv), (f.name, argv)
    assert checked >= 4          # the agent (systemd + launchd), enroll-sync and the ai-sync reporter are all seen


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


def test_lingering_is_read_without_sudo_and_sudo_is_used_only_to_turn_it_on():
    import yaml
    block = next(t for t in yaml.safe_load((ROOT / "ansible/tasks/fabric-systemd.yml").read_text())
                 if isinstance(t, dict) and "block" in t)["block"]
    probe = next(t for t in block if t.get("name", "").startswith("Is lingering already on"))
    enable = next(t for t in block if t.get("name", "").startswith("Enable lingering"))
    assert probe["become"] is False and probe["check_mode"] is False
    assert enable["become"] is True and "(linger_state.stdout | default('no') | trim) != 'yes'" in enable["when"]


def test_check_mode_runs_the_play_with_check_from_anywhere_and_never_touches_the_controller(tmp_path, monkeypatch):
    """fleet_update(check=True, playbook=..., extra_vars=...) end to end against a real clone of this repo, with a real
    recording ``ansible-playbook`` on PATH (the real one would reach the fleet)."""
    from herdr_engineering import fleet
    clone = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "--no-local", str(ROOT), str(clone)], check=True, timeout=300)
    head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    bindir, record = tmp_path / "bin", tmp_path / "ansible.json"
    bindir.mkdir()
    stub = bindir / "ansible-playbook"
    stub.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                    f"json.dump({{'argv': sys.argv[1:], 'roles': os.environ.get('ANSIBLE_ROLES_PATH')}}, open({str(record)!r}, 'w'))\n"
                    "print('    \"msg\": \"HERDR_FLEET_UPDATE_RESULT {\\\\\"host\\\\\": \\\\\"local\\\\\", \\\\\"outcome\\\\\": \\\\\"updated\\\\\", "
                    "\\\\\"reason\\\\\": \\\\\"a \\\\\\\\\\\\\\\\ b\\\\\", \\\\\"check\\\\\": true}\"')\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(clone))
    monkeypatch.chdir(tmp_path)                       # not inside any checkout: roles must still resolve
    inv = tmp_path / "inv.json"
    inv.write_text(json.dumps(fu.build_inventory([])))
    report = fleet.fleet_update(inventory=inv, playbook="fleet-update.yml", check=True,
                                extra_vars=fu.play_vars(os_packages=False, become=False))
    got = json.loads(record.read_text())
    assert got["argv"][-1] == "--check" and got["argv"][:2] == ["-i", str(inv)]
    assert got["argv"][2].endswith("ansible/playbooks/fleet-update.yml")
    extra = json.loads(got["argv"][got["argv"].index("-e") + 1])
    assert extra["fleet_update_live"] is True and extra["herdr_engineering_revision"] == head
    assert got["roles"] == str(clone / "ansible" / "roles")
    for step in ("controller_pull", "controller_reinstall", "controller_fetch", "controller_build_hygiene"):
        assert step not in report["steps"], step          # check mode never touches the controller
    assert subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip() == head
    results = fu.parse_results(report["ansible_stdout"])
    assert results["local"]["reason"] == "a \\ b" and results["local"]["check"] is True   # a backslash survives


def test_a_saved_target_with_user_and_port_becomes_separate_ansible_vars():
    assert fu.ssh_vars("beast") == {"ansible_host": "beast"}
    assert fu.ssh_vars("gw@mbp.lan") == {"ansible_host": "mbp.lan", "ansible_user": "gw"}
    assert fu.ssh_vars("gw@mbp.lan:2222") == {"ansible_host": "mbp.lan", "ansible_user": "gw", "ansible_port": 2222}


def test_a_nonfatal_controller_step_is_a_warning_not_a_failed_update():
    assert "controller_build_hygiene" in fu.NONFATAL_STEPS and "controller_build_hygiene" not in fu.FATAL_STEPS
    text = fu.render({"check": False, "revision": None, "warnings": ["controller_build_hygiene"],
                      "hosts": [fu.host_row("h", {"host": "h", "outcome": "updated"}, False)]})
    assert "warning (non-fatal" in text and "error:" not in text


def test_the_detail_says_whether_agents_run_or_the_busy_state_could_not_be_read():
    base = {"host": "h", "outcome": "updated", "restart_pending": True, "live_busy": True}
    assert fu.host_row("h", {**base, "busy": "yes"}, False)["detail"].startswith("agents running:")
    assert fu.host_row("h", {**base, "busy": "unknown"}, False)["detail"].startswith("busy state unknown")
    assert fu.host_row("h", {**base, "busy": "yes", "busy_source": "herdr"}, False)["detail"].startswith(
        "agents running (herdr):")


def test_a_play_that_reports_no_host_says_why_instead_of_an_empty_table(tmp_path, monkeypatch):
    clone = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "--no-local", str(ROOT), str(clone)], check=True, timeout=300)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ansible-playbook").write_text("#!/bin/sh\necho 'ERROR! the playbook could not be parsed' >&2\nexit 4\n")
    (bindir / "ansible-playbook").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(clone))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    report = fu.run_update(check=True, herdr=fake_herdr(tmp_path, machines=[]))
    assert report["ok"] is False and report["hosts"] == []
    assert "ansible-playbook exited 4 without a host result" in report["error"]
    assert "could not be parsed" in report["error"]
    assert "error: ansible-playbook exited 4" in fu.render(report)
    assert not list((tmp_path / "state" / "herdr-engineering").glob("fabric-inventory-*"))   # temp inventory removed


def test_busy_falls_back_to_herdrs_own_working_count_and_only_a_number_leaves_the_host():
    import yaml
    tasks = yaml.safe_load((ROOT / "ansible/roles/herdr_fleet_update/tasks/busy-probe.yml").read_text())
    count = next(t for t in tasks if t["name"].startswith("Fleet update: count this host's working herdr agents"))
    assert count["become"] is False and count["check_mode"] is False and count["failed_when"] is False
    assert "delegate_to" not in count                                     # runs on the host whose panes it counts
    assert "fleet_update_live" in count["when"]                            # on in live mode, opt-in for the nightly
    shell = count["ansible.builtin.shell"]
    assert 'agent_status") == "working"' in shell and "print(sum(" in shell and 'print("unknown")' in shell
    add = next(t for t in tasks if t["name"].startswith("Fleet update: add herdr's count"))["ansible.builtin.set_fact"]
    # the YAML only passes the count on; the decision (herdr adds busy, never removes it) is in the tested helper
    assert "'herdr_working'" in add["fleet_update_busy_input"] and "agents_running" not in add["fleet_update_busy_input"]


def test_the_herdr_count_script_counts_working_agents_on_real_herdr_output(tmp_path):
    """The exact script from busy-probe.yml, run on herdr-shaped output (and on garbage, and on nothing)."""
    import yaml
    tasks = yaml.safe_load((ROOT / "ansible/roles/herdr_fleet_update/tasks/busy-probe.yml").read_text())
    shell = next(t for t in tasks if t["name"].startswith("Fleet update: count this host's working"))[
        "ansible.builtin.shell"]
    script = shell.split("python3 -c '", 1)[1].rsplit("'", 1)[0]
    panes = {"id": "cli:pane:list", "result": {"panes": [
        {"pane_id": "w1:p1", "agent": "claude", "agent_status": "working"},
        {"pane_id": "w1:p2", "agent": "pi", "agent_status": "idle"},
        {"pane_id": "w2:p1", "agent": None, "agent_status": "unknown"},
        {"pane_id": "w2:p2", "agent": "codex", "agent_status": "working"}]}}
    def run(data: str) -> str:
        return subprocess.run([sys.executable, "-c", script], input=data, capture_output=True, text=True,
                              timeout=30).stdout.strip()
    assert run(json.dumps(panes)) == "2"
    assert run("not json") == "unknown" and run("") == "unknown"


def test_the_fleet_checkout_drives_the_fabric_not_a_dev_checkout_around_the_working_directory(tmp_path, monkeypatch):
    home, dev = tmp_path / "home", tmp_path / "dev"
    fleet_co = home / ".local/share/herdr-engineering/fleet-checkout"
    for root in (fleet_co, dev):
        (root / "ansible/playbooks").mkdir(parents=True)
        (root / "ansible/playbooks/fleet-update.yml").write_text("---\n")
        (root / "ansible/playbooks/fleet-status.yml").write_text("---\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HERDR_ENGINEERING_REPO", raising=False)
    monkeypatch.chdir(dev)                                     # started inside a dev checkout (pi, a popup)
    assert fu._controller_root() == fleet_co
    monkeypatch.setenv("HERDR_ENGINEERING_REPO", str(dev))     # an explicit choice still wins
    assert fu._controller_root() == dev
    monkeypatch.delenv("HERDR_ENGINEERING_REPO")
    import shutil
    shutil.rmtree(fleet_co)                                    # no fleet checkout: the one around cwd
    assert fu._controller_root() == dev


def test_platform_package_installs_skip_a_busy_host_even_with_os():
    for role in ("herdr_macos", "herdr_linux"):
        text = (ROOT / "ansible/roles" / role / "tasks/main.yml").read_text()
        gated = text.count("herdr_platform_packages | default(true) | bool")
        assert gated >= 2 and text.count("not (fleet_update_live_busy | default(false) | bool)") == gated, role


@pytest.mark.parametrize("state,want", [
    (None, ""),
    ({"collected": False}, ""),
    ({"collected": True, "installed": False}, "not installed"),
    ({"collected": True, "installed": True, "behind": 0, "ahead": 0, "drifted": 0, "verify_ok": True}, "in sync"),
    ({"collected": True, "installed": True, "publisher": True, "behind": 0, "verify_ok": True}, "publisher, in sync"),
    ({"collected": True, "installed": True, "behind": 3, "drifted": 2, "verify_ok": False, "verify_errors": 1},
     "3 behind, 2 drifted, 1 load errors"),
    ({"collected": True, "installed": True, "behind": True, "error": True}, "status error"),   # a bool is not a count
])
def test_the_ai_sync_column_summarises_the_status_reporters_counts(state, want):
    assert fu.ai_sync_summary(state) == want
    row = fu.host_row("h", {"host": "h", "outcome": "updated", "ai_sync": state}, False)
    assert row["ai_sync"] == want and (f"ai-sync: {want}" in row["detail"] if want else "ai-sync" not in row["detail"])


def test_live_mode_reuses_the_fleet_sync_task_files_but_never_ai_sync_enforcement():
    role = (ROOT / "ansible/roles/herdr_fleet_update/tasks/main.yml").read_text()
    for task in ("summary-skill.yml", "agent-rules.yml", "ai-sync-feed.yml", "handoff-reap.yml", "pi-session-hook.yml"):
        assert f"tasks/{task}" in role, task
    assert "ai-sync-enforce.yml" not in role          # needs the private inventory's publisher flag
    assert "from herdr_engineering.ai_sync_feed import collect_status" in role   # the reporter's own collector


def test_the_callers_own_pane_is_not_counted_as_a_working_agent(tmp_path, monkeypatch):
    import yaml
    monkeypatch.setenv("HERDR_PANE_ID", "wA:p1")
    assert fu.build_inventory([])["all"]["children"]["herdr_fleet"]["hosts"]["local"]["fleet_update_self_pane"] == "wA:p1"
    monkeypatch.setenv("HERDR_PANE_ID", "-x; rm")
    assert "fleet_update_self_pane" not in fu.build_inventory([])["all"]["children"]["herdr_fleet"]["hosts"]["local"]
    tasks = yaml.safe_load((ROOT / "ansible/roles/herdr_fleet_update/tasks/busy-probe.yml").read_text())
    count = next(t for t in tasks if t["name"].startswith("Fleet update: count this host's working"))
    script = count["ansible.builtin.shell"].split("python3 -c '", 1)[1].rsplit("'", 1)[0]
    panes = json.dumps({"result": {"panes": [{"pane_id": "wA:p1", "agent_status": "working"},
                                             {"pane_id": "w2:p1", "agent_status": "working"}]}})
    def run(me: str) -> str:
        return subprocess.run([sys.executable, "-c", script], input=panes, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "HERDR_SELF_PANE": me}).stdout.strip()
    assert run("") == "2" and run("wA:p1") == "1"


# ---- policy rollout (ai-sync enforcement after the play) ----------------------------------------------------------

def test_policy_rollout_skips_the_publisher(monkeypatch):
    """The publisher host is never enforced (its own files are the source of truth)."""
    monkeypatch.setattr("herdr_engineering.ai_sync_feed.resolve_binary", lambda *a, **kw: "/usr/bin/ai-sync")
    monkeypatch.setattr("herdr_engineering.ai_sync_enforce.enforce", lambda *a, **kw: {"ok": True, "envs": {}})
    # Mock subprocess.run for the remote bender host
    remote_calls = []
    def mock_run(cmd, **kwargs):
        remote_calls.append(cmd)
        class FakeProc:
            returncode = 0
            stdout = json.dumps({"ok": True, "envs": {"claude": {"pull_ok": True, "verify_ok": True}}})
            stderr = ""
        return FakeProc()
    monkeypatch.setattr(fu.subprocess, "run", mock_run)
    results = {
        "beast": {"outcome": "updated", "ai_sync": {"collected": True, "installed": True, "publisher": True}},
        "bender": {"outcome": "updated", "ai_sync": {"collected": True, "installed": True, "publisher": False}},
    }
    inventory = {"all": {"children": {"herdr_fleet": {"hosts": {
        "beast": {"ai_sync_enforce": True},  # publisher: opted in but skipped
        "bender": {"ansible_host": "bender", "ai_sync_enforce": True},  # opted in
    }}}}}
    out = fu._policy_rollout(["beast", "bender"], results, inventory)
    assert out["beast"] == {"ok": True, "skipped": "publisher"}
    # bender was enforced via SSH (publisher check skipped it)
    assert "bender" in out and out["bender"]["ok"] is True
    assert len(remote_calls) == 1  # only bender was called remotely


def test_policy_rollout_skips_uninstalled_and_failed_hosts(monkeypatch):
    """Hosts without ai-sync installed, or that failed in the play, are skipped."""
    monkeypatch.setattr("herdr_engineering.ai_sync_feed.resolve_binary", lambda *a, **kw: "/usr/bin/ai-sync")
    results = {
        "futurama": {"outcome": "updated", "ai_sync": {"collected": True, "installed": False}},
        "dead": {"outcome": "failed", "reason": "os packages failed"},
        "offline": None,   # unreachable
    }
    inventory = {"all": {"children": {"herdr_fleet": {"hosts": {
        "futurama": {"ai_sync_enforce": True},  # opted in but ai-sync not installed
        "dead": {"ai_sync_enforce": True},
        "offline": {"ai_sync_enforce": True},
    }}}}}
    out = fu._policy_rollout(["futurama", "dead", "offline"], results, inventory)
    assert out["futurama"] == {"ok": True, "skipped": "ai-sync not installed"}
    assert "dead" not in out    # failed hosts are skipped entirely
    assert "offline" not in out  # unreachable hosts are skipped entirely


def test_policy_rollout_remote_uses_ssh(monkeypatch):
    """Remote hosts get enforcement via SSH with the reconstructed target and port as a separate flag.

    The Python script is shell-quoted (shlex.quote) so the remote shell cannot mangle it."""
    import shlex
    calls = []
    def mock_run(cmd, **kwargs):
        calls.append(cmd)
        class FakeProc:
            returncode = 0
            stdout = json.dumps({"ok": True, "envs": {"claude": {"pull_ok": True, "verify_ok": True}}})
            stderr = ""
        return FakeProc()
    monkeypatch.setattr(fu.subprocess, "run", mock_run)
    results = {
        "macbook-pro": {"outcome": "updated", "ai_sync": {"collected": True, "installed": True, "publisher": False}},
    }
    inventory = {"all": {"children": {"herdr_fleet": {"hosts": {
        "macbook-pro": {"ansible_host": "mbp.lan", "ansible_user": "gw", "ansible_port": 2222, "ai_sync_enforce": True}}}}}}
    out = fu._policy_rollout(["macbook-pro"], results, inventory)
    assert out["macbook-pro"]["ok"] is True
    assert len(calls) == 1
    cmd = calls[0]
    # Verify SSH flags: BatchMode, ConnectTimeout, port as -p flag, target as user@host
    assert "-o" in cmd and "BatchMode=yes" in cmd
    assert "-p" in cmd and "2222" in cmd
    assert "gw@mbp.lan" in cmd
    # No colon in the SSH target (port is a separate flag)
    target_idx = cmd.index("--")
    assert ":" not in cmd[target_idx + 1]
    # The remote command is a single shell-quoted string using "$HOME"/.venvs/herdr-engineering/bin/python
    remote_cmd = cmd[-1]
    assert '"$HOME"/.venvs/herdr-engineering/bin/python' in remote_cmd
    # The script is shlex.quoted: shlex.split should recover it as one argument
    parts = shlex.split(remote_cmd)
    assert len(parts) == 3  # python, -c, <script>
    assert parts[0].endswith("/python")
    assert "import json" in parts[2]  # the script is intact, not mangled by the shell


def test_policy_rollout_local_enforcement(monkeypatch, tmp_path):
    """The local host runs enforcement directly, not via SSH, and holds an exclusive lock."""
    import fcntl
    enforced = []
    monkeypatch.setattr("herdr_engineering.ai_sync_feed.resolve_binary", lambda *a, **kw: "/usr/bin/ai-sync")
    def mock_enforce(envs, *, binary, home):
        enforced.append((envs, binary, home))
        # Verify the lock is actually held exclusively by trying to acquire it from another fd
        lock_file = home / ".cache/herdr-engineering/ai-sync-enforce.lock"
        assert lock_file.exists(), "lock file should have been created"
        with lock_file.open("w") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # If we get here, the lock was NOT held — that's a bug
                raise AssertionError("lock should have been held during enforcement")
            except OSError:
                pass  # Expected: lock is held
        return {"ok": True, "envs": {"claude": {"pull_ok": True, "verify_ok": True}}}
    monkeypatch.setattr("herdr_engineering.ai_sync_enforce.enforce", mock_enforce)
    # Patch Path.home() to a tmp dir so the lock file and publisher marker work
    import pathlib
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    results = {
        "local": {"outcome": "updated", "ai_sync": {"collected": True, "installed": True, "publisher": False}},
    }
    inventory = {"all": {"children": {"herdr_fleet": {"hosts": {
        "local": {"ansible_connection": "local", "ai_sync_enforce": True}}}}}}
    out = fu._policy_rollout(["local"], results, inventory)
    assert out["local"]["ok"] is True
    assert len(enforced) == 1
    assert enforced[0][0] == ["claude"]  # default envs


def test_policy_summary_phrases():
    assert fu._policy_summary({}) == ""
    assert fu._policy_summary({"ok": True, "skipped": "publisher"}) == "policy: publisher"
    assert fu._policy_summary({"ok": True, "envs": {}}) == "policy: enforced"
    assert "failed" in fu._policy_summary({"ok": False, "envs": {"claude": {"pull_ok": False, "verify_ok": True}}})
    assert "error" in fu._policy_summary({"ok": False, "error": "something went wrong"})


def test_render_shows_policy_results():
    report = {
        "check": False, "revision": "abc123def456", "error": None, "warnings": [],
        "hosts": [fu.host_row(host, {"outcome": "updated"}, False) for host in ("beast", "bender")],
        "policy": {
            "beast": {"ok": True, "skipped": "publisher"},
            "bender": {"ok": True, "envs": {"claude": {"pull_ok": True, "verify_ok": True}}},
        },
    }
    text = fu.render(report)
    assert any("bender" in line and "policy: enforced" in line for line in text.splitlines())
    assert any("beast" in line and "policy: publisher" in line for line in text.splitlines())


def test_check_mode_never_runs_policy_rollout(monkeypatch, tmp_path):
    """In check mode, policy rollout is never attempted."""
    called = []
    monkeypatch.setattr(fu, "_policy_rollout", lambda *a, **kw: called.append(1) or {})
    monkeypatch.setattr(fu, "_controller_root", lambda: ROOT)
    monkeypatch.setattr(fu, "fabric_machines", lambda h: [])
    # Build a valid result line with check mode outcome (escaped JSON inside the debug task msg)
    import json as _json
    payload = _json.dumps({"host": "local", "outcome": "updated", "check": True, "busy": "yes",
                           "reason": "check mode", "restart_pending": False})
    # The ansible debug task prints: "msg": "HERDR_FLEET_UPDATE_RESULT <escaped-json>"
    escaped = payload.replace('"', '\\"')
    result_line = f'    "msg": "HERDR_FLEET_UPDATE_RESULT {escaped}"'
    # Mock fleet_update to return a minimal successful result with per-host output
    def mock_fleet_update(**kwargs):
        return {"ok": True, "revision": "abc", "steps": {"fleet_sync": {"ok": True, "rc": 0}},
                "ansible_stdout": f'{result_line}\nlocal : ok=1 changed=0\n'}
    monkeypatch.setattr("herdr_engineering.fleet.fleet_update", mock_fleet_update)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    report = fu.run_update(check=True, enforce_ai_sync=["local"])
    assert report["ok"] is True
    assert len(called) == 0  # policy rollout was never called in check mode


def test_policy_opt_in_is_pinned_to_selected_hosts():
    machines = [{"name": "beast", "target": "beast"}, {"name": "bender", "target": "bender"}]
    inventory = fu.build_inventory(machines, ["beast", "bender"], enforce_ai_sync=["bender"])
    hosts = inventory["all"]["children"]["herdr_fleet"]["hosts"]
    assert hosts["bender"]["ai_sync_enforce"] is True
    assert "ai_sync_enforce" not in hosts["beast"]
    with pytest.raises(fu.UpdateError, match="not selected"):
        fu.build_inventory(machines, ["beast"], enforce_ai_sync=["bender"])


def test_policy_environments_come_from_nested_fleet_config(tmp_path):
    config = tmp_path / "fleet.yaml"
    config.write_text(
        "version: 1\n"
        "sections:\n"
        "  control_plane:\n"
        "    roles: []\n"
        "    values:\n"
        "      ai_sync:\n"
        "        repo_url: https://git.example.org/fleet/policy\n"
        "        envs: [codex, pi]\n"
        "hosts: {}\n"
    )
    config.chmod(0o600)
    assert fu._policy_environments(config) == ["codex", "pi"]
    config.write_text(config.read_text().replace("[codex, pi]", "[{bad: value}]"))
    with pytest.raises(fu.UpdateError, match="ai_sync.envs"):
        fu._policy_environments(config)


def test_remote_policy_script_executes_and_skips_a_publisher(tmp_path):
    from herdr_engineering.ai_sync_enforce import PUBLISHER_MARKER_REL

    python = tmp_path / ".venvs/herdr-engineering/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    marker = tmp_path / PUBLISHER_MARKER_REL
    marker.parent.mkdir(parents=True)
    marker.touch()

    result = fu._enforce_remote(
        ["env", f"HOME={tmp_path}", f"PYTHONPATH={ROOT}", "sh", "-c"],
        ["codex", "pi"],
    )
    assert result == {"ok": True, "skipped": "publisher"}


@pytest.mark.parametrize("stdout, returncode", [
    ('{"ok": true, "skipped": "publisher"}', 1),
    ('{"ok": "true"}', 0),
    ('{"ok": true, "envs": {}}', 0),
    ('{"ok": true, "envs": {"codex": {"pull_ok": true, "verify_ok": false}}}', 0),
    ('[]', 0),
    ('{"ok": false, "envs": {"codex": null}}', 0),
])
def test_remote_enforcement_rejects_invalid_process_results(stdout, returncode):
    import shlex

    shell = f"printf '%s' {shlex.quote(stdout)}; exit {returncode}"
    result = fu._enforce_remote(["sh", "-c", shell], ["codex"])
    assert result["ok"] is False
    assert result["error"]



def test_remote_enforcement_rejects_non_utf8_output():
    result = fu._enforce_remote(["sh", "-c", r"printf '\377'"], ["codex"])
    assert result["ok"] is False
    assert result["error"]


def test_policy_rejects_a_dangling_fleet_config_symlink(tmp_path):
    config = tmp_path / "fleet.yaml"
    config.symlink_to(tmp_path / "missing.yaml")
    with pytest.raises(fu.UpdateError, match="cannot load ai-sync environments"):
        fu._policy_environments(config)


@pytest.mark.parametrize("outcome", ["deferred", "unrecognized", None])
def test_policy_ignores_hosts_without_a_successful_update(outcome):
    inventory = fu.build_inventory([], ["local"])
    assert fu._policy_rollout(["local"], {"local": {"outcome": outcome}}, inventory) == {}


def test_policy_rejects_a_fleet_config_path_with_a_non_directory_parent(tmp_path):
    parent = tmp_path / "not-a-directory"
    parent.touch()
    with pytest.raises(fu.UpdateError, match="cannot load ai-sync environments"):
        fu._policy_environments(parent / "fleet.yaml")


def test_render_keeps_each_policy_skip_reason_with_its_host():
    report = {
        "hosts": [fu.host_row(host, {"outcome": "updated"}, False) for host in ("beast", "bender")],
        "policy": {
            "beast": {"ok": True, "skipped": "publisher"},
            "bender": {"ok": True, "skipped": "ai-sync not installed"},
        },
    }
    lines = fu.render(report).splitlines()
    assert any("beast" in line and "policy: publisher" in line for line in lines)
    assert any("bender" in line and "policy: ai-sync not installed" in line for line in lines)


def test_publisher_marker_checks_fail_closed(tmp_path):
    from herdr_engineering.ai_sync_enforce import PUBLISHER_MARKER_REL, publisher_marker_present

    marker = tmp_path / PUBLISHER_MARKER_REL
    assert not publisher_marker_present(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.symlink_to(marker.parent / "missing")
    assert publisher_marker_present(tmp_path)

    invalid_home = tmp_path / "regular-file"
    invalid_home.touch()
    with pytest.raises(NotADirectoryError):
        publisher_marker_present(invalid_home)
