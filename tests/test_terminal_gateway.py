"""Terminal gateway (ADR-0009). The stream tests drive a real isolated Herdr; only the tailnet identity lookup is faked."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from aiohttp import (  # noqa: E402
    ClientConnectorError,
    ClientSession,
    TCPConnector,
    WSMsgType,
    WSServerHandshakeError,
)
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from herdr_engineering import terminal_gateway_cli  # noqa: E402
from herdr_engineering.fabric_access import Identity  # noqa: E402
from herdr_engineering.terminal_gateway import (
    CLOSE_REVOKED,
    MAX_INPUT_BYTES,
    Gateway,
    GatewayConfig,
    GatewayConfigError,
    _close_message,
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


class Server(TestServer):
    """TestServer cancels a handler when its client leaves; ``web.run_app`` does not, and the last keystrokes depend on it."""

    __test__ = False

    async def _make_runner(self, **kwargs):
        return await super()._make_runner(**{**kwargs, "handler_cancellation": False})


def drive(gateway: Gateway, scenario, source: str = "127.0.0.2") -> None:
    """The client calls from another address than the gateway's, as another device would."""
    if sys.platform != "linux":
        pytest.skip("only Linux answers on all of 127.0.0.0/8")

    async def main() -> None:
        async with TestClient(Server(gateway.app()), connector=TCPConnector(local_addr=(source, 0))) as client:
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
        ws = await client.ws_connect("/v1/panes/w1:p1/terminal", max_msg_size=0)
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
            "t.GatewayConfig.lookup = lambda self, ip: Identity('alice@example.com', (), 'alice-ipad.tail1.ts.net')\n"
            f"t.serve(t.GatewayConfig(users=frozenset({{'alice@example.com'}}), bind='127.0.0.1', port=int(sys.argv[1]), audit_log=Path({str(tmp_path / 'audit.jsonl')!r}), herdr_bin={herdr_bin!r}))\n")
    if sys.platform != "linux":
        pytest.skip("only Linux answers on all of 127.0.0.0/8")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-c", code, str(port)], cwd=Path(__file__).parents[1], stdout=subprocess.DEVNULL)

    async def main():
        async with ClientSession(connector=TCPConnector(local_addr=("127.0.0.2", 0))) as session:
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


def test_a_close_message_fits_its_frame_and_stays_valid_text():
    assert _close_message("gone") == b"gone"
    assert _close_message("x" * 122 + "é") == b"x" * 122
