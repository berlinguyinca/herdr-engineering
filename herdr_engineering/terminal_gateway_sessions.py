"""What the terminal gateway's overview reads from the harnesses' own session records (ADR-0009).

Model, provider, last write and (Claude) the subagents running inside a pane. No other content of a record leaves the
machine, nor its path; a subagent's description does, and it can summarise a prompt. Every file opened lies inside the
harness's own store, after resolving symlinks; a large record is only read at its end. Store locations are those of
``session_history``.

A gateway that reaches its host over SSH runs this module there: ``overview HERDR...`` prints the overview, because the
records are there, and ``stream COMMAND...`` runs a terminal that must end with the connection.
"""
from __future__ import annotations

import json
import logging
import os
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .session_history import _stores

log = logging.getLogger(__name__)

# Read the end of a record: first the small window, then the large one, never more.
TAIL_BYTES = 256 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
HEAD_BYTES = 1024 * 1024  # codex's first line, which carries the provider beside its whole instructions
META_BYTES = 64 * 1024
CACHE_ENTRIES = 4096
SUBAGENT_AGE = 24 * 3600
SUBAGENT_ACTIVE = 300  # seconds since the last write
MAX_SUBAGENTS = 20
STREAM_GRACE = 2  # seconds
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_PANE_COPIED = ("pane_id", "terminal_id", "tab_id", "workspace_id", "agent", "agent_status", "label")
_RECT = ("x", "y", "width", "height")

AGENT_KINDS = ("claude", "codex", "pi", "opencode")

Model = tuple[str | None, str | None]  # model, provider


def _text(value: Any, limit: int = 128) -> str | None:
    """A short printable string from a record, else None."""
    if not isinstance(value, str):
        return None
    return "".join(c for c in value[:limit] if c.isprintable()).strip() or None


def _object(line: bytes) -> dict:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _tail(path: Path, limit: int) -> list[bytes]:
    """The whole lines within the last ``limit`` bytes."""
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        start = max(0, size - limit)
        fh.seek(max(0, start - 1))
        data = fh.read(limit + 1 if start else limit)
    if start:  # drop what is left of the line cut in two (nothing, if the cut fell between lines)
        data = data.partition(b"\n")[2]
    return data.split(b"\n")


def _claude_model(record: dict, sidechain: bool) -> Model | None:
    message = _dict(record.get("message"))
    model = _text(message.get("model"))
    if record.get("type") != "assistant" or (record.get("isSidechain") and not sidechain) or not model or model.startswith("<"):
        return None
    return model, _text(message.get("provider") or record.get("provider")) or "anthropic"


def _pi_model(record: dict) -> Model | None:
    message = _dict(record.get("message"))
    model = _text(message.get("model"))
    return (model, _text(message.get("provider"))) if message.get("role") == "assistant" and model else None


def _codex_model(record: dict) -> Model | None:
    payload = _dict(record.get("payload"))
    model = _text(payload.get("model"))
    return (model, _text(payload.get("model_provider"))) if record.get("type") == "turn_context" and model else None


def _last(path: Path, pick: Callable[[dict], Model | None]) -> Model:
    for limit in (TAIL_BYTES, MAX_TAIL_BYTES):
        for line in reversed(_tail(path, limit)):
            if b'"model"' in line and (found := pick(_object(line))):
                return found
        if path.stat().st_size <= limit:
            break
    return None, None


