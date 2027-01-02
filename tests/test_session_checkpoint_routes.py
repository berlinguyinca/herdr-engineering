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
    def __init__(
        self, tmp_path: Path, root: Path, herdr, *, agent: str = "claude", state: str = "idle"
    ) -> None:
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
        self.pane = run("workspace", "create", "--cwd", str(root), "--no-focus")["result"][
            "root_pane"
        ]["pane_id"]
        self.report(agent, state)

    def report(self, agent: str, state: str) -> None:
        """The state first: once the agent's own integration reported the session, Herdr takes states from it alone."""
        source = f"herdr:{agent}"
        self.herdr._herdr(
            "pane",
            "report-agent",
            self.pane,
            "--source",
            "test",
            "--agent",
            agent,
            "--state",
            state,
        )
        self.herdr._herdr(
            "pane",
            "report-agent-session",
            self.pane,
            "--source",
            source,
            "--agent",
            agent,
            "--agent-session-id",
            SID,
        )

    def gateway(self, **kw) -> Gateway:
        cfg = config(
            self.tmp / "state", **{"review_roots": (self.root,), "checkpoint_restore": True, **kw}
        )
        return Gateway(cfg, env=self.env, whois=lambda ip: IPAD if ip == "127.0.0.2" else PHONE)

    async def review(self, client) -> dict:
        answer = await client.get(f"/v1/panes/{self.pane}/review")
        assert answer.status == 200, await answer.text()
        return await answer.json()

    async def restore(self, client, view: dict, message: str, mode: str = "conversation", **change):
        point = next(p for p in view["checkpoints"] if p["id"].startswith(message))
        body = {
            "checkpoint_id": point["id"],
            "mode": mode,
            "revision": view["revision"],
            **change.pop("body", {}),
        }
        return await client.post(
            f"/v1/panes/{self.pane}/review/restore",
            json=body,
            headers={"X-Herdr-Session": change.pop("session", view["session_key"])},
        )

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
            (Path(isolated.env["HOME"]) / profile).write_text(
                f"PATH={binaries}:/usr/bin:/bin\nexport PATH\n"
            )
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
        assert view["restore"]["available"] and view["restore"]["modes"] == ["conversation"]
        assert [p["message"] for p in view["checkpoints"]] == ["change a", "add b"]
        assert "+one" in view["checkpoints"][0]["diff"] and "+two" in view["checkpoints"][1]["diff"]
        assert "restore_v1" in (await (await client.get("/v1/overview")).json())["features"]
        for wrong, status in (
            (dict(session="other"), 409),
            (dict(body={"revision": "old"}), 409),
            (dict(body={"mode": "files"}), 400),
            (dict(body={"project_id": "wrong", "session_id": "other"}), 409),
            (dict(body={"path": "/etc"}), 400),
        ):
            answer = await setup.restore(client, view, setup.second, **wrong)
            assert answer.status == status, (wrong, await answer.text())
        setup.made.ask("one more", **{"a.txt": True, "b.txt": True})  # the conversation went on
        stale = await setup.restore(client, view, setup.second)
        assert stale.status == 409 and "changed" in (await stale.json())["error"]

    drive(setup.gateway(), scenario)
    assert setup.records() == [setup.made.path] and setup.made.path.read_bytes().startswith(
        original
    )
    assert (work / "a.txt").read_text() == "one\n" and (work / "b.txt").read_text() == "two\n"


def test_a_busy_agent_is_left_alone(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0], state="working")

    async def scenario(client):
        answer = await setup.restore(
            client, await setup.review(client), setup.second, "conversation_and_files"
        )
        assert answer.status == 409 and "idle" in (await answer.json())["error"]

    drive(setup.gateway(), scenario)
    assert setup.records() == [setup.made.path] and (work / "b.txt").exists()


def test_files_are_left_alone_while_another_agent_works_in_the_checkout(host, work, tmp_path):  # noqa: F811
    herdr, _ = host
    setup = Setup(tmp_path, work, herdr)
    made = json.loads(herdr._herdr("workspace", "create", "--cwd", str(work), "--no-focus").stdout)
    herdr._herdr(
        "pane",
        "report-agent",
        made["result"]["root_pane"]["pane_id"],
        "--source",
        "test",
        "--agent",
        "claude",
        "--state",
        "working",
    )

    async def scenario(client):
        answer = await setup.restore(
            client, await setup.review(client), setup.second, "conversation_and_files"
        )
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
        assert view["restore"] == {
            "available": False,
            "reason": "This agent has no conversation that can be restored.",
        }
        assert "checkpoints" not in view

    drive(setup.gateway(), scenario)


