"""Listing and restoring checkpoints over the gateway, on an isolated Herdr server, a real checkout and real session records."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

from herdr_engineering.terminal_gateway import Gateway, GatewayConfigError, parse_config  # noqa: E402
from tests.handoff_controller_herdr import isolated_herdr  # noqa: E402
from tests.test_session_checkpoints import SID, Recorder, git, nested, work  # noqa: E402, F401
from tests.test_terminal_gateway import IPAD, PHONE, audit, config, drive  # noqa: E402

pytestmark = pytest.mark.herdr_server


class Setup:
    def __init__(self, tmp_path: Path, root: Path, herdr, *, agent: str = "claude", state: str = "idle") -> None:
        self.tmp, self.root, self.herdr = tmp_path, root, herdr
        self.env = {**herdr.env, "HERDR_SOCKET_PATH": os.path.relpath(herdr.root / "s.sock")}
        self.home = Path(herdr.env["HOME"])
        self.made = Recorder(self.home, root)
        self.first = self.made.ask("change a")
        self.made.edit("a.txt", "one\n")
        self.made.answer()
        self.second = self.made.ask("add b", **{"a.txt": True})
        self.made.edit("b.txt", "two\n")
        self.made.answer()
        run = lambda *a: json.loads(herdr._herdr(*a).stdout or "{}")  # noqa: E731
        self.pane = run("workspace", "create", "--cwd", str(root), "--no-focus")["result"]["root_pane"]["pane_id"]
        self.report(agent, state)

    def report(self, agent: str, state: str) -> None:
        """The state first: once the agent's own integration reported the session, Herdr takes states from it alone."""
        source = f"herdr:{agent}"
        self.herdr._herdr("pane", "report-agent", self.pane, "--source", "test", "--agent", agent, "--state", state)
        self.herdr._herdr("pane", "report-agent-session", self.pane, "--source", source, "--agent", agent,
                          "--agent-session-id", SID)

    def gateway(self, **kw) -> Gateway:
        cfg = config(self.tmp / "state", review_roots=(self.root,), **{"checkpoint_restore": True, **kw})
        return Gateway(cfg, env=self.env, whois=lambda ip: IPAD if ip == "127.0.0.2" else PHONE)

    async def review(self, client) -> dict:
        answer = await client.get(f"/v1/panes/{self.pane}/review")
        assert answer.status == 200, await answer.text()
        return await answer.json()

    async def restore(self, client, view: dict, message: str, mode: str = "conversation", **change):
        point = next(p for p in view["checkpoints"] if p["id"].startswith(message))
        body = {"checkpoint_id": point["id"], "mode": mode, "revision": view["revision"], **change.pop("body", {})}
        return await client.post(f"/v1/panes/{self.pane}/review/restore", json=body,
                                 headers={"X-Herdr-Session": change.pop("session", view["session_key"])})

    def records(self) -> list[Path]:
        return sorted(self.made.path.parent.glob("*.jsonl"))


@pytest.fixture
def host(monkeypatch, tmp_path):
    """An isolated Herdr whose panes find ``claude`` only where a test puts it."""
    binaries = tmp_path / "agents"
    binaries.mkdir()
    herdr = shutil.which("herdr")
    if not herdr:
        pytest.skip("herdr binary not installed")
    (binaries / "herdr").symlink_to(herdr)
    monkeypatch.setenv("PATH", f"{binaries}:/usr/bin:/bin")
    monkeypatch.setenv("SHELL", "/bin/sh")
    with isolated_herdr("checkpoints") as isolated:
        # A login shell puts the system's folders first again (macOS path_helper), where a real claude may be installed.
        for profile in (".profile", ".zprofile", ".zshrc", ".bash_profile"):
            (Path(isolated.env["HOME"]) / profile).write_text(f"PATH={binaries}:/usr/bin:/bin\nexport PATH\n")
        yield isolated, binaries