class SessionReader:
    """Facts about the sessions of one user's harnesses, cached by path, time and size. Safe to use from several threads."""

    def __init__(self, home: Path, now: Callable[[], float] = time.time) -> None:
        self.stores = _stores(home)
        self.now = now
        self._cache: OrderedDict[tuple, Any] = OrderedDict()
        self._paths: dict[tuple[str, str], Path] = {}
        self._lock = threading.Lock()

    def facts(self, agent: str | None, session: Any) -> dict[str, Any]:
        empty: dict[str, Any] = {"model": None, "provider": None, "changed_at": None, "subagents": []}
        try:
            return {**empty, **self._read(agent, session)}
        except Exception as exc:  # noqa: BLE001 - a record that cannot be read never fails the overview
            log.warning("session record of a %s pane could not be read: %s", agent, type(exc).__name__)
            return empty

    def _read(self, agent: str | None, session: Any) -> dict[str, Any]:
        session = _dict(session)
        kind, value = session.get("kind"), session.get("value")
        if agent not in self.stores or not isinstance(value, str):
            return {}
        if agent == "opencode":
            return self._opencode(value) if kind == "id" and _SESSION_ID.fullmatch(value) else {}
        path = self._file(agent, kind, value)
        if path is None:
            return {}
        stat = path.stat()
        model, provider = self._cached(path, stat, lambda: self._model(agent, path))
        found = {"model": model, "provider": provider, "changed_at": stat.st_mtime}
        if agent == "claude":
            found["subagents"] = self._subagents(path.with_suffix("") / "subagents")
        return found

    def _inside(self, agent: str, path: Path) -> Path | None:
        """``path`` with symlinks resolved, if it is a file of that harness's own store."""
        real, root = Path(os.path.realpath(path)), Path(os.path.realpath(self.stores[agent]))
        return real if real.is_relative_to(root) and real.suffix in (".jsonl", ".json") and real.is_file() else None

    def _file(self, agent: str, kind: Any, value: str) -> Path | None:
        if kind == "path":
            return self._inside(agent, Path(value)) if os.path.isabs(value) and value.endswith(".jsonl") else None
        if kind != "id" or not _SESSION_ID.fullmatch(value):
            return None
        if (known := self._paths.get((agent, value))) and (path := self._inside(agent, known)):
            return path
        pattern = {"claude": f"*/{value}.jsonl", "codex": f"**/rollout-*{value}.jsonl", "pi": f"*/*_{value}.jsonl"}[agent]
        for found in self.stores[agent].glob(pattern):
            if path := self._inside(agent, found):
                if len(self._paths) >= CACHE_ENTRIES:
                    self._paths.clear()
                self._paths[agent, value] = path
                return path
        return None

    def _cached(self, path: Path, stat: os.stat_result, read: Callable[[], Any]) -> Any:
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        value = read()
        with self._lock:
            self._cache[key] = value
            while len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return value

    def _model(self, agent: str, path: Path) -> Model:
        if agent == "claude":
            return _last(path, lambda r: _claude_model(r, sidechain=False))
        if agent == "pi":
            return _last(path, _pi_model)
        model, provider = _last(path, _codex_model)
        if not provider:
            with open(path, "rb") as fh:
                head = _dict(_object(fh.readline(HEAD_BYTES)).get("payload"))
            provider = _text(head.get("model_provider")) or "openai"
        return model, provider

    def _subagents(self, folder: Path) -> list[dict[str, Any]]:
        """Claude's records of the agents inside one session, written in the last day, newest first."""
        now = self.now()
        recent: list[tuple[float, str, os.DirEntry[str], os.stat_result]] = []
        try:
            entries: Iterable[os.DirEntry[str]] = list(os.scandir(folder))
        except OSError:
            return []
        for entry in entries:
            name = entry.name.removeprefix("agent-").removesuffix(".jsonl")
            if f"agent-{name}.jsonl" != entry.name or not _SESSION_ID.fullmatch(name) or not entry.is_file(follow_symlinks=False):
                continue
            stat = entry.stat(follow_symlinks=False)
            if now - stat.st_mtime <= SUBAGENT_AGE:
                recent.append((stat.st_mtime, name, entry, stat))
        recent.sort(key=lambda item: (-item[0], item[1]))
        out = []
        for changed, name, entry, stat in recent[:MAX_SUBAGENTS]:
            path = self._inside("claude", Path(entry.path))
            if path is None:
                continue
            meta = self._meta(path.with_name(f"agent-{name}.meta.json"))
            model, _ = self._cached(path, stat, lambda: _last(path, lambda r: _claude_model(r, sidechain=True)))
            out.append({"id": name, "label": _text(meta.get("description"), 200) or _text(meta.get("agentType"), 200),
                        "model": model or _text(meta.get("model")), "changed_at": changed,
                        "active": not meta.get("finished") and now - changed <= SUBAGENT_ACTIVE})
        return out

    def _meta(self, path: Path) -> dict:
        real = self._inside("claude", path)
        if real is None or (stat := real.stat()).st_size > META_BYTES:
            return {}
        return self._cached(real, stat, lambda: _object(real.read_bytes()))

    def _opencode(self, sid: str) -> dict[str, Any]:
        db = self._inside_database()
        if db is None:
            return {}
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.2)
        try:
            row = con.execute("select time_updated from session where id = ?", (sid,)).fetchone()
            if row is None:
                return {}
            found: dict[str, Any] = {"changed_at": row[0] / 1000 if isinstance(row[0], (int, float)) else None}
            for (data,) in con.execute("select data from message where session_id = ? order by time_created desc limit 20", (sid,)):
                message = _object(data.encode() if isinstance(data, str) else b"")
                if message.get("role") == "assistant" and (model := _text(message.get("modelID"))):
                    return {**found, "model": model, "provider": _text(message.get("providerID"))}
            return found
        finally:
            con.close()

    def _inside_database(self) -> Path | None:
        db = self.stores["opencode"]
        real = Path(os.path.realpath(db))
        return real if real.is_relative_to(Path(os.path.realpath(db.parent))) and real.is_file() else None


