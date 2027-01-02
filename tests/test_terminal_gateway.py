"""Terminal gateway (ADR-0009). The stream tests drive a real isolated Herdr; only the tailnet identity lookup is faked."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from aiohttp import (  # noqa: E402
    ClientConnectorError,
    ClientSession,
    TCPConnector,
    WSMsgType,
    WSServerHandshakeError,
    web,
)
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from herdr_engineering import terminal_gateway, terminal_gateway_cli  # noqa: E402
from herdr_engineering.fabric_access import Identity  # noqa: E402
from herdr_engineering.terminal_gateway import (
    CLOSE_REVOKED,
    MAX_INPUT_BYTES,
    Gateway,
    GatewayConfig,
    GatewayConfigError,
    _close_message,
    access_level,
    answer_request,
    control_command,
    parse_config,
)
from tests.handoff_controller_herdr import isolated_herdr, wait_for  # noqa: E402

IPAD = Identity("alice@example.com", (), "alice-ipad.tail1.ts.net")
PHONE = Identity("Alice@Example.com", (), "alice-phone.tail1.ts.net")
GUEST = Identity("guest@other.org", (), "alice-ipad.tail1.ts.net")
RAW = {"users": ["alice@example.com"], "control_nodes": ["alice-ipad.tail1.ts.net"], "bind": "100.64.0.7"}


def config(tmp_path: Path, **kw) -> GatewayConfig:
    return GatewayConfig(**{"users": frozenset({"alice@example.com"}), "control_nodes": frozenset({"alice-ipad.tail1.ts.net"}),
                            "bind": "127.0.0.1", "audit_log": tmp_path / "audit.jsonl", **kw})


class Server(TestServer):
    """TestServer cancels a handler when its client leaves; ``web.run_app`` does not, and the last keystrokes depend on it."""

    __test__ = False

    async def _make_runner(self, **kwargs):
        return await super()._make_runner(**{**kwargs, "handler_cancellation": False})


# Only Linux answers on all of 127.0.0.0/8. Elsewhere a test-only middleware, ahead of the gateway's guard, names the other
# address as the peer, so the gateway's own checks still run.
LINUX = sys.platform == "linux"


def as_device(app: web.Application, source: str) -> web.Application:
    @web.middleware
    async def from_another_device(request, handler):
        request.transport._extra["peername"] = (source, 1)
        return await handler(request)

    if not LINUX:
        app.middlewares.insert(0, from_another_device)
    return app


def drive(gateway: Gateway, scenario, source: str = "127.0.0.2") -> None:
    """The client calls from another address than the gateway's, as another device would."""
    async def main() -> None:
        connector = TCPConnector(local_addr=(source, 0)) if LINUX else None
        async with TestClient(Server(as_device(gateway.app(), source)), connector=connector) as client:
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
    {**RAW, "ssh_host": "-oProxyCommand=id"}, {**RAW, "ssh_host": "a b"}, {**RAW, "ssh_host": "me@-x"}, {**RAW, "ssh_python": "python3"},
])
def test_unsafe_or_misspelt_config_is_refused(raw, tmp_path):
    with pytest.raises(GatewayConfigError):
        parse_config(raw, state_dir=tmp_path)


@pytest.mark.parametrize(
    ("ident", "level"),
    [
        (IPAD, "control"),
        (PHONE, "observe"),
        (GUEST, None),
        (None, None),
        (Identity(IPAD.user, ("tag:dev",), IPAD.node), None),
        (Identity(None, ("tag:dev",), "alice-ipad.tail1.ts.net"), None),
    ],
)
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
        for path in ("/v1/whoami", "/v1/panes", "/v1/panes/w1:p1/terminal", "/v1/host"):
            assert (await client.get(path, headers={"X-Forwarded-For": "100.64.0.1", "Tailscale-User-Login": "alice@example.com"})).status == 403
    for whois in (lambda ip: None, lambda ip: GUEST, broken):
        drive(Gateway(config(tmp_path), whois=whois), refused)
    assert not (tmp_path / "audit.jsonl").exists()


def test_the_host_itself_is_refused(tmp_path):
    """tailscaled names the host's owner for a local proxy, so whois alone would let everyone behind it in."""
    async def scenario(client):
        assert (await client.get("/v1/whoami")).status == 403
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD), scenario, source="127.0.0.1")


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
        sock = os.path.relpath(h.root / "s.sock")  # the server's own path is relative to its root; stay short of the 108-byte limit
        env = {**h.env, "HERDR_SOCKET_PATH": sock}
        pane = run("workspace", "create", "--cwd", str(h.root))["root_pane"]["pane_id"]
        yield pane, env


@pytest.mark.herdr_server
def test_type_resize_and_release_on_a_real_pane(herdr, tmp_path):
    pane, env = herdr
    gateway = Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env)
    # Herdr sends only the cells that changed, so a space in the answer may never arrive: print an x there.
    typed = [b"clear; echo A$((6*7))B; stty size | tr ' ' x\r", b"clear; stty size | tr ' ' x\r"]

    async def scenario(client):
        assert pane in [p["pane_id"] for p in (await (await client.get("/v1/panes")).json())["panes"]]
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control&cols=60&rows=20")
        early: list[dict] = []
        if not LINUX:  # zsh drops what arrives before its first prompt
            _, early = await read_until(ws, b"%")
            await asyncio.sleep(0.5)
        await ws.send_bytes(typed[0])
        _, texts = await read_until(ws, b"20x60")
        texts = early + texts
        assert texts[0] == {"type": "ready", "pane": pane, "mode": "control"} and {"type": "size", "cols": 60, "rows": 20} in texts
        await ws.send_json({"type": "resize", "cols": 90, "rows": 30})
        await ws.send_bytes(typed[1])
        await read_until(ws, b"30x90")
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
        refused = await client.ws_connect(url)
        reason = (await read_closed(refused))["reason"]
        end = await refused.receive()
        assert "--takeover" in reason and "--takeover" in end.extra, "both the message and the close frame say why"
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


@pytest.mark.herdr_server
def test_a_big_paste_arrives_even_if_the_client_leaves_at_once(herdr, tmp_path):
    pane, env = herdr
    pasted = tmp_path / "pasted"

    async def scenario(client):
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control")
        await ws.send_bytes(f"clear; echo A$((6*7))B; cat > {pasted}\r".encode())
        await read_until(ws, b"A42B")
        await asyncio.sleep(0.3)  # let cat take over the terminal from the shell's line editor
        await ws.send_bytes(b"0123456789abcde\r" * 5000)
        for _ in range(200):
            await ws.send_bytes(b"x\r")
        await ws.close()
        async with asyncio.timeout(15):
            while not pasted.exists() or pasted.stat().st_size < 80_400:
                await asyncio.sleep(0.05)
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)
    assert pasted.read_text() == "0123456789abcde\n" * 5000 + "x\n" * 200


