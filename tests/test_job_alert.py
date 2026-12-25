"""The scheduled jobs' failure wrapper (``scripts/herdr-job-run``) and the installers that use it.

Everything runs for real under a temp HOME: real ``sh``, real installers (``--no-load``, a temp LaunchAgents
directory; a ``uname`` shim picks the platform branch). Notifications are turned off (``HERDR_JOB_NOTIFY=0``) or
sent to a script in the temp dir (``HERDR_JOB_NOTIFIER``)."""
from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
WRAPPER = SCRIPTS / "herdr-job-run"


def base_env(home: Path, **extra: str) -> dict[str, str]:
    drop = ("HERDR_ENG", "HERDR_ENGINEERING_STATE", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "HERDR_JOB_NOTIFIER")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    return {**env, "HOME": str(home), "HERDR_JOB_NOTIFY": "0",
            "HERDR_LAUNCH_AGENT_DIR": str(home / "agents"), **extra}


def program(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def job(home: Path, command: list[str], *, name: str = "disk-hygiene-tmp", **env: str) -> int:
    return subprocess.run(["sh", str(WRAPPER), name, *command], env=base_env(home, **env),
                          capture_output=True, text=True, timeout=30).returncode


def failures(home: Path) -> Path:
    return home / ".local/share/herdr-engineering/state/job-failures"


def test_failure_leaves_a_marker_and_keeps_the_exit_code_and_success_clears_it(tmp_path: Path) -> None:
    assert job(tmp_path, ["sh", "-c", "exit 7"]) == 7
    marker = failures(tmp_path) / "disk-hygiene-tmp.failed"
    fields = dict(line.split("=", 1) for line in marker.read_text().splitlines())
    assert fields["job"] == "disk-hygiene-tmp" and fields["exit"] == "7" and fields["time"].endswith("Z")
    assert job(tmp_path, ["true"]) == 0
    assert not marker.exists()


def test_a_binary_that_cannot_start_is_still_recorded(tmp_path: Path) -> None:
    broken = program(tmp_path / "broken", "")
    broken.write_text("#!/nonexistent/python\n")
    assert job(tmp_path, [str(broken)]) in (126, 127)
    assert (failures(tmp_path) / "disk-hygiene-tmp.failed").exists()


def test_arguments_pass_through_unchanged(tmp_path: Path) -> None:
    out = subprocess.run(["sh", str(WRAPPER), "j", "printf", "[%s]", "a b", "", "$HOME"],
                         env=base_env(tmp_path), capture_output=True, text=True, check=True).stdout
    assert out == "[a b][][$HOME]"


def test_notifies_at_most_once_a_day_per_job(tmp_path: Path) -> None:
    log = tmp_path / "sent"
    notifier = program(tmp_path / "notify", f'echo "$1" >> "{log}"')
    on = {"HERDR_JOB_NOTIFY": "1", "HERDR_JOB_NOTIFIER": str(notifier)}
    job(tmp_path, ["false"], **on)
    job(tmp_path, ["false"], **on)
    job(tmp_path, ["true"], **on)
    job(tmp_path, ["false"], **on)  # flapping does not notify again
    assert len(log.read_text().splitlines()) == 1 and "disk-hygiene-tmp" in log.read_text()
    job(tmp_path, ["false"], name="handoff-reap", **on)
    assert len(log.read_text().splitlines()) == 2
    (failures(tmp_path) / "disk-hygiene-tmp.notified").write_text("2000-01-01\n")
    job(tmp_path, ["false"], **on)
    assert len(log.read_text().splitlines()) == 3


@pytest.mark.parametrize("ignores_term", [False, True])
def test_a_job_stopped_by_the_service_manager_is_recorded(tmp_path: Path, ignores_term: bool) -> None:
    """systemd's TimeoutStartSec and launchd send TERM, then KILL: the marker must exist before the KILL."""
    log, ready = tmp_path / "sent", tmp_path / "ready"
    notifier = program(tmp_path / "notify", f'echo "$1" >> "{log}"')
    trap = "trap '' TERM; " if ignores_term else ""
    proc = subprocess.Popen(["sh", str(WRAPPER), "handoff-reap", "sh", "-c",
                             f'{trap}echo $$ > "{ready}"; while :; do sleep 0.1; done'],
                            env=base_env(tmp_path, HERDR_JOB_NOTIFY="1", HERDR_JOB_NOTIFIER=str(notifier)),
                            stderr=subprocess.DEVNULL, start_new_session=True)
    marker = failures(tmp_path) / "handoff-reap.failed"

    def wait_for(path: Path) -> None:
        deadline = time.monotonic() + 20
        while not (path.exists() and path.read_text().strip()):
            assert time.monotonic() < deadline, f"{path} never appeared"
            time.sleep(0.05)
    try:
        wait_for(ready)
        proc.terminate()
        if ignores_term:
            wait_for(marker)
            wait_for(log)
            assert proc.poll() is None  # still waiting for its child, as before
        else:
            assert proc.wait(timeout=20) == 143
            with pytest.raises(ProcessLookupError):
                os.kill(int(ready.read_text()), 0)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
    assert "exit=143" in marker.read_text() and len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize("shell", ["sh", "dash", "bash"])
def test_the_command_still_reads_the_wrappers_stdin(tmp_path: Path, shell: str) -> None:
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} here")
    out = subprocess.run([shell, str(WRAPPER), "j", "cat"], input="text", env=base_env(tmp_path),
                         capture_output=True, text=True, check=True, timeout=30).stdout
    assert out == "text"


