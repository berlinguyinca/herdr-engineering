import shutil
import subprocess

import pytest

from herdr_engineering.supervisor.models import LOCAL_MACHINE
from herdr_engineering.supervisor.scan import HerdrFleet


def _herdr_answers() -> bool:
    if not shutil.which("herdr"):
        return False
    try:
        return subprocess.run(["herdr", "agent", "list"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _herdr_answers(), reason="no live local herdr")
def test_real_herdr_agent_list_and_read_only_screen_read():
    fleet = HerdrFleet()
    panes = fleet.list_panes(LOCAL_MACHINE)
    assert all(p.pane_id and p.harness for p in panes)
    idle = next((p for p in panes if p.status != "working"), None)
    if idle is not None:
        assert isinstance(fleet.read_screen(idle), str)


@pytest.mark.skipif(not _herdr_answers(), reason="no live local herdr")
def test_real_herdr_reports_the_focused_flag_for_every_pane():
    panes = HerdrFleet().list_panes(LOCAL_MACHINE)
    assert panes and all(isinstance(p.focused, bool) for p in panes)
    assert sum(p.focused for p in panes) <= 1  # one human, one focused pane
