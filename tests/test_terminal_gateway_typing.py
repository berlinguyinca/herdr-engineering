"""Devices that ask to type: real config files and a real HTTP server; only the tailnet identity lookup is injected."""
from __future__ import annotations

import asyncio
import io
import os
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

pytest.importorskip("aiohttp")

from herdr_engineering import terminal_gateway_cli  # noqa: E402
from herdr_engineering import terminal_gateway_install as gwi  # noqa: E402
from herdr_engineering.fabric_access import Identity  # noqa: E402
from herdr_engineering.terminal_gateway import Gateway, parse_config  # noqa: E402
from herdr_engineering.terminal_gateway_typing import TooManyRequests, TypingRequests  # noqa: E402
from tests.test_terminal_gateway import GUEST, IPAD, PHONE, audit, drive, herdr  # noqa: E402,F401
from tests.test_terminal_gateway_install import CONFIG, home, install, localapi  # noqa: E402,F401

PHONE_NODE = "alice-phone.tail1.ts.net"
IPAD_NODE = "alice-ipad.tail1.ts.net"
LAPTOP_NODE = "alice-laptop.tail1.ts.net"
ASK = "/v1/typing-requests"


def device(n: int) -> Identity:
    return Identity("alice@example.com", (), f"device-{n}.tail1.ts.net")


def installed(tmp_path: Path, **section) -> Path:
    path = tmp_path / "terminal-gateway.yaml"
    body = {"bind": "100.64.0.7", "users": ["alice@example.com"], "control_nodes": [IPAD_NODE],
            "audit_log": str(tmp_path / "audit.jsonl"), "recheck_seconds": 5, **section}
    gwi._write(path, gwi._stamp(yaml.safe_dump({"terminal_gateway": body}, sort_keys=False)), 0o600)
    return path


def nodes(path: Path) -> list[str]:
    return yaml.safe_load(path.read_text())["terminal_gateway"]["control_nodes"]


class Setup:
    """A gateway that serves an installed config, with a clock the test moves and the device that is calling."""

    def __init__(self, tmp_path: Path, *, remember: bool = True, delay: float = 0, **kw) -> None:
        self.tmp = tmp_path
        self.path = installed(tmp_path)
        self.now = 1000.0
        self.current = PHONE
        self.writes: list[str] = []

        def write(node: str) -> frozenset[str]:
            self.writes.append(node)
            time.sleep(delay)
            return gwi.remember_typing(self.path, node, state_dir=tmp_path)

        cfg = parse_config(yaml.safe_load(self.path.read_text())["terminal_gateway"], state_dir=tmp_path)
        self.gateway = Gateway(replace(cfg, bind="127.0.0.1", **kw), whois=lambda ip: self.current,
                               remember=write if remember else None)
        self.gateway.requests = TypingRequests(clock=lambda: self.now)

    def drive(self, scenario) -> None:
        drive(self.gateway, scenario)

    async def ask(self, client, who: Identity = PHONE, status: int = 202) -> dict:
        self.current = who
        response = await client.post(ASK)
        assert response.status == status, await response.text()
        return await response.json()

    async def look(self, client, who: Identity = IPAD) -> dict:
        self.current = who
        response = await client.get(ASK)
        assert response.status == 200
        return await response.json()

    async def answer(self, client, node: str = PHONE_NODE, allow: object = True, who: Identity = IPAD,
                     status: int = 200, **kw) -> dict:
        self.current = who
        response = await client.post(f"{ASK}/{node}", **(kw or {"json": {"allow": allow}}))
        assert response.status == status, await response.text()
        return await response.json()


