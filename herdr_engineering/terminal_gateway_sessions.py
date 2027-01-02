"""What the terminal gateway's overview reads from the harnesses' own session records (ADR-0009).

Model, provider, last write and (Claude) the subagents running inside a pane. A subagent's description leaves the machine
with them, and it can summarise a prompt; no path of a record ever does. What a person wrote and what the agent answered
leaves it only when somebody opens that pane's conversation (``terminal_gateway_conversation``). Every file opened lies inside the
harness's own store, after resolving symlinks; a large record is only read at its end. Store locations are those of
``session_history``.

A gateway that reaches its host over SSH runs this module there: ``overview HERDR...`` prints the overview, because the
records are there, ``stream COMMAND...`` runs a terminal that must end with the connection, ``save NAME`` stores its
input as a file, and ``size PANE HERDR...`` prints how large a terminal is. ``conversation``, ``host``, ``tunnel PORT`` and
``outbox`` are the far ends of the gateway's other routes.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import select
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .session_history import _stores

log = logging.getLogger(__name__)

# Read the end of a record: first the small window, then the large one, never more.
TAIL_BYTES = 256 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
HEAD_BYTES = (
    1024 * 1024
)  # codex's first line, which carries the provider beside its whole instructions
META_BYTES = 64 * 1024
CACHE_ENTRIES = 4096
SUBAGENT_AGE = 24 * 3600
SUBAGENT_ACTIVE = 300  # seconds since the last write
MAX_SUBAGENTS = 20
STREAM_GRACE = 2  # seconds
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_STORED_BYTES = 1024 * 1024 * 1024
FILE_AGE = 7 * 24 * 3600  # seconds
_FILES = ".local/share/herdr-engineering/terminal-gateway-files"  # in the home folder
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_PANE_COPIED = (
    "pane_id",
    "terminal_id",
    "tab_id",
    "workspace_id",
    "agent",
    "agent_status",
    "label",
)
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
    if (
        record.get("type") != "assistant"
        or (record.get("isSidechain") and not sidechain)
        or not model
        or model.startswith("<")
    ):
        return None
    return model, _text(message.get("provider") or record.get("provider")) or "anthropic"


def _pi_model(record: dict) -> Model | None:
    message = _dict(record.get("message"))
    model = _text(message.get("model"))
    return (
        (model, _text(message.get("provider")))
        if message.get("role") == "assistant" and model
        else None
    )


def _codex_model(record: dict) -> Model | None:
    payload = _dict(record.get("payload"))
    model = _text(payload.get("model"))
    return (
        (model, _text(payload.get("model_provider")))
        if record.get("type") == "turn_context" and model
        else None
    )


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
        empty: dict[str, Any] = {
            "model": None,
            "provider": None,
            "changed_at": None,
            "subagents": [],
        }
        try:
            return {**empty, **self._read(agent, session)}
        except Exception as exc:  # noqa: BLE001 - a record that cannot be read never fails the overview
            log.warning(
                "session record of a %s pane could not be read: %s", agent, type(exc).__name__
            )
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
        return (
            real
            if real.is_relative_to(root) and real.suffix in (".jsonl", ".json") and real.is_file()
            else None
        )

    def _file(self, agent: str, kind: Any, value: str) -> Path | None:
        if kind == "path":
            return (
                self._inside(agent, Path(value))
                if os.path.isabs(value) and value.endswith(".jsonl")
                else None
            )
        if kind != "id" or not _SESSION_ID.fullmatch(value):
            return None
        if (known := self._paths.get((agent, value))) and (path := self._inside(agent, known)):
            return path
        pattern = {
            "claude": f"*/{value}.jsonl",
            "codex": f"**/rollout-*{value}.jsonl",
            "pi": f"*/*_{value}.jsonl",
        }[agent]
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
            if (
                f"agent-{name}.jsonl" != entry.name
                or not _SESSION_ID.fullmatch(name)
                or not entry.is_file(follow_symlinks=False)
            ):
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
            model, _ = self._cached(
                path, stat, lambda: _last(path, lambda r: _claude_model(r, sidechain=True))
            )
            out.append(
                {
                    "id": name,
                    "label": _text(meta.get("description"), 200)
                    or _text(meta.get("agentType"), 200),
                    "model": model or _text(meta.get("model")),
                    "changed_at": changed,
                    "active": not meta.get("finished") and now - changed <= SUBAGENT_ACTIVE,
                }
            )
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
            found: dict[str, Any] = {
                "changed_at": row[0] / 1000 if isinstance(row[0], (int, float)) else None
            }
            for (data,) in con.execute(
                "select data from message where session_id = ? order by time_created desc limit 20",
                (sid,),
            ):
                message = _object(data.encode() if isinstance(data, str) else b"")
                if message.get("role") == "assistant" and (model := _text(message.get("modelID"))):
                    return {**found, "model": model, "provider": _text(message.get("providerID"))}
            return found
        finally:
            con.close()

    def _inside_database(self) -> Path | None:
        db = self.stores["opencode"]
        real = Path(os.path.realpath(db))
        return (
            real
            if real.is_relative_to(Path(os.path.realpath(db.parent))) and real.is_file()
            else None
        )


def _copied(item: dict, keys: Iterable[str]) -> dict:
    return {k: item.get(k) for k in keys}


def _items(snapshot: dict, key: str) -> list[dict]:
    value = snapshot.get(key)
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _layout(item: dict) -> dict:
    return {
        "tab_id": item.get("tab_id"),
        "zoomed": item.get("zoomed"),
        "area": _copied(_dict(item.get("area")), _RECT),
        "panes": [
            {"pane_id": p.get("pane_id"), "rect": _copied(_dict(p.get("rect")), _RECT)}
            for p in _items(item, "panes")
        ],
    }


def _session_key(item: dict) -> str | None:
    """Stable cache boundary for a replacement agent. Never send a resume ID or record path."""
    session = _dict(item.get("agent_session"))
    kind, value, agent = session.get("kind"), session.get("value"), item.get("agent")
    if (
        kind not in ("id", "path")
        or not isinstance(value, str)
        or not value
        or not isinstance(agent, str)
        or not agent
    ):
        return None
    return hashlib.sha256(json.dumps([agent, kind, value]).encode()).hexdigest()


def _pane(item: dict, reader: SessionReader) -> dict:
    return {
        **_copied(item, _PANE_COPIED),
        "session_key": _session_key(item),
        "title": item.get("title") or item.get("terminal_title_stripped") or None,
        "cwd": item.get("cwd"),
        "focused": item.get("focused"),
        **reader.facts(item.get("agent"), item.get("agent_session")),
        # Neither Herdr nor any record kept here says which pane started which, and this is never guessed.
        "parent_pane_id": None,
    }


def overview(snapshot: dict, reader: SessionReader) -> dict[str, list]:
    """``result.snapshot`` of ``herdr api snapshot`` as the contract's fields, and nothing else. Reads files: use a thread."""
    return {
        "workspaces": [
            _copied(w, ("workspace_id", "label", "number", "active_tab_id"))
            for w in _items(snapshot, "workspaces")
        ],
        "tabs": [
            _copied(t, ("tab_id", "workspace_id", "label", "number"))
            for t in _items(snapshot, "tabs")
        ],
        "layouts": [_layout(layout) for layout in _items(snapshot, "layouts")],
        "panes": [_pane(p, reader) for p in _items(snapshot, "panes")],
    }