@pytest.mark.herdr_server
def test_an_oversized_message_is_named_in_the_audit_log(herdr, tmp_path):
    pane, env = herdr

    async def scenario(client):
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control")
        await ws.send_bytes(b"x" * (MAX_INPUT_BYTES + 1))
        while (await asyncio.wait_for(ws.receive(), 15)).type in (WSMsgType.TEXT, WSMsgType.BINARY):
            pass
        assert ws.close_code == 1009
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)
    assert "message over" in audit(tmp_path)[-1]["reason"]


# -------------------------------------------------------------------------------------------- overview and changes, refusals
CHANGES = [("post", "/v1/workspaces", {}), ("post", "/v1/tabs", {"workspace_id": "w1"}),
           ("post", "/v1/panes/w1:p1/split", {"direction": "right"}), ("delete", "/v1/panes/w1:p1", None),
           ("delete", "/v1/tabs/w1:t1", None)]


def test_watch_only_devices_and_foreign_origins_change_nothing(tmp_path):
    async def refused(client, **kw):
        for method, path, body in CHANGES:
            response = await client.request(method, path, json=body, **kw)
            assert response.status == 403 and "error" in await response.json(), (method, path)

    async def foreign(client):
        await refused(client, headers={"Origin": "https://evil.example"})
        await refused(client, headers={"Host": "evil.example"})

    async def unreadable(client):  # the level is checked before anything else, so no 415 or 400 tells a watcher apart
        for method, path, _ in CHANGES:
            assert (await client.request(method, path, data=b"nope", headers={"Content-Type": "text/plain"})).status == 403
    stub_path = str(tmp_path / "must-not-run")
    for who in (PHONE, GUEST):
        drive(Gateway(config(tmp_path, herdr_bin=stub_path), whois=lambda ip, who=who: who), refused)
    drive(Gateway(config(tmp_path, herdr_bin=stub_path), whois=lambda ip: PHONE), unreadable)
    drive(Gateway(config(tmp_path, herdr_bin=stub_path), whois=lambda ip: IPAD), foreign)
    assert not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize(("path", "body"), [
    ("/v1/workspaces", []), ("/v1/workspaces", "x"), ("/v1/workspaces", {"cwd": "/"}), ("/v1/workspaces", {"command": "id"}),
    ("/v1/workspaces", {"label": "-x"}), ("/v1/workspaces", {"label": ""}), ("/v1/workspaces", {"label": "a\nb"}),
    ("/v1/workspaces", {"label": "a\u202eb"}), ("/v1/workspaces", {"label": "a" * 65}), ("/v1/workspaces", {"label": 3}),
    ("/v1/workspaces", {"agent": "vim"}), ("/v1/workspaces", {"agent": ["claude"]}), ("/v1/workspaces", {"from_pane": "--help"}),
    ("/v1/workspaces", {"from_pane": "a b"}), ("/v1/tabs", {}), ("/v1/tabs", {"workspace_id": "--x"}),
    ("/v1/tabs", {"workspace_id": "w1:t1"}), ("/v1/tabs", {"workspace_id": None}), ("/v1/panes/w1:p1/split", {}),
    ("/v1/panes/w1:p1/split", {"direction": "left"}), ("/v1/panes/--x/split", {"direction": "down"}),
])
def test_bad_values_never_start_herdr(path, body, tmp_path):
    async def scenario(client):
        response = await client.post(path, json=body)
        assert response.status == 400 and "error" in await response.json()
    drive(Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: IPAD), scenario)
    assert not (tmp_path / "audit.jsonl").exists()


def test_bodies_must_be_json_of_a_sane_size_and_ids_well_formed(tmp_path):
    async def scenario(client):
        for headers in ({"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"}):
            assert (await client.post("/v1/workspaces", data=b"{}", headers=headers)).status == 415
        assert (await client.post("/v1/workspaces")).status == 415
        json_type = {"Content-Type": "application/json"}
        for data in (b"{", b"", b" " * 5000 + b"{}"):
            assert (await client.post("/v1/workspaces", data=data, headers=json_type)).status == 400
        for path in ("/v1/panes/--x", "/v1/tabs/--x", "/v1/tabs/w1"):
            assert (await client.delete(path)).status == 400, path
    drive(Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: IPAD), scenario)


def test_no_change_without_an_audit_record(tmp_path):
    (tmp_path / "audit.jsonl").mkdir()
    ran = tmp_path / "ran"
    herdr_bin = stub(tmp_path, f"open({str(ran)!r}, 'w').close()\n")

    async def scenario(client):
        for method, path, body in CHANGES:
            assert (await client.request(method, path, json=body)).status == 503
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD), scenario)
    assert not ran.exists()


def test_a_silent_herdr_is_timed_out_and_reaped(tmp_path, monkeypatch):
    pid = tmp_path / "pid"
    herdr_bin = stub(tmp_path, f"open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)\n")
    monkeypatch.setattr(terminal_gateway, "HERDR_TIMEOUT", 2)

    async def scenario(client):
        for response in (await client.get("/v1/overview"), await client.delete("/v1/panes/w1:p1")):
            assert response.status == 502 and "error" in await response.json()
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid.read_text()), 0)
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD), scenario)
    assert audit(tmp_path)[-1]["status"] == 502


def test_concurrent_overviews_share_one_reading(tmp_path):
    runs = tmp_path / "runs"
    herdr_bin = stub(tmp_path, f"open({str(runs)!r}, 'a').write('x'); time.sleep(0.5)\n"
                               "print(json.dumps({'result': {'snapshot': {'panes': [{'pane_id': 'w1:p1'}]}}}))\n")

    async def scenario(client):
        answers = await asyncio.gather(*(client.get("/v1/overview") for _ in range(5)))
        bodies = [await a.json() for a in answers]
        assert [b["panes"][0]["pane_id"] for b in bodies] == ["w1:p1"] * 5
        assert runs.read_text() == "x"
        await client.get("/v1/overview")
        assert runs.read_text() == "xx"
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD), scenario)


def test_only_agents_whose_program_is_on_the_path_are_offered(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # no fabric configured
    for name in ("codex", "pi", "vim"):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    herdr_bin = stub(tmp_path, "print(json.dumps({'result': {'snapshot': {}}}))\n")

    async def scenario(client):
        assert await (await client.get("/v1/overview")).json() == {
            "access": "observe", "features": ["answer", "conversation", "events", "files", "message", "text", "tunnel", "host_metrics_v1"], "fabric": None, "agent_kinds": ["codex", "pi"], "workspaces": [], "tabs": [], "layouts": [], "panes": []}
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: PHONE, env={"PATH": str(tmp_path), "HOME": str(tmp_path)}),
          scenario)


