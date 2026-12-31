"""``herdr-eng pipeline record``: one JSON receipt from stdin into the session ledger.

Records only. Values are checked by ``control_plane.pipeline_accounting``; this module checks the shape.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from types import NoneType
from typing import Any, BinaryIO, get_args, get_type_hints

import asyncpg

from .control_plane import pipeline_accounting as ledger
from .fleet_config import load_fleet_config

MAX_BYTES = 64 * 1024
CONNECT_TIMEOUT = 10
COMMAND_TIMEOUT = 20

RECORDED, STORAGE, INVALID, CONTRADICTION = 0, 1, 2, 3


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def _value(name: str, hint: Any, value: Any) -> Any:
    options = get_args(hint) or (hint,)
    if value is None and NoneType in options:
        return None
    kind = next(option for option in options if option is not NoneType)
    wire = int if kind is int else str
    if type(value) is not wire or (kind is datetime and "T" not in value):
        raise ValueError(f"invalid {name}")
    if kind in (str, int):
        return value
    try:
        return datetime.fromisoformat(value) if kind is datetime else kind(value)
    except ValueError:
        raise ValueError(f"invalid {name}") from None


def _build(cls: type, data: dict[str, Any]) -> Any:
    hints = get_type_hints(cls)
    if not set(data) <= {f.name for f in fields(cls)}:
        raise ValueError("unknown key")
    return cls(**{f.name: _value(f.name, hints[f.name], data.get(f.name)) for f in fields(cls)})


def parse(raw: bytes) -> tuple[str | None, ledger.Session | ledger.Event]:
    """The session id of an event (None for a start) and what to record."""
    if len(raw) > MAX_BYTES:
        raise ValueError("input is larger than 64 KiB")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("input is not one JSON object") from None
    if not isinstance(data, dict):
        raise ValueError("input is not one JSON object")
    kind = data.pop("type", None)
    if kind == "start":
        return None, _build(ledger.Session, data)
    if kind == "event":
        session_id = _value("session_id", str, data.pop("session_id", None))
        return session_id, _build(ledger.Event, data)
    raise ValueError("type must be start or event")


async def _record(dsn: str, session_id: str | None, receipt: ledger.Session | ledger.Event) -> bool:
    try:
        conn = await asyncpg.connect(dsn, timeout=CONNECT_TIMEOUT, command_timeout=COMMAND_TIMEOUT)
    except Exception:
        # A malformed DSN raises a ValueError that quotes it: never let that pass for invalid input.
        raise ConnectionError from None
    try:
        if session_id is None:
            return await ledger.start(conn, receipt)
        return await ledger.record(conn, session_id, receipt)
    finally:
        # The outcome is already decided; a failed goodbye must not replace it.
        with contextlib.suppress(Exception):
            await conn.close(timeout=5)


def _failed(code: int, error: str) -> tuple[int, dict[str, Any]]:
    return code, {"ok": False, "error": error}


def run(fleet_config: str, stdin: BinaryIO) -> tuple[int, dict[str, Any]]:
    """Exit code and the JSON answer. No answer repeats the DSN or a value from the input."""
    try:
        session_id, receipt = parse(stdin.read(MAX_BYTES + 1))
    except ValueError as exc:
        # A number with thousands of digits raises Python's own message.
        known = str(exc).startswith(("invalid ", "input ", "type ", "unknown ", "duplicate "))
        return _failed(INVALID, str(exc) if known else "invalid input")
    try:
        config = load_fleet_config(Path(fleet_config).expanduser())
        dsn = config.section("control_plane")["pg_dsn"]
        if not isinstance(dsn, str) or not dsn:
            raise KeyError("pg_dsn")
    except Exception:
        return _failed(STORAGE, "the fleet config gives no usable control_plane.pg_dsn")
    try:
        recorded = asyncio.run(_record(dsn, session_id, receipt))
    except ledger.Conflict as exc:
        return _failed(CONTRADICTION, str(exc))
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError):
        return _failed(STORAGE, "accounting storage is not migrated")
    except (asyncpg.PostgresError, asyncpg.InterfaceError):
        return _failed(STORAGE, "accounting storage unavailable")
    except (ValueError, OverflowError) as exc:
        # OverflowError: a time that leaves the calendar when converted to UTC.
        return _failed(INVALID, "invalid time" if isinstance(exc, OverflowError) else str(exc))
    except Exception:
        return _failed(STORAGE, "accounting storage unavailable")
    return RECORDED, {"ok": True, "recorded": recorded}
