"""Pi's per-session control socket: newline-delimited JSON over a unix socket (pi-engineering `SessionControl`).

Used by the handoff controller for four things: `status` (the session's own context numbers and its handoff trigger),
`handoff` (put a source whose successor is live into answer-only mode), and `ask` (a follow-up question to a kept source).
A pi build without these ops answers `ok: false` or lacks `data.context` in `status`; callers then use the pane path.
Nothing here raises for an unreachable session: the functions return None / a failed result instead.
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

VERSION = 1
MAX_TEXT_BYTES = 8192
MAX_ASK_TIMEOUT_MS = 1_800_000
_MAX_REPLY_BYTES = 8 * 1024 * 1024
BUSY = "busy"
TIMEOUT = "timeout"


def control_root(env: Mapping[str, str] | None = None) -> Path:
    """Where pi writes its session descriptors and sockets (pi-engineering `sessionControlRoot`)."""
    env = os.environ if env is None else env
    if env.get("PI_ENGINEERING_CONTROL_DIR"):
        return Path(env["PI_ENGINEERING_CONTROL_DIR"]).resolve()
    uid = os.getuid()
    if os.uname().sysname == "Darwin":
        return Path("/tmp") / f"pi-engineering-{uid}"
    runtime = env.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "pi-engineering" if runtime else Path(env.get("TMPDIR") or tempfile.gettempdir()) / f"pi-engineering-{uid}"


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, owned by someone else
    return True


def find_descriptor(session_id: str | None, env: Mapping[str, str] | None = None) -> dict[str, object] | None:
    """The live descriptor of the pi process that holds `session_id`, else None."""
    if not session_id:
        return None
    root = control_root(env)
    try:
        names = sorted(root.glob("*.json"))
    except OSError:
        return None
    for path in names:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (isinstance(data, dict) and data.get("sessionId") == session_id and isinstance(data.get("socketPath"), str)
                and _alive(data.get("pid"))):
            return data
    return None


def request(descriptor: Mapping[str, object], payload: Mapping[str, object], timeout_s: float) -> dict[str, object] | None:
    """One request and its one reply line; None when the socket cannot be reached or does not answer in `timeout_s`."""
    line = json.dumps(payload, separators=(",", ":")).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(max(timeout_s, 0.1))
            sock.connect(str(descriptor["socketPath"]))
            sock.sendall(line)
            body = b""
            while b"\n" not in body:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                body += chunk
                if len(body) > _MAX_REPLY_BYTES:
                    return None
        reply = json.loads(body.split(b"\n", 1)[0])
    except (OSError, ValueError, KeyError):
        return None
    return reply if isinstance(reply, dict) and reply.get("version") == VERSION and isinstance(reply.get("ok"), bool) else None


@dataclass(frozen=True)
class PiContext:
    tokens: int
    window: int
    handoff_at_tokens: int | None
    handoff_due: bool | None
    in_herdr_pane: bool | None
    compaction_suppressed: bool | None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def parse_context(data: object) -> PiContext | None:
    """`status.data.context`, or None for a pi build that does not report it (the older-pi detection)."""
    block = data.get("context") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None
    tokens, window = _int(block.get("tokens")), _int(block.get("window"))
    if tokens is None or not window:
        return None
    due, herdr, suppressed = block.get("handoffDue"), block.get("inHerdrPane"), block.get("compactionSuppressed")
    return PiContext(tokens, window, _int(block.get("handoffAtTokens")) or None, due if isinstance(due, bool) else None,
                     herdr if isinstance(herdr, bool) else None, suppressed if isinstance(suppressed, bool) else None)


def status(session_id: str | None, env: Mapping[str, str] | None = None, timeout_s: float = 3.0) -> dict[str, object] | None:
    """`data` of a `status` reply, or None."""
    descriptor = find_descriptor(session_id, env)
    if descriptor is None:
        return None
    reply = request(descriptor, {"version": VERSION, "op": "status"}, timeout_s)
    data = reply.get("data") if reply and reply.get("ok") is True else None
    return data if isinstance(data, dict) else None


def supports_handoff_ops(data: Mapping[str, object] | None) -> bool:
    return parse_context(data) is not None


@dataclass(frozen=True)
class ControlResult:
    ok: bool
    answer: str | None = None
    error: str | None = None  # the control socket's error word (`busy`, `timeout`, ...) or `unreachable`


def mark_handoff(session_id: str | None, state: str, env: Mapping[str, str] | None = None, *,
                 successor: Mapping[str, str] | None = None, timeout_s: float = 5.0) -> ControlResult:
    """The `handoff` op: `handed_off` puts the source in answer-only mode, `active` takes it out."""
    descriptor = find_descriptor(session_id, env)
    if descriptor is None:
        return ControlResult(False, error="unreachable")
    payload: dict[str, object] = {"version": VERSION, "op": "handoff", "messageId": str(uuid.uuid4()), "state": state}
    if successor:
        payload["successor"] = dict(successor)
    reply = request(descriptor, payload, timeout_s)
    if reply is None:
        return ControlResult(False, error="unreachable")
    return ControlResult(True) if reply["ok"] else ControlResult(False, error=str(reply.get("error", "error")))


def ask(session_id: str | None, text: str, env: Mapping[str, str] | None = None, *, timeout_s: float = 600.0) -> ControlResult:
    """One `ask` op; the caller retries `busy` (see `handoff_controller.qa.ask_source`)."""
    if len(text.encode()) > MAX_TEXT_BYTES:
        return ControlResult(False, error="question_too_long")
    descriptor = find_descriptor(session_id, env)
    if descriptor is None:
        return ControlResult(False, error="unreachable")
    payload = {"version": VERSION, "op": "ask", "messageId": str(uuid.uuid4()), "text": text,
               "timeoutMs": min(MAX_ASK_TIMEOUT_MS, max(1000, int(timeout_s * 1000)))}
    reply = request(descriptor, payload, timeout_s + 10.0)
    if reply is None:
        return ControlResult(False, error="unreachable")
    if not reply["ok"]:
        return ControlResult(False, error=str(reply.get("error", "error")))
    answer = reply.get("answer")
    return ControlResult(True, answer if isinstance(answer, str) else "")