# -------------------------------------------------------------------------------------------------- this computer's numbers
@pytest.fixture
def samples(tmp_path, monkeypatch):
    """Count the real readings: each runs ``ps`` once. The sampler's ``sudo -n`` probe is refused, so no test uses sudo."""
    folder, runs = tmp_path / "host-bin", tmp_path / "ps-runs"
    folder.mkdir()
    for name, script in (("ps", f'echo x >> {shlex.quote(str(runs))}\nexec {shutil.which("ps")} "$@"'), ("sudo", f"echo x >> {shlex.quote(str(tmp_path / 'sudo'))}\nexit 1")):
        (folder / name).write_text(f"#!/bin/sh\n{script}\n")
        (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    yield lambda: len(runs.read_text().split()) if runs.exists() else 0
    assert not (tmp_path / "sudo").exists()  # a request from a device never tries for root


def test_a_device_that_may_type_gets_every_number_and_a_watcher_no_processes(samples, tmp_path):
    seen = {}

    async def scenario(client):
        response = await client.get("/v1/host")
        assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
        body = await response.json()
        assert list(body) == ["host"]
        seen.update(body["host"])

    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD), scenario)
    control = dict(seen)
    seen.clear()
    drive(Gateway(config(tmp_path), whois=lambda ip: PHONE), scenario)
    # the first answer of a gateway already has the rates, which need two readings
    assert {"at", "cores", "cpu", "load1", "load5", "load15", "mem", "mem_used_b", "mem_total_b", "disk", "uptime_s",
            "net_rx_bps", "net_tx_bps", "mounts", "agents_running"} <= set(control)
    assert control["cores"] == os.cpu_count()
    assert datetime.fromisoformat(control["at"]).utcoffset() == timedelta(0)
    assert control["top"]["cpu"] and control["top"]["mem"]
    assert set(seen) >= {"at", "cpu", "mem", "agents_running"} and "top" not in seen
    assert not any(key.startswith("_") or value is None for found in (control, seen) for part in found.get("mounts", [])
                   for key, value in part.items())


def test_a_reading_is_shared_and_reused_for_a_while(samples, tmp_path, monkeypatch):
    async def scenario(client):
        async def read() -> dict:
            return (await (await client.get("/v1/host")).json())["host"]

        first = await asyncio.gather(*(read() for _ in range(5)))
        assert len({host["at"] for host in first}) == 1 and samples() == 1  # one reading for all five
        assert await read() == first[0] and samples() == 1  # younger than 5 s
        monkeypatch.setattr(terminal_gateway, "HOST_REUSE_SECONDS", 0)
        later = await read()
        assert later["at"] > first[0]["at"] and samples() == 2 and "cpu" in later
        monkeypatch.setattr(terminal_gateway, "HOST_STALE_SECONDS", 0)
        monkeypatch.setattr(terminal_gateway, "HOST_PRIME_SECONDS", 5)
        start = time.monotonic()
        assert "cpu" in await read() and time.monotonic() - start >= 5  # too old to take rates from: read twice again
        assert samples() == 3

    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD), scenario)


def test_an_older_far_end_cannot_measure_its_computer(samples, tmp_path):
    env = ssh_stub(tmp_path, 'print(json.dumps({"agent_kinds": [], "workspaces": [], "tabs": [], "layouts": [], "panes": []}))')

    async def scenario(client):
        assert "host_metrics_v1" not in (await (await client.get("/v1/overview")).json())["features"]

    for who in (IPAD, PHONE):
        drive(Gateway(config(tmp_path, ssh_host="far"), whois=lambda ip, who=who: who, env=env), scenario)
    assert samples() == 0


def test_the_far_end_says_that_it_can_measure(tmp_path):
    env = ssh_stub(tmp_path, 'print(json.dumps({"host_metrics": True, "agent_kinds": [], "workspaces": [], "tabs": [], "layouts": [], "panes": []}))')

    async def scenario(client):
        body = await (await client.get("/v1/overview")).json()
        assert "host_metrics_v1" in body["features"] and "host_metrics" not in body

    drive(Gateway(config(tmp_path, ssh_host="far"), whois=lambda ip: PHONE, env=env), scenario)


def test_the_numbers_of_the_agents_computer_come_over_ssh(samples, tmp_path):
    env = {**ssh_stub(tmp_path), "PYTHONPATH": str(Path(__file__).parents[1])}
    seen = []

    async def scenario(client):
        answers = await asyncio.gather(*(client.get("/v1/host") for _ in range(3)))
        assert [r.status for r in answers] == [200] * 3
        seen.append((await answers[0].json())["host"])
        assert (await (await client.get("/v1/host")).json())["host"] == seen[-1]  # reused

    for who in (IPAD, PHONE):
        drive(Gateway(config(tmp_path, ssh_host="far", ssh_python=sys.executable), whois=lambda ip, who=who: who, env=env), scenario)
    assert {"at", "cores", "cpu", "mem", "disk", "net_rx_bps", "agents_running"} <= set(seen[0])  # rates too, from one call
    assert seen[0]["top"]["cpu"] and "top" not in seen[1]
    calls = [json.loads(line) for line in (tmp_path / "ssh-calls").read_text().splitlines()]
    assert len(calls) == 2 and all(call[-2] == "far" and call[-1].endswith("terminal_gateway_sessions host") for call in calls)


def test_a_far_end_that_does_not_measure_is_an_error(tmp_path):
    for body in ("sys.exit(255)", "print('{}')", "print('[]')"):
        folder = tmp_path / str(abs(hash(body)))
        folder.mkdir()

        async def scenario(client):
            assert (await client.get("/v1/host")).status == 502

        drive(Gateway(config(folder, ssh_host="far"), whois=lambda ip: IPAD, env=ssh_stub(folder, body)), scenario)


# ------------------------------------------------------------------------------------- overview and changes on a real Herdr
@pytest.fixture
def managed():
    """A server whose new shells find only our own programs: a real harness on this machine must never be started."""
    with isolated_herdr("terminal-gateway-manage", use_program_path=True) as h:
        def snapshot() -> dict:
            out = subprocess.run(["herdr", "api", "snapshot"], env=h.env, cwd=h.root, capture_output=True, text=True,
                                 timeout=20, check=True).stdout
            return json.loads(out)["result"]["snapshot"]
        programs = h.program.parent
        (programs / "python3").symlink_to(sys.executable)
        (programs / "opencode").write_text("#!/bin/sh\nexit 1\n")  # a harness that does not come up
        (programs / "opencode").chmod(0o755)
        for name in (".zshrc", ".profile", ".bashrc"):  # read after the system's own PATH setup, which puts its folders first
            (h.root / "home" / name).write_text(f"export PATH={shlex.quote(str(programs))}:/usr/bin:/bin\n")
        env = {**h.env, "HERDR_SOCKET_PATH": os.path.relpath(h.root / "s.sock"), "PATH": f"{programs}{os.pathsep}{h.env['PATH']}"}
        h._herdr("workspace", "create", "--cwd", str(h.root))  # the person's own view, which must stay
        yield h, env, snapshot


