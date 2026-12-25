"""Terminal gateway: watch, and from approved devices type into, this host's Herdr panes over a WebSocket (ADR-0009).

One small process per host, next to an unmodified Herdr. A stream is one ``herdr terminal session observe|control`` child
whose NDJSON records are translated to WebSocket messages; the gateway never creates a pane, a shell or a Herdr session.

Access is the caller's tailnet identity (tailscaled ``whois`` of the TCP peer), denied by default:

* a login in ``users`` may list panes and watch them;
* typing also needs the caller's *device* in ``control_nodes`` (full tailnet name). Remove the name, or the device from
  the tailnet, to revoke it: open streams are checked again every ``recheck_seconds``.

There are no tokens. Loopback gets no special trust, so putting a local reverse proxy in front denies everybody instead of
lending them the proxy's identity. Needs the ``terminal-gateway`` extra (aiohttp).

Wire format of ``GET /v1/panes/{pane}/terminal`` (query: mode=observe|control, cols, rows, takeover=1):

* server binary = raw ANSI bytes; server text = ``ready``, ``size`` (before the first frame of that size), ``closed``;
* client binary = input bytes; client text = ``resize``, ``scroll``, ``mouse``, ``release``. All need mode=control.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import WSCloseCode, WSMsgType, web

from .control_plane.browser_guard import host_ok
from .fabric_access import Identity, TailscaleWhois

log = logging.getLogger(__name__)

DEFAULT_PORT = 29990
MAX_INPUT_BYTES = 64 * 1024
MAX_RECORD_BYTES = 32 * 1024 * 1024  # one NDJSON line; a full frame with graphics is far above asyncio's 64 KiB default
CLOSE_REVOKED = 4403
_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_PANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")
_PANE_FIELDS = ("pane_id", "tab_id", "workspace_id", "agent", "agent_status", "label", "cwd", "focused")
_KEYS = {"users", "control_nodes", "bind", "port", "hosts", "origins", "tls_cert", "tls_key", "audit_log", "max_streams",
         "recheck_seconds", "herdr_bin", "herdr_session"}


class GatewayConfigError(ValueError):
    pass


@dataclass(frozen=True)
class GatewayConfig:
    users: frozenset[str]
    bind: str
    audit_log: Path
    control_nodes: frozenset[str] = frozenset()
    port: int = DEFAULT_PORT
    hosts: frozenset[str] = frozenset()
    origins: frozenset[str] = frozenset()
    tls_cert: str | None = None
    tls_key: str | None = None
    max_streams: int = 32
    recheck_seconds: float = 30.0
    herdr_bin: str = "herdr"
    herdr_session: str | None = None


def _names(raw: Mapping[str, Any], key: str) -> frozenset[str]:
    value = raw.get(key) or []
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise GatewayConfigError(f"terminal_gateway.{key} must be a list of names")
    return frozenset(v.strip().lower().rstrip("./") for v in value)


def _number(raw: Mapping[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = raw.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise GatewayConfigError(f"terminal_gateway.{key} must be a whole number from {low} to {high}")
    return value


def parse_config(raw: object, *, state_dir: Path) -> GatewayConfig:
    """Validate the ``terminal_gateway`` section of the machine config. Unknown keys are errors: a misspelt access key
    must not silently mean something else."""
    if not isinstance(raw, dict):
        raise GatewayConfigError("no terminal_gateway section in the machine config, so nobody is allowed; see docs/operations/terminal-gateway.md")
    if unknown := set(raw) - _KEYS:
        raise GatewayConfigError(f"unknown terminal_gateway keys: {', '.join(sorted(map(str, unknown)))}")
    users, nodes = _names(raw, "users"), _names(raw, "control_nodes")
    if not users:
        raise GatewayConfigError("terminal_gateway.users is empty, so nobody would be allowed")
    if short := sorted(n for n in nodes if "." not in n):
        raise GatewayConfigError(f"terminal_gateway.control_nodes needs full tailnet names (device.tailnet.ts.net), not {', '.join(short)}")
    try:
        bind = ipaddress.ip_address(str(raw.get("bind")))
    except ValueError:
        raise GatewayConfigError("terminal_gateway.bind must be this host's tailnet IP address") from None
    if not any(bind in net for net in _TAILNET):
        raise GatewayConfigError("terminal_gateway.bind must be a tailnet address; the gateway never listens on another interface")
    text = {}
    for key in ("tls_cert", "tls_key", "audit_log", "herdr_bin", "herdr_session"):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            raise GatewayConfigError(f"terminal_gateway.{key} must be text")
        text[key] = value
    if bool(text["tls_cert"]) != bool(text["tls_key"]):
        raise GatewayConfigError("terminal_gateway.tls_cert and tls_key go together")
    if text["herdr_session"] and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", text["herdr_session"]):
        raise GatewayConfigError("terminal_gateway.herdr_session is not a valid session name")
    return GatewayConfig(
        users=users, control_nodes=nodes, bind=str(bind), port=_number(raw, "port", DEFAULT_PORT, 1024, 65535),
        hosts=_names(raw, "hosts"), origins=_names(raw, "origins"), tls_cert=text["tls_cert"], tls_key=text["tls_key"],
        audit_log=Path(text["audit_log"]).expanduser() if text["audit_log"] else state_dir / "terminal-gateway.jsonl",
        max_streams=_number(raw, "max_streams", 32, 1, 256), recheck_seconds=_number(raw, "recheck_seconds", 30, 5, 300),
        herdr_bin=text["herdr_bin"] or "herdr", herdr_session=text["herdr_session"])


def access_level(cfg: GatewayConfig, ident: Identity | None) -> str | None:
    """``control``, ``observe`` or None. Tagged devices have no login, so they are never allowed."""
    if ident is None or not ident.user or ident.user.lower() not in cfg.users:
        return None
    return "control" if ident.node and ident.node.lower() in cfg.control_nodes else "observe"


def _int(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"expected a whole number from {low} to {high}")
    return value


def _choice(value: object, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise ValueError(f"expected one of {', '.join(allowed)}")
    return str(value)


def control_command(text: str) -> dict[str, Any]:
    """Rebuild one client text message as a Herdr command. Only known fields are copied; anything else raises ValueError."""
    msg = json.loads(text)
    if not isinstance(msg, dict):
        raise ValueError("expected an object")
    kind = msg.get("type")
    if kind == "resize":
        return {"type": "terminal.resize", "cols": _int(msg.get("cols"), 10, 500), "rows": _int(msg.get("rows"), 3, 300)}
    if kind == "scroll":
        return {"type": "terminal.scroll", "direction": _choice(msg.get("direction"), ("up", "down")),
                "lines": _int(msg.get("lines"), 1, 1000), "source": _choice(msg.get("source", "wheel"), ("wheel", "page_key"))}
    if kind == "mouse":
        return {"type": "terminal.mouse", "action": _choice(msg.get("action"), ("down", "up", "drag", "move")),
                "button": _choice(msg.get("button", "left"), ("left", "right", "middle")),
                "column": _int(msg.get("column"), 0, 499), "row": _int(msg.get("row"), 0, 299),
                "modifiers": _int(msg.get("modifiers", 0), 0, 7)}
    if kind == "release":
        return {"type": "terminal.release"}
    raise ValueError("unknown message type")


class Audit:
    """Append-only JSONL, mode 0600: who opened which pane, how, and how many bytes were typed. Never what was typed."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, event: str, **fields: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}) + "\n")


