"""Optional read-only check against the running Mac desktop."""

import os
import sqlite3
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
        if pane.get("agent") != "codex" or (pane.get("agent_session") or {}).get("kind") != "id":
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
            logs = (Path.home() / ".codex/logs_2.sqlite").as_uri()
            with sqlite3.connect(logs + "?mode=ro", uri=True) as db:
                records = db.execute(
                    """SELECT process_uuid,thread_id FROM logs
                    WHERE ts >= ? AND process_uuid LIKE ? AND thread_id IS NOT NULL
                    GROUP BY process_uuid,thread_id""",
                    (started, f"pid:{pid}:%"),
                ).fetchall()
            if len(records) != 1:
                assert value is None
                continue
            if value is None or directory == directory.parent:
                continue
            if recovery.binding(pane["pane_id"], expected=value) is None:
                continue
            assert value == records[0][1] == pane["agent_session"]["value"]
            assert recovery.identity(pid, started, directory.parent) is None
            matched += 1
    if not matched:
        pytest.skip("no unambiguous live Codex process")