@pytest.mark.herdr_server
def test_create_split_and_close_without_moving_the_focus(managed, tmp_path):
    h, env, snapshot = managed
    first = snapshot()["focused_pane_id"]
    folder = tmp_path / "work dir"
    folder.mkdir()

    async def scenario(client):
        async def made(path: str, body: dict) -> dict:
            response = await client.post(path, json=body)
            data = await response.json()
            assert response.status == 201, data
            assert set(data) == {"workspace_id", "tab_id", "pane_id", "terminal_id", "warning"} and data["warning"] is None
            assert snapshot()["focused_pane_id"] == first
            return data

        def pane(pane_id: str) -> dict | None:
            return next((p for p in snapshot()["panes"] if p["pane_id"] == pane_id), None)

        h._herdr("pane", "run", first, f"cd {shlex.quote(str(folder))}")
        assert wait_for(lambda: pane(first)["cwd"] == str(folder), 10)
        space = await made("/v1/workspaces", {"from_pane": first, "label": "a b; $(id)", "agent": None})
        assert pane(space["pane_id"])["cwd"] == str(folder) and pane(space["pane_id"])["terminal_id"] == space["terminal_id"]
        assert "a b; $(id)" in [w["label"] for w in snapshot()["workspaces"]]
        tab = await made("/v1/tabs", {"workspace_id": space["workspace_id"], "from_pane": None, "label": "t"})
        assert tab["workspace_id"] == space["workspace_id"] and tab["tab_id"] != space["tab_id"]
        right = await made(f"/v1/panes/{tab['pane_id']}/split", {"direction": "right"})
        assert right["tab_id"] == tab["tab_id"] and pane(right["pane_id"])["cwd"] == pane(tab["pane_id"])["cwd"]

        overview = await (await client.get("/v1/overview")).json()
        assert overview["access"] == "control" and overview["agent_kinds"][0] == "claude"
        assert {space["pane_id"], tab["pane_id"], right["pane_id"]} <= {p["pane_id"] for p in overview["panes"]}
        layout = next(x for x in overview["layouts"] if x["tab_id"] == tab["tab_id"])
        rects = {p["pane_id"]: p["rect"] for p in layout["panes"]}
        assert rects[right["pane_id"]]["x"] > rects[tab["pane_id"]]["x"] and layout["area"]["width"] > 0
        assert next(t for t in overview["tabs"] if t["tab_id"] == tab["tab_id"])["label"] == "t"

        for path in (f"/v1/panes/{right['pane_id']}", f"/v1/tabs/{tab['tab_id']}"):
            response = await client.delete(path)
            assert (response.status, await response.json()) == (200, {"closed": True}), path
            again = await client.delete(path)
            assert again.status == 404 and "error" in await again.json(), path
        assert pane(tab["pane_id"]) is None and snapshot()["focused_pane_id"] == first
        assert (await client.post("/v1/tabs", json={"workspace_id": "w99"})).status == 404
        assert (await client.post("/v1/panes/w99:p1/split", json={"direction": "down"})).status == 404

    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)
    log = audit(tmp_path)
    assert [(e["event"], e["action"]) for e in log[:4]] == [("change", "workspace.create"), ("changed", "workspace.create"),
                                                          ("change", "tab.create"), ("changed", "tab.create")]
    assert log[0]["node"] == IPAD.node and log[0]["from_pane"] == first and log[1]["status"] == 201 and log[1]["pane"]
    text = json.dumps(log)
    assert "$(id)" not in text and "work dir" not in text


@pytest.mark.herdr_server
def test_an_agent_is_started_in_the_new_pane_and_a_failure_keeps_the_pane(managed, tmp_path, monkeypatch):
    h, env, snapshot = managed
    first = snapshot()["focused_pane_id"]
    monkeypatch.setattr(terminal_gateway, "AGENT_SECONDS", 12)  # the program that exits is waited for in full

    async def scenario(client):
        data = await (await client.post("/v1/workspaces", json={"agent": "claude"})).json()
        assert data["warning"] is None, data
        pane = next(p for p in (await (await client.get("/v1/overview")).json())["panes"] if p["pane_id"] == data["pane_id"])
        assert pane["agent"] == "claude"
        running = h._herdr("pane", "process-info", "--pane", data["pane_id"]).stdout
        assert str(h.program) in running, running  # our fixture, not a claude installed on this machine
        # this opencode never comes up: the pane stays, the answer says so
        response = await client.post(f"/v1/panes/{data['pane_id']}/split", json={"direction": "down", "agent": "opencode"})
        failed = await response.json()
        assert response.status == 201 and "opencode" in failed["warning"] and "/" not in failed["warning"], failed
        assert failed["pane_id"] in [p["pane_id"] for p in snapshot()["panes"]]
        assert snapshot()["focused_pane_id"] == first

    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)
    assert audit(tmp_path)[-1]["status"] == 201 and audit(tmp_path)[-1]["started"] is False


# --------------------------------------------------------------------------------------------------- messages, text and files
OCTETS = {"Content-Type": "application/octet-stream"}


@pytest.mark.herdr_server
@pytest.mark.parametrize("ssh", [False, True])
def test_a_message_reaches_the_agent_and_its_text_can_be_read(managed, tmp_path, ssh):
    h, env, snapshot = managed
    if ssh:
        env = {**env, "PATH": f"{ssh_stub(tmp_path)['PATH'].partition(os.pathsep)[0]}{os.pathsep}{env['PATH']}"}
    shell = snapshot()["focused_pane_id"]
    said = ["hello 'q' $(id) `id`", "--wait", "one\ntwo\x1b[201~\x03"]

    async def scenario(client):
        pane = (await (await client.post("/v1/workspaces", json={"agent": "claude"})).json())["pane_id"]
        size = next(p["rect"] for w in snapshot()["layouts"] for p in w["panes"] if p["pane_id"] == pane)
        stale = await client.post(f"/v1/panes/{pane}/message", json={"text": "wrong session"}, headers={"X-Herdr-Session": "a" * 64})
        assert stale.status == 409 and not h.submitted.exists()
        for text in said:
            response = await client.post(f"/v1/panes/{pane}/message", json={"text": text})
            assert response.status == 200, await response.text()
        assert await asyncio.to_thread(wait_for, lambda: h.submitted.exists() and "two" in h.submitted.read_text(), 10)
        got = h.submitted.read_text()
        assert said[0] in got and "--wait" in got and "one" in got and "\x1b" not in got and "\x03" not in got
        assert size == next(p["rect"] for w in snapshot()["layouts"] for p in w["panes"] if p["pane_id"] == pane)
        assert (await client.post(f"/v1/panes/{shell}/message", json={"text": "x"})).status == 404  # only a shell
        h._herdr("pane", "run", shell, "echo $((6*7))-" + "x" * 200)
        async with asyncio.timeout(10):
            while "42-" + "x" * 200 not in (seen := (await (await client.get(f"/v1/panes/{shell}/text")).json())["text"]):  # joined
                await asyncio.sleep(0.1)
        assert "\x1b" not in seen
        assert (await client.get("/v1/panes/w99:p9/text")).status == 404
    drive(Gateway(config(tmp_path, **({"ssh_host": "far"} if ssh else {})), whois=lambda ip: IPAD, env=env), scenario)
    log = [e for e in audit(tmp_path) if e["action"] == "agent.message"]
    assert [e["status"] for e in log if e["event"] == "changed"] == [409, 200, 200, 200, 404]
    assert any(e.get("input_bytes") == len(said[0]) for e in log) and "hello" not in json.dumps(log)