def test_restore_opens_the_earlier_conversation_and_does_not_touch_files(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    started = program(
        binaries, f"exec {herdr.program}"
    )  # the repository's program that Herdr takes for Claude Code
    head = git(work, "rev-parse", "HEAD")
    original = setup.made.path.read_bytes()

    async def scenario(client):
        view = await setup.review(client)
        answer = await setup.restore(client, view, setup.second)
        body = await answer.json()
        assert answer.status == 201, body
        assert body["pane_id"] != setup.pane and body["restored_files"] == []
        assert (work / "b.txt").exists() and (work / "a.txt").read_text() == "one\n"
        again = await setup.restore(client, view, setup.second)
        assert again.status == 409 and (await again.json())["operation"] == body["operation"]
        now = await setup.review(client)
        assert now["checkpoints"][0]["id"] != view["checkpoints"][0]["id"]
        assert not now["operations"][0]["undo_available"]
        (work / "a.txt").write_text(
            "edited later\n"
        )  # the restore did not change it, so undoing must not either
        undo = await client.post(
            f"/v1/panes/{setup.pane}/review/restore/{body['operation']}/undo",
            json={},
            headers={"X-Herdr-Session": view["session_key"]},
        )
        assert undo.status == 409, await undo.text()
        assert (work / "b.txt").read_text() == "two\n" and (
            work / "a.txt"
        ).read_text() == "edited later\n"
        missing = await client.post(
            f"/v1/panes/{setup.pane}/review/restore/{'0' * 24}/undo",
            json={},
            headers={"X-Herdr-Session": view["session_key"]},
        )
        assert missing.status == 404

    drive(setup.gateway(), scenario)
    [new] = [r.stem for r in setup.records() if r != setup.made.path]
    assert started.read_text() == f"--resume {new}\n"
    assert len(setup.records()) == 2 and setup.made.path.read_bytes() == original
    assert git(work, "rev-parse", "HEAD") == head and not git(work, "stash", "list")
    kinds = [(r["event"], r.get("action"), r.get("status")) for r in audit(tmp_path / "state")]
    assert ("changed", "session.restore", 201) in kinds and (
        "changed",
        "session.restore.undo",
        409,
    ) in kinds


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


def test_a_web_page_can_neither_restore_nor_undo(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])

    async def scenario(client):
        view = await setup.review(client)
        for path in ("review/restore", f"review/restore/{'0' * 24}/undo"):
            answer = await client.post(
                f"/v1/panes/{setup.pane}/{path}",
                json={},
                headers={"X-Herdr-Session": view["session_key"], "Origin": "https://dash.example"},
            )
            assert answer.status == 403, path

    drive(
        setup.gateway(origins=frozenset({"https://dash.example"})), scenario
    )  # even one that may read


def test_an_edit_after_the_review_of_a_file_to_restore_makes_it_stale(host, work, tmp_path):  # noqa: F811
    herdr, binaries = host
    setup = Setup(tmp_path, work, herdr)
    program(binaries, f"exec {herdr.program}")

    async def scenario(client):
        view = await setup.review(client)
        (work / "b.txt").write_text(
            "my edit after the review\n"
        )  # untracked: the checkout's revision does not move
        answer = await setup.restore(client, view, setup.first, "conversation_and_files")
        assert answer.status == 409 and "changed" in (await answer.json())["error"], (
            await answer.text()
        )
        assert (work / "b.txt").read_text() == "my edit after the review\n" and (
            work / "a.txt"
        ).read_text() == "one\n"
        fresh = await setup.restore(
            client, await setup.review(client), setup.first, "conversation_and_files"
        )
        assert fresh.status == 409 and "exclusive" in (await fresh.json())["error"], (
            await fresh.text()
        )

    drive(setup.gateway(), scenario)