def agent_kinds(path: str | None = None) -> list[str]:
    """The agents whose program is on the PATH."""
    return [kind for kind in AGENT_KINDS if shutil.which(kind, path=path)]


_HOST_NAME = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{1,63}")


def _host_name(value: object) -> str | None:
    name = str(value or "").strip().strip(".").lower()
    if not _HOST_NAME.fullmatch(name):
        return None
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return name
    return None


def fabric_names() -> dict[str, Any] | None:
    """The fabric's public name and the old ones it also answers to, if this computer's configuration names them."""
    try:
        from .config import load_config
        from .fabric_tls import PrivateCA

        cfg = load_config().get("fabric") or {}
        domain = _host_name(cfg.get("acme_domain")) or _host_name(cfg.get("url_base"))
        if not domain:
            return None
        ca = PrivateCA(Path(cfg.get("ca_dir") or Path.home() / ".config/herdr-engineering/ca"))
        aliases = [*(cfg.get("url_aliases") or []), *(ca.domains() if ca.exists() else [])]
        return {
            "domain": domain,
            "aliases": sorted({a for a in map(_host_name, aliases) if a and a != domain}),
        }
    except Exception as exc:  # noqa: BLE001 - a broken configuration never fails the overview
        log.warning("the fabric's names could not be read: %s", type(exc).__name__)
        return None


class StoreFull(OSError):
    pass


def file_name(name: str) -> str:
    """``name`` without anything that a shell, a path or an agent's prompt could read as more than a name."""
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem:
        stem, extension = name, ""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:60] or "file"
    extension = re.sub(r"[^A-Za-z0-9]", "", extension)[:10]
    return f"{stem}.{extension}" if extension else stem