def test_an_agent_that_waits_for_a_decision_gets_no_message(tmp_path):
    herdr_bin = stub(tmp_path, """sys.stderr.write('{"error":{"code":"agent_blocked","message":"secret"}}'); sys.exit(1)""")

    async def scenario(client):
        response = await client.post("/v1/panes/w1:p1/message", json={"text": "yes"})
        assert response.status == 409 and "decision" in (await response.json())["error"]
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD), scenario)


@pytest.mark.parametrize("body", [{}, {"text": 1}, {"text": " \n"}, {"text": "x", "keys": "y"}, ["x"], {"text": "x" * 65537}, {"text": "\ud800"}])
def test_what_is_no_message_is_refused(tmp_path, body):
    async def scenario(client):
        assert (await client.post("/v1/panes/w1:p1/message", json=body)).status == 400
        assert (await client.post("/v1/panes/-x/message", json={"text": "x"})).status == 400
    drive(Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: IPAD), scenario)
    assert not (tmp_path / "audit.jsonl").exists()


def test_a_watcher_reads_only_the_screen(tmp_path):
    herdr_bin = stub(tmp_path, "print(json.dumps(sys.argv[1:]))")

    async def scenario(client):
        assert json.loads((await (await client.get("/v1/panes/w1:p1/text")).json())["text"]) == [
            "pane", "read", "w1:p1", "--source", "visible", "--format", "text"]
        for path, kind in (("/v1/panes/w1:p1/message", "text/plain"), ("/v1/files?name=x", "application/octet-stream")):
            assert (await client.post(path, data=b"x", headers={"Content-Type": kind})).status == 403
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: PHONE), scenario)
    assert not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize("ssh", [False, True])
def test_a_file_is_stored_privately_under_a_harmless_name(tmp_path, monkeypatch, ssh):
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {**ssh_stub(tmp_path), "PYTHONPATH": str(Path(__file__).parents[1])}
    data = bytes(range(256)) * 9000  # more than aiohttp's own limit

    async def scenario(client):
        paths = []
        for name, stored in (("../../a b'$(id).PNG", "a-b-id.PNG"), ("../../a b'$(id).PNG", "a-b-id.PNG"), ("-rf", "rf"), ("\u00fc", "file"),
                             (".ssh", "ssh")):
            response = await client.post("/v1/files", params={"name": name}, data=data, headers=OCTETS)
            assert response.status == 201, await response.text()
            path = Path((await response.json())["path"])
            assert path.name == stored and path.read_bytes() == data and path.stat().st_mode & 0o777 == 0o600
            assert path.is_relative_to(tmp_path / ".local/share/herdr-engineering/terminal-gateway-files")
            assert path.parent.stat().st_mode & 0o777 == 0o700
            paths.append(path)
        assert len(set(paths)) == len(paths)
        assert (await client.post("/v1/files", data=b"x", headers={"Content-Type": "text/plain"})).status == 415
        assert (await client.post("/v1/files", data=b"x" * (terminal_gateway.MAX_FILE_BYTES + 1), headers=OCTETS)).status == 413
    kw = {"ssh_host": "far", "ssh_python": sys.executable} if ssh else {}
    drive(Gateway(config(tmp_path, **kw), whois=lambda ip: IPAD, env=env), scenario)
    log = audit(tmp_path)
    assert log[0]["file_bytes"] == len(data) and log[1]["status"] == 201 and "PNG" not in json.dumps(log)


def test_without_an_audit_log_there_is_no_message_and_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "audit.jsonl").mkdir()

    async def scenario(client):
        assert (await client.post("/v1/panes/w1:p1/message", json={"text": "x"})).status == 503
        assert (await client.post("/v1/files", data=b"x", headers=OCTETS)).status == 503
    drive(Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: IPAD), scenario)
    assert not (tmp_path / "home").exists()


# ----------------------------------------------------------------------------------------------- answers to what is on screen
def test_an_answer_is_normalised_like_the_screen():
    screen = ["  Do you want\u00a0this? ", "", " \x00 ", "\u276f 1. Yes"]
    assert answer_request({"screen": screen, "keys": ["1", " ", "shift+tab", "-"]}) == (
        ["Doyouwantthis?", "\u276f1.Yes"], ["1", "space", "shift+tab", "-"], None)
    assert answer_request({"screen": ["q"], "text": " a\r\nb\tc\x1b\u2028d \n"}) == (["q"], None, "a  b c  d")
    assert answer_request({"screen": ["q"], "text": "--help"})[2] == " --help"  # never an option of herdr


@pytest.mark.parametrize("body", [
    None, ["x"], {}, {"screen": ["q"]}, {"keys": ["1"]}, {"screen": ["q"], "keys": ["1"], "text": "x"},
    {"screen": ["q"], "keys": ["1"], "more": 1},
    {"screen": "q", "keys": ["1"]}, {"screen": [], "keys": ["1"]}, {"screen": ["", " \x00"], "keys": ["1"]},
    {"screen": [1], "keys": ["1"]}, {"screen": ["q"] * 301, "keys": ["1"]}, {"screen": ["q" * 65537], "keys": ["1"]},
    {"screen": ["\ud800"], "keys": ["1"]},
    {"screen": ["q"], "keys": []}, {"screen": ["q"], "keys": ["1"] * 5}, {"screen": ["q"], "keys": "1"},
    {"screen": ["q"], "keys": ["ctrl+c"]}, {"screen": ["q"], "keys": ["12"]}, {"screen": ["q"], "keys": ["\x03"]},
    {"screen": ["q"], "keys": ["\u00e9"]}, {"screen": ["q"], "keys": [1]}, {"screen": ["q"], "keys": [["up"]]},
    {"screen": ["q"], "text": ""}, {"screen": ["q"], "text": " \n\x03"}, {"screen": ["q"], "text": 1},
    {"screen": ["q"], "text": "x" * 4097}, {"screen": ["q"], "text": "\ud800"},
])
def test_what_is_no_answer_is_refused(body):
    with pytest.raises(ValueError):
        answer_request(body)


