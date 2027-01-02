"""Terminal gateway: watch, and from approved devices type into and arrange, this host's Herdr panes (ADR-0009).

One small process per host, next to an unmodified Herdr. A stream is one ``herdr terminal session observe|control`` child
whose NDJSON records are translated to WebSocket messages; watching never creates anything, and the gateway never starts
a Herdr session.

Access is the caller's tailnet identity (Tailscale ``whois`` of the TCP peer, see ``terminal_gateway_identity``), denied by
default:

* a login in ``users`` may list panes and watch them;
* typing also needs the caller's *device* in ``control_nodes`` (full tailnet name). Remove the name, or the device from
  the tailnet, to revoke it: open streams are checked again every ``recheck_seconds``.

There are no tokens. Connections from this host itself are refused, so a local reverse proxy in front denies everybody
instead of lending them the host owner's identity. Needs the ``terminal-gateway`` extra (aiohttp).

It also answers ``GET /v1/overview`` (workspaces, tabs, layouts, panes with what their session records say) and, for
devices that may type, creates and closes workspaces, tabs and panes. Such a device can also send an agent a message without
taking its pane over, answer the question a pane shows with keys or a line of text, and store a file for it. A client never
sends a path or a command: it names a file, the gateway places it.

For the person holding the device it also gives a pane's conversation as text (``terminal_gateway_conversation``), sends the
sounds and texts agents want heard (``terminal_gateway_events``, ``device_outbox``) and, for devices that may type, tunnels
to a port on the loopback of the agents' computer (``terminal_gateway_tunnel``). ``GET /v1/host`` says how this computer is
doing (``host_metrics``); only devices that may type learn which processes use it.

A device that may only watch can ask to type (``terminal_gateway_typing``). A device that may type already answers, and an
approval is written to the config that ``install`` wrote and counts at once.

With ``ssh_host`` set it serves the Herdr of that host instead of this one's: every Herdr command then runs there over SSH.
That is for a host whose firewall lets SSH in but not the gateway. Who may do what is still decided here.

Wire format of ``GET /v1/panes/{pane}/terminal`` (query: mode=observe|control, cols, rows, takeover=1). The pane may
be a Herdr pane id or terminal id (``term_...``). A watcher that names no size gets the pane's own:

* server binary = raw ANSI bytes; server text = ``ready``, ``size`` (before the first frame of that size), ``closed``;
* client binary = input bytes; client text = ``resize``, ``scroll``, ``mouse``, ``release``. All need mode=control.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import ssl
import subprocess
import sys
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from aiohttp import WSCloseCode, WSMsgType, web

from . import workspace_files
from .answer_target import AnswerTarget
from .control_plane.browser_guard import host_ok
from .fabric_access import Identity
from .handoff_controller.store import shared_store_root
from .host_metrics import HostSampler
from .native_handoff_timeline import history as timeline_history
from .native_handoff_timeline import link_current
from .native_handover import DestinationChanged, Jobs
from .native_launch import prepare, profiles
from .native_reports import read_report, review_changes
from .native_review_records import enrich
from .project_layout import Layout
from .session_checkpoint_routes import CheckpointRoutes
from .session_publication import Publisher
from .session_publication import handle as handle_publication
from .terminal_gateway_conversation import DEFAULT_MESSAGES, MAX_MESSAGES, of_pane
from .terminal_gateway_events import Events
from .terminal_gateway_host import new_sampler, read_host
from .terminal_gateway_identity import tailscale_source
from .terminal_gateway_sessions import (
    AGENT_KINDS,
    MAX_FILE_BYTES,
    SessionReader,
    StoreFull,
    _session_key,
    agent_kinds,
    fabric_names,
    overview,
    pane_size,
    save_file,
)
from .terminal_gateway_tunnel import Tunnels
from .terminal_gateway_typing import TooManyRequests, TypingRequests, node_name

log = logging.getLogger(__name__)

DEFAULT_PORT = 29990
MAX_INPUT_BYTES = 1024 * 1024  # one WebSocket message, so one paste
MAX_RECORD_BYTES = 32 * 1024 * 1024  # one NDJSON line; a full frame with graphics can be large
CLOSE_REVOKED = 4403
_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_PANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")
_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_TAB = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}:[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
# Nobody is there to answer a question, and an unknown or changed host key is refused. Nothing is forwarded.
_SSH = (
    "ssh",
    "-T",
    "-a",
    "-x",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=10",
    "-o",
    "ServerAliveCountMax=3",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "LogLevel=ERROR",
)
_SSH_OWN = (
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPath=none",
)  # a terminal does not depend on a connection shared with others
_SSH_HOST = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
HERDR_TIMEOUT = 10  # seconds, any one Herdr call
AGENT_SECONDS = 30  # to start an agent in a new pane, including the wait for its shell
MAX_BODY_BYTES = 4096
MAX_LABEL = 64
MAX_MESSAGE_BYTES = 64 * 1024  # Herdr takes it as an argument
MAX_TEXT_LINES = 2000
MAX_SCREEN_ROWS = 300  # of the question an answer is for
MAX_SCREEN_BYTES = 64 * 1024
MAX_ANSWER_BYTES = 4096  # one line of free text
ANSWER_PAUSE = 0.3  # between the text and Return, or the program takes both for one paste
ANSWER_SETTLE = 1.0  # how long the next answer waits for the screen to change
_ANSWER_KEYS = (
    "up",
    "down",
    "left",
    "right",
    "enter",
    "esc",
    "space",
    "tab",
    "shift+tab",
    "backspace",
)
FILE_SECONDS = 120  # to store a file, over SSH too
FEATURES = (
    "answer",
    "conversation",
    "events",
    "files",
    "message",
    "text",
    "tunnel",
)  # so that a client knows without trying
MAX_QUEUED_CHANGES = 8
HOST_REUSE_SECONDS = 5.0  # a reading of this computer younger than this answers again
HOST_STALE_SECONDS = (
    60.0  # CPU and network are rates since the last reading; after this long it is read twice
)
HOST_PRIME_SECONDS = 1.0  # between those two
HOST_FAR_TIMEOUT = 20.0  # over SSH: a login, and always both readings
_PANE_FIELDS = (
    "pane_id",
    "terminal_id",
    "tab_id",
    "workspace_id",
    "agent",
    "agent_status",
    "label",
    "cwd",
    "focused",
)
_KEYS = {
    "users",
    "control_nodes",
    "bind",
    "port",
    "hosts",
    "origins",
    "tls_cert",
    "tls_key",
    "audit_log",
    "max_streams",
    "recheck_seconds",
    "herdr_bin",
    "herdr_session",
    "tailscaled_socket",
    "ssh_host",
    "ssh_python",
    "native_report",
    "native_handover",
    "native_handoff_history",
    "review_records",
    "review_roots",
    "workspace_roots",
    "publish_roots",
    "checkpoint_restore",
    "checkpoint_file_snapshots",
    "worktree_roots",
    "launch_profiles",
}


def _close_message(reason: str) -> bytes:
    """The reason again, in the close frame: some clients lose a message that the close follows at once. A close frame holds 123 bytes."""
    return reason.encode()[:123].decode(errors="ignore").encode()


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
    tailscaled_socket: str | None = None
    ssh_host: str | None = None  # serve the Herdr of this host instead
    ssh_python: str = "python3"  # a Python there that has this package

    launch_profiles: dict[str, dict[str, tuple[str, ...]]] = field(default_factory=dict)
    worktree_roots: tuple[Path, ...] = ()
    native_report: Path | None = None
    native_handover: bool = False
    native_handoff_history: bool = False
    review_records: Path | None = None
    checkpoint_file_snapshots: bool = False
    checkpoint_restore: bool = False  # restore conversations to before a message
    review_roots: tuple[Path, ...] = ()
    workspace_roots: tuple[Path, ...] = ()
    publish_roots: tuple[Path, ...] = ()

    def lookup(self, ip: str) -> Identity | None:
        return tailscale_source(self.tailscaled_socket).lookup(ip)


def _names(raw: Mapping[str, Any], key: str) -> frozenset[str]:
    value = raw.get(key) or []
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise GatewayConfigError(f"terminal_gateway.{key} must be a list of names")
    return frozenset(v.strip().lower().rstrip("./") for v in value)


def _number(raw: Mapping[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = raw.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise GatewayConfigError(
            f"terminal_gateway.{key} must be a whole number from {low} to {high}"
        )
    return value


def _checkout_roots(raw: Mapping[str, Any], key: str) -> list[str]:
    roots = raw.get(key, [])
    message = f"{key} must list canonical absolute checkout paths without symlinks"
    try:
        valid = isinstance(roots, list) and all(
            isinstance(root, str)
            and Path(root).is_absolute()
            and Path(root).resolve() == Path(root)
            for root in roots
        )
    except (OSError, RuntimeError, ValueError):
        valid = False
    if not valid:
        raise GatewayConfigError(message)
    return roots


def parse_config(raw: object, *, state_dir: Path) -> GatewayConfig:
    """Validate the ``terminal_gateway`` section of the machine config. Unknown keys are errors: a misspelt access key
    must not silently mean something else."""
    if not isinstance(raw, dict):
        raise GatewayConfigError(
            "no terminal_gateway section in the machine config, so nobody is allowed; see docs/operations/terminal-gateway.md"
        )
    if unknown := set(raw) - _KEYS:
        raise GatewayConfigError(
            f"unknown terminal_gateway keys: {', '.join(sorted(map(str, unknown)))}"
        )
    users, nodes = _names(raw, "users"), _names(raw, "control_nodes")
    if not users:
        raise GatewayConfigError("terminal_gateway.users is empty, so nobody would be allowed")
    if short := sorted(n for n in nodes if "." not in n):
        raise GatewayConfigError(
            f"terminal_gateway.control_nodes needs full tailnet names (device.tailnet.ts.net), not {', '.join(short)}"
        )
    try:
        bind = ipaddress.ip_address(str(raw.get("bind")))
    except ValueError:
        raise GatewayConfigError(
            "terminal_gateway.bind must be this host's tailnet IP address"
        ) from None
    if not any(bind in net for net in _TAILNET):
        raise GatewayConfigError(
            "terminal_gateway.bind must be a tailnet address; the gateway never listens on another interface"
        )
    text = {}
    for key in (
        "tls_cert",
        "tls_key",
        "audit_log",
        "herdr_bin",
        "herdr_session",
        "tailscaled_socket",
        "ssh_host",
        "ssh_python",
    ):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            raise GatewayConfigError(f"terminal_gateway.{key} must be text")
        text[key] = value
    if bool(text["tls_cert"]) != bool(text["tls_key"]):
        raise GatewayConfigError("terminal_gateway.tls_cert and tls_key go together")
    if text["herdr_session"] and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", text["herdr_session"]
    ):
        raise GatewayConfigError("terminal_gateway.herdr_session is not a valid session name")
    if text["ssh_host"] and not _SSH_HOST.fullmatch(text["ssh_host"]):
        raise GatewayConfigError("terminal_gateway.ssh_host must be a host name, or user@host")
    if text["ssh_python"] and not text["ssh_host"]:
        raise GatewayConfigError("terminal_gateway.ssh_python needs ssh_host")
    report = raw.get("native_report")
    roots = _checkout_roots(raw, "review_roots")
    if report is not None and not (isinstance(report, str) and Path(report).is_absolute()):
        raise GatewayConfigError("native_report must be an absolute path")
    workspace_roots = _checkout_roots(raw, "workspace_roots")
    if any(path not in roots for path in workspace_roots):
        raise GatewayConfigError("workspace_roots must list checkouts that are in review_roots")
    publish = raw.get("publish_roots", [])
    if not isinstance(publish, list) or any(r not in roots for r in publish):
        raise GatewayConfigError("publish_roots must list checkouts that are in review_roots")
    records = raw.get("review_records")
    if records is not None and (
        not roots
        or not isinstance(records, str)
        or not Path(records).is_absolute()
        or any(Path(records).resolve().is_relative_to(Path(r).resolve()) for r in roots)
    ):
        raise GatewayConfigError(
            "review_records must be an absolute path outside the approved checkouts"
        )
    worktrees = _checkout_roots(raw, "worktree_roots")
    try:
        launch_profiles = profiles(raw.get("launch_profiles", {}))
    except ValueError:
        raise GatewayConfigError("invalid launch profile") from None
    native_history = raw.get("native_handoff_history", False)
    if type(native_history) is not bool or (native_history and text["ssh_host"]):
        raise GatewayConfigError(
            "native_handoff_history must be a boolean and requires a local gateway"
        )
    native_handover = raw.get("native_handover", False)
    if type(native_handover) is not bool or (native_handover and text["ssh_host"]):
        raise GatewayConfigError("native_handover must be a boolean and requires a local gateway")
    checkpoint_restore = raw.get("checkpoint_restore", False)
    if type(checkpoint_restore) is not bool or (checkpoint_restore and not roots):
        raise GatewayConfigError("checkpoint_restore must be a boolean and needs review_roots")
    snapshots = raw.get("checkpoint_file_snapshots", False)
    audit_log = (
        Path(text["audit_log"]).expanduser()
        if text["audit_log"]
        else state_dir / "terminal-gateway.jsonl"
    )
    if type(snapshots) is not bool or (
        snapshots
        and (
            not checkpoint_restore
            or not audit_log.is_absolute()
            or any(
                audit_log.parent.resolve().is_relative_to(Path(root).resolve()) for root in roots
            )
        )
    ):
        raise GatewayConfigError(
            "checkpoint_file_snapshots requires restore and storage outside reviewed checkouts"
        )
    if text["ssh_host"] and (roots or report or launch_profiles or worktrees):
        raise GatewayConfigError("native reports and checkout review require a local gateway")
    return GatewayConfig(
        review_records=Path(records) if records else None,
        publish_roots=tuple(map(Path, publish)),
        checkpoint_restore=checkpoint_restore,
        checkpoint_file_snapshots=snapshots,
        native_handover=native_handover,
        native_handoff_history=native_history,
        launch_profiles=launch_profiles,
        worktree_roots=tuple(map(Path, worktrees)),
        native_report=Path(report) if report else None,
        review_roots=tuple(map(Path, roots)),
        workspace_roots=tuple(map(Path, workspace_roots)),
        users=users,
        control_nodes=nodes,
        bind=str(bind),
        port=_number(raw, "port", DEFAULT_PORT, 1024, 65535),
        hosts=_names(raw, "hosts"),
        origins=_names(raw, "origins"),
        tls_cert=text["tls_cert"],
        tls_key=text["tls_key"],
        audit_log=audit_log,
        max_streams=_number(raw, "max_streams", 32, 1, 256),
        recheck_seconds=_number(raw, "recheck_seconds", 30, 5, 300),
        herdr_bin=text["herdr_bin"] or "herdr",
        herdr_session=text["herdr_session"],
        tailscaled_socket=text["tailscaled_socket"],
        ssh_host=text["ssh_host"],
        ssh_python=text["ssh_python"] or "python3",
    )


def access_level(cfg: GatewayConfig, ident: Identity | None) -> str | None:
    """``control``, ``observe`` or None. Tagged devices have no login, so they are never allowed."""
    if ident is None or ident.tags or not ident.user or ident.user.lower() not in cfg.users:
        return None
    return "control" if ident.node and ident.node.lower() in cfg.control_nodes else "observe"


class HerdrError(Exception):
    """A Herdr call failed. ``code`` is Herdr's own word for it, safe to repeat; nothing else of its answer is."""

    def __init__(self, code: str = "no_answer") -> None:
        super().__init__(code)
        self.code = code


