"""``GET /v1/tunnel/{port}``: one WebSocket is one TCP connection to the loopback of the computer the agents run on (ADR-0009).

So that a page at ``localhost:PORT`` there opens in a browser on the device. Over SSH the connection runs through
``terminal_gateway_relay`` on a connection that tunnels share, so that the six a page opens at once cost one login.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import struct
import tempfile
from typing import TYPE_CHECKING

from aiohttp import WSCloseCode, WSMsgType, web

from .terminal_gateway_relay import CHUNK, CONNECT_SECONDS

if TYPE_CHECKING:
    from .terminal_gateway import Gateway

log = logging.getLogger(__name__)

MAX_TUNNELS = 64
SHARED_SESSIONS = 8  # on one SSH connection; sshd refuses an eleventh by default
SHARED_SECONDS = 60  # an unused shared connection stays this long
FLUSH_SECONDS = 2  # for what is still on its way when the client has left
PROBE_SECONDS = 1
HEARTBEAT = 60  # longer than a terminal's: a server that is busy reading holds the pong back too
_PORT = re.compile(r"[0-9]{1,5}")


class _Direct:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    async def read(self) -> bytes:
        return await self.reader.read(CHUNK)

    async def write(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def finish(self) -> None:
        self.writer.write_eof()

    async def broken(self) -> None:
        await asyncio.Future()  # a socket says so when it is read or written

    async def close(self, flush: bool) -> None:
        if flush:
            self.writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(FLUSH_SECONDS):
                    await self.writer.wait_closed()
                return
        self.writer.transport.abort()


class _Far:
    """The same through ssh and the relay, which frames both directions."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        self.proc, self.stdin, self.stdout = proc, proc.stdin, proc.stdout

    async def read(self) -> bytes:
        try:
            size = struct.unpack(">I", await self.stdout.readexactly(4))[0]
            if size > CHUNK:
                raise ConnectionError("not a frame of the relay")
            return await self.stdout.readexactly(size)
        except (
            asyncio.IncompleteReadError
        ):  # the relay or ssh ended without saying that the server had
            raise ConnectionError("the tunnel broke") from None

    async def write(self, data: bytes) -> None:
        if data:
            self.stdin.write(struct.pack(">I", len(data)) + data)
            await self.stdin.drain()

    async def finish(self) -> None:
        self.stdin.write(bytes(4))
        await self.stdin.drain()

    async def broken(self) -> None:
        await self.proc.wait()  # the server reset the connection, or ssh ended

    async def close(self, flush: bool) -> None:
        if flush:
            self.stdin.close()  # the relay ends once it has passed everything on
        elif self.proc.returncode is None:
            self.proc.kill()
        for seconds in (
            FLUSH_SECONDS,
            FLUSH_SECONDS,
        ):  # read to the end, or the process is never reaped
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(seconds):
                    while await self.stdout.read(CHUNK):
                        pass
                    await self.proc.wait()
                    return
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()