ANSWER = {"screen": ["Proceed?"], "keys": ["1"]}


def test_a_watcher_cannot_answer_and_herdr_is_not_started(tmp_path):
    async def scenario(client):
        assert (await client.post("/v1/panes/w1:p1/answer", json=ANSWER)).status == 403
        assert (await client.post("/v1/panes/w1:p1/answer", data=b"x", headers={"Content-Type": "text/plain"})).status == 403
    drive(Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: PHONE), scenario)
    assert not (tmp_path / "audit.jsonl").exists()


def test_a_bad_answer_never_starts_herdr_and_none_is_given_without_an_audit_record(tmp_path):
    (tmp_path / "audit.jsonl").mkdir()

    async def scenario(client):
        assert (await client.post("/v1/panes/w1:p1/answer", data=b"{}", headers={"Content-Type": "text/plain"})).status == 415
        assert (await client.post("/v1/panes/w1:p1/answer", json={"screen": []})).status == 400
        assert (await client.post("/v1/panes/-x/answer", json=ANSWER)).status == 400
        assert (await client.post("/v1/panes/w1:p1/answer", json=ANSWER)).status == 503
    drive(Gateway(config(tmp_path, herdr_bin=str(tmp_path / "must-not-run")), whois=lambda ip: IPAD), scenario)


@pytest.mark.parametrize(("code", "status"), [("pane_not_found", 404), ("server_down", 502)])
def test_an_answer_that_herdr_refuses(tmp_path, code, status):
    herdr_bin = stub(tmp_path, f"""sys.stderr.write('{{"error":{{"code":"{code}","message":"secret"}}}}'); sys.exit(1)""")
    gateway = Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD)

    async def scenario(client):
        response = await client.post("/v1/panes/w1:p1/answer", json=ANSWER)
        assert response.status == status and "secret" not in await response.text()
        assert not gateway._answering  # no lock is kept for a pane
    drive(gateway, scenario)
    assert audit(tmp_path)[-1]["status"] == status


# Shows a question, records what arrives in raw mode, and redraws after each read so that the screen is another.
ASKS = """
import os, sys, tty
tty.setraw(0)
got = b''
while True:
    print('\\x1b[2J\\x1b[Hearlier words\\r\\n\\r\\n Proceed?  (%d)\\r\\n\\r\\n > 1. Yes\\r\\n   2. No' % len(got), end='', flush=True)
    got += os.read(0, 4096)
    open(sys.argv[1], 'wb').write(got)
"""


@pytest.mark.herdr_server
@pytest.mark.parametrize("ssh", [False, True])
def test_an_answer_reaches_the_question_on_the_screen(managed, tmp_path, ssh):
    h, env, snapshot = managed
    if ssh:
        env = {**env, "PATH": f"{ssh_stub(tmp_path)['PATH'].partition(os.pathsep)[0]}{os.pathsep}{env['PATH']}"}
    pane, script, record = snapshot()["focused_pane_id"], tmp_path / "asks.py", tmp_path / "got"
    script.write_text(ASKS)
    gateway = Gateway(config(tmp_path, **({"ssh_host": "far"} if ssh else {})), whois=lambda ip: IPAD, env=env)

    def got() -> bytes:
        return record.read_bytes() if record.exists() else b""

    async def scenario(client):
        async def shown(count: int) -> list[str]:
            """The question as a person sees it, once the script has read ``count`` bytes."""
            async with asyncio.timeout(10):
                while f"({count})" not in (text := (await (await client.get(f"/v1/panes/{pane}/text")).json())["text"]):
                    await asyncio.sleep(0.05)
            rows = [row for row in text.splitlines() if row.strip()]
            return rows[next(i for i, row in enumerate(rows) if "Proceed?" in row):]

        async def answer(screen: list[str], **what) -> int:
            return (await client.post(f"/v1/panes/{pane}/answer", json={"screen": screen, **what})).status

        h._herdr("pane", "run", pane, shlex.join([sys.executable, str(script), str(record)]))
        screen = await shown(0)
        for other in (["another question"], ["Proceed?  (0)"], [*screen, "3. Maybe"]):  # the pane does not end like this
            assert await answer(other, keys=["1"]) == 409, other
        await asyncio.sleep(0.3)
        assert got() == b""

        assert await answer(screen, keys=["2"]) == 200
        screen = await shown(1)
        assert got() == b"2"
        assert await answer(screen, keys=["down", "enter"]) == 200
        screen = await shown(5)
        assert got() == b"2\x1b[B\r"
        assert await answer(screen, text="--yes 'q' $(id)") == 200
        said = b"2\x1b[B\r --yes 'q' $(id)\r"
        assert await asyncio.to_thread(wait_for, lambda: got() == said, 10), got()

        screen = await shown(len(said))
        both = await asyncio.gather(answer(screen, keys=["y"]), answer(screen, keys=["y"]))  # a double tap
        assert sorted(both) == [200, 409]
        await asyncio.sleep(0.3)
        assert got() == said + b"y" and not gateway._answering
    drive(gateway, scenario)
    log = [e for e in audit(tmp_path) if e["action"] == "agent.answer"]
    assert sorted(e["status"] for e in log if e["event"] == "changed") == [200, 200, 200, 200, 409, 409, 409, 409]
    assert log[0]["pane"] == pane and log[0]["keys"] == 1 and log[0]["input_bytes"] == 0
    assert not any(word in json.dumps(log) for word in ("Proceed", "question", "--yes", "down"))


# ---------------------------------------------------------------------------------------------- the Herdr of a host behind SSH
SSHD = """
import subprocess
far = subprocess.Popen(['sh', '-c', sys.argv[-1]], stdin=subprocess.PIPE, start_new_session=True)
def pump():
    try:
        while data := os.read(0, 65536):
            far.stdin.write(data); far.stdin.flush()
        far.stdin.close()
    except OSError:
        pass
import threading
threading.Thread(target=pump, daemon=True).start()
sys.stdout.flush(); os._exit(far.wait() & 255)
"""


