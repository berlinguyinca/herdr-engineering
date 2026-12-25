"""Terminal gateway (ADR-0009). The stream tests drive a real isolated Herdr; only the tailnet identity lookup is faked."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from aiohttp import WSMsgType, WSServerHandshakeError  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from herdr_engineering.fabric_access import Identity  # noqa: E402
from herdr_engineering.terminal_gateway import (  # noqa: E402
    CLOSE_REVOKED,
    Gateway,
    GatewayConfig,
    GatewayConfigError,
    access_level,
    control_command,
    parse_config,
)
from tests.handoff_controller_herdr import isolated_herdr  # noqa: E402

IPAD = Identity("alice@example.com", (), "alice-ipad.tail1.ts.net")
PHONE = Identity("Alice@Example.com", (), "alice-phone.tail1.ts.net")
GUEST = Identity("guest@other.org", (), "alice-ipad.tail1.ts.net")
RAW = {"users": ["alice@example.com"], "control_nodes": ["alice-ipad.tail1.ts.net"], "bind": "100.64.0.7"}


def config(tmp_path: Path, **kw) -> GatewayConfig:
    return GatewayConfig(**{"users": frozenset({"alice@example.com"}), "control_nodes": frozenset({"alice-ipad.tail1.ts.net"}),
                            "bind": "127.0.0.1", "audit_log": tmp_path / "audit.jsonl", **kw})


def drive(gateway: Gateway, scenario) -> None:
    async def main() -> None:
        async with TestClient(TestServer(gateway.app())) as client:
            await asyncio.wait_for(scenario(client), 60)
    asyncio.run(main())


def audit(tmp_path: Path) -> list[dict]:
    return [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]


async def read_until(ws, needle: bytes) -> tuple[bytes, list[dict]]:
    out, texts = b"", []
    async with asyncio.timeout(15):
        while needle not in out:
            msg = await ws.receive()
            if msg.type == WSMsgType.BINARY:
                out += msg.data
            elif msg.type == WSMsgType.TEXT:
                texts.append(json.loads(msg.data))
            else:
                raise AssertionError(f"stream ended ({msg}); texts={texts}")
    return out, texts


async def read_closed(ws) -> dict:
    async with asyncio.timeout(15):
        while True:
            msg = await ws.receive()
            if msg.type == WSMsgType.TEXT and (data := json.loads(msg.data))["type"] == "closed":
                return data
            assert msg.type in (WSMsgType.TEXT, WSMsgType.BINARY), msg


# ------------------------------------------------------------------------------------------------ configuration and access
def test_config_defaults_to_nobody_typing(tmp_path):
    cfg = parse_config({"users": ["Alice@Example.com"], "bind": "100.64.0.7"}, state_dir=tmp_path)
    assert access_level(cfg, IPAD) == "observe"


@pytest.mark.parametrize("raw", [
    None, {}, {**RAW, "users": []}, {**RAW, "users": "alice@example.com"}, {**RAW, "control_node": ["x.y"]},
    {**RAW, "control_nodes": ["alice-ipad"]}, {**RAW, "bind": "0.0.0.0"}, {**RAW, "bind": "192.168.1.4"}, {**RAW, "bind": "::"},
    {**RAW, "bind": "127.0.0.1"}, {**RAW, "bind": None}, {**RAW, "tls_cert": "/c.pem"}, {**RAW, "port": True},
    {**RAW, "recheck_seconds": 0}, {**RAW, "herdr_session": "--remote"},
])
def test_unsafe_or_misspelt_config_is_refused(raw, tmp_path):
    with pytest.raises(GatewayConfigError):
        parse_config(raw, state_dir=tmp_path)


@pytest.mark.parametrize(("ident", "level"), [
    (IPAD, "control"), (PHONE, "observe"), (GUEST, None), (None, None), (Identity(None, ("tag:dev",), "alice-ipad.tail1.ts.net"), None)])
def test_typing_needs_both_the_user_and_the_device(ident, level, tmp_path):
    assert access_level(parse_config(RAW, state_dir=tmp_path), ident) == level


@pytest.mark.parametrize("text", [
    "[]", "nope", '{"type":"terminal.input","text":"x"}', '{"type":"resize","cols":0,"rows":5}', '{"type":"resize","cols":true,"rows":5}',
    '{"type":"scroll","direction":"left","lines":1}', '{"type":"mouse","action":"down","column":1}'])
def test_malformed_control_messages_are_refused(text):
    with pytest.raises(ValueError):
        control_command(text)


def test_only_known_fields_reach_herdr():
    assert control_command('{"type":"resize","cols":80,"rows":24,"extra":1}') == {"type": "terminal.resize", "cols": 80, "rows": 24}


# ------------------------------------------------------------------------------------------------------- refusals over HTTP
def test_unidentified_callers_get_nothing(tmp_path):
    def broken(ip):
        raise OSError("tailscaled down")

    async def refused(client):
        for path in ("/v1/whoami", "/v1/panes", "/v1/panes/w1:p1/terminal"):
            assert (await client.get(path, headers={"X-Forwarded-For": "100.64.0.1", "Tailscale-User-Login": "alice@example.com"})).status == 403
    for whois in (lambda ip: None, lambda ip: GUEST, broken):
        drive(Gateway(config(tmp_path), whois=whois), refused)
    assert not (tmp_path / "audit.jsonl").exists()


def test_foreign_origins_and_host_names_are_refused(tmp_path):
    async def scenario(client):
        assert (await client.get("/v1/whoami", headers={"Origin": "https://evil.example"})).status == 403
        assert (await client.get("/v1/whoami", headers={"Host": "evil.example"})).status == 403
        ok = await client.get("/v1/whoami", headers={"Origin": "https://dash.example"})
        assert ok.status == 200 and ok.headers["Access-Control-Allow-Origin"] == "https://dash.example"
        assert await ok.json() == {"user": IPAD.user, "node": IPAD.node, "access": "control"}
        with pytest.raises(WSServerHandshakeError):
            await client.ws_connect("/v1/panes/w1:p1/terminal", origin="https://evil.example")
    drive(Gateway(config(tmp_path, origins=frozenset({"https://dash.example"})), whois=lambda ip: IPAD), scenario)


def test_bad_requests_and_watch_only_devices_never_start_herdr(tmp_path):
    gateway = Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: PHONE)

    async def scenario(client):
        for query, status in {"mode=control": 403, "mode=both": 400, "cols=0": 400, "rows=x": 400, "takeover=1": 400, "mode=observe": 426}.items():
            assert (await client.get(f"/v1/panes/w1:p1/terminal?{query}")).status == status, query
        assert (await client.get("/v1/panes/--takeover/terminal")).status == 400
    drive(gateway, scenario)
    assert not (tmp_path / "audit.jsonl").exists() and gateway.streams == 0


def test_no_terminal_without_an_audit_record(tmp_path):
    (tmp_path / "audit.jsonl").mkdir()
    gateway = Gateway(config(tmp_path), whois=lambda ip: IPAD)

    async def scenario(client):
        with pytest.raises(WSServerHandshakeError) as refused:
            await client.ws_connect("/v1/panes/w1:p1/terminal")
        assert refused.value.status == 503
    drive(gateway, scenario)
    assert gateway.streams == 0


# -------------------------------------------------------------------------------------------------------------- real Herdr
@pytest.fixture
def herdr():
    with isolated_herdr("terminal-gateway") as h:
        def run(*args: str) -> dict:
            out = subprocess.run(["herdr", *args], env=h.env, cwd=h.root, capture_output=True, text=True, timeout=20, check=True).stdout
            return json.loads(out)["result"]
        socket = os.path.relpath(h.root / "s.sock")  # the server's own path is relative to its root; stay short of the 108-byte limit
        env = {**h.env, "HERDR_SOCKET_PATH": socket}
        pane = run("workspace", "create", "--cwd", str(h.root))["root_pane"]["pane_id"]
        yield pane, env


@pytest.mark.herdr_server
def test_type_resize_and_release_on_a_real_pane(herdr, tmp_path):
    pane, env = herdr
    gateway = Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env)
    typed = [b"clear; echo A$((6*7))B; stty size\r", b"clear; stty size\r"]

    async def scenario(client):
        assert pane in [p["pane_id"] for p in (await (await client.get("/v1/panes")).json())["panes"]]
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control&cols=60&rows=20")
        await ws.send_bytes(typed[0])
        _, texts = await read_until(ws, b"20 60")
        assert texts[0] == {"type": "ready", "pane": pane, "mode": "control"} and {"type": "size", "cols": 60, "rows": 20} in texts
        await ws.send_json({"type": "resize", "cols": 90, "rows": 30})
        await ws.send_bytes(typed[1])
        await read_until(ws, b"30 90")
        await ws.send_json({"type": "release"})
        assert (await read_closed(ws))["reason"] == "detached"
        await ws.close()
        assert pane in [p["pane_id"] for p in (await (await client.get("/v1/panes")).json())["panes"]]
    drive(gateway, scenario)
    opened, closed = audit(tmp_path)
    assert (opened["event"], opened["node"], opened["mode"]) == ("open", IPAD.node, "control")
    assert closed["event"] == "close" and closed["input_bytes"] == sum(map(len, typed)) and "echo" not in json.dumps([opened, closed])
    assert stat.S_IMODE((tmp_path / "audit.jsonl").stat().st_mode) == 0o600 and gateway.streams == 0


@pytest.mark.herdr_server
def test_watchers_see_output_but_cannot_type(herdr, tmp_path):
    pane, env = herdr

    async def scenario(client):
        ipad = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control")
        watcher = await client.ws_connect(f"/v1/panes/{pane}/terminal")
        await ipad.send_bytes(b"clear; echo A$((6*7))B\r")
        await read_until(watcher, b"A42B")
        await watcher.send_bytes(b"touch typed-by-watcher\r")
        assert "watch-only" in (await read_closed(watcher))["reason"]
        await ipad.send_bytes(b"clear; test -e typed-by-watcher || echo Z$((9*11))Y\r")
        await read_until(ipad, b"Z99Y")  # shares no cell with A42B: Herdr sends only the cells that changed
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)


@pytest.mark.herdr_server
def test_second_controller_needs_takeover(herdr, tmp_path):
    pane, env = herdr

    async def scenario(client):
        url = f"/v1/panes/{pane}/terminal?mode=control"
        first = await client.ws_connect(url)
        await first.send_bytes(b"echo A$((6*7))B\r")
        await read_until(first, b"A42B")
        assert "--takeover" in (await read_closed(await client.ws_connect(url)))["reason"]
        second = await client.ws_connect(url + "&takeover=1")
        assert "taken over" in (await read_closed(first))["reason"]
        await second.send_bytes(b"echo C$((6*7))D\r")
        await read_until(second, b"C42D")
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)


@pytest.mark.herdr_server
def test_revoking_a_device_ends_its_open_terminal(herdr, tmp_path):
    pane, env = herdr
    current = [IPAD]

    async def scenario(client):
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control")
        await ws.send_bytes(b"echo A$((6*7))B\r")
        await read_until(ws, b"A42B")
        current[0] = PHONE  # still an allowed user, no longer an approved device
        assert "revoked" in (await read_closed(ws))["reason"]
        await ws.receive()
        assert ws.close_code == CLOSE_REVOKED
    drive(Gateway(config(tmp_path, recheck_seconds=0.3), whois=lambda ip: current[0], env=env), scenario)
    assert audit(tmp_path)[-1]["reason"] == "access was revoked"


@pytest.mark.herdr_server
def test_a_vanished_client_frees_the_pane(herdr, tmp_path):
    pane, env = herdr
    gateway = Gateway(config(tmp_path, max_streams=1), whois=lambda ip: IPAD, env=env)

    async def scenario(client):
        url = f"/v1/panes/{pane}/terminal?mode=control"
        ws = await client.ws_connect(url)
        await read_until(ws, b"\x1b")
        with pytest.raises(WSServerHandshakeError) as full:
            await client.ws_connect(url)
        assert full.value.status == 503
        ws._response.connection.transport.abort()  # the phone lost its network: no close frame
        async with asyncio.timeout(10):
            while gateway.streams:
                await asyncio.sleep(0.05)
        again = await client.ws_connect(url)  # no takeover needed
        await again.send_bytes(b"echo A$((6*7))B\r")
        await read_until(again, b"A42B")
    drive(gateway, scenario)
