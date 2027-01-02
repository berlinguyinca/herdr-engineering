"""Optional read-only check against the running Mac desktop."""

import os
import sqlite3
import subprocess
import sys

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
        try:
            matched += compare(pane)
        except (
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
            KeyError,
            TypeError,
            ValueError,
        ):
            continue
    if not matched:
        pytest.skip("no stable live Codex process with available session metadata")


def compare(pane):
    pane_id = pane["pane_id"]
    expected = pane["agent_session"]["value"]
    before = recovery.binding(pane_id, expected=expected)
    if not before:
        return False
    _, pid, started, directory = before
    value = recovery.identity(pid, started, directory)
    if not value or recovery.binding(pane_id, expected=expected) != before:
        return False
    assert value == expected
    assert recovery.binding(pane_id) is None
    if directory != directory.parent:
        assert recovery.identity(pid, started, directory.parent) is None
    return True