def test_a_watcher_asks_and_only_those_who_may_type_see_it(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        assert (await s.look(client, PHONE)) == {"state": "none", "requests": []}
        assert await s.ask(client) == {"state": "waiting", "seconds_left": 600}
        assert await s.look(client, PHONE) == {"state": "waiting", "requests": []}
        assert await s.look(client) == {"state": "allowed", "requests": [
            {"node": PHONE_NODE, "user": "Alice@Example.com", "seconds_left": 600}]}
        assert await s.ask(client, IPAD, 200) == {"state": "allowed"}
    s.drive(scenario)
    assert nodes(s.path) == [IPAD_NODE]


def test_allow_counts_at_once_and_is_written_to_the_installed_config(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client)
        assert await s.answer(client) == {"state": "allowed"}
        s.current = PHONE
        assert (await (await client.get("/v1/whoami")).json())["access"] == "control"
        assert await s.look(client) == {"state": "allowed", "requests": []}
        assert (await s.look(client, PHONE))["state"] == "allowed"
    s.drive(scenario)
    assert nodes(s.path) == sorted([IPAD_NODE, PHONE_NODE])
    assert gwi._state(s.path) == "ours" and stat.S_IMODE(s.path.stat().st_mode) == 0o600
    before, after = audit(tmp_path)
    assert (before["action"], before["device"], before["node"]) == ("typing.allow", PHONE_NODE, IPAD.node)
    assert (after["event"], after["status"]) == ("changed", 200)


@pytest.mark.herdr_server
def test_an_open_terminal_stays_open_through_an_approval(herdr, tmp_path):  # noqa: F811
    pane, env = herdr
    s = Setup(tmp_path, recheck_seconds=0.3)
    s.gateway.env = env

    async def scenario(client):
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal")
        assert (await ws.receive_json())["type"] == "ready"
        await s.ask(client)
        await s.answer(client)
        s.current = PHONE
        await asyncio.sleep(1)  # several rechecks
        assert s.gateway.streams == 1
        await ws.close()
    s.drive(scenario)
    assert audit(tmp_path)[-1]["reason"] == "client left"


def test_decline_is_told_to_the_asker_who_may_ask_again(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client)
        assert await s.answer(client, allow=False) == {"state": "declined"}
        assert await s.answer(client, allow=False) == {"state": "declined"}
        await s.answer(client, status=404)
        assert await s.look(client, PHONE) == {"state": "declined", "requests": []}
        assert (await (await client.get("/v1/whoami")).json())["access"] == "observe"
        assert (await s.look(client))["requests"] == []
        await s.ask(client)
        assert (await s.look(client, PHONE))["state"] == "waiting"
    s.drive(scenario)
    assert nodes(s.path) == [IPAD_NODE] and not s.writes
    assert audit(tmp_path)[0]["action"] == "typing.decline"


def test_a_request_ends_after_ten_minutes(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client)
        s.now += 599
        assert (await s.look(client))["requests"][0]["seconds_left"] == 1
        s.now += 1
        assert (await s.look(client))["requests"] == []
        assert (await s.look(client, PHONE))["state"] == "none"
        await s.answer(client, status=404)
    s.drive(scenario)
    assert nodes(s.path) == [IPAD_NODE] and not (tmp_path / "audit.jsonl").exists()


def test_what_is_refused_changes_nothing(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client)
        await s.answer(client, who=PHONE, status=403)
        await s.answer(client, who=device(1), status=403)
        for body in ({}, {"allow": 1}, {"allow": "true"}, {"allow": None}, {"allow": True, "x": 1}, [True], True):
            await s.answer(client, status=400, json=body)
        for data in (b"", b"{", b" " * 5000 + b'{"allow":true}'):
            await s.answer(client, status=400, data=data, headers={"Content-Type": "application/json"})
        # a page of an allowed origin can send a simple request without a preflight; it must not count
        await s.answer(client, status=415, data=b'{"allow":true}', headers={"Content-Type": "text/plain"})
        await s.answer(client, "nobody.tail1.ts.net", status=404)
        await s.answer(client, "nobody.tail1.ts.net", allow=False, status=404)
    s.drive(scenario)
    assert nodes(s.path) == [IPAD_NODE] and not s.writes and not (tmp_path / "audit.jsonl").exists()


def test_a_web_page_cannot_ask(tmp_path):
    s = Setup(tmp_path, origins=frozenset({"https://dash.example"}))

    async def scenario(client):
        assert (await client.post(ASK, headers={"Origin": "https://dash.example"})).status == 403
        assert (await s.look(client))["requests"] == []
    s.drive(scenario)


def test_callers_without_an_allowed_login_get_nothing(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client)
        for who in (GUEST, None, Identity(None, ("tag:dev",), PHONE_NODE)):
            s.current = who
            for method, path in (("GET", ASK), ("POST", ASK), ("POST", f"{ASK}/{PHONE_NODE}")):
                assert (await client.request(method, path, json={"allow": True})).status == 403, (who, method, path)
    s.drive(scenario)
    assert nodes(s.path) == [IPAD_NODE] and not s.writes


def test_a_device_without_a_name_cannot_ask(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client, Identity("alice@example.com", (), None), 403)
        assert (await s.look(client))["requests"] == []
    s.drive(scenario)


def test_the_name_is_the_identitys_and_is_normalised(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        s.current = Identity("alice@example.com", (), "Alice-Phone.Tail1.ts.net.")
        response = await client.post(ASK, json={"node": LAPTOP_NODE, "user": "mallory@example.com"})
        assert response.status == 202
        assert [(r["node"], r["user"]) for r in (await s.look(client))["requests"]] == [(PHONE_NODE, "alice@example.com")]
        await s.answer(client, "ALICE-PHONE.tail1.ts.net.")
    s.drive(scenario)
    assert nodes(s.path) == sorted([IPAD_NODE, PHONE_NODE])


def test_sixteen_devices_may_wait_and_one_counts_once(tmp_path):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client, device(0))
        s.now += 100
        assert (await s.ask(client, device(0)))["seconds_left"] == 500
        for n in range(1, 16):
            await s.ask(client, device(n))
        await s.ask(client, device(16), 429)
        await s.ask(client, device(3))
        assert len((await s.look(client))["requests"]) == 16
        s.now += 500  # the first one has expired
        await s.ask(client, device(16))
    s.drive(scenario)


def test_a_config_edited_by_hand_is_not_changed(tmp_path):
    s = Setup(tmp_path)
    s.path.write_text(s.path.read_text() + "# mine\n")
    edited = s.path.read_text()

    async def scenario(client):
        await s.ask(client)
        assert "error" in await s.answer(client, status=409)
        assert (await (await client.get("/v1/whoami")).json())["access"] == "control"
        assert (await s.look(client, PHONE))["state"] == "waiting"
    s.drive(scenario)
    assert s.path.read_text() == edited and s.gateway.cfg.control_nodes == {IPAD_NODE}
    assert audit(tmp_path)[-1]["status"] == 409


def test_nothing_changes_without_an_audit_record(tmp_path):
    s = Setup(tmp_path)
    (tmp_path / "audit.jsonl").mkdir()
    before = s.path.read_text()

    async def scenario(client):
        await s.ask(client)
        await s.answer(client, status=503)
        await s.answer(client, allow=False, status=503)
        assert (await s.look(client, PHONE))["state"] == "waiting"
        assert (await (await client.get("/v1/whoami")).json())["access"] == "observe"
    s.drive(scenario)
    assert s.path.read_text() == before and not s.writes


def test_an_approval_keeps_what_allow_changed_while_the_gateway_ran(home):  # noqa: F811
    api = localapi("ts.sock", peers=["alice-laptop", "alice-ipad"])
    try:
        install(home, "ts.sock", allow_typing=[IPAD_NODE])
        path = home / CONFIG
        current = [PHONE]
        cfg = parse_config(yaml.safe_load(path.read_text())["terminal_gateway"], state_dir=home)
        gateway = Gateway(replace(cfg, bind="127.0.0.1"), whois=lambda ip: current[0],
                          remember=lambda node: gwi.remember_typing(path, node, state_dir=home))

        async def scenario(client):
            assert (await client.post(ASK)).status == 202
            await asyncio.to_thread(gwi.set_typing, home, ["alice-laptop"], add=True, platform="linux", yes=True,
                                    activate=False, command=[sys.executable, "-m", "herdr_engineering.cli"],
                                    out=io.StringIO())
            current[0] = IPAD
            assert (await client.post(f"{ASK}/{PHONE_NODE}", json={"allow": True})).status == 200
        drive(gateway, scenario)
    finally:
        api.shutdown()
        api.server_close()
    assert nodes(path) == sorted([IPAD_NODE, LAPTOP_NODE, PHONE_NODE]) and gwi._state(path) == "ours"
    assert gateway.cfg.control_nodes == {IPAD_NODE, LAPTOP_NODE, PHONE_NODE}


def test_a_command_waiting_at_its_prompt_does_not_undo_an_approval(home):  # noqa: F811
    api = localapi("ts.sock", peers=["alice-laptop", "alice-ipad"])

    class Prompt(io.StringIO):
        def isatty(self) -> bool:
            return True

        def readline(self, *_) -> str:  # the approval arrives while the person reads the question
            gwi.remember_typing(home / CONFIG, PHONE_NODE, state_dir=home)
            return "y\n"
    try:
        install(home, "ts.sock", allow_typing=[IPAD_NODE])
        with pytest.raises(gwi.InstallError, match="changed meanwhile"):
            gwi.set_typing(home, ["alice-laptop"], add=True, platform="linux", activate=False, stdin=Prompt(), out=io.StringIO(),
                           command=[sys.executable, "-m", "herdr_engineering.cli"])
    finally:
        api.shutdown()
        api.server_close()
    assert nodes(home / CONFIG) == sorted([IPAD_NODE, PHONE_NODE])


@pytest.mark.parametrize("second", [True, False])
def test_two_answers_at_once_write_once_and_neither_fails(tmp_path, second):
    s = Setup(tmp_path, delay=0.3)

    async def scenario(client):
        await s.ask(client)
        s.current = IPAD
        first = asyncio.create_task(client.post(f"{ASK}/{PHONE_NODE}", json={"allow": True}))
        while not s.writes:
            await asyncio.sleep(0.01)
        other = await client.post(f"{ASK}/{PHONE_NODE}", json={"allow": second})
        for response in (await first, other):
            assert response.status == 200 and await response.json() == {"state": "allowed"}
    s.drive(scenario)
    assert s.writes == [PHONE_NODE] and [r["event"] for r in audit(tmp_path)] == ["change", "changed"]


@pytest.mark.parametrize(("happens", "status"), [("revoked", 403), ("removed", 403), ("expired", 404), ("user_gone", 404)])
def test_an_approval_that_waited_checks_again(tmp_path, happens, status):
    s = Setup(tmp_path)

    async def scenario(client):
        await s.ask(client)
        s.current = IPAD
        async with s.gateway._changes:
            task = asyncio.create_task(client.post(f"{ASK}/{PHONE_NODE}", json={"allow": True}))
            while not s.gateway._changes._waiters:
                await asyncio.sleep(0.01)
            if happens == "revoked":
                s.current = PHONE
            elif happens == "removed":
                s.current = None
            elif happens == "expired":
                s.now += 600
            else:
                s.gateway.cfg = replace(s.gateway.cfg, users=frozenset({"bob@example.com"}))
                s.current = Identity("bob@example.com", (), IPAD_NODE)
        assert (await task).status == status
    s.drive(scenario)
    assert not s.writes and nodes(s.path) == [IPAD_NODE] and not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize("remember", [True, False])
def test_the_overview_says_whether_a_device_can_ask(tmp_path, remember):
    stub = tmp_path / "herdr"
    stub.write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps({{'result': {{'snapshot': {{}}}}}}))\n")
    stub.chmod(0o755)
    s = Setup(tmp_path, remember=remember, herdr_bin=str(stub))

    async def scenario(client):
        found = await (await client.get("/v1/overview")).json()
        assert ("typing_requests_v1" in found["features"]) is remember
        if not remember:
            assert "error" in await s.ask(client, status=409)
            assert await s.look(client) == {"state": "allowed", "requests": []}
            assert await s.ask(client, IPAD, 200) == {"state": "allowed"}
    s.drive(scenario)