def test_notifications_can_be_turned_off(tmp_path: Path) -> None:
    log = tmp_path / "sent"
    notifier = program(tmp_path / "notify", f'echo x >> "{log}"')
    job(tmp_path, ["false"], HERDR_JOB_NOTIFY="0", HERDR_JOB_NOTIFIER=str(notifier))
    assert not log.exists()


def test_a_bad_job_name_is_refused(tmp_path: Path) -> None:
    assert job(tmp_path, ["true"], name="../x") == 2


def test_status_surfaces_the_markers(tmp_path: Path) -> None:
    job(tmp_path, ["sh", "-c", "exit 3"])
    out = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "disk-hygiene", "status", "--json"],
                         env=base_env(tmp_path), capture_output=True, text=True, check=True, cwd=ROOT).stdout
    failure, = json.loads(out)["job_failures"]
    assert failure["job"] == "disk-hygiene-tmp" and failure["exit"] == "3" and failure["time"]


def test_a_job_that_reports_an_error_exits_nonzero_and_is_recorded(tmp_path: Path) -> None:
    """The run itself finishes, but one of its jobs could not work (here: git is not on PATH).

    ``--repo`` confines this real run to a temp repository: without it, discovery would also reap this
    machine's own ``/tmp/wt-*`` and scratch worktrees, whatever HOME is."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (tmp_path / "bin").mkdir()
    command = [sys.executable, "-m", "herdr_engineering.cli", "disk-hygiene", "run", "--only", "worktrees",
               "--repo", str(repo), "--json"]
    env = {"HERDR_JOB_NOTIFY": "0", "PYTHONPATH": str(ROOT)}
    marker = failures(tmp_path) / "disk-hygiene-tmp.failed"
    assert job(tmp_path, ["env", f"PATH={tmp_path / 'bin'}", *command], **env) == 1
    assert marker.exists()
    assert job(tmp_path, command, **env) == 0  # git answers again: the marker goes
    assert not marker.exists()


# --- installers -----------------------------------------------------------------------------------

INSTALLERS = ("install-disk-hygiene.sh", "install-handoff-reap.sh")


def install(home: Path, script: str, system: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    shim = home / "shim"
    program(shim / "uname", f'[ "$1" = "-s" ] && echo {system} || /usr/bin/uname "$@"')
    for guard in ("launchctl", "systemctl"):  # never reach the real service manager, whatever the script does
        program(shim / guard, f'echo "test guard: {guard} $*" >&2; exit 99')
    variables = base_env(home, **env)
    variables["PATH"] = f"{shim}:/usr/bin:/bin" if "PATH" not in env else f"{shim}:{env['PATH']}"
    # handoff-reap reads its policy through python3; keep the test interpreter reachable
    variables["PATH"] += f":{Path(sys.executable).parent}"
    return subprocess.run(["bash", str(SCRIPTS / script), *(args or ("install", "--no-load"))],
                          env=variables, capture_output=True, text=True, timeout=60)


def agent_plists(home: Path) -> dict[str, dict]:
    return {p.stem.removeprefix("com.herdr-engineering."): plistlib.loads(p.read_bytes())
            for p in (home / "agents").glob("*.plist")}


@pytest.mark.parametrize("script", INSTALLERS)
def test_installers_prefer_the_installed_herdr_eng_and_wrap_every_job(tmp_path: Path, script: str) -> None:
    stable = program(tmp_path / ".local/bin/herdr-eng", "exit 0")
    other = program(tmp_path / "onpath/herdr-eng", "exit 0")
    proc = install(tmp_path, script, "Darwin", PATH=f"{other.parent}:/usr/bin:/bin")
    assert proc.returncode == 0, proc.stderr
    wrapper = tmp_path / ".local/share/herdr-engineering/bin/herdr-job-run"
    assert wrapper.read_bytes() == WRAPPER.read_bytes() and os.access(wrapper, os.X_OK)
    plists = agent_plists(tmp_path)
    assert plists
    for name, plist in plists.items():
        assert plist["ProgramArguments"][:3] == [str(wrapper), name, str(stable)], plist
    # the job as launchd would run it: once the binary breaks, the wrapper records it
    stable.write_text("#!/bin/sh\nexit 1\n")
    name, plist = next(iter(plists.items()))
    run = subprocess.run(plist["ProgramArguments"], env=base_env(tmp_path), capture_output=True, timeout=30)
    assert run.returncode == 1 and (failures(tmp_path) / f"{name}.failed").exists()


@pytest.mark.parametrize("script", INSTALLERS)
def test_installers_skip_a_herdr_eng_that_cannot_run(tmp_path: Path, script: str) -> None:
    program(tmp_path / ".local/bin/herdr-eng", "exit 1")
    good = program(tmp_path / "onpath/herdr-eng", "exit 0")
    proc = install(tmp_path, script, "Darwin", PATH=f"{good.parent}:/usr/bin:/bin")
    assert proc.returncode == 0, proc.stderr
    assert all(p["ProgramArguments"][2] == str(good) for p in agent_plists(tmp_path).values())


@pytest.mark.parametrize("script", INSTALLERS)
def test_installers_refuse_an_explicit_binary_that_cannot_run(tmp_path: Path, script: str) -> None:
    program(tmp_path / ".local/bin/herdr-eng", "exit 0")
    broken = program(tmp_path / "venv/herdr-eng", "exit 1")
    proc = install(tmp_path, script, "Darwin", HERDR_ENG=str(broken))
    assert proc.returncode != 0 and "cannot run" in proc.stderr
    assert not (tmp_path / "agents").exists()


@pytest.mark.parametrize("script", INSTALLERS)
def test_linux_units_run_through_the_wrapper_and_a_dry_run_writes_nothing(tmp_path: Path, script: str) -> None:
    proc = install(tmp_path, script, "Linux", "install", "--dry-run", HERDR_ENG="/bin/echo")
    assert proc.returncode == 0, proc.stderr
    wrapper = tmp_path / ".local/share/herdr-engineering/bin/herdr-job-run"
    name = "handoff-reap" if "handoff" in script else "disk-hygiene-worktrees"
    assert f'ExecStart="{wrapper}" {name} "/bin/echo" ' in proc.stdout, proc.stdout
    assert not wrapper.exists() and not (tmp_path / ".config").exists()


@pytest.mark.parametrize("script", INSTALLERS)
def test_jobs_use_the_state_directory_set_at_install_time(tmp_path: Path, script: str) -> None:
    """Else the wrapper's marker lands where `disk-hygiene status` does not look."""
    program(tmp_path / ".local/bin/herdr-eng", "exit 0")
    state = str(tmp_path / "my & state 100%")
    proc = install(tmp_path, script, "Darwin", HERDR_ENGINEERING_STATE=state)
    assert proc.returncode == 0, proc.stderr
    for plist in agent_plists(tmp_path).values():
        assert plist["EnvironmentVariables"]["HERDR_ENGINEERING_STATE"] == state
        assert "/usr/bin" in plist["EnvironmentVariables"]["PATH"]
    proc = install(tmp_path, script, "Linux", "install", "--dry-run", HERDR_ENGINEERING_STATE=state)
    escaped = state.replace("%", "%%")
    service = proc.stdout.split("[Service]", 1)[1].split("ExecStart=")[0]
    assert f'Environment="HERDR_ENGINEERING_STATE={escaped}"' in service, proc.stdout


def test_uninstall_and_status_do_not_require_a_runnable_binary(tmp_path: Path) -> None:
    proc = install(tmp_path, "install-disk-hygiene.sh", "Darwin", "uninstall", "--dry-run",
                   HERDR_ENG="/nonexistent")
    assert "cannot run" not in proc.stderr