def ssh_stub(tmp_path: Path, body: str = SSHD) -> dict[str, str]:
    """An ``ssh`` that records its arguments and, like sshd, hands the command to a shell as one string. When it is killed the
    far command only loses its input, as over a real connection. For a child's PATH."""
    folder = tmp_path / "ssh-bin"
    folder.mkdir()
    (folder / "ssh").write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                                f"open({str(tmp_path / 'ssh-calls')!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n{body}\n")
    (folder / "ssh").chmod(0o755)
    return {"PATH": f"{folder}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path)}


@pytest.mark.herdr_server
def test_the_herdr_of_another_host_is_served_over_ssh(managed, tmp_path):
    h, env, snapshot = managed
    first = snapshot()["focused_pane_id"]
    folder = tmp_path / "it's $(a) dir"
    folder.mkdir()
    env = {**env, "PATH": f"{ssh_stub(tmp_path)['PATH'].partition(os.pathsep)[0]}{os.pathsep}{env['PATH']}",
           "PYTHONPATH": str(Path(__file__).parents[1])}
    cfg = config(tmp_path, ssh_host="me@far", ssh_python=sys.executable)

    async def scenario(client):
        h._herdr("pane", "run", first, f"cd {shlex.quote(str(folder))}")
        assert wait_for(lambda: snapshot()["panes"][0]["cwd"] == str(folder), 10)
        response = await client.post("/v1/workspaces", json={"from_pane": first, "label": "a 'b'; $(id) `id`"})
        made = await response.json()
        assert response.status == 201, made
        assert "a 'b'; $(id) `id`" in [w["label"] for w in snapshot()["workspaces"]]
        found = await (await client.get("/v1/overview")).json()
        assert found["access"] == "control" and found["agent_kinds"][0] == "claude"
        pane = next(p for p in found["panes"] if p["pane_id"] == made["pane_id"])
        assert pane["cwd"] == str(folder) and pane["terminal_id"] == made["terminal_id"] and pane["subagents"] == []
        ws = await client.ws_connect(f"/v1/panes/{made['pane_id']}/terminal?mode=control&cols=60&rows=20")
        await ws.send_bytes(b"clear; echo A$((6*7))B\r")
        await read_until(ws, b"A42B")
        await ws.close()
        assert (await client.delete(f"/v1/panes/{made['pane_id']}")).status == 200
        assert (await client.delete(f"/v1/panes/{made['pane_id']}")).status == 404  # Herdr's own error still arrives
    drive(Gateway(cfg, whois=lambda ip: IPAD, env=env), scenario)
    calls = [json.loads(line) for line in (tmp_path / "ssh-calls").read_text().splitlines()]
    assert all(c[-3:-1] == ["--", "me@far"] and "StrictHostKeyChecking=yes" in c and "BatchMode=yes" in c for c in calls)
    assert ["ControlPath=none" in c for c in calls if "terminal session" in c[-1]] == [True]
    assert all(e["ssh_host"] == "me@far" for e in audit(tmp_path))


@pytest.mark.herdr_server
@pytest.mark.parametrize("mode", ["observe", "control"])
def test_closing_a_quiet_terminal_leaves_nothing_on_the_other_host(managed, tmp_path, mode):
    """sshd does not end a command whose client is gone, and Herdr's ``observe`` never notices while the pane is quiet."""
    h, env, snapshot = managed
    pane = snapshot()["panes"][0]["terminal_id"]
    env = {**env, "PATH": f"{ssh_stub(tmp_path)['PATH'].partition(os.pathsep)[0]}{os.pathsep}{env['PATH']}",
           "PYTHONPATH": str(Path(__file__).parents[1])}

    def running() -> list[str]:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,args="], capture_output=True, text=True, check=True).stdout
        return [line for line in listed.splitlines() if f"terminal session {mode} {pane}" in line]

    async def scenario(client):
        ws = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode={mode}")
        await read_until(ws, b"\x1b")
        await asyncio.sleep(1)  # the shell has drawn its prompt; from here the pane is quiet
        assert running()
        await ws.close()
        assert await asyncio.to_thread(wait_for, lambda: not running(), 8), running()
    try:
        drive(Gateway(config(tmp_path, ssh_host="far", ssh_python=sys.executable), whois=lambda ip: IPAD, env=env), scenario)
    finally:
        for line in running():
            os.kill(int(line.split()[0]), signal.SIGKILL)


def test_watchers_and_strangers_never_cause_an_ssh_login(tmp_path):
    env = ssh_stub(tmp_path)

    async def refused(client):
        for method, path, body in CHANGES:
            assert (await client.request(method, path, json=body)).status == 403
        assert (await client.get("/v1/panes/w1:p1/terminal?mode=control")).status == 403
    for who in (PHONE, GUEST):
        drive(Gateway(config(tmp_path, ssh_host="far"), whois=lambda ip, who=who: who, env=env), refused)
    assert not (tmp_path / "ssh-calls").exists()


def test_a_host_that_ssh_cannot_reach_is_an_error_and_only_the_log_says_why(tmp_path, caplog):
    env = ssh_stub(tmp_path, "sys.stderr.write('Host key verification failed.'); sys.exit(255)")

    async def scenario(client):
        for method, path in (("get", "/v1/overview"), ("get", "/v1/panes"), ("delete", "/v1/panes/w1:p1")):
            response = await client.request(method, path)
            assert response.status == 502 and "key" not in await response.text(), path
        ws = await client.ws_connect("/v1/panes/w1:p1/terminal")
        assert (await read_closed(ws))["reason"] == "herdr ended the stream"
    drive(Gateway(config(tmp_path, ssh_host="far"), whois=lambda ip: IPAD, env=env), scenario)
    assert "Host key verification failed" in caplog.text


# ------------------------------------------------------------------------------------------------- stand-in for the herdr CLI
def stub(tmp_path: Path, body: str) -> str:
    path = tmp_path / "herdr-stub"
    path.write_text(f"#!{sys.executable}\nimport base64, json, os, sys, time\n{body}")
    path.chmod(0o755)
    return str(path)


FRAME = 'json.dumps({"type": "terminal.frame", "width": 80, "height": 24, "bytes": base64.b64encode(b"x" * %d).decode()}) + "\\n"'


def test_a_slow_client_holds_herdr_back_instead_of_filling_memory(tmp_path):
    """Herdr skips stale frames for a reader that falls behind, but only if the gateway stops reading."""
    count = tmp_path / "count"
    herdr_bin = stub(tmp_path, f"line = {FRAME % 30_000}\nn = 0\nwhile True:\n    sys.stdout.write(line); sys.stdout.flush(); n += len(line)\n"
                               f"    open({str(count)!r}, 'w').write(str(n))\n")

    async def scenario(client):
        # Supply the viewport. The frame producer is an unbounded terminal stream,
        # not a finite pane-list command for the preliminary size probe.
        ws = await client.ws_connect("/v1/panes/w1:p1/terminal?cols=80&rows=24", max_msg_size=0)
        ws._response.connection.transport.pause_reading()
        last, quiet = -1, 0
        while quiet < 10:  # one second without a byte accepted
            await asyncio.sleep(0.1)
            now = int(count.read_text() or 0) if count.exists() else 0
            quiet, last = (quiet + 1 if now and now == last else 0), now
            assert now < 24_000_000, "the gateway keeps reading for a client that does not"
        ws._response.connection.transport.abort()
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD), scenario)