def test_requests_in_memory(tmp_path):
    now = [0.1]
    requests = TypingRequests(clock=lambda: now[0])
    assert requests.ask(PHONE) == 600 and requests.state(PHONE_NODE) == "waiting"
    assert requests.take(PHONE_NODE) == PHONE and requests.take(PHONE_NODE) is None
    requests.decline(PHONE_NODE)  # nothing waits: nothing to decline
    assert requests.state(PHONE_NODE) == "none" and requests.waiting() == []
    requests.ask(PHONE)
    requests.decline(PHONE_NODE)
    assert requests.state(PHONE_NODE) == "declined" and requests.get(PHONE_NODE) is None
    now[0] += 600
    assert requests.state(PHONE_NODE) == "none"
    for n in range(16):
        requests.ask(device(n))
    with pytest.raises(TooManyRequests):
        requests.ask(PHONE)


def test_remember_typing_changes_only_the_typing_list(tmp_path):
    path = installed(tmp_path, hosts=["bender.tail1.ts.net"])
    before = yaml.safe_load(path.read_text())["terminal_gateway"]
    found = gwi.remember_typing(path, "Alice-Phone.tail1.ts.net.", state_dir=tmp_path)
    assert found == {IPAD_NODE, PHONE_NODE}
    after = yaml.safe_load(path.read_text())["terminal_gateway"]
    assert after == {**before, "control_nodes": sorted(found)}
    assert gwi._state(path) == "ours" and stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("how", ["absent", "edited", "foreign", "short_name", "unwritable"])
