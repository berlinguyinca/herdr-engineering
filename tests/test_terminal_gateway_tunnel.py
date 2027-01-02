"""The tunnel to this host's loopback, with real sockets: directly, over the stand-in ssh, and over a private sshd."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import getpass
import hashlib
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")
from aiohttp import WSMsgType, WSServerHandshakeError  # noqa: E402

from herdr_engineering import terminal_gateway_tunnel as tunnel  # noqa: E402
from herdr_engineering.terminal_gateway import CLOSE_REVOKED, Gateway  # noqa: E402
from tests.handoff_controller_herdr import wait_for  # noqa: E402
from tests.test_terminal_gateway import IPAD, PHONE, audit, config, drive, ssh_stub  # noqa: E402

ROOT = Path(__file__).parents[1]
EVERY_BYTE = bytes(range(256)) * 8192  # 2 MiB
CHUNK = 256 * 1024
MUCH = 64 * 1024 * 1024  # far more than all buffers on the way hold


@pytest.fixture(params=["direct", "ssh"])
def there(request, tmp_path):
    """How the gateway reaches the host: ``(config values, environment)``."""
    if request.param == "direct":
        return {}, None
    env = {**os.environ, **ssh_stub(tmp_path), "PYTHONPATH": str(ROOT)}
    return {"ssh_host": "far", "ssh_python": sys.executable}, env


def gateway_for(tmp_path, there, whois=lambda ip: IPAD, **kw) -> Gateway:
    values, env = there
    return Gateway(config(tmp_path, **values, **kw), whois=whois, env=env)


@contextlib.asynccontextmanager
async def serving(handle, host: str = "127.0.0.1"):
    writers: list[asyncio.StreamWriter] = []

    async def each(reader, writer):
        writers.append(writer)
        with contextlib.suppress(ConnectionError):
            await handle(reader, writer)

    server = await asyncio.start_server(each, host, 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        for writer in writers:
            if not writer.is_closing():
                writer.transport.abort()


async def digest(reader, writer):
    """Answers only when the client has finished sending, with everything it got."""
    data = await reader.read(-1)
    writer.write(hashlib.sha256(data).digest() + data)
    await writer.drain()
    writer.close()


async def echo(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.close()


async def received(ws, size: int) -> bytes:
    out = bytearray()
    async with asyncio.timeout(30):
        while len(out) < size:
            msg = await ws.receive()
            assert msg.type == WSMsgType.BINARY, msg
            out += msg.data
    return bytes(out)


async def ended(ws) -> int | None:
    async with asyncio.timeout(30):
        while (await ws.receive()).type in (WSMsgType.BINARY, WSMsgType.TEXT):
            pass
    return ws.close_code


def helpers(port: int) -> list[str]:
    listed = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True, check=True).stdout
    return [line for line in listed.splitlines() if f"terminal_gateway_sessions tunnel {port}" in line]


async def gone(port: int) -> None:
    assert await asyncio.to_thread(wait_for, lambda: not helpers(port), 10), helpers(port)


async def both_halves(client, port: int) -> None:
    ws = await client.ws_connect(f"/v1/tunnel/{port}")
    for start in range(0, len(EVERY_BYTE), CHUNK):
        await ws.send_bytes(EVERY_BYTE[start:start + CHUNK])
    await ws.send_json({"type": "eof"})
    got = await received(ws, 32 + len(EVERY_BYTE))
    assert got == hashlib.sha256(EVERY_BYTE).digest() + EVERY_BYTE
    assert await ws.receive_json(timeout=10) == {"type": "eof"}
    assert await ended(ws) == 1000


def test_bytes_go_both_ways_untouched_and_each_side_can_finish_alone(tmp_path, there):
    async def scenario(client):
        async with serving(digest) as port:
            await both_halves(client, port)
            await gone(port)
    drive(gateway_for(tmp_path, there), scenario)
    assert [(e["event"], e["port"]) for e in audit(tmp_path)][0][0] == "tunnel.open" and audit(tmp_path)[-1]["event"] == "tunnel.close"


def test_a_server_that_finishes_first_still_hears_the_client(tmp_path, there):
    heard = []

    async def talk_first(reader, writer):
        writer.write(b"hello")
        writer.write_eof()
        heard.append(await reader.read(-1))

    async def scenario(client):
        async with serving(talk_first) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            assert await received(ws, 5) == b"hello"
            assert await ws.receive_json(timeout=10) == {"type": "eof"}
            await ws.send_bytes(b"still there")
            await ws.send_json({"type": "eof"})
            assert await ended(ws) == 1000
            assert await asyncio.to_thread(wait_for, lambda: heard == [b"still there"], 10), heard
            await gone(port)
    drive(gateway_for(tmp_path, there), scenario)


def test_what_was_sent_arrives_when_the_client_leaves_at_once(tmp_path, there):
    heard = []

    async def listen(reader, writer):
        heard.append(await reader.read(-1))

    async def scenario(client):
        async with serving(listen) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            await ws.send_bytes(b"last words")
            await ws.close()
            assert await asyncio.to_thread(wait_for, lambda: heard == [b"last words"], 10), heard
            await gone(port)
    drive(gateway_for(tmp_path, there), scenario)


def test_a_vanished_client_and_a_reset_server_leave_nothing(tmp_path, there):
    closed = asyncio.Event
    gateway = gateway_for(tmp_path, there)

    async def scenario(client):
        done = closed()

        async def quiet(reader, writer):
            await reader.read(-1)
            done.set()

        async with serving(quiet) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            await ws.send_bytes(b"x")
            ws._response.connection.transport.abort()
            await asyncio.wait_for(done.wait(), 10)
            await gone(port)

        async def reset(reader, writer):
            await reader.read(1)
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\0\0\0\0\0\0\0")
            writer.transport.abort()

        async with serving(reset) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            await ws.send_bytes(b"x")
            await ended(ws)
            await gone(port)
        assert await asyncio.to_thread(wait_for, lambda: not gateway.tunnels.open, 10)
    drive(gateway, scenario)
    assert [e["event"] for e in audit(tmp_path)] == ["tunnel.open", "tunnel.close"] * 2


def test_a_server_that_does_not_read_holds_the_client_back(tmp_path, there):
    async def scenario(client):
        stop = asyncio.Event()

        async def deaf(reader, writer):
            await stop.wait()

        async with serving(deaf) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            sent = 0
            with contextlib.suppress(TimeoutError):
                while sent < MUCH:
                    await asyncio.wait_for(ws.send_bytes(bytes(CHUNK)), 2)
                    sent += CHUNK
            assert sent < MUCH // 2, sent
            stop.set()
            ws._response.connection.transport.abort()
            assert await asyncio.to_thread(wait_for, lambda: not gateway.tunnels.open, 20), "the tunnel stayed"
            await gone(port)
    gateway = gateway_for(tmp_path, there)
    drive(gateway, scenario)


def test_a_client_that_does_not_read_holds_the_server_back(tmp_path, there):
    written = [0]

    async def flood(reader, writer):
        while written[0] < MUCH:
            writer.write(bytes(CHUNK))
            await writer.drain()
            written[0] += CHUNK

    async def scenario(client):
        async with serving(flood) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            previous = -1
            async with asyncio.timeout(30):
                while written[0] != previous:  # until the server cannot write any more
                    previous = written[0]
                    await asyncio.sleep(1)
            assert written[0] < MUCH // 2, written
            ws._response.connection.transport.abort()
            await gone(port)
    drive(gateway_for(tmp_path, there), scenario)


def test_a_port_on_the_v6_loopback_is_found(tmp_path, there):
    async def scenario(client):
        async with serving(digest, "::1") as port:
            await both_halves(client, port)
    drive(gateway_for(tmp_path, there), scenario)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_nothing_listening_is_said_before_the_upgrade(tmp_path, there):
    port = free_port()

    async def scenario(client):
        response = await client.get(f"/v1/tunnel/{port}", headers=UPGRADE)
        assert response.status == 502 and await response.json() == {"error": f"nothing answers on port {port}"}
    gateway = gateway_for(tmp_path, there)
    drive(gateway, scenario)
    assert not (tmp_path / "audit.jsonl").exists() and not gateway.tunnels.open


UPGRADE = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode("ascii")}


def test_only_control_devices_and_no_web_page_open_a_tunnel(tmp_path, monkeypatch):
    env = ssh_stub(tmp_path)  # would record a login

    async def refused(client):
        assert (await client.get("/v1/tunnel/8000", headers=UPGRADE)).status == 403

    async def pages(client):
        for origin in ("https://evil.example", "https://dash.example", "null"):  # not even a listed one
            assert (await client.get("/v1/tunnel/8000", headers={**UPGRADE, "Origin": origin})).status == 403, origin
        assert (await client.get("/v1/tunnel/8000", headers={**UPGRADE, "Host": "evil.example"})).status == 403

    async def bad(client):
        for port in ("0", "65536", "-1", "x", "80x", str(client.server.port), "29990"):
            response = await client.get(f"/v1/tunnel/{port}", headers=UPGRADE)
            assert response.status == 400, port
        assert (await client.get("/v1/tunnel/8000")).status == 426

    far = {"ssh_host": "far"}
    drive(Gateway(config(tmp_path, **far), whois=lambda ip: PHONE, env=env), refused)
    drive(Gateway(config(tmp_path, origins=frozenset({"https://dash.example"}), **far), whois=lambda ip: IPAD, env=env), pages)
    drive(Gateway(config(tmp_path, **far), whois=lambda ip: IPAD, env=env), bad)
    assert not (tmp_path / "ssh-calls").exists() and not (tmp_path / "audit.jsonl").exists()


def test_one_audit_record_per_device_and_port_and_a_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(tunnel, "MAX_TUNNELS", 2)
    gateway = Gateway(config(tmp_path), whois=lambda ip: IPAD)

    async def scenario(client):
        async with serving(echo) as port:
            first = await client.ws_connect(f"/v1/tunnel/{port}")
            second = await client.ws_connect(f"/v1/tunnel/{port}")
            with pytest.raises(WSServerHandshakeError) as full:
                await client.ws_connect(f"/v1/tunnel/{port}")
            assert full.value.status == 503
            await first.close()
            await second.send_bytes(b"secret")
            assert await received(second, 6) == b"secret"
            assert [e["event"] for e in audit(tmp_path)] == ["tunnel.open"]
            await second.close()
            assert await asyncio.to_thread(wait_for, lambda: not gateway.tunnels.open, 10)
    drive(gateway, scenario)
    opened, closed = audit(tmp_path)
    assert (opened["event"], closed["event"], opened["node"]) == ("tunnel.open", "tunnel.close", IPAD.node)
    assert "peer" not in opened and "secret" not in str(audit(tmp_path))


def test_no_tunnel_without_an_audit_record(tmp_path):
    (tmp_path / "audit.jsonl").mkdir()
    gateway = Gateway(config(tmp_path), whois=lambda ip: IPAD)

    async def scenario(client):
        async with serving(echo) as port:
            with pytest.raises(WSServerHandshakeError) as refused:
                await client.ws_connect(f"/v1/tunnel/{port}")
            assert refused.value.status == 503
    drive(gateway, scenario)
    assert not gateway.tunnels.open


def test_a_device_that_loses_its_right_loses_its_tunnels(tmp_path, there):
    current = [IPAD]

    async def scenario(client):
        done = asyncio.Event()

        async def until_closed(reader, writer):
            await echo(reader, writer)
            done.set()

        async with serving(until_closed) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}")
            await ws.send_bytes(b"x")
            await received(ws, 1)
            current[0] = PHONE
            assert await ended(ws) == CLOSE_REVOKED
            await asyncio.wait_for(done.wait(), 10)
            await gone(port)
    drive(gateway_for(tmp_path, there, whois=lambda ip: current[0], recheck_seconds=0.3), scenario)


def test_anything_but_bytes_and_eof_ends_the_tunnel(tmp_path):
    async def scenario(client):
        async with serving(echo) as port:
            for message in ('{"type":"connect","port":22}', "nope"):
                ws = await client.ws_connect(f"/v1/tunnel/{port}")
                await ws.send_str(message)
                assert await ended(ws) == 1008
    drive(Gateway(config(tmp_path), whois=lambda ip: IPAD), scenario)


# ---------------------------------------------------------------------------------------------------------- a real sshd
@pytest.fixture
def real_sshd(tmp_path):
    """A private sshd on the loopback that accepts one throwaway key, and an ``ssh`` for the gateway that knows it."""
    sshd, ssh, keygen = shutil.which("sshd") or "/usr/sbin/sshd", shutil.which("ssh"), shutil.which("ssh-keygen")
    if not (Path(sshd).exists() and ssh and keygen):
        pytest.skip("no sshd here")
    for name in ("host", "user"):
        subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / name)], check=True)
    port = free_port()
    (tmp_path / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp_path / 'host'}\nAuthorizedKeysFile {tmp_path / 'user.pub'}\n"
        f"PidFile {tmp_path / 'sshd.pid'}\nStrictModes no\nUsePAM no\nPasswordAuthentication no\nAllowTcpForwarding no\n")
    (tmp_path / "known_hosts").write_text(f"[127.0.0.1]:{port} {(tmp_path / 'host.pub').read_text()}")
    (tmp_path / "ssh_config").write_text(
        f"Host far\n  HostName 127.0.0.1\n  Port {port}\n  User {getpass.getuser()}\n  IdentityFile {tmp_path / 'user'}\n"
        f"  IdentitiesOnly yes\n  IdentityAgent none\n  UserKnownHostsFile {tmp_path / 'known_hosts'}\n")
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "ssh").write_text(f"#!/bin/sh\nexec {ssh} -F {shlex.quote(str(tmp_path / 'ssh_config'))} \"$@\"\n")
    (folder / "python").write_text(f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(ROOT))} exec {shlex.quote(sys.executable)} \"$@\"\n")
    for program in folder.iterdir():
        program.chmod(0o755)
    log = tmp_path / "sshd.log"
    with open(log, "wb") as out:
        server = subprocess.Popen([sshd, "-D", "-e", "-f", str(tmp_path / "sshd_config")], stderr=out, stdout=out)
    try:
        env = {**os.environ, "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path)}
        probe = [str(folder / "ssh"), "-o", "BatchMode=yes", "far", "true"]
        if not wait_for(lambda: server.poll() is not None or subprocess.run(probe, capture_output=True).returncode == 0, 10) or server.poll() is not None:
            pytest.skip(f"a private sshd does not work here: {log.read_text()[-300:]}")
        yield ({"ssh_host": "far", "ssh_python": str(folder / "python")}, env), log
    finally:
        server.terminate()
        server.wait(10)


def test_over_a_real_sshd_tunnels_share_their_login(tmp_path, real_sshd):
    there, log = real_sshd
    gateway = gateway_for(tmp_path, there)
    logins = log.read_text().count("Accepted publickey")

    async def scenario(client):
        async with serving(digest) as port:
            await asyncio.gather(*(both_halves(client, port) for _ in range(6)))
            await both_halves(client, port)
            await gone(port)
        async with serving(echo) as port:
            many = [await client.ws_connect(f"/v1/tunnel/{port}") for _ in range(12)]  # more than sshd's 10 sessions
            for n, ws in enumerate(many):
                await ws.send_bytes(bytes([n]))
                assert await received(ws, 1) == bytes([n])
            for ws in many:
                ws._response.connection.transport.abort()
            await gone(port)
        control = gateway.tunnels.control_dir
        assert control and Path(control).stat().st_mode & 0o777 == 0o700
    drive(gateway, scenario)
    assert log.read_text().count("Accepted publickey") - logins == 2, log.read_text()
    assert gateway.tunnels.control_dir is None, "the shared connections end with the gateway"


def test_shutdown_accounts_for_late_tunnel_close(tmp_path, real_sshd):
    there, _ = real_sshd
    gateway = gateway_for(tmp_path, there)

    async def scenario(client):
        async with serving(echo) as port:
            ws = await client.ws_connect(f"/v1/tunnel/{port}", autoclose=False)
            await ws.send_bytes(b"ready")
            assert await received(ws, 5) == b"ready"
            assert gateway.tunnels.open == 1
            await gateway.tunnels.close()
            await ws.close()
            async with asyncio.timeout(8):
                while gateway.tunnels.open:
                    await asyncio.sleep(0.02)
            assert not gateway.tunnels._ports
            assert not any(gateway.tunnels._shared)

    drive(gateway, scenario)
    assert [event["event"] for event in audit(tmp_path)] == ["tunnel.open", "tunnel.close"]