def test_input_received_before_the_connection_dropped_still_reaches_herdr(tmp_path):
    """Output to a lost client fails at once; that must not discard what the client typed just before."""
    got = tmp_path / "got"
    herdr_bin = stub(tmp_path, f"line = {FRAME % 10}\nfor _ in range(50):\n    sys.stdout.write(line); sys.stdout.flush(); time.sleep(0.02)\n"
                               f"n = sum(1 for _ in sys.stdin)\nopen({str(got)!r}, 'w').write(str(n))\n")
    gateway = Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD)

    async def scenario(client):
        ws = await client.ws_connect("/v1/panes/w1:p1/terminal?mode=control")
        await ws.receive()
        for _ in range(120):  # more than the pipe to Herdr holds, so some still waits in the gateway
            await ws.send_bytes(b"x" * 1000)
        ws._response.connection.transport.close()
        async with asyncio.timeout(10):
            while gateway.streams:
                await asyncio.sleep(0.05)
    drive(gateway, scenario)
    assert got.read_text() == "120"


def test_a_record_larger_than_the_pipe_buffer_arrives_whole(tmp_path):
    herdr_bin = stub(tmp_path, f"sys.stdout.write({FRAME % 3_000_000}); sys.stdout.flush(); time.sleep(30)\n")

    async def scenario(client):
        ws = await client.ws_connect("/v1/panes/w1:p1/terminal", max_msg_size=0)
        out, _ = await read_until(ws, b"x" * 3_000_000)
        assert len(out) == 3_000_000
    drive(Gateway(config(tmp_path, herdr_bin=herdr_bin), whois=lambda ip: IPAD), scenario)


def test_stopping_the_gateway_ends_open_terminals_at_once(tmp_path):
    herdr_bin = stub(tmp_path, "sys.stdin.read()\n")
    code = ("import sys; from pathlib import Path; from herdr_engineering import terminal_gateway as t; from herdr_engineering.fabric_access import Identity\n"
            "from tests.test_terminal_gateway import as_device; made = t.Gateway.app; t.Gateway.app = lambda self: as_device(made(self), '127.0.0.2')\n"
            "t.GatewayConfig.lookup = lambda self, ip: Identity('alice@example.com', (), 'alice-ipad.tail1.ts.net')\n"
            f"t.serve(t.GatewayConfig(users=frozenset({{'alice@example.com'}}), bind='127.0.0.1', port=int(sys.argv[1]), audit_log=Path({str(tmp_path / 'audit.jsonl')!r}), herdr_bin={herdr_bin!r}))\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-c", code, str(port)], cwd=Path(__file__).parents[1], stdout=subprocess.DEVNULL)

    async def main():
        async with ClientSession(connector=TCPConnector(local_addr=("127.0.0.2", 0)) if LINUX else None) as session:
            async with asyncio.timeout(15):
                while True:
                    try:
                        ws = await session.ws_connect(f"http://127.0.0.1:{port}/v1/panes/w1:p1/terminal")
                        break
                    except ClientConnectorError:
                        await asyncio.sleep(0.1)
            await ws.receive()
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            assert (await read_closed(ws))["reason"] == "the gateway is stopping"
            await ws.receive()
            assert ws.close_code == 1001
            await asyncio.to_thread(proc.wait, 20)
            assert time.monotonic() - started < 5
    try:
        asyncio.run(main())
    finally:
        proc.kill()
        proc.wait()
    assert audit(tmp_path)[-1]["reason"] == "the gateway is stopping"


@pytest.mark.parametrize(("status", "ok"), [("known", True), ("unknown", False), ("down", False)])
def test_check_fails_when_tailscaled_cannot_identify_anyone(status, ok, tmp_path, monkeypatch, capsys):
    def lookup(self, ip):
        if status == "down":
            raise OSError("tailscaled LocalAPI unreachable")
        return IPAD if status == "known" else None
    monkeypatch.setattr(GatewayConfig, "lookup", lookup)
    monkeypatch.setattr("herdr_engineering.config.load_config", lambda: {"terminal_gateway": RAW})
    assert terminal_gateway_cli._cmd(argparse.Namespace(terminal_gateway_command="check")) == (0 if ok else 1)
    assert json.loads(capsys.readouterr().out)["ok"] is ok


@pytest.mark.herdr_server
def test_a_watcher_gets_the_whole_pane_by_terminal_id(herdr, tmp_path):
    """Herdr crops to the watcher's size from the top left, so without a size the gateway asks for the pane's own."""
    pane, env = herdr

    async def scenario(client):
        listed = (await (await client.get("/v1/panes")).json())["panes"][0]
        assert listed["pane_id"] == pane and listed["terminal_id"].startswith("term_")
        ipad = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control&cols=120&rows=40")
        await ipad.send_bytes(b"clear; for i in $(seq 38); do echo; done; echo A$((6*7))B\r")
        await read_until(ipad, b"A42B")
        watcher = await client.ws_connect(f"/v1/panes/{listed['terminal_id']}/terminal")
        _, texts = await read_until(watcher, b"A42B")  # on the bottom rows
        assert {"type": "size", "cols": 120, "rows": 40} in texts
        gone = await client.ws_connect("/v1/panes/term_none/terminal")
        assert "not found" in (await read_closed(gone))["reason"]
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD, env=env), scenario)


@pytest.mark.herdr_server
@pytest.mark.parametrize("far", [False, True])
def test_a_watcher_gets_a_terminal_that_is_larger_than_herdrs_layout(managed, tmp_path, far):
    """With Herdr's window on another computer the layout stays 120x40 whatever the terminals are."""
    h, env, snapshot = managed
    pane = snapshot()["panes"][0]["terminal_id"]
    env = {**env, "PATH": f"{ssh_stub(tmp_path)['PATH'].partition(os.pathsep)[0]}{os.pathsep}{env['PATH']}",
           "PYTHONPATH": str(Path(__file__).parents[1])}

    async def scenario(client):
        ipad = await client.ws_connect(f"/v1/panes/{pane}/terminal?mode=control&cols=300&rows=100")
        await ipad.send_bytes(b"clear; for i in $(seq 98); do echo; done; echo A$((6*7))B\r")
        await read_until(ipad, b"A42B")
        assert snapshot()["layouts"][0]["panes"][0]["rect"]["width"] == 120
        _, texts = await read_until(await client.ws_connect(f"/v1/panes/{pane}/terminal"), b"A42B")
        assert {"type": "size", "cols": 300, "rows": 100} in texts
    there = {"ssh_host": "far", "ssh_python": sys.executable} if far else {}
    drive(Gateway(config(tmp_path, **there), whois=lambda ip: IPAD, env=env), scenario)


def test_a_close_message_fits_its_frame_and_stays_valid_text():
    assert _close_message("gone") == b"gone"
    assert _close_message("x" * 122 + "é") == b"x" * 122
