"""The whole path with the real Codex: it edits files, the gateway lists and restores through ``codex app-server``, and the
resumed Codex in an isolated Herdr sends the model only what came before. Only the model is a local scripted server.

Opt in with ``-m integration``; needs ``codex`` and ``herdr``. No account, setting or session of this user is touched.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

from herdr_engineering.terminal_gateway import Gateway  # noqa: E402
from tests.checkpoint_model_server import model_server  # noqa: E402
from tests.handoff_controller_herdr import isolated_herdr, wait_for  # noqa: E402
from tests.test_session_checkpoints import work  # noqa: E402, F401
from tests.test_terminal_gateway import IPAD, config, drive  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.herdr_server]


def test_restore_with_the_real_codex(monkeypatch, tmp_path, work):  # noqa: F811
    codex, herdr_bin = shutil.which("codex"), shutil.which("herdr")
    node = shutil.which("node")
    if not codex or not herdr_bin:
        pytest.skip("needs codex and herdr")
    binaries = tmp_path / "agents"
    binaries.mkdir()
    (binaries / "codex").symlink_to(os.path.realpath(codex))
    (binaries / "herdr").symlink_to(herdr_bin)
    if node:  # a codex installed with npm starts through it
        (binaries / "node").symlink_to(os.path.realpath(node))
    with model_server() as (url, requests):
        for name in list(os.environ):
            if name.startswith(("CODEX", "OPENAI")):
                monkeypatch.delenv(name)
        path = f"{binaries}:/usr/bin:/bin"
        monkeypatch.setenv("PATH", path)
        monkeypatch.setenv("SHELL", "/bin/sh")
        with isolated_herdr("checkpoints-codex") as herdr:
            try:
                _scenario(herdr, tmp_path, work, path, url, requests)
            finally:
                _stop_background(herdr.root)


def _stop_background(root: Path) -> None:
    """Codex starts a server of its own that outlives the pane; it runs from a copy inside the isolated home."""
    found = subprocess.run(
        ["pgrep", "-f", f"^{root}/"], capture_output=True, text=True, check=False
    )
    for pid in map(int, found.stdout.split()):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)


def _scenario(herdr, tmp_path: Path, work: Path, path: str, url: str, requests: list) -> None:  # noqa: F811
    home = Path(herdr.env["HOME"])
    for profile in (".profile", ".zprofile", ".zshrc", ".bash_profile"):
        (home / profile).write_text(f"PATH={path}\nexport PATH\n")
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").write_text(f'''model = "gpt-5"
model_provider = "local"
approval_policy = "never"
sandbox_mode = "danger-full-access"
check_for_update_on_startup = false
[model_providers.local]
name = "local"
base_url = "{url}/v1"
wire_api = "responses"
[projects."{work}"]
trust_level = "trusted"
''')

    def codex(*args: str) -> str:
        done = subprocess.run(
            ["codex", "exec", *args],
            env=herdr.env,
            cwd=work,
            capture_output=True,
            text=True,
            timeout=90,
            stdin=subprocess.DEVNULL,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    started = codex("--json", f"first WRITE {work / 'c.txt'} one")
    thread = json.loads(started.splitlines()[0])["thread_id"]
    codex("resume", thread, f"second WRITE {work / 'd.txt'} two")
    codex("resume", thread, "third")
    run = lambda *a: json.loads(herdr._herdr(*a).stdout)["result"]  # noqa: E731
    pane = run("workspace", "create", "--cwd", str(work), "--no-focus")["root_pane"]["pane_id"]
    herdr._herdr(
        "pane", "report-agent", pane, "--source", "test", "--agent", "codex", "--state", "idle"
    )
    herdr._herdr(
        "pane",
        "report-agent-session",
        pane,
        "--source",
        "herdr:codex",
        "--agent",
        "codex",
        "--agent-session-id",
        thread,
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
        assert view["restore"]["available"] and view["restore"]["modes"] == ["conversation"], view
        first, second, third = view["checkpoints"]
        assert "+one" in first["diff"] and "+two" in second["diff"] and not third["diff"]
        headers = {"X-Herdr-Session": view["session_key"]}
        body = {
            "checkpoint_id": second["id"],
            "mode": "conversation_and_files",
            "revision": view["revision"],
        }
        refused = await client.post(f"/v1/panes/{pane}/review/restore", headers=headers, json=body)
        assert refused.status == 409 and "no file backups" in (await refused.json())["error"]
        answer = await client.post(
            f"/v1/panes/{pane}/review/restore",
            headers=headers,
            json={**body, "mode": "conversation"},
        )
        assert answer.status == 201, await answer.text()
        restored.update(await answer.json())

    drive(gateway, scenario)
    assert (work / "d.txt").exists()
    new, asked = restored["pane_id"], len(requests)

    def sent() -> str:
        return next(
            (
                json.dumps(r["input"])
                for r in requests[asked:]
                if "after restoring" in json.dumps(r.get("input"))
            ),
            "",
        )

    assert wait_for(
        lambda: (
            run("api", "snapshot")["snapshot"]
            and "Done" in herdr._herdr("pane", "read", new, "--format", "text").stdout
        ),
        60,
        0.5,
    ), herdr._herdr("pane", "read", new, "--format", "text").stdout
    herdr._herdr("agent", "prompt", new, "fourth, after restoring")
    assert wait_for(lambda: bool(sent()), 60, 0.5), herdr._herdr(
        "pane", "read", new, "--format", "text"
    ).stdout
    assert "first WRITE" in sent() and "second WRITE" not in sent()
