"""Exercise real offline systemd unit files in a private configuration tree."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/retire-polling-services.sh"
TIMER = "herdr-ai-review.timer"
pytestmark = pytest.mark.skipif(not shutil.which("systemctl"), reason="requires Linux systemctl")


@pytest.fixture
def offline(tmp_path):
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    env = dict(
        HOME=str(home),
        PATH=os.environ["PATH"],
        SYSTEMD_OFFLINE="1",
        XDG_RUNTIME_DIR=str(runtime),
        DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/absent",
        SYSTEMD_UNIT_PATH=str(units),
    )
    (units / TIMER).write_text("[Timer]\nOnBootSec=1d\n[Install]\nWantedBy=timers.target\n")
    subprocess.run(["systemctl", "--user", "--no-reload", "enable", TIMER], env=env, check=True)
    link = units / "timers.target.wants" / TIMER
    assert link.is_symlink()
    return env, link


@pytest.mark.parametrize("args", [[], ["status"], ["--dry-run"], ["retire", "--dry-run"]])
def test_inspection_never_disables_installed_timer(offline, args):
    env, link = offline
    result = subprocess.run(["bash", str(SCRIPT), *args], env=env, text=True, capture_output=True)
    assert link.is_symlink()
    assert result.returncode == 0 and TIMER in result.stdout
    if "--dry-run" in args:
        assert f"would retire: {TIMER}" in result.stdout


@pytest.mark.parametrize("args", [["retire", "status"], ["status", "retire"], ["retire"]])
def test_ambiguous_or_disconnected_request_refuses_before_mutation(offline, args):
    env, link = offline
    result = subprocess.run(["bash", str(SCRIPT), *args], env=env, text=True, capture_output=True)
    assert link.is_symlink()
    assert result.returncode == (2 if len(args) == 2 else 1)


@pytest.mark.parametrize("flag", ["0", "false", "off", "NO"])
def test_explicit_false_is_not_an_offline_flag(flag):
    body = SCRIPT.read_text().split("offline_mode() {", 1)[1].split("\n}", 1)[0]
    result = subprocess.run(
        ["bash", "-c", "offline_mode() {" + body + "\n}\noffline_mode"],
        env={"SYSTEMD_OFFLINE": flag},
    )
    assert result.returncode == 1


def test_unreachable_bus_refuses_when_offline_flag_is_unset(offline):
    env, link = offline
    env.pop("SYSTEMD_OFFLINE")
    result = subprocess.run(
        ["bash", str(SCRIPT), "retire"], env=env, text=True, capture_output=True
    )
    assert link.is_symlink() and result.returncode != 0