def program(binaries: Path, then: str) -> Path:
    """A ``claude`` for the panes that notes how it was started."""
    started = binaries / "started.txt"
    (binaries / "claude").write_text(f'#!/bin/sh\necho "$@" >> {started}\n{then}\n')
    (binaries / "claude").chmod(0o755)
    return started


def test_review_lists_messages_and_a_refused_restore_changes_nothing(host, work, tmp_path):  # noqa: F811
    herdr, _ = host
    setup = Setup(tmp_path, work, herdr)
    original = setup.made.path.read_bytes()

    async def scenario(client):
        view = await setup.review(client)
        assert view["restore"]["available"] and view["restore"]["modes"] == ["conversation", "conversation_and_files"]
        assert [p["message"] for p in view["checkpoints"]] == ["change a", "add b"]
        assert "+one" in view["checkpoints"][0]["diff"] and "+two" in view["checkpoints"][1]["diff"]
        assert "restore_v1" in (await (await client.get("/v1/overview")).json())["features"]
        for wrong, status in ((dict(session="other"), 409), (dict(body={"revision": "old"}), 409),
                              (dict(body={"mode": "files"}), 400), (dict(body={"path": "/etc"}), 400)):
            answer = await setup.restore(client, view, setup.second, **wrong)
            assert answer.status == status, (wrong, await answer.text())
        setup.made.ask("one more", **{"a.txt": True, "b.txt": True})  # the conversation went on
        stale = await setup.restore(client, view, setup.second)
        assert stale.status == 409 and "changed" in (await stale.json())["error"]

    drive(setup.gateway(), scenario)
    assert setup.records() == [setup.made.path] and setup.made.path.read_bytes().startswith(original)
    assert (work / "a.txt").read_text() == "one\n" and (work / "b.txt").read_text() == "two\n"


def test_a_busy_agent_is_left_alone(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0], state="working")

    async def scenario(client):
        answer = await setup.restore(client, await setup.review(client), setup.second, "conversation_and_files")
        assert answer.status == 409 and "idle" in (await answer.json())["error"]

    drive(setup.gateway(), scenario)
    assert setup.records() == [setup.made.path] and (work / "b.txt").exists()


def test_files_are_left_alone_while_another_agent_works_in_the_checkout(host, work, tmp_path):  # noqa: F811
    herdr, _ = host
    setup = Setup(tmp_path, work, herdr)
    made = json.loads(herdr._herdr("workspace", "create", "--cwd", str(work), "--no-focus").stdout)
    herdr._herdr("pane", "report-agent", made["result"]["root_pane"]["pane_id"], "--source", "test", "--agent", "claude",
                 "--state", "working")

    async def scenario(client):
        answer = await setup.restore(client, await setup.review(client), setup.second, "conversation_and_files")
        assert answer.status == 409 and "Another agent" in (await answer.json())["error"]

    drive(setup.gateway(), scenario)
    assert setup.records() == [setup.made.path] and (work / "b.txt").exists()


def test_a_watching_device_cannot_restore(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])

    async def scenario(client):
        answer = await client.post(f"/v1/panes/{setup.pane}/review/restore", json={})
        assert answer.status == 403

    drive(setup.gateway(), scenario, source="127.0.0.3")
    assert setup.records() == [setup.made.path]


def test_other_agents_say_why_they_cannot(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0], agent="droid")  # Herdr keeps a reported session for it

    async def scenario(client):
        view = await setup.review(client)
        assert view["restore"] == {"available": False, "reason": "This agent has no conversation that can be restored."}
        assert "checkpoints" not in view

    drive(setup.gateway(), scenario)