def _copied(item: dict, keys: Iterable[str]) -> dict:
    return {k: item.get(k) for k in keys}


def _items(snapshot: dict, key: str) -> list[dict]:
    value = snapshot.get(key)
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _layout(item: dict) -> dict:
    return {"tab_id": item.get("tab_id"), "zoomed": item.get("zoomed"), "area": _copied(_dict(item.get("area")), _RECT),
            "panes": [{"pane_id": p.get("pane_id"), "rect": _copied(_dict(p.get("rect")), _RECT)} for p in _items(item, "panes")]}


def _pane(item: dict, reader: SessionReader) -> dict:
    return {**_copied(item, _PANE_COPIED), "title": item.get("title") or item.get("terminal_title_stripped") or None,
            "cwd": item.get("cwd"), "focused": item.get("focused"), **reader.facts(item.get("agent"), item.get("agent_session")),
            # Neither Herdr nor any record kept here says which pane started which, and this is never guessed.
            "parent_pane_id": None}


def overview(snapshot: dict, reader: SessionReader) -> dict[str, list]:
    """``result.snapshot`` of ``herdr api snapshot`` as the contract's fields, and nothing else. Reads files: use a thread."""
    return {
        "workspaces": [_copied(w, ("workspace_id", "label", "number", "active_tab_id")) for w in _items(snapshot, "workspaces")],
        "tabs": [_copied(t, ("tab_id", "workspace_id", "label", "number")) for t in _items(snapshot, "tabs")],
        "layouts": [_layout(layout) for layout in _items(snapshot, "layouts")],
        "panes": [_pane(p, reader) for p in _items(snapshot, "panes")],
    }


def agent_kinds(path: str | None = None) -> list[str]:
    """The agents whose program is on the PATH."""
    return [kind for kind in AGENT_KINDS if shutil.which(kind, path=path)]


def _stream(command: list[str]) -> int:
    """Run ``command`` with this process's own input and output, and end it soon after the other side of the input is gone.
    sshd does not end a command when its client goes, and ``herdr terminal session observe`` does not watch its input."""
    child = subprocess.Popen(command)

    def end_with_the_connection() -> None:
        gone = select.poll()
        gone.register(0, select.POLLHUP)  # nothing is read here. Linux reports this unasked, macOS only when asked
        while not gone.poll(1000):  # and macOS may miss it in a call that began while typed text was waiting
            pass
        try:
            child.wait(STREAM_GRACE)  # a controller still reads what was typed, and then ends by itself
        except subprocess.TimeoutExpired:
            child.kill()
    threading.Thread(target=end_with_the_connection, daemon=True).start()
    return child.wait() & 0xFF


def _print_overview(herdr: list[str]) -> int:
    """The overview of this host as one JSON object. ``herdr`` is the command, with its ``--session`` if it needs one."""
    done = subprocess.run([*herdr, "api", "snapshot"], stdin=subprocess.DEVNULL, capture_output=True, timeout=8, check=False)
    if done.returncode:
        sys.stderr.buffer.write(done.stderr)  # Herdr's own error object, which the gateway understands
        return 1
    snapshot = json.loads(done.stdout)["result"]["snapshot"]
    print(json.dumps({"agent_kinds": agent_kinds(), **overview(snapshot, SessionReader(Path.home()))}))
    return 0


if __name__ == "__main__":
    sys.exit({"overview": _print_overview, "stream": _stream}[sys.argv[1]](sys.argv[2:]))
