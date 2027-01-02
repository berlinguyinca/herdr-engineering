"""Optional read-only check against the running Mac desktop."""

import os
import sys
from pathlib import Path

import pytest

from scripts import mac_session_recovery as recovery


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.getenv("HERDR_RECOVERY_TEST"),
    reason="requires live Mac panes",
)
def test_process_identity_matches_native_codex_session():
    os.environ.update(LC_ALL="C", TZ="UTC")
    matched = 0
    for pane in recovery.api("pane", "list")["panes"]:
        if pane.get("agent") != "codex" or not pane.get("agent_session"):
            continue
        assert recovery.binding(pane["pane_id"]) is None
        rows = recovery.api("pane", "process-info", "--pane", pane["pane_id"])["process_info"][
            "foreground_processes"
        ]
        if len(rows) == 1 and rows[0]["name"] == "codex":
            pid = rows[0]["pid"]
            directory = Path(rows[0]["cwd"])
            started = recovery.start_time(pid)
            value = recovery.identity(pid, started, directory)
            assert value == pane["agent_session"]["value"]
            assert recovery.identity(pid, started + 86400, directory) is None
            assert recovery.identity(pid, started, directory.parent) is None
            matched += 1
    assert matched