def test_a_gateway_without_restore_says_nothing_about_it(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])

    async def scenario(client):
        assert "restore" not in await setup.review(client)

    drive(setup.gateway(checkpoint_restore=False), scenario)


def test_restore_needs_review_roots(tmp_path):
    raw = {"bind": "100.64.0.8", "users": ["reader"], "checkpoint_restore": True}
    with pytest.raises(GatewayConfigError):
        parse_config(raw, state_dir=tmp_path)


def test_scoped_receipt_survives_gateway_restart(host, work, tmp_path):  # noqa: F811
    from uuid import uuid4

    setup = Setup(tmp_path, work, host[0])
    identifier = str(uuid4())
    url = f"/v1/panes/{setup.pane}/review/outcomes/{identifier}"
    headers = {}

    async def send(client):
        view = await setup.review(client)
        headers["X-Herdr-Session"] = view["session_key"]
        features = (await (await client.get("/v1/overview")).json())["features"]
        assert "review_outcomes_v1" in features
        assert (await client.get(url)).status == 409
        assert (await (await client.get(url, headers=headers)).json()) == {
            "state": "unknown",
            "request_id": identifier,
            "session_key": view["session_key"],
        }
        refused = await setup.restore(
            client, view, setup.first, body={"request_id": identifier, "revision": "stale"}
        )
        assert refused.status == 409

    async def check(client):
        answer = await client.get(url, headers=headers)
        assert answer.headers["Cache-Control"] == "no-store"
        data = await answer.json()
        assert data["action"] == "restore" and data["state"] == "refused"
        assert "fingerprint" not in data and "checkout changed" in data["error"]

    async def revoked(client):
        assert (await client.get(url, headers=headers)).status == 403

    drive(setup.gateway(), send)
    drive(setup.gateway(), check)
    drive(setup.gateway(), revoked, source="127.0.0.3")


def test_review_capabilities_are_independent(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])
    features = {"restore_v1", "draft_pr_v1", "session_review_v1", "review_outcomes_v1"}
    for restore, publish in [(False, False), (True, False), (False, True), (True, True)]:
        gateway = setup.gateway(
            checkpoint_restore=restore, publish_roots=(work,) if publish else ()
        )

        async def check(client):
            advertised = set((await (await client.get("/v1/overview")).json())["features"])
            expected = {"session_review_v1", "review_outcomes_v1"}
            if restore:
                expected.add("restore_v1")
            if publish:
                expected.update(gateway.publication.features())
            assert advertised & features == expected
            view = await setup.review(client)
            assert ("restore" in view) == restore
            assert ("publication" in view) == publish
            if not restore:
                assert (
                    await client.post(f"/v1/panes/{setup.pane}/review/restore", json={})
                ).status == 404
            if not publish:
                assert (
                    await client.post(f"/v1/panes/{setup.pane}/review/publish", json={})
                ).status == 404

        drive(gateway, check)

    async def none(client):
        advertised = (await (await client.get("/v1/overview")).json())["features"]
        assert not features.intersection(advertised)
        assert (await client.get(f"/v1/panes/{setup.pane}/review")).status == 404

    gateway = setup.gateway(review_roots=(), checkpoint_restore=False)
    drive(gateway, none)


