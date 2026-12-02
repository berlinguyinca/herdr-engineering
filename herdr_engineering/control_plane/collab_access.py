"""The access snapshot and the request spool shared with the lab doors.

collab-public is the only writer of ``<access_dir>/access.json`` (ids and statuses, never emails). The doors write
one small request file per person under ``<access_dir>/requests/<door>/``; collab-public reads and registers them.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SNAPSHOT_NAME = "access.json"
SNAPSHOT_VERSION = 1
MAX_REQUEST_BYTES = 4096
MAX_FILES_PER_READ = 1000
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")


@dataclass(frozen=True)
class AccessRequest:
    user: str
    email: str
    door: str
    share_id: str | None
    invited_by: str | None
    at: float | None
    key: tuple[str, int]          # (path, mtime_ns): a rewritten file is seen again


def build_snapshot(users: Mapping[str, Mapping], operator: str, trusted: Iterable[str], now: float) -> dict:
    people = {uid: u["status"] for uid, u in users.items()}
    people[operator] = "approved"
    return {"version": SNAPSHOT_VERSION, "written": float(now), "operator": operator,
            "trusted_groups": sorted(set(trusted)), "people": people}


def write_snapshot(access_dir: Path, snapshot: dict) -> None:
    """Temp file, fsync, rename: a reader sees the old or the new file, never a torn one."""
    access_dir = Path(access_dir)
    fd, tmp = tempfile.mkstemp(dir=access_dir, prefix=".access-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, access_dir / SNAPSHOT_NAME)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(access_dir, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 200 else None


def _read_one(path: Path, door: str) -> AccessRequest | None:
    try:
        st = path.lstat()
        if not path.is_file() or path.is_symlink():
            return None
        if st.st_size > MAX_REQUEST_BYTES:
            log.warning("access request skipping %s: larger than %d bytes", path.name, MAX_REQUEST_BYTES)
            return None
        data = json.loads(path.read_bytes()[:MAX_REQUEST_BYTES + 1].decode("utf-8"))
    except (OSError, ValueError):
        log.warning("access request skipping %s: unreadable", path.name)
        return None
    user, email = (data.get("user"), data.get("email")) if isinstance(data, dict) else (None, None)
    if not (isinstance(user, str) and 0 < len(user) <= 128 and isinstance(email, str) and _EMAIL.match(email)):
        log.warning("access request skipping %s: not a request", path.name)
        return None
    at = data.get("at")
    return AccessRequest(user=user, email=email, door=door, share_id=_opt_str(data.get("share_id")),
                         invited_by=_opt_str(data.get("invited_by")),
                         at=float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
                         key=(str(path), st.st_mtime_ns))


def read_requests(access_dir: Path) -> list[AccessRequest]:
    """Every valid request file, oldest name first. A bad file is skipped with a log line, never raised."""
    out: list[AccessRequest] = []
    seen = 0
    root = Path(access_dir) / "requests"
    try:
        doors = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return out
    for door in doors:
        try:
            files = sorted(door.glob("*.json"))
        except OSError:
            continue
        for path in files:
            if seen >= MAX_FILES_PER_READ:
                log.warning("access requests: more than %d files, the rest wait for a later tick", MAX_FILES_PER_READ)
                return out
            seen += 1
            req = _read_one(path, door.name)
            if req is not None:
                out.append(req)
    return out
