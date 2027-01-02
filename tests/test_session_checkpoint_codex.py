"""Codex checkpoints from the items its app-server answers with (shapes observed with codex-cli 0.177)."""

from __future__ import annotations

import subprocess

import pytest

from herdr_engineering import checkpoint_codex as codex
from herdr_engineering import checkpoint_files as files
from herdr_engineering.session_checkpoints import Checkpoints, Scope
from herdr_engineering.terminal_gateway_sessions import SessionReader


def turn(ident: str, text: str | None, *changes, status: str = "completed") -> dict:
    items = (
        [{"type": "userMessage", "id": f"u-{ident}", "content": [{"type": "text", "text": text}]}]
        if text
        else []
    )
    if changes:
        items.append(
            {"type": "fileChange", "id": "c", "status": "completed", "changes": list(changes)}
        )
    return {
        "id": ident,
        "items": [*items, {"type": "agentMessage", "text": "Done."}],
        "status": status,
    }


def test_turns_become_messages_with_what_they_changed(tmp_path):
    root = tmp_path.resolve()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    history = codex.from_turns(
        str(root),
        [
            turn(
                "t1",
                "make a",
                {"path": str(root / "a.txt"), "kind": {"type": "add"}, "diff": "one\n"},
            ),
            turn("t2", None),  # a turn nobody typed, for example a goal continuing
            turn(
                "t3",
                "change it",
                {
                    "path": str(root / "a.txt"),
                    "kind": {"type": "update", "move_path": None},
                    "diff": "@@ -1 +1 @@\n-one\n+two\n",
                },
                {"path": str(root / ".env"), "kind": {"type": "add"}, "diff": "TOKEN=hunter2\n"},
                {"path": "/etc/hosts", "kind": {"type": "delete"}, "diff": "private\n"},
            ),
        ],
    )
    assert [(t.uuid, t.message, t.parent) for t in history.turns] == [
        ("t1", "make a", None),
        ("t3", "change it", "t2"),
    ]
    assert history.leaf == "t3"
    diffs = history.changes(root)
    assert (
        diffs["t1"]
        == "diff --git a/a.txt b/a.txt\n--- /dev/null\n+++ b/a.txt\n@@ -0,0 +1 @@\n+one\n"
    )
    assert (
        "-one\n+two" in diffs["t3"]
        and "hunter2" not in diffs["t3"]
        and "private" not in diffs["t3"]
    )
    assert "outside the checkout" in diffs["t3"] and "may hold a secret" in diffs["t3"]
    assert not history.recorded
    with pytest.raises(files.Unrestorable):
        history.targets(root, "t3")


def test_injected_text_is_no_message():
    history = codex.from_turns(
        "/x", [turn("t1", "<environment_context>\n</environment_context>"), turn("t2", "hello")]
    )
    assert [t.message for t in history.turns] == ["hello"]


def test_without_codex_on_the_path_it_says_so(tmp_path):
    with pytest.raises(files.Unrestorable, match="not installed"):
        codex.read("abc", {"PATH": str(tmp_path), "HOME": str(tmp_path)})


@pytest.mark.parametrize("agent", ["pi", "opencode"])
def test_agents_without_restore_name_the_reason(agent, tmp_path):
    checkpoints = Checkpoints(SessionReader(tmp_path), tmp_path / "state")
    found = checkpoints.view(
        Scope("owner", "key", {"agent": agent, "agent_status": "idle"}, tmp_path)
    )
    assert found["restore"] == {
        "available": False,
        "reason": f"Restore is not implemented for {agent} on this gateway.",
    }
