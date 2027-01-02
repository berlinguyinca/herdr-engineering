"""``GET /v1/events``: what agents want heard goes to the one device that was last in somebody's hand (ADR-0009).

While a device is connected, ``device_outbox.watch`` runs where the agents are (over SSH if needed). Each item it prints
is sent to the device with the latest ``here``; its ``done`` or ``failed`` goes back to the waiting command.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import WSCloseCode, WSMsgType, web

if TYPE_CHECKING:
    from .terminal_gateway import Gateway

log = logging.getLogger(__name__)

MAX_DEVICES = 16
MAX_MESSAGE = 64 * 1024  # from a device
REPLY_SECONDS = 5  # a command waits no longer
SEND_SECONDS = 5
RESTART_SECONDS = 2


@dataclass(eq=False)
class _Device:
    ws: web.WebSocketResponse
    name: str
    node: str
    joined: int
    here: int = 0  # the order of its last "here" among all devices'
    sending: asyncio.Lock = field(
        default_factory=asyncio.Lock
    )  # a sound's two frames belong together
    waiting: dict[str, asyncio.Future] = field(default_factory=dict)

    def disconnect(self) -> None:
        # A sent clip may have played. Report uncertainty instead of replaying it on another device.
        for pending in self.waiting.values():
            if not pending.done():
                pending.set_result({"ok": False, "error": "device disconnected before confirming playback"})


class Events:
    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway
        self.devices: list[_Device] = []
        self._order = itertools.count(1)
        self._watcher: asyncio.Task | None = None
        self._outbox_process: asyncio.subprocess.Process | None = None

    async def handle(self, request: web.Request) -> web.StreamResponse:
        gateway = self.gateway
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_MESSAGE)
        if not ws.can_prepare(request):
            return web.json_response({"error": "this address needs a WebSocket"}, status=426)
        if len(self.devices) >= MAX_DEVICES:
            return web.json_response({"error": "too many devices are listening"}, status=503)
        node = str(request["ident"].node)
        device = _Device(ws, node.split(".")[0], node, next(self._order))
        self.devices.append(device)
        try:
            await ws.prepare(request)
            if self._watcher is None:
                self._watcher = asyncio.create_task(self._watch())
            tasks = [
                asyncio.create_task(t)
                for t in (
                    self._input(device),
                    gateway._stopping(),
                    gateway._recheck(request["peer"], "observe"),
                )
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            code, reason = next(
                (t.result() for t in done if not t.exception()),
                (WSCloseCode.INTERNAL_ERROR, "events failed"),
            )
            self.devices.remove(device)  # before the goodbye: nothing more goes to it
            await gateway.goodbye(ws, code, reason)
            return ws
        finally:
            if device in self.devices:
                self.devices.remove(device)
            device.disconnect()
            if not self.devices and self._watcher is not None:
                watcher, self._watcher = self._watcher, None
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    async def _input(self, device: _Device) -> tuple[int, str]:
        async for msg in device.ws:
            if msg.type == WSMsgType.ERROR:
                break
            try:
                if msg.type != WSMsgType.TEXT or not isinstance(body := json.loads(msg.data), dict):
                    raise ValueError
                kind, ident = body.get("type"), body.get("id")
                if kind == "here":
                    device.here = next(self._order)
                elif kind in ("done", "failed") and isinstance(ident, str):
                    if (reply := device.waiting.get(ident)) and not reply.done():
                        error = "".join(
                            c
                            for c in str(body.get("error") or "it failed")[:200]
                            if c.isprintable()
                        )
                        reply.set_result(
                            {"ok": True} if kind == "done" else {"ok": False, "error": error}
                        )
                else:
                    raise ValueError
            except (ValueError, RecursionError):
                return WSCloseCode.POLICY_VIOLATION, "send here, done or failed"
        return WSCloseCode.OK, "client left"

    # -- the outbox ----------------------------------------------------------------------------------------------------
    async def _watch(self) -> None:
        """Run the watcher until cancelled, and again if it ends by itself."""
        gateway = self.gateway
        package = str(Path(__file__).resolve().parents[1])
        env = dict(gateway.env or os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (package, env.get("PYTHONPATH"))))
        while True:
            deliveries: set[asyncio.Task] = set()
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *gateway._outbox_argv(),
                    env=env if not gateway.cfg.ssh_host else gateway.env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                self._outbox_process = proc
                assert proc.stdout is not None
                async for line in gateway.records(proc.stdout):
                    task = asyncio.create_task(self._deliver(line, proc))
                    deliveries.add(task)
                    task.add_done_callback(deliveries.discard)
                log.warning("the outbox watcher ended")
            except (OSError, ValueError) as exc:
                log.warning("the outbox cannot be watched: %s", exc)
            finally:
                for task in deliveries:
                    task.cancel()
                if proc is not None:
                    await gateway.finish(proc)
                    # A newly connected device may have started a different watcher.
                    if self._outbox_process is proc:
                        self._outbox_process = None
            await asyncio.sleep(RESTART_SECONDS)

    async def _deliver(self, line: bytes, proc: asyncio.subprocess.Process) -> None:
        try:
            found = json.loads(line)
            item, data = found["item"], base64.b64decode(found["data"])
            ident, kind, pane = item["id"], item["kind"], item.get("pane")
            if kind == "say":
                message: dict[str, Any] = {
                    "type": "say",
                    "id": ident,
                    "text": data.decode("utf-8", "replace"),
                    "pane": pane,
                }
                sound = None
            else:
                message = {
                    "type": "play",
                    "id": ident,
                    "name": item["name"],
                    "format": item["format"],
                    "size": len(data),
                    "pane": pane,
                }
                sound = data
        except (ValueError, KeyError, TypeError):
            log.warning("an item of the outbox could not be read")
            return
        for device in sorted(self.devices, key=lambda d: (d.here, d.joined), reverse=True):
            try:  # kind and size, never the contents
                self.gateway.audit.write(
                    "device.sound", node=device.node, kind=kind, bytes=len(data)
                )
            except OSError as exc:
                log.error("audit log not writable: %s", exc)
                return
            reply = device.waiting[ident] = asyncio.get_running_loop().create_future()
            try:
                try:
                    async with device.sending, asyncio.timeout(SEND_SECONDS):
                        await device.ws.send_json(message)
                        if sound is not None:
                            await device.ws.send_bytes(sound)
                except (ConnectionError, TimeoutError):
                    continue  # it did not get it: the next one
                with contextlib.suppress(TimeoutError, ConnectionError):
                    async with asyncio.timeout(REPLY_SECONDS):
                        result = {"id": ident, "name": device.name, **await reply}
                        assert proc.stdin is not None
                        proc.stdin.write(json.dumps(result).encode() + b"\n")
                        await proc.stdin.drain()
                return
            finally:
                device.waiting.pop(ident, None)