def _id(value: object, pattern: re.Pattern[str], what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"invalid {what}")
    return value


def _label(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= MAX_LABEL
        or value.startswith("-")
        or any(unicodedata.category(c)[0] in "CZ" and c != " " for c in value)
    ):
        raise ValueError(
            f"a label is 1 to {MAX_LABEL} printable characters and does not start with '-'"
        )
    return value


def change_request(action: str, body: object) -> dict[str, str | None]:
    """The values of one POST body, each checked; unknown keys and bad values raise ValueError."""
    keys = {
        "workspace.create": ("from_pane", "label", "agent"),
        "tab.create": ("workspace_id", "from_pane", "label", "agent"),
        "pane.split": ("direction", "agent"),
    }[action]
    if not isinstance(body, dict) or set(body) - set(keys):
        raise ValueError(f"expected an object with only: {', '.join(keys)}")
    out: dict[str, str | None] = {}
    if action == "tab.create":
        out["workspace_id"] = _id(body.get("workspace_id"), _WORKSPACE, "workspace id")
    if action == "pane.split":
        out["direction"] = _choice(body.get("direction"), ("right", "down"))
    if "from_pane" in keys:
        out["from_pane"] = (
            None if body.get("from_pane") is None else _id(body["from_pane"], _PANE, "pane id")
        )
        out["label"] = None if body.get("label") is None else _label(body["label"])
    out["agent"] = None if body.get("agent") is None else _choice(body["agent"], AGENT_KINDS)
    return out


def message_text(body: object) -> str:
    """The text of a message, without control characters: they could act as keys."""
    if not isinstance(body, dict) or set(body) != {"text"} or not isinstance(body["text"], str):
        raise ValueError("send {text}")
    text = body["text"].replace("\r\n", "\n").replace("\r", "\n")
    try:
        size = len(text.encode())
    except UnicodeEncodeError:
        raise ValueError("the text is not valid Unicode") from None
    if size > MAX_MESSAGE_BYTES:
        raise ValueError(f"a message may have up to {MAX_MESSAGE_BYTES // 1024} KB")
    text = "".join(
        c if c in "\n\t" or unicodedata.category(c) != "Cc" else " " for c in text
    ).strip()
    if not text:
        raise ValueError("the message is empty")
    return f" {text}" if text.startswith("-") else text  # never an option of herdr


def _rows(rows: list[str]) -> list[str]:
    """A screen as it is compared: no blank rows, and no spacing, which a client may render in its own way."""
    return [bare for row in rows if (bare := "".join(row.replace("\0", "").split()))]


def answer_request(body: object) -> tuple[list[str], list[str] | None, str | None]:
    """The rows the person saw, and the keys or the line of text to send if the pane still shows them."""
    if not isinstance(body, dict) or set(body) not in ({"screen", "keys"}, {"screen", "text"}):
        raise ValueError("send {screen, keys} or {screen, text}")
    screen, keys, text = body["screen"], body.get("keys"), body.get("text")
    if (
        not isinstance(screen, list)
        or not 0 < len(screen) <= MAX_SCREEN_ROWS
        or not all(isinstance(r, str) for r in screen)
    ):
        raise ValueError(f"screen is 1 to {MAX_SCREEN_ROWS} rows of text")
    try:
        size = sum(len(row.encode()) for row in screen)
        length = len(text.encode()) if isinstance(text, str) else 0
    except UnicodeEncodeError:
        raise ValueError("the text is not valid Unicode") from None
    if size > MAX_SCREEN_BYTES or not (
        rows := _rows(screen)
    ):  # no rows at all would match any screen
        raise ValueError(f"screen is empty or over {MAX_SCREEN_BYTES // 1024} KB")
    if "keys" in body:
        if (
            not isinstance(keys, list)
            or not 0 < len(keys) <= 4
            or not all(
                isinstance(k, str) and (k in _ANSWER_KEYS or len(k) == 1 and " " <= k <= "~")
                for k in keys
            )
        ):
            raise ValueError(
                f"keys are 1 to 4 of {', '.join(_ANSWER_KEYS)} or one printable ASCII character"
            )
        return (
            rows,
            ["space" if k == " " else k for k in keys],
            None,
        )  # Herdr knows the space only by name
    if isinstance(text, str) and length <= 2 * MAX_ANSWER_BYTES:
        text = "".join(
            " " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in text
        ).strip()
        if 0 < len(text.encode()) <= MAX_ANSWER_BYTES:
            return (
                rows,
                None,
                f" {text}" if text.startswith("-") else text,
            )  # never an option of herdr
    raise ValueError(f"text is 1 to {MAX_ANSWER_BYTES} bytes")