@dataclass
class Gateway:
    cfg: GatewayConfig
    whois: Callable[[str], Identity | None] = field(default_factory=lambda: TailscaleWhois().lookup)
    env: Mapping[str, str] | None = None  # environment of the herdr children (tests point it at a private server)
    streams: int = 0

    def __post_init__(self) -> None:
        self.audit = Audit(self.cfg.audit_log)

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=MAX_INPUT_BYTES)
        app.router.add_get("/v1/whoami", self._whoami)
        app.router.add_get("/v1/panes", self._panes)
        app.router.add_get("/v1/panes/{pane}/terminal", self._terminal)
        return app

    # -- access --------------------------------------------------------------------------------------------------------
    async def _identify(self, peer: str | None) -> tuple[Identity | None, str | None]:
        """The caller and its access level, always asked fresh; a failed lookup is no access."""
        if not peer:
            return None, None
        try:
            ident = await asyncio.to_thread(self.whois, peer.split("%")[0])
        except Exception as exc:  # noqa: BLE001 - whatever failed, the answer is "not identified"
            log.warning("tailnet identity lookup failed: %s", type(exc).__name__)
            return None, None
        return ident, access_level(self.cfg, ident)

    @web.middleware
    async def _guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        origin = request.headers.get("Origin")
        if not host_ok(request.host, self.cfg.hosts):  # DNS rebinding
            return web.json_response({"error": "unknown host name; add it to terminal_gateway.hosts"}, status=403)
        if origin is not None and origin.lower() not in self.cfg.origins:  # another site's page in an allowed browser
            return web.json_response({"error": "origin not allowed"}, status=403)
        peer = request.transport.get_extra_info("peername") if request.transport else None
        request["peer"] = peer[0] if peer else None  # the TCP peer only; forwarded headers are never read
        request["ident"], request["level"] = await self._identify(request["peer"])
        if request["level"] is None:
            log.warning("denied %s", request["peer"])
            return web.json_response({"error": "this user or device is not allowed"}, status=403)
        response = await handler(request)
        if origin is not None and not response.prepared:
            response.headers.update({"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
        return response

    # -- JSON routes ---------------------------------------------------------------------------------------------------
    async def _whoami(self, request: web.Request) -> web.Response:
        return web.json_response({"user": request["ident"].user, "node": request["ident"].node, "access": request["level"]})

    def _argv(self, *args: str) -> list[str]:
        session = ["--session", self.cfg.herdr_session] if self.cfg.herdr_session else []
        return [self.cfg.herdr_bin, *session, *args]

    async def _panes(self, request: web.Request) -> web.Response:
        try:
            proc = await asyncio.create_subprocess_exec(*self._argv("pane", "list"), env=self.env, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 10)
            finally:
                await _stop(proc)
            panes = json.loads(out)["result"]["panes"]
        except (OSError, TimeoutError, ValueError, KeyError, TypeError):
            return web.json_response({"error": "herdr did not answer on this host"}, status=502)
        return web.json_response({"panes": [{k: p.get(k) for k in _PANE_FIELDS} for p in panes]})

    # -- the stream ----------------------------------------------------------------------------------------------------
    async def _terminal(self, request: web.Request) -> web.StreamResponse:
        pane, query = request.match_info["pane"], request.query
        try:
            if not _PANE.fullmatch(pane):
                raise ValueError("invalid pane id")
            mode = _choice(query.get("mode", "observe"), ("observe", "control"))
            cols, rows = _int(int(query.get("cols", "80")), 10, 500), _int(int(query.get("rows", "24")), 3, 300)
            takeover = _choice(query.get("takeover", "0"), ("0", "1")) == "1"
            if takeover and mode != "control":
                raise ValueError("takeover needs mode=control")
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if mode == "control" and request["level"] != "control":
            return web.json_response({"error": "this device may watch but not type; add it to terminal_gateway.control_nodes"}, status=403)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_INPUT_BYTES)
        if not ws.can_prepare(request):
            return web.json_response({"error": "this address needs a WebSocket"}, status=426)
        if self.streams >= self.cfg.max_streams:
            return web.json_response({"error": "too many open terminals"}, status=503)
        self.streams += 1
        who = {"user": request["ident"].user, "node": request["ident"].node, "peer": request["peer"], "pane": pane, "mode": mode}
        stats = {"input_bytes": 0}
        opened, proc, reason = False, None, "gateway error"
        try:
            try:
                self.audit.write("open", **who, takeover=takeover)
            except OSError as exc:  # an unrecorded terminal is refused, not allowed
                log.error("audit log not writable: %s", exc)
                return web.json_response({"error": "the audit log is not writable"}, status=503)
            opened = True
            args = ["terminal", "session", mode, pane, "--cols", str(cols), "--rows", str(rows), *(["--takeover"] if takeover else [])]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self._argv(*args), env=self.env, limit=MAX_RECORD_BYTES, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.PIPE)
            except OSError:
                reason = "herdr could not be started"
                return web.json_response({"error": reason}, status=502)
            await ws.prepare(request)
            await ws.send_json({"type": "ready", "pane": pane, "mode": mode})
            tasks = {asyncio.create_task(self._output(proc, ws)), asyncio.create_task(self._input(proc, ws, mode, stats)),
                     asyncio.create_task(self._recheck(request["peer"], mode))}
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            code, reason = next((r for r in results if isinstance(r, tuple)), (WSCloseCode.INTERNAL_ERROR, "stream failed"))
            for task in done:
                if (exc := task.exception()) and not isinstance(exc, ConnectionError):
                    log.error("terminal stream failed", exc_info=exc)
            await _stop(proc)  # before the goodbye: Herdr gives the pane its desktop size back when the controller goes
            if not ws.closed:
                try:
                    async with asyncio.timeout(5):  # a client that stopped reading must not hold its slot
                        await ws.send_json({"type": "closed", "reason": reason})
                        await ws.close(code=code)
                except (ConnectionError, TimeoutError):
                    pass
            return ws
        finally:
            self.streams -= 1
            if proc is not None:
                await _stop(proc)
            if opened:
                try:
                    self.audit.write("close", **who, reason=reason, **stats)
                except OSError as exc:
                    log.error("audit log not writable: %s", exc)

    async def _output(self, proc: asyncio.subprocess.Process, ws: web.WebSocketResponse) -> tuple[int, str]:
        assert proc.stdout is not None
        size = None
        while line := await proc.stdout.readline():
            record = json.loads(line)
            if record.get("type") == "terminal.closed":
                return WSCloseCode.OK, str(record.get("reason") or "closed")
            if record.get("type") != "terminal.frame":
                continue
            if (now := (record["width"], record["height"])) != size:
                size = now
                await ws.send_json({"type": "size", "cols": now[0], "rows": now[1]})
            await ws.send_bytes(base64.b64decode(record["bytes"]))
        return WSCloseCode.OK, "herdr ended the stream"

    async def _input(self, proc: asyncio.subprocess.Process, ws: web.WebSocketResponse, mode: str, stats: dict[str, int]) -> tuple[int, str]:
        assert proc.stdin is not None
        async for msg in ws:
            if msg.type not in (WSMsgType.BINARY, WSMsgType.TEXT):
                break
            if mode != "control":
                return WSCloseCode.POLICY_VIOLATION, "this stream is watch-only"
            if msg.type == WSMsgType.BINARY:
                stats["input_bytes"] += len(msg.data)
                command = {"type": "terminal.input", "bytes": base64.b64encode(msg.data).decode()}
            else:
                try:
                    command = control_command(msg.data)
                except ValueError as exc:
                    return WSCloseCode.POLICY_VIOLATION, f"invalid message: {exc}"
            proc.stdin.write(json.dumps(command).encode() + b"\n")
            await proc.stdin.drain()
        return WSCloseCode.OK, "client left"

    async def _recheck(self, peer: str | None, mode: str) -> tuple[int, str]:
        while True:
            await asyncio.sleep(self.cfg.recheck_seconds)
            _, level = await self._identify(peer)
            if level is None or (mode == "control" and level != "control"):
                return CLOSE_REVOKED, "access was revoked"


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()


def serve(cfg: GatewayConfig) -> None:
    context = None
    if cfg.tls_cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cfg.tls_cert, cfg.tls_key)
    web.run_app(Gateway(cfg).app(), host=cfg.bind, port=cfg.port, ssl_context=context, access_log=None)