def test_keyboard_verification_cannot_join_an_earlier_snapshot(host, work, tmp_path):  # noqa: F811
    import asyncio
    from uuid import uuid4

    setup = Setup(tmp_path, work, host[0])
    gateway = setup.gateway()
    headers = {"X-Herdr-Fresh": "keyboard"}

    async def scenario(client):
        def key(body):
            return next(p["session_key"] for p in body["panes"] if p["pane_id"] == setup.pane)

        # Hold the real session reader after Herdr has returned the original snapshot.
        # Its replacement has no transcript, so it needs no session cache lock.
        gateway.sessions._lock.acquire()
        old = asyncio.create_task(client.get("/v1/overview"))
        try:
            async with asyncio.timeout(8):
                while ("claude", SID) not in gateway.sessions._paths:
                    await asyncio.sleep(0.01)
            await asyncio.to_thread(
                setup.herdr._herdr,
                "pane",
                "report-agent-session",
                setup.pane,
                "--source",
                "herdr:claude",
                "--agent",
                "claude",
                "--agent-session-id",
                str(uuid4()),
                "--session-start-source",
                "clear",
            )
            live = next(
                pane
                for pane in (await gateway._snapshot())["panes"]
                if pane["pane_id"] == setup.pane
            )
            assert live["agent_session"]["value"] != SID
            fresh = await asyncio.wait_for(client.get("/v1/overview", headers=headers), timeout=12)
            assert not old.done()
        finally:
            gateway.sessions._lock.release()
            original = await (await old).json()
        assert fresh.status == 200
        assert fresh.headers["Cache-Control"] == "no-store"
        assert fresh.headers["X-Herdr-Fresh"] == "keyboard"
        assert "keyboard_fresh_v1" in original["features"]
        assert key(original) != key(await fresh.json())
        assert (await client.get("/v1/overview", headers={"X-Herdr-Fresh": "other"})).status == 400

    async def observe(client):
        ordinary = await (await client.get("/v1/overview")).json()
        assert "keyboard_fresh_v1" not in ordinary["features"]
        assert (await client.get("/v1/overview", headers=headers)).status == 403

    drive(gateway, scenario)
    drive(setup.gateway(), observe, source="127.0.0.3")


def test_file_snapshots_require_explicit_separate_storage(tmp_path):
    raw = {
        "users": ["reader"],
        "bind": "100.64.0.8",
        "review_roots": [str(tmp_path / "repo")],
        "checkpoint_restore": True,
    }
    assert not parse_config(raw, state_dir=tmp_path).checkpoint_file_snapshots
    enabled = {**raw, "checkpoint_file_snapshots": True}
    assert parse_config(enabled, state_dir=tmp_path / "private").checkpoint_file_snapshots
    for bad in (
        {**enabled, "checkpoint_restore": False},
        {**enabled, "checkpoint_file_snapshots": 1},
        {**enabled, "audit_log": str(tmp_path / "repo" / "audit.log")},
    ):
        with pytest.raises(GatewayConfigError):
            parse_config(bad, state_dir=tmp_path / "private")


def test_historical_snapshot_http_round_trip(host, work, tmp_path):  # noqa: F811
    from uuid import uuid4

    setup = Setup(tmp_path, work, host[0])
    gateway = setup.gateway(checkpoint_file_snapshots=True)
    request_id = str(uuid4())

    async def scenario(client):
        view = await setup.review(client)
        assert "file_snapshot_v1" in (await (await client.get("/v1/overview")).json())["features"]
        assert view["checkpoints"][0]["snapshot"]["files"] == ["a.txt"]
        for bad in (
            {},
            {"request_id": request_id},
            {"confirmed": True},
            {"request_id": request_id, "confirmed": False},
        ):
            response = await setup.restore(client, view, setup.first, "file_snapshot", body=bad)
            assert response.status == 400
        body = {"request_id": request_id, "confirmed": True}
        response = await setup.restore(client, view, setup.first, "file_snapshot", body=body)
        assert response.status == 201
        result = await response.json()
        assert "pane_id" not in result and result["restored_files"] == ["a.txt"]
        saved = Path(result["snapshot_path"])
        assert (saved / "a.txt").read_text() == "original\n"
        assert (
            await (
                await setup.restore(client, view, setup.first, "file_snapshot", body=body)
            ).json()
        ) == result
        op = (await setup.review(client))["operations"][0]
        assert op["undo_available"] and op["snapshot_path"] == str(saved)
        headers = {"X-Herdr-Session": view["session_key"]}
        url = f"/v1/panes/{setup.pane}/review/restore/{op['id']}/undo"
        assert (await client.post(url, json={}, headers=headers)).status == 400
        headers["X-Herdr-Request-ID"] = str(uuid4())
        undone = await client.post(url, json={}, headers=headers)
        assert undone.status == 200
        answer = await undone.json()
        assert (
            not saved.exists()
            and (Path(answer["snapshot_path"]) / "a.txt").read_text() == "original\n"
        )
        assert (await (await client.post(url, json={}, headers=headers)).json()) == answer
        assert (work / "a.txt").read_text() == "one\n"
        assert (await setup.review(client))["operations"][0]["status"] == "archived"

    drive(gateway, scenario)
    assert setup.records() == [setup.made.path]
