"""Bounded handoff history from the controller, without resume IDs or user text."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .terminal_gateway_sessions import _session_key

LIMIT = 4096
MAX_BYTES = 8 * 1024 * 1024
RESULTS = {
    "handoff.succeeded": "succeeded",
    "handoff.failed_compacted": "compacted",
    "handoff.stuck": "stuck",
}


def _key(agent: str, sid: Any) -> str | None:
    if not isinstance(sid, str) or not sid or len(sid) > 4096:
        return None
    if agent == "pi" and sid.startswith("/"):
        from .handoff_adapters.pi import session_id_from_record_path

        sid = session_id_from_record_path(sid) or sid
    return _session_key(
        {
            "agent": agent,
            "agent_session": {
                "kind": "path" if agent == "pi" and sid.startswith("/") else "id",
                "value": sid,
            },
        }
    )


def history(path: Path) -> list[dict[str, Any]]:
    try:
        meta = path.lstat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid():
            return []
        return _read(path, meta.st_ino, meta.st_mtime_ns, meta.st_size)
    except (OSError, ValueError, OverflowError):
        return []


@lru_cache(maxsize=4)
def _read(path: Path, inode: int, mtime: int, size: int) -> list[dict[str, Any]]:
    chains: dict[str, dict[str, Any]] = {}
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as data:
        meta = os.fstat(fd)
        if (meta.st_ino, meta.st_mtime_ns, meta.st_size) != (inode, mtime, size):
            return []
        data.seek(max(0, size - MAX_BYTES))
        if size > MAX_BYTES:
            data.readline(MAX_BYTES)
        lines = data.read(MAX_BYTES).splitlines()
    for line in lines:
        if len(line) > 65536:
            continue
        try:
            event = json.loads(line)
            kind = event["event"]
            chain = event["chain_id"]
            agent = event["harness"]
            if (
                not isinstance(chain, str)
                or not chain
                or not isinstance(kind, str)
                or agent not in ("claude", "codex", "pi", "opencode")
            ):
                continue
            stamp = datetime.fromisoformat(event["at"])
            if stamp.tzinfo is None:
                continue
            at = stamp.timestamp()
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError, OSError):
            continue
        if kind == "handoff.triggered" and chain not in chains:
            chains[chain] = {
                "id": hashlib.sha256(chain.encode()).hexdigest(),
                "started": at,
                "agent": agent,
                "source": _key(agent, event.get("session_id")),
                "destination": None,
                "status": "pending",
                "duration": None,
            }
        row = chains.get(chain)
        if not row or kind not in RESULTS or at < row["started"]:
            continue
        if row["status"] == "succeeded":
            if kind == "handoff.succeeded" and not row["destination"]:
                row["destination"] = _key(agent, event.get("successor_session_id"))
            continue
        row["status"] = RESULTS[kind]
        row["duration"] = at - row["started"]
        if kind == "handoff.succeeded" or (
            kind == "handoff.stuck"
            and str(event.get("reason")).split(":")[0].split(";")[0]
            == "source_not_closed_successor_live"
        ):
            row["destination"] = _key(agent, event.get("successor_session_id"))
    return sorted(chains.values(), key=lambda row: row["started"])[-LIMIT:]


def link_current(rows: list[dict[str, Any]], panes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve a controller UUID to a single current record, without changing cached history."""
    from .handoff_adapters.pi import session_id_from_agent_session

    aliases: dict[str, list[str]] = {}
    for pane in panes:
        if not isinstance(pane, dict) or pane.get("agent") != "pi":
            continue
        key = _session_key(pane)
        if not key:
            continue
        session = pane["agent_session"]
        sid = session_id_from_agent_session(session["kind"], session["value"])
        alias = _key("pi", sid)
        if alias:
            aliases.setdefault(alias, []).append(key)
    unique = {k: v[0] for k, v in aliases.items() if len(v) == 1}
    return [
        {
            **row,
            **{field: unique.get(row[field], row[field]) for field in ("source", "destination")},
        }
        for row in rows
    ]