async def _body(request: web.Request, limit: int) -> bytes:
    if (request.content_length or 0) > limit:
        raise ValueError("the body is too large")
    data = bytearray()
    async for chunk in request.content.iter_chunked(1 << 16):
        data += chunk
        if len(data) > limit:
            raise ValueError("the body is too large")
    return bytes(data)


def _int(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"expected a whole number from {low} to {high}")
    return value


def _choice(value: object, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"expected one of {', '.join(allowed)}")
    return str(value)


def control_command(text: str) -> dict[str, Any]:
    """Rebuild one client text message as a Herdr command. Only known fields are copied; anything else raises ValueError."""
    msg = json.loads(text)
    if not isinstance(msg, dict):
        raise ValueError("expected an object")
    kind = msg.get("type")
    if kind == "resize":
        return {
            "type": "terminal.resize",
            "cols": _int(msg.get("cols"), 10, 500),
            "rows": _int(msg.get("rows"), 3, 300),
        }
    if kind == "scroll":
        return {
            "type": "terminal.scroll",
            "direction": _choice(msg.get("direction"), ("up", "down")),
            "lines": _int(msg.get("lines"), 1, 1000),
            "source": _choice(msg.get("source", "wheel"), ("wheel", "page_key")),
        }
    if kind == "mouse":
        return {
            "type": "terminal.mouse",
            "action": _choice(msg.get("action"), ("down", "up", "drag", "move")),
            "button": _choice(msg.get("button", "left"), ("left", "right", "middle")),
            "column": _int(msg.get("column"), 0, 499),
            "row": _int(msg.get("row"), 0, 299),
            "modifiers": _int(msg.get("modifiers", 0), 0, 7),
        }
    if kind == "release":
        return {"type": "terminal.release"}
    raise ValueError("unknown message type")


class Audit:
    """Append-only JSONL, mode 0600: who opened which pane, how, and how many bytes were typed. Never what was typed."""

    def __init__(self, path: Path, **always: Any) -> None:
        self.path = path
        self.always = always

    def write(self, event: str, **fields: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(
            self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"ts": round(time.time(), 3), "event": event, **self.always, **fields})
                + "\n"
            )


