"""The macOS fabric-agent loader must fail when launchd did not load the agent.

Why this file exists: `scripts/fabric-agent-macos.sh` ran `launchctl bootout` (killing a running
agent), then `bootstrap`, then swallowed every failure with `|| true`, then only `warn`ed and exited
0 if the agent never came back. The Ansible caller's `launchctl kickstart -k` was best-effort too, so
the 2026-11-05 nightly reported a successful fleet update while leaving the mac's fabric agent
stopped. Nothing noticed until parity failed on the next run.

The contract is in scripts/fabric-agent-load.sh so it can be exercised here, where launchd does not
exist - which is the point: a macOS-only failure path that no test can reach is how this shipped.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LOADER = REPO / "scripts" / "fabric-agent-load.sh"
LABEL = "com.herdr-engineering.fabric-agent"

# `$LOADED` is a sentinel FILE: its existence is "the agent is loaded". `print` answers from it, and
# every call is appended to $CALLS. `BOOTSTRAP_RC` models a launchd that refuses, and `BOOTOUT_RC`
# one whose bootout does not take the label away (which is what makes `bootstrap` answer 5).
# `LINGER=n` is a bootout that returns 0 while the label survives n more `print` calls, and
# `REFUSALS=n` a bootstrap that still answers 5 n times after `print` stopped seeing the label.
STUB = """#!/bin/sh
echo "launchctl $*" >> "$CALLS"
refuse() { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }
case "$1" in
  print)
    if [ -f "$LOADED.linger" ]; then
      n=$(cat "$LOADED.linger")
      if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$LOADED.linger"; exit 0; fi
      rm -f "$LOADED" "$LOADED.linger"
    fi
    [ -f "$LOADED" ] && exit 0 || exit 1 ;;
  bootout|remove)
    [ "${BOOTOUT_RC:-0}" = "0" ] || exit "$BOOTOUT_RC"
    if [ "${LINGER:-0}" -gt 0 ] && [ -f "$LOADED" ]; then echo "$LINGER" > "$LOADED.linger"
    else rm -f "$LOADED"; fi
    exit 0 ;;
  bootstrap|load)
    [ "${BOOTSTRAP_RC:-0}" = "0" ] || refuse
    [ -f "$LOADED" ] && refuse
    n=$(cat "$LOADED.refused" 2>/dev/null || echo 0)
    if [ "$n" -lt "${REFUSALS:-0}" ]; then echo $((n + 1)) > "$LOADED.refused"; refuse; fi
    echo 1 > "$LOADED"; exit 0 ;;
  kickstart)
    # By now launchd has finished a removal that was still pending.
    [ -f "$LOADED.linger" ] && rm -f "$LOADED" "$LOADED.linger"
    exit 0 ;;
  *) exit 0 ;;
esac
"""


def env(tmp_path: Path, *, loaded: str = "0", bootstrap_rc: str = "0", bootout_rc: str = "0"):
    stub = tmp_path / "launchctl"
    stub.write_text(STUB)
    stub.chmod(0o755)
    state = tmp_path / "loaded"
    if loaded == "1":
        state.write_text("1")
    else:
        state.unlink(missing_ok=True)
    plist = tmp_path / "agent.plist"
    plist.write_text("<plist/>")
    environment = {
        "PATH": "/usr/bin:/bin",
        "HERDR_LAUNCHCTL": str(stub),
        "LOADED": str(state),
        "CALLS": str(tmp_path / "calls.log"),
        "BOOTSTRAP_RC": bootstrap_rc,
        "BOOTOUT_RC": bootout_rc,
        "HOME": str(tmp_path),
        # launchd needs a moment to report a fresh load; the stub answers instantly.
        "HERDR_FABRIC_AGENT_SETTLE": "0",
        # Only the stuck-bootout case ever reaches this ceiling; keep it short.
        "HERDR_FABRIC_AGENT_BOOTOUT_WAIT": "2",
    }
    return environment, plist, tmp_path / "calls.log"


def run(environment, plist):
    return subprocess.run(["bash", str(LOADER), LABEL, str(plist)],
                          capture_output=True, text=True, env=environment, timeout=60)


def test_install_fails_when_launchd_did_not_load_the_agent(tmp_path):
    """The bug: bootstrap fails, the script warns, exits 0, and the fleet's agent stays stopped."""
    environment, plist, calls = env(tmp_path, loaded="0", bootstrap_rc="1")
    result = run(environment, plist)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert LABEL in result.stderr and "NOT loaded" in result.stderr
    assert "fabric agent installed" not in result.stdout