def save_file(name: str, data: bytes, home: Path) -> str:
    """Store ``data`` where only this account can read it, and return the path. Each file has a folder of its own, so nothing
    is ever replaced. Files that are a week old are removed here, because nothing else does it."""
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("the file is too large")
    store = home / _FILES
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    kept = 0
    for folder in store.iterdir():
        if folder.is_symlink() or not re.fullmatch(r"[0-9a-f]{16}", folder.name):
            continue
        if folder.stat().st_mtime < time.time() - FILE_AGE:
            shutil.rmtree(folder, ignore_errors=True)
        else:
            kept += sum(f.lstat().st_size for f in folder.iterdir())
    if kept + len(data) > MAX_STORED_BYTES:
        raise StoreFull("too many files are stored")
    folder = store / secrets.token_hex(8)
    folder.mkdir(mode=0o700)
    path = folder / file_name(name)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
        fh.write(data)
    return str(path)


def _save(arguments: list[str]) -> int:
    try:
        print(
            json.dumps(
                {
                    "path": save_file(
                        arguments[0], sys.stdin.buffer.read(MAX_FILE_BYTES + 1), Path.home()
                    )
                }
            )
        )
    except StoreFull:
        print(json.dumps({"error": {"code": "store_full"}}), file=sys.stderr)
        return 1
    return 0


def _stream(command: list[str]) -> int:
    """Run ``command`` with this process's own input and output, and end it soon after the other side of the input is gone.
    sshd does not end a command when its client goes, and ``herdr terminal session observe`` does not watch its input."""
    child = subprocess.Popen(command)

    def end_with_the_connection() -> None:
        gone = select.poll()
        gone.register(
            0, select.POLLHUP
        )  # nothing is read here. Linux reports this unasked, macOS only when asked
        while not gone.poll(
            1000
        ):  # and macOS may miss it in a call that began while typed text was waiting
            pass
        try:
            child.wait(
                STREAM_GRACE
            )  # a controller still reads what was typed, and then ends by itself
        except subprocess.TimeoutExpired:
            child.kill()

    threading.Thread(target=end_with_the_connection, daemon=True).start()
    return child.wait() & 0xFF


def pane_size(
    herdr: list[str], target: str, env: Mapping[str, str] | None = None
) -> tuple[int, int] | None:
    """Columns and rows of a pane, given by pane or terminal id. Herdr's layout is that of its own window: with a window on
    another computer it says 120x40 for a terminal of 507x139. So ask the terminal too, and take the larger: too large only
    shows empty space, too small cuts off the prompt."""

    def ask(*args: str) -> dict[str, Any]:
        return json.loads(
            subprocess.run(
                [*herdr, *args],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                check=True,
            ).stdout
        )["result"]

    sizes = []
    try:
        pane = next(
            p
            for p in ask("pane", "list")["panes"]
            if target in (p["pane_id"], p.get("terminal_id"))
        )["pane_id"]
        panes = ask("pane", "layout", "--pane", pane)["layout"]["panes"]
        sizes += [(p["rect"]["width"], p["rect"]["height"]) for p in panes if p["pane_id"] == pane]
        shell = ask("pane", "process-info", "--pane", pane)["process_info"]["shell_pid"]
        tty = subprocess.run(
            ["ps", "-o", "tty=", "-p", str(shell)],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        terminal = os.open(f"/dev/{tty}", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            size = os.get_terminal_size(terminal)
            sizes.append((size.columns, size.lines))
        finally:
            os.close(terminal)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
    ) as exc:
        log.info("size of a pane not fully known: %s", type(exc).__name__)
    return (max(c for c, _ in sizes), max(r for _, r in sizes)) if sizes else None


def _size(arguments: list[str]) -> int:
    print(json.dumps({"size": pane_size(arguments[1:], arguments[0])}))
    return 0


def _print_overview(herdr: list[str]) -> int:
    """The overview of this host as one JSON object. ``herdr`` is the command, with its ``--session`` if it needs one."""
    done = subprocess.run(
        [*herdr, "api", "snapshot"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=8,
        check=False,
    )
    if done.returncode:
        sys.stderr.buffer.write(
            done.stderr
        )  # Herdr's own error object, which the gateway understands
        return 1
    snapshot = json.loads(done.stdout)["result"]["snapshot"]
    print(
        json.dumps(
            {
                "host_metrics": True,
                "agent_kinds": agent_kinds(),
                "fabric": fabric_names(),
                **overview(snapshot, SessionReader(Path.home())),
            }
        )
    )
    return 0


def _run_action(action: str, arguments: list[str]) -> int:
    from . import (
        device_outbox,
        terminal_gateway_conversation,
        terminal_gateway_host,
        terminal_gateway_relay,
    )

    return {
        "overview": _print_overview,
        "stream": _stream,
        "save": _save,
        "size": _size,
        "outbox": device_outbox.watch,
        "conversation": terminal_gateway_conversation.command,
        "tunnel": terminal_gateway_relay.relay,
        "host": terminal_gateway_host.command,
    }[action](arguments)


if __name__ == "__main__":
    sys.exit(_run_action(sys.argv[1], sys.argv[2:]))