def test_remember_typing_refuses_what_it_cannot_change(tmp_path, how):
    path = installed(tmp_path)
    if how == "absent":
        path.unlink()
    elif how == "edited":
        path.write_text(path.read_text() + "# mine\n")
    elif how == "foreign":
        path.write_text(path.read_text().partition("\n")[2])
    elif how == "unwritable":
        (tmp_path / f".{path.name}.{os.getpid()}").mkdir()
    before = path.read_text() if path.exists() else None
    with pytest.raises(gwi.InstallError):
        gwi.remember_typing(path, "phone" if how == "short_name" else PHONE_NODE, state_dir=tmp_path)
    assert (path.read_text() if path.exists() else None) == before


def test_the_command_line_remembers_only_in_one_config_of_installs(tmp_path, monkeypatch):
    path = installed(tmp_path)
    other = tmp_path / "other.yaml"
    other.write_text("version: 1\n")
    for env in (None, "", str(other), str(tmp_path / "missing.yaml"), f"{path}{os.pathsep}{other}"):
        if env is None:
            monkeypatch.delenv("HERDR_ENGINEERING_CONFIG", raising=False)
        else:
            monkeypatch.setenv("HERDR_ENGINEERING_CONFIG", env)
        assert terminal_gateway_cli._remember(tmp_path) is None, env
    monkeypatch.setenv("HERDR_ENGINEERING_CONFIG", str(path))
    remember = terminal_gateway_cli._remember(tmp_path)
    assert remember is not None and remember(PHONE_NODE) == {IPAD_NODE, PHONE_NODE}
    assert nodes(path) == sorted([IPAD_NODE, PHONE_NODE])