def test_files_come_back_when_the_agent_does_not_start(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    started = program(binaries, "exit 1")
    herdr_timeout = setup.gateway()

    async def scenario(client):
        view = await setup.review(client)
        answer = await setup.restore(client, view, setup.first, "conversation_and_files")
        body = await answer.json()
        assert answer.status == 502 and "as before" in body["error"], body
        assert (await setup.review(client))["operations"][0]["status"] == "rolled_back"

    from herdr_engineering import terminal_gateway
    previous, terminal_gateway.AGENT_SECONDS = terminal_gateway.AGENT_SECONDS, 5
    try:
        drive(herdr_timeout, scenario)
    finally:
        terminal_gateway.AGENT_SECONDS = previous
    assert started.read_text() == "\n"  # before the first message there is nothing to resume: a fresh session
    assert (work / "a.txt").read_text() == "one\n" and (work / "b.txt").read_text() == "two\n"


def test_restore_opens_the_earlier_conversation_and_can_be_undone(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    started = program(binaries, f"exec {herdr.program}")  # the repository's program that Herdr takes for Claude Code
    head = git(work, "rev-parse", "HEAD")
    original = setup.made.path.read_bytes()

    async def scenario(client):
        view = await setup.review(client)
        answer = await setup.restore(client, view, setup.second, "conversation_and_files")
        body = await answer.json()
        assert answer.status == 201, body
        assert body["pane_id"] != setup.pane and body["restored_files"] == ["b.txt"]
        assert not (work / "b.txt").exists() and (work / "a.txt").read_text() == "one\n"
        again = await setup.restore(client, view, setup.second, "conversation_and_files")
        assert again.status == 409 and (await again.json())["operation"] == body["operation"]
        now = await setup.review(client)
        assert now["checkpoints"][0]["id"] != view["checkpoints"][0]["id"]
        assert now["operations"][0]["undo_available"]
        (work / "a.txt").write_text("edited later\n")  # the restore did not change it, so undoing must not either
        undo = await client.post(f"/v1/panes/{setup.pane}/review/restore/{body['operation']}/undo", json={},
                                 headers={"X-Herdr-Session": view["session_key"]})
        assert undo.status == 200, await undo.text()
        assert (work / "b.txt").read_text() == "two\n" and (work / "a.txt").read_text() == "edited later\n"
        missing = await client.post(f"/v1/panes/{setup.pane}/review/restore/{'0' * 24}/undo", json={},
                                    headers={"X-Herdr-Session": view["session_key"]})
        assert missing.status == 404

    drive(setup.gateway(), scenario)
    [new] = [r.stem for r in setup.records() if r != setup.made.path]
    assert started.read_text() == f"--resume {new}\n"
    assert len(setup.records()) == 2 and setup.made.path.read_bytes() == original
    assert git(work, "rev-parse", "HEAD") == head and not git(work, "stash", "list")
    kinds = [(r["event"], r.get("action"), r.get("status")) for r in audit(tmp_path / "state")]
    assert ("changed", "session.restore", 201) in kinds and ("changed", "session.restore.undo", 200) in kinds


def test_restore_works_where_the_checkout_may_be_published_too(host, work, tmp_path):  # noqa: F811
    """Publishing gives the review a revision of its own; the app sends that one back to restore."""
    herdr, binaries = host
    program(binaries, "sleep 60")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(work, "remote", "set-head", "origin", "main")
    git(work, "checkout", "-q", "-b", "feat/beans")
    setup = Setup(tmp_path, work, herdr)

    async def scenario(client):
        view = await setup.review(client)
        assert "base" in view["publication"] and view["restore"]["available"]
        (work / "untracked.txt").write_text("new\n")
        stale = await setup.restore(client, view, setup.second)
        assert stale.status == 409 and "checkout changed" in (await stale.json())["error"]
        answer = await setup.restore(client, await setup.review(client), setup.second)
        assert answer.status == 201, await answer.text()

    drive(setup.gateway(publish_roots=(work,)), scenario)


def test_nothing_is_restored_or_undone_while_the_checkout_is_published(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    program(binaries, f"exec {herdr.program}")
    setup = Setup(tmp_path, work, herdr)
    gateway = setup.gateway(publish_roots=(work,))

    async def scenario(client):
        async def undo(view, operation):
            return await client.post(f"/v1/panes/{setup.pane}/review/restore/{operation}/undo", json={},
                                     headers={"X-Herdr-Session": view["session_key"]})

        view = await setup.review(client)
        with gateway.publication.alone(work):  # as a publication holds it
            refused = await setup.restore(client, view, setup.second, "conversation_and_files")
            assert refused.status == 409 and "Nothing was changed" in (await refused.json())["error"]
        assert (work / "b.txt").read_text() == "two\n" and len(setup.records()) == 1
        made = await setup.restore(client, view, setup.second, "conversation_and_files")
        assert made.status == 201, await made.text()
        operation = (await made.json())["operation"]
        with gateway.publication.alone(work):
            assert (await undo(view, operation)).status == 409 and not (work / "b.txt").exists()
        assert (await undo(view, operation)).status == 200 and (work / "b.txt").exists()

    drive(gateway, scenario)


def failing_launch(setup_gateway, scenario) -> None:
    from herdr_engineering import terminal_gateway
    previous, terminal_gateway.AGENT_SECONDS = terminal_gateway.AGENT_SECONDS, 5
    try:
        drive(setup_gateway, scenario)
    finally:
        terminal_gateway.AGENT_SECONDS = previous


def test_putting_back_after_a_failed_start_spares_what_was_edited_meanwhile(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    program(binaries, f"echo mine > '{work}/b.txt'\nexit 1")  # someone edits while the agent is starting

    async def scenario(client):
        answer = await setup.restore(client, await setup.review(client), setup.first, "conversation_and_files")
        body = await answer.json()
        assert answer.status == 502 and body["files_left"] == ["b.txt"], body
        assert "b.txt" in body["error"] and "Your files are as before" not in body["error"]
        assert (await setup.review(client))["operations"][0]["undo_available"]

    failing_launch(setup.gateway(), scenario)
    assert (work / "a.txt").read_text() == "one\n" and (work / "b.txt").read_text() == "mine\n"


def test_undo_names_the_edits_it_overwrites_and_keeps_them(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    program(binaries, f"exec {herdr.program}")

    async def undo(client, view, operation):
        answer = await client.post(f"/v1/panes/{setup.pane}/review/restore/{operation}/undo", json={},
                                   headers={"X-Herdr-Session": view["session_key"]})
        assert answer.status == 200, await answer.text()
        return await answer.json()

    async def scenario(client):
        view = await setup.review(client)
        made = await (await setup.restore(client, view, setup.first, "conversation_and_files")).json()
        assert made["overwritten_edits"] == []
        (work / "a.txt").write_text("edited after the restore\n")
        undone = await undo(client, view, made["operation"])
        assert undone["overwritten_edits"] == ["a.txt"] and undone["skipped_files"] == {}
        assert (work / "a.txt").read_text() == "one\n"
        await undo(client, view, undone["operation"])
        assert (work / "a.txt").read_text() == "edited after the restore\n"

    drive(setup.gateway(), scenario)


@pytest.mark.parametrize("starts", [False, True])
def test_a_journal_that_cannot_be_written_is_not_called_no_change(host, work, tmp_path, starts):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    lock = f"for f in '{tmp_path}'/state/session-checkpoints/*/*/; do chmod 500 \"$f\"; done"
    program(binaries, f"{lock}\n" + (f"exec {herdr.program}" if starts else "exit 1"))

    async def scenario(client):
        answer = await setup.restore(client, await setup.review(client), setup.first, "conversation_and_files")
        body = await answer.json()
        assert answer.status == (201 if starts else 502), body
        assert body["operation"] and "journal" in body["warning" if starts else "error"]

    try:
        (drive if starts else failing_launch)(setup.gateway(), scenario)  # a program that starts gets the usual time
    finally:
        for folder in (tmp_path / "state/session-checkpoints").glob("*/*"):
            folder.chmod(0o700)
    assert (work / "a.txt").read_text() == ("original\n" if starts else "one\n")


def test_unreadable_saved_copies_are_not_called_no_change(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    program(binaries, f"rm '{tmp_path}'/state/session-checkpoints/*/*/saved/*.blob\nexit 1")

    async def scenario(client):
        view = await setup.review(client)
        answer = await setup.restore(client, view, setup.first, "conversation_and_files")
        body = await answer.json()
        assert answer.status == 502 and body["operation"] and "could not be put back" in body["error"], body
        undo = await client.post(f"/v1/panes/{setup.pane}/review/restore/{body['operation']}/undo", json={},
                                 headers={"X-Herdr-Session": view["session_key"]})
        assert undo.status == 409 and "Nothing was changed" in (await undo.json())["error"]

    failing_launch(setup.gateway(), scenario)


def test_a_web_page_can_neither_restore_nor_undo(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])

    async def scenario(client):
        view = await setup.review(client)
        for path in ("review/restore", f"review/restore/{'0' * 24}/undo"):
            answer = await client.post(f"/v1/panes/{setup.pane}/{path}", json={},
                                       headers={"X-Herdr-Session": view["session_key"], "Origin": "https://dash.example"})
            assert answer.status == 403, path

    drive(setup.gateway(origins=frozenset({"https://dash.example"})), scenario)  # even one that may read


def test_an_edit_after_the_review_of_a_file_to_restore_makes_it_stale(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    program(binaries, f"exec {herdr.program}")

    async def scenario(client):
        view = await setup.review(client)
        (work / "b.txt").write_text("my edit after the review\n")  # untracked: the checkout's revision does not move
        answer = await setup.restore(client, view, setup.first, "conversation_and_files")
        assert answer.status == 409 and "changed" in (await answer.json())["error"], await answer.text()
        assert (work / "b.txt").read_text() == "my edit after the review\n" and (work / "a.txt").read_text() == "one\n"
        fresh = await setup.restore(client, await setup.review(client), setup.first, "conversation_and_files")
        assert fresh.status == 201, await fresh.text()

    drive(setup.gateway(), scenario)


@pytest.mark.parametrize("partly", [False, True])
def test_an_undo_says_what_it_cannot_put_back(host, work, tmp_path, partly):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    program(binaries, f"exec {herdr.program}")
    third = setup.made.ask("add c", **{"a.txt": True, "b.txt": True})
    setup.made.edit("lib/c.txt", "c\n")
    if partly:
        setup.made.edit("a.txt", "three\n")
    changed = ["a.txt", "lib/c.txt"] if partly else ["lib/c.txt"]

    async def scenario(client):
        view = await setup.review(client)
        made = await (await setup.restore(client, view, third, "conversation_and_files")).json()
        assert sorted(made["restored_files"]) == changed, made
        nested(work, "lib", submodule=True)  # since then the folder became a submodule
        answer = await client.post(f"/v1/panes/{setup.pane}/review/restore/{made['operation']}/undo", json={},
                                   headers={"X-Herdr-Session": view["session_key"]})
        body = await answer.json()
        if partly:
            assert answer.status == 200 and list(body["skipped_files"]) == ["lib/c.txt"], body
            assert body["restored_files"] == ["a.txt"] and (work / "a.txt").read_text() == "three\n"
        else:
            assert answer.status == 409 and "lib/c.txt" in body["error"] and "Nothing was changed" in body["error"], body
        assert (await setup.review(client))["operations"][0]["undo_available"]

    drive(setup.gateway(), scenario)
    assert not (work / "lib/c.txt").exists()


def test_a_gateway_without_restore_says_nothing_about_it(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])

    async def scenario(client):
        assert "restore" not in await setup.review(client)

    drive(setup.gateway(checkpoint_restore=False), scenario)


def test_restore_needs_review_roots(tmp_path):
    raw = {"bind": "100.64.0.8", "users": ["reader"], "checkpoint_restore": True}
    with pytest.raises(GatewayConfigError):
        parse_config(raw, state_dir=tmp_path)
