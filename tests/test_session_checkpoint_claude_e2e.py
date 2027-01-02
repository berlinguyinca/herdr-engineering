"""The whole path with the real Claude Code: it edits files in an isolated Herdr, the gateway lists and restores, and the
restarted Claude Code sends the model only what came before. Only the model itself is a local scripted server.

Opt in with ``-m integration``; needs ``claude`` and ``herdr``. No account, setting or session of this user is touched.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

from herdr_engineering.terminal_gateway import Gateway  # noqa: E402
from tests.checkpoint_model_server import model_server  # noqa: E402
from tests.handoff_controller_herdr import isolated_herdr, wait_for  # noqa: E402
from tests.test_session_checkpoints import work  # noqa: E402, F401
from tests.test_terminal_gateway import IPAD, config, drive  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.herdr_server]
KEY = "sk-ant-api03-local-test-key-000000000000"


def test_restore_with_the_real_claude_code(monkeypatch, tmp_path, work):  # noqa: F811
    claude, herdr_bin = shutil.which("claude"), shutil.which("herdr")
    if not claude or not herdr_bin:
        pytest.skip("needs claude and herdr")
    binaries = tmp_path / "agents"
    binaries.mkdir()
    (binaries / "claude").symlink_to(os.path.realpath(claude))
    (binaries / "herdr").symlink_to(herdr_bin)
    with model_server() as (url, requests):
        for name in list(os.environ):
            if name.startswith(("CLAUDE", "ANTHROPIC")):
                monkeypatch.delenv(name)
        path = f"{binaries}:/usr/bin:/bin"
        monkeypatch.setenv("PATH", path)
        monkeypatch.setenv("SHELL", "/bin/sh")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        monkeypatch.setenv("DISABLE_AUTOUPDATER", "1")
        with isolated_herdr("checkpoints-claude") as herdr:
            _scenario(herdr, tmp_path, work, path, requests)


def _scenario(herdr, tmp_path: Path, work: Path, path: str, requests: list) -> None:  # noqa: F811
    home = Path(herdr.env["HOME"])
    for profile in (".profile", ".zprofile", ".zshrc", ".bash_profile"):
        (home / profile).write_text(f"PATH={path}\nexport PATH\n")
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "customApiKeyResponses": {"approved": [KEY[-20:]], "rejected": []},
                "projects": {
                    str(work): {
                        "hasTrustDialogAccepted": True,
                        "hasCompletedProjectOnboarding": True,
                    }
                },
            }
        )
    )
    (home / ".claude").mkdir()
    run = lambda *a: json.loads(herdr._herdr(*a).stdout)["result"]  # noqa: E731
    pane = run("workspace", "create", "--cwd", str(work), "--no-focus")["root_pane"]["pane_id"]
    herdr._herdr(
        "agent",
        "start",
        "first",
        "--kind",
        "claude",
        "--pane",
        pane,
        "--",
        "--permission-mode",
        "acceptEdits",
    )

    def current(target: str) -> dict:
        return next(
            p for p in run("api", "snapshot")["snapshot"]["panes"] if p["pane_id"] == target
        )

    def say(target: str, text: str, done) -> None:
        herdr._herdr("agent", "prompt", target, text)
        assert wait_for(done, 60, 0.5), herdr._herdr(
            "pane", "read", target, "--format", "text"
        ).stdout
        assert wait_for(lambda: current(target).get("agent_status") in ("idle", "done"), 60, 0.5)

    target = work / "a.txt"
    say(pane, f"first WRITE {target} one", lambda: target.read_text() == "one\n")
    say(pane, f"second WRITE {work / 'b.txt'} two", lambda: (work / "b.txt").exists())
    say(pane, f"third WRITE {target} three", lambda: target.read_text() == "three\n")

    # Herdr's hook would report the id; it cannot reach this server's relative socket from another folder, so the test does.
    [record] = (home / ".claude/projects").glob("*/*.jsonl")
    herdr._herdr(
        "pane",
        "report-agent-session",
        pane,
        "--source",
        "herdr:claude",
        "--agent",
        "claude",
        "--agent-session-id",
        record.stem,
    )
    env = {**herdr.env, "HERDR_SOCKET_PATH": os.path.relpath(herdr.root / "s.sock")}
    gateway = Gateway(
        config(tmp_path / "state", review_roots=(work,), checkpoint_restore=True),
        env=env,
        whois=lambda ip: IPAD,
    )
    restored: dict = {}

    async def scenario(client):
        view = await (await client.get(f"/v1/panes/{pane}/review")).json()
        assert view["restore"]["modes"] == ["conversation"], view
        first, second, third = view["checkpoints"]
        assert [p["message"].split()[0] for p in view["checkpoints"]] == [
            "first",
            "second",
            "third",
        ]
        assert (
            "-original" in first["diff"] and "+two" in second["diff"] and "+three" in third["diff"]
        )
        answer = await client.post(
            f"/v1/panes/{pane}/review/restore",
            headers={"X-Herdr-Session": view["session_key"]},
            json={
                "checkpoint_id": second["id"],
                "mode": "conversation",
                "revision": view["revision"],
            },
        )
        assert answer.status == 201, await answer.text()
        restored.update(await answer.json())

    drive(gateway, scenario)
    assert target.read_text() == "three\n" and (work / "b.txt").exists()
    new = restored["pane_id"]
    assert wait_for(lambda: current(new).get("agent_status") in ("idle", "done"), 60, 0.5)
    asked = len(requests)
    herdr._herdr("agent", "prompt", new, "fourth, after restoring")
    assert wait_for(
        lambda: any(
            "fourth, after restoring" in json.dumps(r["messages"]) for r in requests[asked:]
        ),
        60,
        0.5,
    ), herdr._herdr("pane", "read", new, "--format", "text").stdout
    sent = json.dumps(
        next(r for r in requests[asked:] if "fourth, after restoring" in json.dumps(r["messages"]))[
            "messages"
        ]
    )
    assert "first WRITE" in sent and "second WRITE" not in sent and "third WRITE" not in sent
    records = {p.stem for p in (home / ".claude/projects").glob("*/*.jsonl")}
    assert len(records) == 2 and record.stem in records and "third WRITE" in record.read_text()