@dataclass
class Gateway:
    cfg: GatewayConfig
    whois: Callable[[str], Identity | None] | None = None  # default: ask this host's tailscaled
    env: Mapping[str, str] | None = (
        None  # environment of the herdr children (tests point it at a private server)
    )
    streams: int = 0
    stopping: asyncio.Event = field(default_factory=asyncio.Event)
    # Writes a device into the typing list of the config and returns the list; None: the config cannot be changed here.
    remember: Callable[[str], frozenset[str]] | None = None

    def __post_init__(self) -> None:
        self.whois = self.whois or self.cfg.lookup
        self.audit = Audit(
            self.cfg.audit_log, **({"ssh_host": self.cfg.ssh_host} if self.cfg.ssh_host else {})
        )
        self.sessions = SessionReader(Path((self.env or os.environ).get("HOME") or Path.home()))
        self.checkpoints = CheckpointRoutes(self, HerdrError)
        self._reading: asyncio.Task[dict[str, list]] | None = (
            None  # the overview being read, shared by whoever asks now
        )
        self._sampler: HostSampler | None = None
        self._host: tuple[float, dict[str, Any]] | None = (
            None  # the last reading of this computer, and when
        )
        self._sampling: asyncio.Task[dict[str, Any]] | None = (
            None  # the one being taken, shared like the overview
        )
        self._changes = asyncio.Lock()  # one change at a time
        self._queued = 0
        self._answering: dict[
            str, tuple[asyncio.Lock, int]
        ] = {}  # per pane, only while somebody answers or waits to
        self.max_message, self.records, self.finish = MAX_INPUT_BYTES, _records, _finish
        self.tunnels = Tunnels(self)
        self.events = Events(self)
        self.jobs = Jobs()
        self.requests = TypingRequests()
        self.publication = Publisher(
            self.cfg.publish_roots, self.cfg.audit_log.parent / "publications", env=self.env
        )

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=MAX_INPUT_BYTES)
        app.router.add_get("/v1/whoami", self._whoami)
        app.router.add_get("/v1/typing-requests", self._typing_requests)
        app.router.add_post("/v1/typing-requests", self._ask_typing)
        app.router.add_post("/v1/typing-requests/{node}", self._answer_typing)
        app.router.add_get("/v1/panes", self._panes)
        app.router.add_get("/v1/panes/{pane}/terminal", self._terminal)
        app.router.add_get("/v1/overview", self._overview)
        app.router.add_get("/v1/host", self._host_metrics)
        app.router.add_post("/v1/launch", self._launch)
        app.router.add_post("/v1/handovers", self._delegation)
        app.router.add_get("/v1/handovers/{job}", self._delegation)
        app.router.add_delete("/v1/handovers/{job}", self._delegation)
        app.router.add_post("/v1/handovers/{job}/dispatch", self._delegation)
        app.router.add_post("/v1/project-layout", self._project_layout)
        app.router.add_get("/v1/schedules", self._report)
        app.router.add_get("/v1/usage", self._report)
        app.router.add_get("/v1/panes/{pane}/review", self._review)
        app.router.add_get("/v1/panes/{pane}/workspace", self._workspace)
        app.router.add_get("/v1/handoff-history", self._handoff_history)
        app.router.add_post("/v1/panes/{pane}/review/publish", partial(handle_publication, self))
        self.checkpoints.add(app.router)
        app.router.add_get("/v1/panes/{pane}/text", self._text)
        app.router.add_post("/v1/panes/{pane}/message", self._message)
        app.router.add_post("/v1/panes/{pane}/answer", self._answer)
        app.router.add_post("/v1/files", self._file)
        app.router.add_get("/v1/panes/{pane}/conversation", self._conversation)
        app.router.add_get("/v1/tunnel/{port}", self.tunnels.handle)
        app.router.add_get("/v1/events", self.events.handle)
        app.router.add_post("/v1/workspaces", self._change("workspace.create"))
        app.router.add_post("/v1/tabs", self._change("tab.create"))
        app.router.add_post("/v1/panes/{pane}/split", self._change("pane.split"))
        app.router.add_delete("/v1/panes/{pane}", self._change("pane.close"))
        app.router.add_delete("/v1/tabs/{tab}", self._change("tab.close"))
        app.on_shutdown.append(self._shutdown)
        return app

    async def _shutdown(self, app: web.Application) -> None:
        """End every open terminal now; without this a restart would leave a revoked device its stream for up to a minute."""
        self.stopping.set()
        deadline = time.monotonic() + 8
        while (
            self.streams or self.tunnels.open or self.events.devices
        ) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await self.tunnels.close()

    # -- access --------------------------------------------------------------------------------------------------------
    async def _identify(self, peer: str | None) -> tuple[Identity | None, str | None]:
        """The caller and its access level, always asked fresh; a failed lookup is no access."""
        if not peer:
            return None, None
        try:
            ident = await asyncio.to_thread(self.whois or self.cfg.lookup, peer.split("%")[0])
        except Exception as exc:  # noqa: BLE001 - whatever failed, the answer is "not identified"
            log.warning("tailnet identity lookup failed: %s", type(exc).__name__)
            return None, None
        return ident, access_level(self.cfg, ident)

    @web.middleware
    async def _guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        origin = request.headers.get("Origin")
        if not host_ok(request.host, self.cfg.hosts):  # DNS rebinding
            return web.json_response(
                {"error": "unknown host name; add it to terminal_gateway.hosts"}, status=403
            )
        if (
            origin is not None and origin.lower() not in self.cfg.origins
        ):  # another site's page in an allowed browser
            return web.json_response({"error": "origin not allowed"}, status=403)
        peer = request.transport.get_extra_info("peername") if request.transport else None
        request["peer"] = (
            peer[0] if peer else None
        )  # the TCP peer only; forwarded headers are never read
        local = request.transport.get_extra_info("sockname") if request.transport else None
        if (
            not peer or not local or peer[0] == local[0]
        ):  # a local proxy or account would borrow the host owner's identity
            log.warning("denied a connection from this host itself")
            return web.json_response(
                {"error": "connections from the gateway's own host are not allowed"}, status=403
            )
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
        return web.json_response(
            {
                "user": request["ident"].user,
                "node": request["ident"].node,
                "access": request["level"],
            }
        )

    # -- devices that ask to type --------------------------------------------------------------------------------------
    async def _ask_typing(self, request: web.Request) -> web.Response:
        if (
            "Origin" in request.headers
        ):  # a page could send this without asking first, in the name of the device that shows it
            return web.json_response({"error": "a web page cannot ask to type"}, status=403)
        if request["level"] == "control":
            return web.json_response({"state": "allowed"})
        if not node_name(request["ident"].node or ""):
            return web.json_response(
                {"error": "this device has no tailnet name, so it cannot be let type"}, status=403
            )
        if self.remember is None:
            return web.json_response(
                {"error": "the typing list cannot be changed here; run terminal-gateway allow"},
                status=409,
            )
        try:
            left = self.requests.ask(request["ident"])
        except TooManyRequests:
            return web.json_response(
                {"error": "too many devices are waiting; try again later"}, status=429
            )
        return web.json_response({"state": "waiting", "seconds_left": left}, status=202)

    async def _typing_requests(self, request: web.Request) -> web.Response:
        control = request["level"] == "control"
        state = (
            "allowed" if control else self.requests.state(node_name(request["ident"].node or ""))
        )
        return web.json_response(
            {"state": state, "requests": self.requests.waiting() if control else []},
            headers={"Cache-Control": "no-store"},
        )

    async def _answer_typing(self, request: web.Request) -> web.Response:
        """Allow or decline a waiting device. Only a JSON body counts: a web page cannot send one without asking first."""
        watching = {"error": "this device may watch but not type, so it cannot answer"}
        if request["level"] != "control":
            return web.json_response(watching, status=403)
        if request.content_type != "application/json":
            return web.json_response({"error": "send Content-Type: application/json"}, status=415)
        try:
            body = json.loads(await _body(request, MAX_BODY_BYTES))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict) or set(body) != {"allow"} or type(body["allow"]) is not bool:
            return web.json_response({"error": "send {allow: true} or {allow: false}"}, status=400)
        node, allow = node_name(request.match_info["node"]), body["allow"]
        async with (
            self._changes
        ):  # everything is looked at only now: it may have changed while this waited
            if (await self._identify(request["peer"]))[1] != "control":
                return web.json_response(watching, status=403)
            if node in self.cfg.control_nodes:  # somebody else was quicker
                return web.json_response({"state": "allowed"})
            asker = self.requests.get(node)
            if asker is not None and (asker.user or "").lower() not in self.cfg.users:
                self.requests.take(node)
                asker = None
            if asker is None:
                if not allow and self.requests.state(node) == "declined":
                    return web.json_response({"state": "declined"})
                return web.json_response(
                    {"error": "no such request, or it has expired"}, status=404
                )

            async def approve() -> tuple[int, dict[str, Any]]:
                refused = {
                    "error": "the typing list cannot be changed here; run terminal-gateway allow"
                }
                if self.remember is None:
                    return 409, refused
                try:
                    nodes = await asyncio.to_thread(self.remember, node)
                except Exception as exc:  # noqa: BLE001 - whatever failed, nobody new may type
                    log.warning("%s may not type, the config was not changed: %s", node, exc)
                    return 409, refused
                self.cfg = dataclasses.replace(self.cfg, control_nodes=nodes)  # only after the file
                self.requests.take(node)
                return 200, {"state": "allowed"}

            async def decline() -> tuple[int, dict[str, Any]]:
                self.requests.decline(node)
                return 200, {"state": "declined"}

            return await self._recorded(
                request,
                "typing.allow" if allow else "typing.decline",
                {"device": node},
                approve if allow else decline,
            )

    def _command(self) -> list[str]:
        return [
            self.cfg.herdr_bin,
            *(["--session", self.cfg.herdr_session] if self.cfg.herdr_session else []),
        ]

    def _there(self, *command: str, options: tuple[str, ...] = ()) -> list[str]:
        """``command`` as it is, or run on ``ssh_host``, whose shell must get every argument quoted."""
        return (
            [*_SSH, *options, "--", self.cfg.ssh_host, shlex.join(command)]
            if self.cfg.ssh_host
            else list(command)
        )

    def _helper(self, action: str) -> list[str]:
        return [self.cfg.ssh_python, "-m", "herdr_engineering.terminal_gateway_sessions", action]

    def _ssh(self, options: tuple[str, ...], command: str) -> list[str]:
        """ssh to the agents' host with these further options; ``command`` is one string, already quoted."""
        return [*_SSH, *options, "--", str(self.cfg.ssh_host), *([command] if command else [])]

    def _relay_command(self, port: int) -> str:
        return shlex.join(
            [
                self.cfg.ssh_python,
                "-m",
                "herdr_engineering.terminal_gateway_sessions",
                "tunnel",
                str(port),
            ]
        )

    def _outbox_argv(self) -> list[str]:
        python = self.cfg.ssh_python if self.cfg.ssh_host else sys.executable
        return self._there(
            python, "-m", "herdr_engineering.terminal_gateway_sessions", "outbox", options=_SSH_OWN
        )

    def _argv(self, *args: str) -> list[str]:
        return self._there(*self._command(), *args)

    def _stream_argv(self, *args: str) -> list[str]:
        """Over SSH the helper sees to it that Herdr ends when the connection does."""
        helper = self._helper("stream") if self.cfg.ssh_host else []
        return self._there(*helper, *self._command(), *args, options=_SSH_OWN)

    async def _desktop_size(self, target: str) -> tuple[int, int]:
        """The pane's size on the desktop. Herdr shows a watcher the top left corner that fits, so a smaller screen would
        miss the prompt at the bottom."""
        try:
            if self.cfg.ssh_host:
                size = (
                    await self._json(self._there(*self._helper("size"), target, *self._command()))
                )["size"]
            else:
                size = await asyncio.to_thread(pane_size, self._command(), target, self.env)
            return min(max(size[0], 10), 500), min(max(size[1], 3), 300)
        except (HerdrError, KeyError, TypeError):
            return 80, 24

    async def _panes(self, request: web.Request) -> web.Response:
        try:
            panes = (await self._herdr("pane", "list"))["panes"]
        except (HerdrError, KeyError, TypeError):
            return web.json_response({"error": "herdr did not answer on this host"}, status=502)
        return web.json_response({"panes": [{k: p.get(k) for k in _PANE_FIELDS} for p in panes]})

    # -- overview ------------------------------------------------------------------------------------------------------
    async def _herdr(self, *args: str, timeout: float | None = None) -> dict[str, Any]:
        """``result`` of one Herdr command."""
        return (await self._json(self._argv(*args), timeout)).get("result") or {}

    async def _json(
        self, argv: list[str], timeout: float | None = None, data: bytes | None = None
    ) -> dict[str, Any]:
        """The object a command prints."""
        try:
            answer = (
                json.loads(out) if (out := await self._run(argv, timeout, data)).strip() else {}
            )
        except ValueError as exc:
            raise HerdrError() from exc
        if not isinstance(answer, dict):
            raise HerdrError()
        return answer

    async def _run(
        self, argv: list[str], timeout: float | None = None, data: bytes | None = None
    ) -> bytes:
        """What a command prints. A call that does not end in time is killed and reaped."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=self.env,
                stdin=asyncio.subprocess.DEVNULL if data is None else asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(data), timeout or HERDR_TIMEOUT)
            finally:
                await _stop(proc)
            if proc.returncode:
                if (
                    self.cfg.ssh_host and err.strip() and not err.lstrip().startswith(b"{")
                ):  # not from Herdr; only the log says what it was
                    log.warning(
                        "over ssh to %s: exit %s: %r",
                        self.cfg.ssh_host,
                        proc.returncode,
                        err.strip()[-300:],
                    )
                code = str(json.loads(err)["error"]["code"])
                raise HerdrError(code if re.fullmatch(r"[a-z_]{1,64}", code) else "failed")
            return out
        except (OSError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            raise HerdrError() from exc

    async def _snapshot(self) -> dict[str, Any]:
        snapshot = (await self._herdr("api", "snapshot")).get("snapshot")
        if not isinstance(snapshot, dict):
            raise HerdrError()
        return snapshot

    async def read_overview(self) -> dict[str, list]:
        if self.cfg.ssh_host:  # the session records and the agents' programs are there too
            found = await self._json(self._there(*self._helper("overview"), *self._command()))
            if (
                "panes" not in found
            ):  # a login that ends without an answer is not a host without panes
                raise HerdrError
            return found
        snapshot = await self._snapshot()
        found = await asyncio.to_thread(
            overview, snapshot, self.sessions
        )  # reads files; the streams must not wait
        fabric = await asyncio.to_thread(fabric_names)
        return {
            "agent_kinds": agent_kinds((self.env or os.environ).get("PATH")),
            "fabric": fabric,
            **found,
        }

    async def _overview(self, request: web.Request) -> web.Response:
        fresh = request.headers.getall("X-Herdr-Fresh", [])
        headers = {"Cache-Control": "no-store"}
        if fresh and request["level"] != "control":
            raise web.HTTPForbidden(headers=headers)
        if fresh and fresh != ["keyboard"]:
            raise web.HTTPBadRequest(headers=headers)
        try:
            if fresh:
                # A keyboard grant must be verified against a snapshot begun after this
                # request. Neither consume nor replace another caller's in-flight read.
                found = await self.read_overview()
                headers["X-Herdr-Fresh"] = "keyboard"
            else:
                if self._reading is None or self._reading.done():
                    self._reading = asyncio.create_task(self.read_overview())
                found = await asyncio.shield(self._reading)
        except HerdrError:
            return web.json_response(
                {"error": "herdr did not answer on this host"}, status=502, headers=headers
            )
        features = [*FEATURES, *self.layout_features(request["level"])]
        far = found.get("host_metrics") is True  # an older far end does not know how
        found = {k: v for k, v in found.items() if k != "host_metrics"}
        if far or not self.cfg.ssh_host:
            features.append("host_metrics_v1")
        if request["level"] == "control":
            features.extend(("scoped_answer_v1", "keyboard_fresh_v1", "startup_answer_v1"))
        if self.remember is not None:
            features.append("typing_requests_v1")
        if self.can_delegate(request["level"]):
            features.append("reviewed_handover_v1")
        if request["level"] == "control" and not self.cfg.ssh_host:
            for agent, options in self.cfg.launch_profiles.items():
                if agent in found["agent_kinds"]:
                    features.extend(f"launch_v1:{agent}:{option}" for option in options)
            for pane in found["panes"]:
                if self.cfg.worktree_roots and pane.get("cwd") in {
                    str(root) for root in self.cfg.worktree_roots
                }:
                    features.append("worktree_v1:" + pane["pane_id"])
            if self.cfg.native_handoff_history:
                features.append("handoff_history_v1")
            if self.cfg.workspace_roots:
                features.append("workspace_inspect_v1")
            if self.cfg.review_roots:
                features.extend(("session_review_v1", "review_outcomes_v1"))
                features.extend(self.publication.features())
                features.extend(self.checkpoints.features())
            if self.cfg.native_report:
                report = await asyncio.to_thread(
                    read_report, self.cfg.native_report, request["ident"].user
                )
                if "schedules" in report:
                    features.append("schedules_v1")
                if "accounts" in report:
                    features.append("usage_v1")
        return web.json_response(
            {**found, "access": request["level"], "features": features}, headers=headers
        )

    # -- this computer -------------------------------------------------------------------------------------------------
    def _sample_host(self) -> dict[str, Any]:
        """One reading, in a worker thread: it runs programs and reads files. Only one runs at a time (``_sampling``)."""
        if self._sampler is None:
            self._sampler = new_sampler()
        stale = self._host is None or time.monotonic() - self._host[0] >= HOST_STALE_SECONDS
        found = read_host(self._sampler, HOST_PRIME_SECONDS if stale else None)
        self._host = (time.monotonic(), found)
        return found

    async def _read_host(self) -> dict[str, Any]:
        """The numbers of the computer the agents run on, which with ``ssh_host`` reads them itself."""
        if not self.cfg.ssh_host:
            return await asyncio.to_thread(self._sample_host)
        found = await self._json(self._there(*self._helper("host")), HOST_FAR_TIMEOUT)
        if not found:
            raise HerdrError
        self._host = (time.monotonic(), found)
        return found

    async def _host_metrics(self, request: web.Request) -> web.Response:
        if self._host is not None and time.monotonic() - self._host[0] < HOST_REUSE_SECONDS:
            found = self._host[1]
        else:
            if self._sampling is None or self._sampling.done():
                self._sampling = asyncio.create_task(self._read_host())
            try:
                found = await asyncio.shield(self._sampling)  # as for the overview
            except Exception as exc:  # noqa: BLE001 - whatever failed, there is no reading
                log.warning("this computer could not be read: %s", type(exc).__name__)
                return web.json_response(
                    {"error": "this host's performance could not be read"}, status=502
                )
        if request["level"] != "control":  # names and users of processes
            found = {k: v for k, v in found.items() if k != "top"}
        return web.json_response({"host": found}, headers={"Cache-Control": "no-store"})

    @staticmethod
    def layout_features(level: str) -> tuple[str, ...]:
        return ("project_layout_v1",) if level == "control" else ()

    async def _project_layout(self, request: web.Request) -> web.Response:
        if not self.layout_features(request["level"]):
            raise web.HTTPForbidden()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            layout = Layout.parse(json.loads(await _body(request, 96 * 1024)))
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None

        async def work() -> tuple[int, dict]:
            try:
                return 200, await layout.apply(self)
            finally:
                self._reading = None

        if self._changes.locked():
            raise web.HTTPConflict()
        async with self._changes:
            return await self._recorded(
                request, "project.layout", {"count": len(layout.panes)}, work
            )

    async def _launch(self, request: web.Request) -> web.Response:
        if request["level"] != "control" or self.cfg.ssh_host:
            raise web.HTTPForbidden()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = json.loads(await _body(request, MAX_BODY_BYTES))
            pane = _id(body["from_pane"], _PANE, "pane id")
            kind = _choice(body["agent"], AGENT_KINDS)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise web.HTTPBadRequest() from None

        async def work() -> tuple[int, dict]:
            try:
                current: dict[str, Any] = next(
                    (p for p in (await self._snapshot())["panes"] if p.get("pane_id") == pane), {}
                )
                options = await asyncio.to_thread(
                    prepare, self.cfg, body, current, _session_key(current)
                )
                if kind not in agent_kinds((self.env or os.environ).get("PATH")):
                    raise ValueError
                where = ["--cwd", str(options.checkout)]
                action = body["action"]
                if body["checkout"] == "new_worktree":
                    suffix = secrets.token_hex(8)
                    branch = "feat/mobile-" + suffix
                    path = options.checkout.parent / ("herdr-mobile-" + suffix)
                    args = [
                        "worktree",
                        "create",
                        *where,
                        "--path",
                        str(path),
                        "--branch",
                        branch,
                        "--no-focus",
                    ]
                elif action == "newWorkspace":
                    args = ["workspace", "create", *where, "--no-focus"]
                elif action == "newTab":
                    args = [
                        "tab",
                        "create",
                        "--workspace",
                        _id(body["workspace_id"], _WORKSPACE, "workspace"),
                        *where,
                        "--no-focus",
                    ]
                else:
                    direction = "right" if action == "splitRight" else "down"
                    args = ["pane", "split", "--pane", pane, "--direction", direction, *where]
                result = await self._herdr(*args)
                made = result.get("root_pane") or result.get("pane") or {}
                target = _id(made.get("pane_id"), _PANE, "pane")
                warning = await self._start_agent(kind, target, options.argv)
                return 201, {
                    **{
                        key: made.get(key)
                        for key in ("pane_id", "terminal_id", "workspace_id", "tab_id")
                    },
                    "warning": warning,
                }
            except (ValueError, TypeError, OSError, KeyError):
                return 409, {
                    "error": "The launch source or options changed. Check the workspace before retrying."
                }
            except HerdrError:
                return 502, {
                    "error": "Launch was not confirmed. Check the workspace before retrying."
                }
            finally:
                self._reading = None

        if self._changes.locked():
            raise web.HTTPConflict()
        async with self._changes:
            return await self._recorded(
                request, "agent.launch", {"pane": pane, "agent": kind}, work
            )

    def can_delegate(self, level: str) -> bool:
        return level == "control" and self.cfg.native_handover and not self.cfg.ssh_host

    async def _delegation(self, request: web.Request) -> web.Response:
        if not self.can_delegate(request["level"]):
            raise web.HTTPForbidden()
        owner = json.dumps([request["ident"].user, request["ident"].node])
        identifier = request.match_info.get("job")
        headers = {"Cache-Control": "no-store"}

        async def snapshot() -> dict:
            try:
                return await self._snapshot()
            except HerdrError:
                raise web.HTTPServiceUnavailable() from None

        async def body() -> dict:
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            data = json.loads(await _body(request, 310000))
            if not isinstance(data, dict):
                raise ValueError
            return data

        try:
            if not identifier:
                draft = await body()
                prepared = self.jobs.prepare(owner, draft, (await snapshot()).get("panes", []))
                return web.json_response(prepared.response(), headers=headers)
            job = self.jobs.find(owner, identifier)
            if job is None:
                raise web.HTTPNotFound()
            if request.method == "DELETE":
                job.cancel()
                return web.json_response(job.response(), headers=headers)
            if request.method == "GET":
                if job.status in ("submitted", "unknown", "answered"):
                    before = await snapshot()
                    job.check(before.get("panes", []))
                    target = job.destination.fields
                    view = await asyncio.to_thread(
                        of_pane, before, target["pane"], self.sessions, MAX_MESSAGES
                    )
                    job.check((await snapshot()).get("panes", []))
                    if view.get("session_key") == target["session"]:
                        result = job.result(view["messages"])
                        if result is not None:
                            job.finish("answered")
                            return web.json_response(
                                {**job.response(), "result": result}, headers=headers
                            )
                return web.json_response(job.response(), headers=headers)
            action = await body()
            if (
                set(action) != {"confirmed", "prompt"}
                or action["confirmed"] is not True
                or not isinstance(action["prompt"], str)
            ):
                raise ValueError
            if job.status != "ready":
                raise DestinationChanged
            pane = job.destination.fields["pane"]

            async def dispatch() -> tuple[int, dict[str, Any]]:
                current = await snapshot()
                if self.jobs.find(owner, identifier) is not job:
                    raise DestinationChanged
                job.begin(action["prompt"], current.get("panes", []))
                try:
                    await self._herdr("agent", "prompt", pane, action["prompt"])
                except HerdrError as exc:
                    job.finish(
                        "rejected"
                        if exc.code in ("agent_blocked", "pane_not_found", "agent_not_found")
                        else "unknown"
                    )
                else:
                    job.finish("submitted")
                finally:
                    if job.status == "sending":
                        job.finish("unknown")
                return 200, job.response()

            reply = await self._serialized_change(
                request, lambda: self._recorded(request, "agent.handover", {"pane": pane}, dispatch)
            )
            reply.headers.update(headers)
            return reply
        except DestinationChanged:
            return web.json_response(
                {"error": "The reviewed handover is no longer current."},
                status=409,
                headers=headers,
            )
        except (ValueError, RecursionError):
            return web.json_response(
                {"error": "Invalid or conflicting handover request."}, status=400, headers=headers
            )

    async def _report(self, request: web.Request) -> web.Response:
        if request["level"] != "control" or self.cfg.ssh_host:
            raise web.HTTPForbidden()
        key = "schedules" if request.path == "/v1/schedules" else "accounts"
        report = await asyncio.to_thread(read_report, self.cfg.native_report, request["ident"].user)
        if key not in report:
            raise web.HTTPNotFound()
        return web.json_response({key: report[key]}, headers={"Cache-Control": "no-store"})

    async def _handoff_history(self, request: web.Request) -> web.Response:
        if request["level"] != "control" or self.cfg.ssh_host:
            raise web.HTTPForbidden()
        if not self.cfg.native_handoff_history:
            raise web.HTTPNotFound()
        path = shared_store_root(self.env or os.environ) / "events.jsonl"
        rows = await asyncio.to_thread(timeline_history, path)
        if any(row["agent"] == "pi" for row in rows):
            try:
                current = (await self._snapshot()).get("panes", [])
            except HerdrError:
                current = []
            if isinstance(current, list):
                rows = await asyncio.to_thread(link_current, rows, current)
        return web.json_response({"events": rows}, headers={"Cache-Control": "no-store"})

    async def _workspace(self, request: web.Request) -> web.Response:
        """Share only an expressly enabled local checkout with existing control clients."""
        if request["level"] != "control" or self.cfg.ssh_host:
            raise web.HTTPForbidden()
        if not self.cfg.workspace_roots:
            raise web.HTTPNotFound()

        async def resolve() -> tuple[str, str, str, str, str]:
            matches = [
                item
                for item in (await self._snapshot()).get("panes", [])
                if item.get("pane_id") == request.match_info["pane"]
            ]
            if len(matches) != 1:
                raise web.HTTPConflict()
            item = matches[0]
            key = _session_key(item)
            if not key or key != request.headers.get("X-Herdr-Session") or not item.get("cwd"):
                raise web.HTTPConflict()
            session = item.get("agent_session") or {}
            sid = session.get("value") if session.get("kind") == "id" else ""
            return key, item["cwd"], item["terminal_id"], item.get("agent", ""), sid or ""

        try:
            before = await resolve()
            root = await asyncio.to_thread(
                workspace_files.checkout, Path(before[1]), self.cfg.workspace_roots
            )
            name = request.query.get("path", "")
            result = await asyncio.to_thread(workspace_files.inspect_workspace, root, name)
            if not name and before[4]:
                home = Path((self.env or os.environ).get("HOME") or Path.home())
                result["summary"] = await asyncio.to_thread(
                    workspace_files.session_report,
                    home / ".cache/herdr-engineering/summary",
                    before[3],
                    before[4],
                )
            if before != await resolve():
                raise web.HTTPConflict()
            result["session_key"] = before[0]
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except HerdrError:
            return web.json_response(
                {"error": "herdr did not answer on this host"},
                status=502,
                headers={"Cache-Control": "no-store"},
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise web.HTTPNotFound() from None

    async def _review(self, request: web.Request) -> web.Response:
        if request["level"] != "control" or self.cfg.ssh_host:
            raise web.HTTPForbidden()
        if not self.cfg.review_roots:
            raise web.HTTPNotFound()

        async def scope():
            panes = (await self._snapshot()).get("panes", [])
            current = next((p for p in panes if p.get("pane_id") == request.match_info["pane"]), {})
            key = _session_key(current)
            if not key or not current.get("cwd"):
                raise web.HTTPConflict()
            busy = self.publication.busy(panes, current.get("pane_id"), current["cwd"])
            return (
                key,
                current["cwd"],
                current.get("terminal_id"),
                current.get("workspace_id"),
                current.get("tab_id"),
                busy,
            )

        try:
            before = await scope()
            result = await asyncio.to_thread(
                review_changes, Path(before[1]), self.cfg.review_roots, before[0]
            )
            root = max(
                (r for r in self.cfg.review_roots if Path(before[1]).resolve().is_relative_to(r)),
                key=lambda r: len(r.parts),
            )
            annotate = partial(
                enrich, path=self.cfg.review_records, owner=request["ident"].user, root=root
            )
            if self.cfg.publish_roots:
                result = await asyncio.to_thread(
                    self.publication.review,
                    Path(before[1]),
                    before[0],
                    result,
                    annotate,
                    busy=before[5],
                )
            else:
                result = await asyncio.to_thread(annotate, result)
            result = await self.checkpoints.view(request, root, result)
            if before[:5] != (await scope())[:5]:
                raise web.HTTPConflict()
        except (ValueError, OSError, HerdrError, subprocess.SubprocessError):
            return web.json_response(
                {"error": "Checkout unavailable or diff too large"}, status=422
            )
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def _text(self, request: web.Request) -> web.Response:
        """A pane as plain text, long lines joined, to select and copy from. A watcher gets what is on the screen: for the lines
        above it Herdr may scroll the agent's own view for a moment."""
        may = request["level"] == "control"
        try:
            pane = _id(request.match_info["pane"], _PANE, "pane id")
            more = (
                ["--source", "recent-unwrapped", "--lines", str(MAX_TEXT_LINES)]
                if may
                else ["--source", "visible"]
            )
            text = await self._run(self._argv("pane", "read", pane, *more, "--format", "text"))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except HerdrError as exc:
            if exc.code == "pane_not_found":
                return web.json_response({"error": "no such pane"}, status=404)
            return web.json_response({"error": "herdr did not answer on this host"}, status=502)
        return web.json_response({"text": text.decode("utf-8", "replace")})

    async def _conversation(self, request: web.Request) -> web.Response:
        """For whoever may read the pane's text. The ETag lets a client ask again at no cost."""
        try:
            pane = _id(request.match_info["pane"], _PANE, "pane id")
            limit = _int(int(request.query.get("limit", str(DEFAULT_MESSAGES))), 1, MAX_MESSAGES)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        try:
            if self.cfg.ssh_host:
                found = await self._json(
                    self._there(*self._helper("conversation"), pane, str(limit), *self._command())
                )
            else:
                snapshot = await self._snapshot()
                found = await asyncio.to_thread(of_pane, snapshot, pane, self.sessions, limit)
            if "error" in found:
                raise HerdrError(found["error"]["code"])
            if "messages" not in found:
                raise HerdrError
        except HerdrError as exc:
            if exc.code == "pane_not_found":
                return web.json_response({"error": "no such pane"}, status=404)
            if exc.code == "no_conversation":
                return web.json_response(
                    {"error": "this pane has no conversation to read"}, status=409
                )
            return web.json_response({"error": "herdr did not answer on this host"}, status=502)
        body = json.dumps(found).encode()
        headers = {
            "ETag": f'"{hashlib.sha256(body).hexdigest()[:32]}"',
            "Cache-Control": "no-cache",
        }
        if request.headers.get("If-None-Match") == headers["ETag"]:
            return web.Response(status=304, headers=headers)
        return web.Response(body=body, content_type="application/json", headers=headers)

    # -- messages and files --------------------------------------------------------------------------------------------
    async def _recorded(
        self,
        request: web.Request,
        action: str,
        facts: dict[str, Any],
        work: Callable[[], Awaitable[tuple[int, dict[str, Any]]]],
    ) -> web.Response:
        """Do ``work`` between two audit records, or not at all when they cannot be written."""
        who = {
            "user": request["ident"].user,
            "node": request["ident"].node,
            "peer": request["peer"],
            "action": action,
        }
        try:
            self.audit.write("change", **who, **facts)
        except OSError as exc:
            log.error("audit log not writable: %s", exc)
            return web.json_response({"error": "the audit log is not writable"}, status=503)
        status = 500
        try:
            status, body = await work()
            return web.json_response(body, status=status)
        finally:
            try:
                self.audit.write("changed", **who, status=status)
            except OSError as exc:
                log.error("audit log not writable: %s", exc)

    async def _message(self, request: web.Request) -> web.Response:
        """Text and Return for an agent, in one step and without the pane changing its size. Herdr refuses while the agent waits
        for a decision, so a message can never be taken for an approval."""
        if request["level"] != "control":
            return web.json_response(
                {
                    "error": "this device may watch but not type; add it to terminal_gateway.control_nodes"
                },
                status=403,
            )
        if request.content_type != "application/json":
            return web.json_response({"error": "send Content-Type: application/json"}, status=415)
        try:
            pane = _id(request.match_info["pane"], _PANE, "pane id")
            text = message_text(
                json.loads(await _body(request, 6 * MAX_MESSAGE_BYTES + 100))
            )  # JSON may need six bytes for one
        except (ValueError, RecursionError) as exc:
            return web.json_response(
                {"error": str(exc) if type(exc) is ValueError else "the body is not JSON"},
                status=400,
            )

        async def work() -> tuple[int, dict[str, Any]]:
            try:
                expected = request.headers.get("X-Herdr-Session")
                if expected is not None:
                    snapshot = await self._snapshot()
                    current = next(
                        (
                            p
                            for p in snapshot.get("panes", [])
                            if isinstance(p, dict) and p.get("pane_id") == pane
                        ),
                        {},
                    )
                    if expected != _session_key(current):
                        return 409, {"error": "The agent session changed. Nothing was sent."}
                await self._herdr("agent", "prompt", pane, text)
            except HerdrError as exc:
                if exc.code == "agent_blocked":
                    return 409, {
                        "error": "the agent is waiting for a decision; answer it in the terminal first"
                    }
                if exc.code.endswith("_not_found"):
                    return 404, {"error": "no agent runs in this pane"}
                log.warning("message failed: %s", exc.code)
                return 502, {
                    "error": "herdr did not confirm the message; look at the pane before you send it again"
                }
            return 200, {"sent": True}

        return await self._recorded(
            request, "agent.message", {"pane": pane, "input_bytes": len(text.encode())}, work
        )

    async def _visible(self, pane: str) -> str:
        return (
            await self._run(
                self._argv("pane", "read", pane, "--source", "visible", "--format", "text")
            )
        ).decode("utf-8", "replace")

    @contextlib.asynccontextmanager
    async def _one_answer(self, pane: str) -> AsyncIterator[None]:
        """The pane's own lock. It is forgotten with its last user, so panes that are gone leave nothing behind."""
        lock, users = self._answering.get(pane) or (asyncio.Lock(), 0)
        self._answering[pane] = lock, users + 1
        try:
            async with lock:
                yield
        finally:
            if users := self._answering[pane][1] - 1:
                self._answering[pane] = lock, users
            else:
                del self._answering[pane]

    async def _answer(self, request: web.Request) -> web.Response:
        """Keys or a line of text for the question a pane shows, only while it still shows what the person saw: an option's
        number means something else in the next question. Herdr's status does not tell whether there is one."""
        if request["level"] != "control":
            return web.json_response(
                {
                    "error": "this device may watch but not type; add it to terminal_gateway.control_nodes"
                },
                status=403,
            )
        if request.content_type != "application/json":
            return web.json_response({"error": "send Content-Type: application/json"}, status=415)
        try:
            pane = _id(request.match_info["pane"], _PANE, "pane id")
            raw = await _body(
                request, 6 * (MAX_SCREEN_BYTES + 2 * MAX_ANSWER_BYTES) + 4096
            )  # as for a message
            body = json.loads(raw)
            target = (
                AnswerTarget.parse(body.pop("target"), pane)
                if isinstance(body, dict) and "target" in body
                else None
            )
            screen, keys, text = answer_request(body)
            if target is not None and not target.permits(screen, keys, text):
                raise ValueError("unsupported startup prompt or input")
        except (ValueError, RecursionError) as exc:
            return web.json_response(
                {"error": str(exc) if type(exc) is ValueError else "the body is not JSON"},
                status=400,
            )

        async def work() -> tuple[int, dict[str, Any]]:
            try:
                async with self._one_answer(pane):
                    before = await self._visible(pane)
                    if _rows(before.split("\n"))[-len(screen) :] != screen:
                        return 409, {"error": "the screen has changed; nothing was sent"}
                    if target is not None and not target.matches(
                        (await self._snapshot()).get("panes", [])
                    ):
                        return 409, {"error": "the session has changed; nothing was sent"}
                    if text is None:
                        assert keys is not None
                        await self._herdr("pane", "send-keys", pane, *keys)
                    else:
                        await self._herdr("pane", "send-text", pane, text)
                        await asyncio.sleep(ANSWER_PAUSE)
                        if target is not None and not target.matches(
                            (await self._snapshot()).get("panes", [])
                        ):
                            return 502, {
                                "error": "session changed after text insertion; Return was withheld"
                            }
                        await self._herdr("pane", "send-keys", pane, "enter")
                    # A second tap must meet the new screen, not the one its answer was already given to.
                    with contextlib.suppress(
                        HerdrError, TimeoutError
                    ):  # it was sent, whatever happens now
                        async with asyncio.timeout(ANSWER_SETTLE):
                            while await self._visible(pane) == before:
                                await asyncio.sleep(0.05)
            except HerdrError as exc:
                if exc.code == "pane_not_found":
                    return 404, {"error": "no such pane"}
                log.warning("answer failed: %s", exc.code)
                return 502, {
                    "error": "herdr did not confirm the answer; look at the pane before you send it again"
                }
            return 200, {"sent": True}

        counts = {"keys": len(keys or ()), "input_bytes": len((text or "").encode())}
        return await self._recorded(request, "agent.answer", {"pane": pane, **counts}, work)

    async def _file(self, request: web.Request) -> web.Response:
        """Store the body under a name of our making and say where. Nothing is run or opened."""
        if request["level"] != "control":
            return web.json_response(
                {
                    "error": "this device may watch but not send files; add it to terminal_gateway.control_nodes"
                },
                status=403,
            )
        if (
            request.content_type != "application/octet-stream"
        ):  # a web page cannot send this without asking first
            return web.json_response(
                {"error": "send Content-Type: application/octet-stream"}, status=415
            )
        name = request.query.get("name", "file")[:200]
        try:
            data = await _body(request, MAX_FILE_BYTES)
        except ValueError:
            return web.json_response(
                {"error": f"files may have up to {MAX_FILE_BYTES // 1024 // 1024} MB"}, status=413
            )

        async def work() -> tuple[int, dict[str, Any]]:
            try:
                if self.cfg.ssh_host:
                    path = (
                        await self._json(
                            self._there(*self._helper("save"), name), FILE_SECONDS, data
                        )
                    ).get("path")
                else:
                    path = await asyncio.to_thread(save_file, name, data, Path.home())
            except (StoreFull, HerdrError) as exc:
                if isinstance(exc, StoreFull) or exc.code == "store_full":
                    return 507, {
                        "error": "too many files are stored on this host; old ones are removed after a week"
                    }
                return 502, {"error": "the file could not be stored on this host"}
            except OSError as exc:
                log.warning("file not stored: %s", exc)
                return 502, {"error": "the file could not be stored on this host"}
            return 201, {"path": path}

        return await self._recorded(request, "file.save", {"file_bytes": len(data)}, work)

    # -- changes -------------------------------------------------------------------------------------------------------
    async def _serialized_change(
        self, request: web.Request, work: Callable[[], Awaitable[web.Response]]
    ) -> web.Response:
        """Check the same principal under the lock, using this listener's own authentication."""
        original = request["ident"]

        async def authorized(current: web.Request) -> web.Response:
            if current["level"] != "control" or current["ident"] != original:
                return web.json_response(
                    {"error": "Control access changed. Nothing was sent."}, status=403
                )
            return await work()

        async with self._changes:
            response = await self._guard(request, authorized)
            assert isinstance(response, web.Response)
            return response

    def _change(self, action: str) -> Callable[[web.Request], Awaitable[web.Response]]:
        async def handler(request: web.Request) -> web.Response:
            if request["level"] != "control":  # before anything about the request is looked at
                return web.json_response(
                    {
                        "error": "this device may watch but not change; add it to terminal_gateway.control_nodes"
                    },
                    status=403,
                )
            try:
                if request.method == "DELETE":
                    key, pattern = ("pane", _PANE) if action == "pane.close" else ("tab", _TAB)
                    values: dict[str, str | None] = {
                        key: _id(request.match_info[key], pattern, f"{key} id")
                    }
                else:
                    if request.content_type != "application/json":
                        return web.json_response(
                            {"error": "send Content-Type: application/json"}, status=415
                        )
                    if (request.content_length or 0) > MAX_BODY_BYTES or len(
                        raw := await request.read()
                    ) > MAX_BODY_BYTES:
                        raise ValueError("the body is too large")
                    values = change_request(action, json.loads(raw))
                    if action == "pane.split":
                        values["pane"] = _id(request.match_info["pane"], _PANE, "pane id")
            except (ValueError, RecursionError) as exc:
                return web.json_response(
                    {"error": str(exc) if type(exc) is ValueError else "the body is not JSON"},
                    status=400,
                )
            if self._queued >= MAX_QUEUED_CHANGES:
                return web.json_response({"error": "too many changes are waiting"}, status=503)
            self._queued += 1
            try:
                return await self._serialized_change(
                    request, lambda: self._apply(request, action, values)
                )
            finally:
                self._queued -= 1

        return handler

    async def _apply(
        self, request: web.Request, action: str, values: dict[str, str | None]
    ) -> web.Response:
        who = {
            "user": request["ident"].user,
            "node": request["ident"].node,
            "peer": request["peer"],
            "action": action,
        }
        try:  # ids and choices only; a label is content and is not recorded
            self.audit.write(
                "change",
                **who,
                **{k: v for k, v in values.items() if k != "label" and v is not None},
            )
        except OSError as exc:
            log.error("audit log not writable: %s", exc)
            return web.json_response({"error": "the audit log is not writable"}, status=503)
        body: dict[str, Any]
        outcome: dict[str, Any] = {"status": 500}
        try:
            try:
                if action.endswith(".close"):
                    [target] = values.values()
                    await self._herdr(action.split(".")[0], "close", str(target))
                    status, body = 200, {"closed": True}
                else:
                    status, body = 201, await self._create(action, values, outcome)
            except HerdrError as exc:
                if exc.code.endswith("_not_found"):
                    status, body = (
                        404,
                        {
                            "error": f"no such {exc.code.removesuffix('_not_found').replace('_', ' ')}"
                        },
                    )
                else:
                    status, body = 502, {"error": "herdr did not answer on this host"}
                    log.warning("%s failed: %s", action, exc.code)
            outcome["status"] = status
            return web.json_response(body, status=status)
        finally:
            self._reading = None  # whoever asks from now on sees the change
            try:
                self.audit.write("changed", **who, **outcome)
            except OSError as exc:
                log.error("audit log not writable: %s", exc)

    async def _is_dir(self, path: str) -> bool:
        if not self.cfg.ssh_host:
            return os.path.isdir(path)
        try:
            await self._json(self._there("test", "-d", path))
        except HerdrError:
            return False
        return True

    async def _create(
        self, action: str, values: dict[str, str | None], outcome: dict[str, Any]
    ) -> dict[str, Any]:
        """A new workspace, tab or split, never focused; then the agent in its pane. Records the new ids in ``outcome``."""
        source = values.get("pane") or values.get("from_pane")
        cwd = None
        if source:
            panes = (await self._snapshot()).get("panes") or []
            cwd = next((p.get("cwd") for p in panes if p.get("pane_id") == source), None)
        where = (
            ["--cwd", cwd]
            if isinstance(cwd, str) and os.path.isabs(cwd) and await self._is_dir(cwd)
            else []
        )
        label = ["--label", value] if (value := values.get("label")) else []
        if action == "pane.split":
            args = [
                "pane",
                "split",
                "--pane",
                str(values["pane"]),
                "--direction",
                str(values["direction"]),
                *where,
            ]
        elif action == "tab.create":
            args = [
                "tab",
                "create",
                "--workspace",
                str(values["workspace_id"]),
                *where,
                *label,
                "--no-focus",
            ]
        else:
            args = ["workspace", "create", *where, *label, "--no-focus"]
        result = await self._herdr(*args)
        pane = result.get("root_pane") or result.get("pane")
        if not isinstance(pane, dict) or not _PANE.fullmatch(str(pane.get("pane_id"))):
            raise HerdrError()
        made = {k: pane.get(k) for k in ("workspace_id", "tab_id", "pane_id", "terminal_id")}
        outcome.update(workspace_id=made["workspace_id"], tab=made["tab_id"], pane=made["pane_id"])
        warning = None
        if kind := values.get("agent"):
            warning = await self._start_agent(kind, str(made["pane_id"]))
            outcome["started"] = warning is None
        return {**made, "warning": warning}

    async def _start_agent(self, kind: str, pane: str, profile: tuple[str, ...] = ()) -> str | None:
        """None once Herdr reports the agent, else what went wrong. A shell that was just made may not be ready yet."""
        name = f"{kind}-{secrets.token_hex(4)}"  # Herdr's agent names are unique
        deadline = time.monotonic() + AGENT_SECONDS
        while True:
            left = deadline - time.monotonic()
            try:
                await self._herdr(
                    "agent",
                    "start",
                    name,
                    "--kind",
                    kind,
                    "--pane",
                    pane,
                    "--timeout",
                    str(int(max(left, 1) * 1000)),
                    *(("--", *profile) if profile else ()),
                    timeout=max(left, 1) + 3,
                )
                return None
            except HerdrError as exc:
                if exc.code != "agent_pane_busy" or left < 1:
                    log.warning("agent start failed: %s", exc.code)
                    return f"{kind} could not be started in the new pane ({exc.code}); the pane is open"
            await asyncio.sleep(0.5)

    # -- the stream ----------------------------------------------------------------------------------------------------
    async def _terminal(self, request: web.Request) -> web.StreamResponse:
        pane, query = request.match_info["pane"], request.query
        try:
            if not _PANE.fullmatch(pane):
                raise ValueError("invalid pane id")
            mode = _choice(query.get("mode", "observe"), ("observe", "control"))
            cols, rows = (
                _int(int(query.get("cols", "80")), 10, 500),
                _int(int(query.get("rows", "24")), 3, 300),
            )
            takeover = _choice(query.get("takeover", "0"), ("0", "1")) == "1"
            if takeover and mode != "control":
                raise ValueError("takeover needs mode=control")
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if mode == "control" and request["level"] != "control":
            return web.json_response(
                {
                    "error": "this device may watch but not type; add it to terminal_gateway.control_nodes"
                },
                status=403,
            )
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_INPUT_BYTES)
        if not ws.can_prepare(request):
            return web.json_response({"error": "this address needs a WebSocket"}, status=426)
        if self.streams >= self.cfg.max_streams:
            return web.json_response({"error": "too many open terminals"}, status=503)
        self.streams += 1
        who = {
            "user": request["ident"].user,
            "node": request["ident"].node,
            "peer": request["peer"],
            "pane": pane,
            "mode": mode,
        }
        stats = {"input_bytes": 0}
        opened, proc, reason = False, None, "gateway error"
        try:
            try:
                self.audit.write("open", **who, takeover=takeover)
            except OSError as exc:  # an unrecorded terminal is refused, not allowed
                log.error("audit log not writable: %s", exc)
                return web.json_response({"error": "the audit log is not writable"}, status=503)
            opened = True
            if mode == "observe" and not {"cols", "rows"} & set(query):
                cols, rows = await self._desktop_size(pane)
            # The client may leave while the gateway measures a preview.
            transport = request.transport
            if transport is None or transport.is_closing():
                reason = "client left before terminal start"
                return web.Response(status=499)
            args = [
                "terminal",
                "session",
                mode,
                pane,
                "--cols",
                str(cols),
                "--rows",
                str(rows),
                *(["--takeover"] if takeover else []),
            ]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self._stream_argv(*args),
                    env=self.env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    stdin=asyncio.subprocess.PIPE,
                )
            except OSError:
                reason = "herdr could not be started"
                return web.json_response({"error": reason}, status=502)
            # WebSocketResponse requires a live transport. The subprocess start
            # above yields to the loop, so check again before upgrading.
            transport = request.transport
            if transport is None or transport.is_closing():
                reason = "client left during terminal start"
                return web.Response(status=499)
            try:
                await ws.prepare(request)
                await ws.send_json({"type": "ready", "pane": pane, "mode": mode})
            except ConnectionError:
                reason = "client left during terminal upgrade"
                return ws if ws.prepared else web.Response(status=499)
            tasks = {
                asyncio.create_task(self._output(proc, ws)),
                asyncio.create_task(self._input(proc, ws, mode, stats)),
                asyncio.create_task(self._recheck(request["peer"], mode)),
                asyncio.create_task(self._stopping()),
            }
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            code, reason = next(
                (r for r in results if isinstance(r, tuple)),
                (WSCloseCode.INTERNAL_ERROR, "stream failed"),
            )
            for task in done:
                if (failure := task.exception()) and not isinstance(failure, ConnectionError):
                    log.error("terminal stream failed", exc_info=failure)
            # Before the goodbye: Herdr gives the pane its desktop size back when the controller goes.
            if code == CLOSE_REVOKED:
                await _stop(proc)
            else:
                await _finish(proc)
            await self.goodbye(ws, code, reason, {"type": "closed", "reason": reason})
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

    async def _output(
        self, proc: asyncio.subprocess.Process, ws: web.WebSocketResponse
    ) -> tuple[int, str]:
        assert proc.stdout is not None
        size = None

        async def send(message: Awaitable[None]) -> None:
            try:
                await message
            except ConnectionError:
                pass  # the client left; _input ends the stream once it has passed on what the client typed before that

        async for line in _records(proc.stdout):
            record = json.loads(line)
            if record.get("type") == "terminal.closed":
                return WSCloseCode.OK, str(record.get("reason") or "closed")
            if record.get("type") != "terminal.frame":
                continue
            if (now := (record["width"], record["height"])) != size:
                size = now
                await send(ws.send_json({"type": "size", "cols": now[0], "rows": now[1]}))
            await send(ws.send_bytes(base64.b64decode(record["bytes"])))
        return WSCloseCode.OK, "herdr ended the stream"

    async def _input(
        self,
        proc: asyncio.subprocess.Process,
        ws: web.WebSocketResponse,
        mode: str,
        stats: dict[str, int],
    ) -> tuple[int, str]:
        assert proc.stdin is not None
        async for msg in ws:
            if (
                msg.type == WSMsgType.ERROR
            ):  # aiohttp has closed the socket already, so this reason is for the audit log
                too_big = getattr(msg.data, "code", None) == WSCloseCode.MESSAGE_TOO_BIG
                return (
                    WSCloseCode.MESSAGE_TOO_BIG,
                    f"message over {MAX_INPUT_BYTES} bytes" if too_big else "broken connection",
                )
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

    async def goodbye(
        self, ws: web.WebSocketResponse, code: int, reason: str, last: dict[str, str] | None = None
    ) -> None:
        if ws.closed:
            return
        try:
            async with asyncio.timeout(5):  # a client that stopped reading must not hold its slot
                if last:
                    await ws.send_json(last)
                await ws.close(code=code, message=_close_message(reason))
        except (ConnectionError, TimeoutError):
            pass

    async def _stopping(self) -> tuple[int, str]:
        await self.stopping.wait()
        return WSCloseCode.GOING_AWAY, "the gateway is stopping"

    async def _recheck(self, peer: str | None, mode: str) -> tuple[int, str]:
        while True:
            await asyncio.sleep(self.cfg.recheck_seconds)
            _, level = await self._identify(peer)
            if level is None or (mode == "control" and level != "control"):
                return CLOSE_REVOKED, "access was revoked"