class Tunnels:
    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway
        self.open = 0
        self.control_dir: str | None = None  # of the shared SSH connections' sockets
        self._ports: dict[tuple[str, int], int] = {}  # per device and port: how many connections
        self._shared: list[int] = []  # per shared SSH connection: how many tunnels
        self._starting = asyncio.Lock()

    # -- the connection ------------------------------------------------------------------------------------------------
    def _control(self, slot: int) -> tuple[str, ...]:
        return "-o", f"ControlPath={self.control_dir}/{slot}"

    async def _ssh(self, *options: str, command: str = "") -> int:
        """An ssh call about a shared connection; nothing of it is read, and the connection it leaves holds no pipe."""
        cfg = self.gateway.cfg
        proc = await asyncio.create_subprocess_exec(
            *self.gateway._ssh(options, command),
            env=self.gateway.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(2 * CONNECT_SECONDS):
                return await proc.wait()
        except TimeoutError:
            log.warning("over ssh to %s: the shared connection did not answer", cfg.ssh_host)
            return 255
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def _share(self) -> int:
        """The number of a shared connection with room, which is up if the host can be reached."""
        async with self._starting:
            if self.gateway.stopping.is_set():
                raise web.HTTPServiceUnavailable()
            if self.control_dir is None:  # a short path: a socket's name may have about 100 bytes
                self.control_dir = tempfile.mkdtemp(prefix="htg-", dir="/tmp")
            slot = next(
                (i for i, used in enumerate(self._shared) if used < SHARED_SESSIONS),
                len(self._shared),
            )
            if slot == len(self._shared):
                self._shared.append(0)
            if await self._ssh(*self._control(slot), "-O", "check"):
                await self._ssh(
                    *self._control(slot),
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    f"ControlPersist={SHARED_SECONDS}",
                    command="true",
                )
            self._shared[slot] += 1
            return slot

    async def _connect(self, port: int) -> tuple[_Direct | _Far | None, int | None, str]:
        """``(connection, shared slot, why not)``."""
        gateway, refused = self.gateway, f"nothing answers on port {port}"
        if not gateway.cfg.ssh_host:
            for host in ("127.0.0.1", "::1"):
                with contextlib.suppress(OSError, TimeoutError):
                    async with asyncio.timeout(CONNECT_SECONDS):
                        return (
                            _Direct(*await asyncio.open_connection(host, port, limit=CHUNK)),
                            None,
                            "",
                        )
            return None, None, refused
        slot = await self._share()
        proc, answer = None, b""
        try:
            command = gateway._relay_command(port)
            proc = await asyncio.create_subprocess_exec(
                *gateway._ssh((*self._control(slot), "-o", "ControlMaster=no"), command),
                env=gateway.env,
                limit=CHUNK,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdout is not None
            with contextlib.suppress(TimeoutError, ValueError):
                async with asyncio.timeout(3 * CONNECT_SECONDS):
                    answer = await proc.stdout.readline()
        except OSError as exc:
            log.warning("ssh could not be started: %s", exc)
        finally:
            if answer != b"ok\n":
                self._shared[slot] -= 1
                if proc is not None:
                    await _Far(proc).close(flush=False)
        if answer == b"ok\n" and proc is not None:
            return _Far(proc), slot, ""
        if answer != b"refused\n":
            log.warning("over ssh to %s: no tunnel to port %s", gateway.cfg.ssh_host, port)
            return None, None, "the host of the agents did not answer"
        return None, None, refused

    async def close(self) -> None:
        """End the shared connections."""
        async with self._starting:
            if self.control_dir is None:
                return
            for slot in range(len(self._shared)):
                await self._ssh(*self._control(slot), "-O", "exit")
            shutil.rmtree(self.control_dir, ignore_errors=True)
            self.control_dir = None
            # A handler may still be finishing its WebSocket handshake after shutdown.
            # It owns its slot through both the connection and the final audit entry.
            if not self.open:
                self._shared.clear()

    # -- the route -----------------------------------------------------------------------------------------------------
    async def handle(self, request: web.Request) -> web.StreamResponse:
        gateway = self.gateway
        if (
            request.headers.get("Origin") is not None
        ):  # the app sends none; no web page opens one, listed or not
            return web.json_response({"error": "a web page cannot open a tunnel"}, status=403)
        if request["level"] != "control":
            return web.json_response(
                {
                    "error": "this device may watch but not connect; add it to terminal_gateway.control_nodes"
                },
                status=403,
            )
        sockname = request.transport.get_extra_info("sockname") if request.transport else None
        raw = request.match_info["port"]
        port = int(raw) if _PORT.fullmatch(raw) else 0
        if not 0 < port < 65536 or port in (gateway.cfg.port, sockname[1] if sockname else None):
            return web.json_response(
                {"error": "a port is 1 to 65535 and not the gateway's own"}, status=400
            )
        ws = web.WebSocketResponse(
            heartbeat=HEARTBEAT, max_msg_size=gateway.max_message, compress=False
        )
        if not ws.can_prepare(request):
            return web.json_response({"error": "this address needs a WebSocket"}, status=426)
        if gateway.stopping.is_set():
            raise web.HTTPServiceUnavailable()
        if self.open >= MAX_TUNNELS:
            return web.json_response({"error": "too many open tunnels"}, status=503)
        self.open += 1
        pipe, slot, counted = None, None, False
        key = (str(request["ident"].node), port)
        who = {"user": request["ident"].user, "node": request["ident"].node, "port": port}
        try:
            pipe, slot, why = await self._connect(port)
            if pipe is None:
                return web.json_response({"error": why}, status=502)
            if not self._ports.get(key):
                try:
                    gateway.audit.write("tunnel.open", **who)
                except OSError as exc:  # an unrecorded tunnel is refused, not allowed
                    log.error("audit log not writable: %s", exc)
                    return web.json_response({"error": "the audit log is not writable"}, status=503)
            self._ports[key] = self._ports.get(key, 0) + 1
            counted = True
            await ws.prepare(request)
            code, reason = await self._relay(request, ws, pipe)
            await pipe.close(
                flush=code == WSCloseCode.OK
            )  # before the goodbye: a revoked device's connection ends now
            pipe = None
            await gateway.goodbye(ws, code, reason)
            return ws
        finally:
            if pipe is not None:
                await pipe.close(flush=False)
            if slot is not None:
                self._shared[slot] -= 1
            if counted:
                self._ports[key] -= 1
                if not self._ports[key]:
                    del self._ports[key]
                    try:
                        gateway.audit.write("tunnel.close", **who)
                    except OSError as exc:
                        log.error("audit log not writable: %s", exc)
            self.open -= 1
            if not self.open and self.control_dir is None:
                self._shared.clear()

    async def _relay(
        self, request: web.Request, ws: web.WebSocketResponse, pipe: _Direct | _Far
    ) -> tuple[int, str]:
        """Until both sides have finished, one is gone, or the right to be here is."""
        finished = {"client": False, "server": False}
        both = (WSCloseCode.OK, "both sides have finished")

        async def down() -> tuple[int, str]:
            try:
                while data := await pipe.read():
                    await ws.send_bytes(
                        data
                    )  # waits while the client is behind, and so then does the server
                finished["server"] = True
                await ws.send_json({"type": "eof"})
            except ConnectionError:
                if ws.closed or request.transport is None or request.transport.is_closing():
                    await asyncio.Future()  # the client left; up passes on what it sent before that
                return WSCloseCode.INTERNAL_ERROR, "the server's connection broke"
            if not finished["client"]:
                await asyncio.Future()
            return both

        async def up() -> tuple[int, str]:
            try:
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY and not finished["client"]:
                        await pipe.write(msg.data)
                    elif (
                        msg.type == WSMsgType.TEXT and not finished["client"] and _is_eof(msg.data)
                    ):
                        finished["client"] = True
                        await pipe.finish()
                        if finished["server"]:
                            return both
                    elif msg.type == WSMsgType.ERROR:
                        break
                    else:
                        return WSCloseCode.POLICY_VIOLATION, 'send bytes, then {"type":"eof"}'
            except ConnectionError:
                return WSCloseCode.INTERNAL_ERROR, "the server's connection broke"
            return WSCloseCode.OK, "client left"

        async def broken() -> tuple[int, str]:
            await pipe.broken()
            if not finished["server"]:  # down reads what is left, and then says so itself
                await asyncio.sleep(FLUSH_SECONDS)
            return WSCloseCode.INTERNAL_ERROR, "the server's connection broke"

        async def gone() -> tuple[int, str]:
            while request.transport is not None and not request.transport.is_closing():
                # Nothing is read from the client while a write to the server waits; writing to it shows that it is gone.
                await asyncio.sleep(PROBE_SECONDS)
                with contextlib.suppress(OSError, TimeoutError):
                    async with asyncio.timeout(PROBE_SECONDS):
                        await ws.ping()
            await asyncio.sleep(FLUSH_SECONDS)
            return WSCloseCode.INTERNAL_ERROR, "client gone"

        tasks = [
            asyncio.create_task(t)
            for t in (
                down(),
                up(),
                broken(),
                gone(),
                self.gateway._stopping(),
                self.gateway._recheck(request["peer"], "control"),
            )
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            if not task.exception():
                return task.result()
            if not isinstance(task.exception(), OSError):
                log.error("tunnel failed", exc_info=task.exception())
        return WSCloseCode.INTERNAL_ERROR, "tunnel failed"


def _is_eof(text: str) -> bool:
    try:
        return json.loads(text) == {"type": "eof"}
    except (ValueError, RecursionError):
        return False