def test_install_succeeds_when_the_agent_ends_up_loaded(tmp_path):
    environment, plist, _ = env(tmp_path, loaded="0", bootstrap_rc="0")
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert f"LaunchAgent running: {LABEL}" in result.stdout


def test_a_bootstrap_refusal_that_leaves_the_label_loaded_is_not_a_failure(tmp_path):
    """launchd answers "5: Input/output error" when the label is already loaded.

    Deciding the outcome from bootstrap's exit status would call a healthy agent a failed install -
    the opposite mistake, and the reason the loader asks `print` instead. Modelled here as a bootout
    that does not take the label away, so bootstrap refuses while the agent is in fact loaded.
    """
    environment, plist, _ = env(tmp_path, loaded="1", bootstrap_rc="1", bootout_rc="1")
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_a_fleet_update_leaves_a_loaded_agent_alone(tmp_path):
    """HERDR_FABRIC_AGENT_NO_RESTART=1: the caller restarts it once, after all updates succeeded."""
    environment, plist, calls = env(tmp_path, loaded="1")
    environment["HERDR_FABRIC_AGENT_NO_RESTART"] = "1"
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr)
    recorded = calls.read_text()
    assert "bootout" not in recorded, recorded


def test_a_fleet_update_still_fails_when_no_agent_could_be_loaded(tmp_path):
    """The defer-restart flag defers a *restart*; it must not turn "no agent" into success."""
    environment, plist, _ = env(tmp_path, loaded="0", bootstrap_rc="1")
    environment["HERDR_FABRIC_AGENT_NO_RESTART"] = "1"
    result = run(environment, plist)
    assert result.returncode == 1, (result.stdout, result.stderr)


def test_a_fleet_update_loads_an_agent_that_is_not_loaded(tmp_path):
    """"Leave a loaded agent alone" means load one that is absent - a host whose agent went missing
    is repaired by the next fleet update rather than staying broken."""
    environment, plist, calls = env(tmp_path, loaded="0")
    environment["HERDR_FABRIC_AGENT_NO_RESTART"] = "1"
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "bootstrap" in calls.read_text()


def test_a_missing_plist_fails_rather_than_reporting_success(tmp_path):
    environment, plist, _ = env(tmp_path)
    plist.unlink()
    result = run(environment, plist)
    assert result.returncode == 1
    assert "no launchagent plist" in result.stderr.lower()


def test_a_reload_waits_for_a_bootout_that_returns_before_the_label_is_gone(tmp_path):
    """`bootout` answers 0 while launchd is still tearing the job down; `bootstrap` then answers 5.

    Bootstrapping straight away left nothing loaded once launchd finished the removal.
    """
    environment, plist, calls = env(tmp_path, loaded="1")
    environment["LINGER"] = "3"
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr, calls.read_text())
    assert (tmp_path / "loaded").exists()


def test_a_bootstrap_refused_just_after_the_label_is_gone_is_retried(tmp_path):
    environment, plist, calls = env(tmp_path, loaded="1")
    environment["REFUSALS"] = "3"
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr, calls.read_text())
    assert (tmp_path / "loaded").exists()


