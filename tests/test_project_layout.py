"""Only isolated HerdR instances. No commands run in existing terminals."""

import asyncio
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from herdr_engineering.project_layout import Layout, matching
from herdr_engineering.terminal_gateway import Gateway, GatewayConfig


def move(pane, purpose):
    return {
        "workspace": pane["workspace_id"],
        "tab": pane["tab_id"],
        "pane": pane["pane_id"],
        "terminal": pane["terminal_id"],
        "purpose": purpose,
    }


def test_exact_session_and_explicit_confirmation():
    original = {"workspace_id": "w", "tab_id": "t", "pane_id": "p", "terminal_id": "term"}
    item = move(original, "Build")
    assert matching(item, original)
    for field in original:
        assert not matching(item, dict(original, **{field: "other"}))
    assert not matching(item, dict(original, agent="pi"))
    assert not matching(dict(item, agent="pi"), dict(original, agent="pi"))
    request = {"project": "Garden", "confirmed": True, "panes": [item]}
    for edit in [
        {"confirmed": False},
        {"panes": []},
        {"panes": [item, item]},
        {"project": "-bad"},
        {"panes": [dict(item, purpose="bad\nname")]},
        {"panes": [dict(item, command="run")]},
    ]:
        with pytest.raises(ValueError):
            Layout.parse({**request, **edit})


def test_preserves_existing_terminals_and_supports_repeated_purposes():
    binary = shutil.which("herdr")
    if not binary:
        pytest.skip("native HerdR CLI required")
    Path(".herdr-test").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=".herdr-test") as base:
        home = Path(base).resolve()
        env = dict(
            PATH=os.defpath,
            HOME=str(home),
            SHELL="/bin/sh",
            TERM="xterm-256color",
            HERDR_SOCKET_PATH=os.path.relpath(home / "socket"),
            XDG_CONFIG_HOME=str(home / "cfg"),
        )
        server = subprocess.Popen(
            [binary, "server"],
            env=env,
            start_new_session=True,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not (home / "socket").exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            gate = Gateway(
                GatewayConfig(
                    users=frozenset(), bind="127.0.0.1", audit_log=home / "audit", herdr_bin=binary
                ),
                env=env,
            )

            async def scenario():
                items = []
                for purpose in ("Review", "Test", "Review", "Test", "Other"):
                    made = await gate._herdr(
                        "workspace", "create", "--cwd", str(home), "--no-focus"
                    )
                    items.append(move(made["root_pane"], purpose))
                body = {"project": "Garden", "confirmed": True, "panes": items[:4]}
                invalid = Layout.parse(
                    dict(body, panes=items[:3] + [dict(items[3], terminal="missing")])
                )
                assert await invalid.apply(gate) == {"moved": 0, "complete": False}
                plan = Layout.parse(body)
                assert await plan.apply(gate) == {"moved": 4, "complete": True}
                assert await plan.apply(gate) == {"moved": 0, "complete": False}
                after = await gate._snapshot()
                panes = {p["terminal_id"]: p for p in after["panes"]}
                assert set(panes) == {item["terminal"] for item in items}
                assert matching(items[-1], panes[items[-1]["terminal"]])
                assert len({panes[m["terminal"]]["workspace_id"] for m in items[:4]}) == 1
                labels = {tab["tab_id"]: tab.get("label") for tab in after["tabs"]}
                for item in items[:4]:
                    assert labels[panes[item["terminal"]]["tab_id"]] == item["purpose"]

            asyncio.run(scenario())
        finally:
            server.terminate()
            server.wait(8)


def test_ssh_layout_arguments_are_literal_and_only_control_clients_discover_moves(tmp_path):
    import shlex

    gate = Gateway(
        GatewayConfig(
            users=frozenset(), bind="127.0.0.1", audit_log=tmp_path / "audit", ssh_host="gateway"
        )
    )
    label = "Today's notes & follow-up"
    args = [
        "pane",
        "move",
        "w1:p2",
        "--new-workspace",
        "--label",
        label,
        "--tab-label",
        "Test",
        "--no-focus",
    ]
    assert shlex.split(gate._argv(*args)[-1]) == [gate.cfg.herdr_bin, *args]
    assert "project_layout_v1" not in gate.layout_features("observe")
    assert "project_layout_v1" in gate.layout_features("control")