async def _records(stdout: asyncio.StreamReader) -> AsyncIterator[bytes]:
    """NDJSON lines of any size up to MAX_RECORD_BYTES. ``readline`` would need a buffer of that size, and then a slow client
    gets megabytes of stale frames; with a small one the pipe fills and Herdr itself skips to the current screen."""
    parts: list[bytes] = []
    size = 0
    while chunk := await stdout.read(64 * 1024):
        *lines, rest = chunk.split(b"\n")
        for line in lines:
            yield b"".join([*parts, line])
            parts, size = [], 0
        parts.append(rest)
        size += len(rest)
        if size > MAX_RECORD_BYTES:
            raise ValueError("herdr sent an oversized record")


async def _finish(proc: asyncio.subprocess.Process) -> None:
    """Let Herdr read the input already sent to it, then stop: it exits by itself at the end of its input."""
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.close()
    try:
        async with asyncio.timeout(2):
            while await proc.stdout.read(64 * 1024):  # a full pipe would block it
                pass
            await proc.wait()
    except TimeoutError:
        pass
    await _stop(proc)


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()


def serve(cfg: GatewayConfig, remember: Callable[[str], frozenset[str]] | None = None) -> None:
    context = None
    if cfg.tls_cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cfg.tls_cert, cfg.tls_key)
    web.run_app(
        Gateway(cfg, remember=remember).app(),
        host=cfg.bind,
        port=cfg.port,
        ssl_context=context,
        access_log=None,
        shutdown_timeout=5,
    )