def test_an_absent_label_is_not_waited_for(tmp_path):
    environment, plist, calls = env(tmp_path, loaded="0")
    result = run(environment, plist)
    assert result.returncode == 0, (result.stdout, result.stderr)
    verbs = [line.split()[1] for line in calls.read_text().splitlines()]
    assert verbs[: verbs.index("bootstrap")] == ["bootout", "print"], verbs


def test_an_unusable_wait_value_fails_before_the_agent_is_stopped(tmp_path):
    environment, plist, calls = env(tmp_path, loaded="1")
    environment["HERDR_FABRIC_AGENT_BOOTOUT_WAIT"] = "2.5"
    result = run(environment, plist)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "HERDR_FABRIC_AGENT_BOOTOUT_WAIT" in result.stderr
    assert (tmp_path / "loaded").exists()
    assert not calls.exists() or "bootout" not in calls.read_text()


def test_a_failed_load_reports_what_launchd_said(tmp_path):
    environment, plist, _ = env(tmp_path, loaded="0", bootstrap_rc="1")
    result = run(environment, plist)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "Bootstrap failed: 5: Input/output error" in result.stderr


def _has_gui_domain() -> bool:
    if sys.platform != "darwin":
        return False
    probe = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}"],
                           capture_output=True, timeout=30)
    return probe.returncode == 0


def _service(target: str) -> tuple[bool, int | None]:
    result = subprocess.run(["launchctl", "print", target],
                            capture_output=True, text=True, timeout=30)
    match = re.search(r"^\s*pid = (\d+)$", result.stdout, re.MULTILINE)
    return result.returncode == 0, int(match.group(1)) if match else None


def _wait_for(condition, what: str, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.1)


@pytest.mark.skipif(not _has_gui_domain(), reason="needs macOS launchd with a gui domain")
def test_real_launchd_reloads_a_running_agent_that_is_slow_to_exit(tmp_path):
    label = f"com.herdr-engineering.test-reload-{uuid.uuid4().hex[:12]}"
    target = f"gui/{os.getuid()}/{label}"
    ready = tmp_path / "ready"
    plist = tmp_path / f"{label}.plist"
    plist.write_bytes(plistlib.dumps({
        "Label": label,
        "ProgramArguments": [
            "/bin/bash", "-c",
            'trap "sleep 2; exit 0" TERM; : > "$0"; while :; do sleep 0.1; done', str(ready),
        ],
        "KeepAlive": True,
        "RunAtLoad": True,
        "ExitTimeOut": 5,
    }))
    # `enable` writes a permanent entry into launchd's override database, one per throwaway label.
    # Everything else goes to the real launchctl.
    shim = tmp_path / "launchctl"
    shim.write_text('#!/bin/sh\n[ "$1" = enable ] && exit 0\nexec /bin/launchctl "$@"\n')
    shim.chmod(0o755)
    try:
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)],
                       check=True, capture_output=True, timeout=30)
        _wait_for(lambda: ready.exists() and _service(target)[1] is not None, "the job to start")
        old_pid = _service(target)[1]

        result = subprocess.run(
            ["/bin/bash", str(LOADER), label, str(plist)], capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "HERDR_LAUNCHCTL": str(shim)},
            timeout=60)

        assert result.returncode == 0, (result.stdout, result.stderr)
        _wait_for(lambda: _service(target)[1] not in (None, old_pid), "a new pid")
    finally:
        subprocess.run(["launchctl", "bootout", target], capture_output=True, timeout=30)
        _wait_for(lambda: not _service(target)[0], "the throwaway job to be removed")


def test_the_installer_uses_the_loader_rather_than_its_own_copy():
    """The installer once carried its own inline copy, so the tested path was not the shipped one."""
    installer = (REPO / "scripts" / "fabric-agent-macos.sh").read_text()
    assert "fabric-agent-load.sh" in installer
    # The installer must not re-implement the load/verify it is now supposed to delegate.
    assert "bootstrap" not in installer, "the load contract belongs to fabric-agent-load.sh"
    assert "kickstart" not in installer, "the restart contract belongs to fabric-agent-load.sh"
