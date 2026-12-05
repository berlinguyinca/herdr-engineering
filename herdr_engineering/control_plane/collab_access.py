"""The access snapshot and the request spool shared with the lab doors.

collab-public is the only writer of ``<access_dir>/access.json`` (ids and statuses, never emails). The doors write
one small request file per person under ``<access_dir>/requests/<door>/``; collab-public reads and registers them.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import tempfile
from collections.abc import Container, Iterable, Mapping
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


def _opt_at(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        at = float(value)
    except (OverflowError, ValueError):
        return None
    return at if math.isfinite(at) else None


def _read_bounded(path: Path) -> bytes | None:
    """At most MAX_REQUEST_BYTES of a regular file, opened without following a symlink or blocking on a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REQUEST_BYTES:
            return None
        raw = os.read(fd, MAX_REQUEST_BYTES + 1)
    finally:
        os.close(fd)
    return None if len(raw) > MAX_REQUEST_BYTES else raw


def _read_one(path: Path, door: str, mtime_ns: int) -> AccessRequest | None:
    try:
        raw = _read_bounded(path)
        if raw is None:
            log.warning("access request skipping %s: not a regular file of at most %d bytes", path.name,
                        MAX_REQUEST_BYTES)
            return None
        data = json.loads(raw.decode("utf-8"))
        user, email = (data.get("user"), data.get("email")) if isinstance(data, dict) else (None, None)
        if not (isinstance(user, str) and 0 < len(user) <= 128 and isinstance(email, str) and _EMAIL.match(email)):
            log.warning("access request skipping %s: not a request", path.name)
            return None
        return AccessRequest(user=user, email=email, door=door, share_id=_opt_str(data.get("share_id")),
                             invited_by=_opt_str(data.get("invited_by")), at=_opt_at(data.get("at")),
                             key=(str(path), mtime_ns))
    except Exception as e:  # one bad file must never abort the pass for every door
        log.warning("access request skipping %s: unreadable (%s)", path.name, type(e).__name__)
        return None


@dataclass(frozen=True)
class SpoolScan:
    requests: list[AccessRequest]
    rejected: list[tuple[str, int]]        # keys of files that are not requests
    present: set[tuple[str, int]]          # keys of every file looked at
    complete_doors: frozenset[str]         # doors listed to the end (their absent keys are really gone)


def scan_requests(access_dir: Path, seen: Container[tuple[str, int]] = frozenset()) -> SpoolScan:
    """Read the spool. Per door, at most MAX_FILES_PER_READ files not already in ``seen`` are read, so one door
    cannot starve another and handled files never use the budget. A bad file is logged and reported, never raised."""
    requests: list[AccessRequest] = []
    rejected: list[tuple[str, int]] = []
    present: set[tuple[str, int]] = set()
    complete: set[str] = set()
    root = Path(access_dir) / "requests"
    try:
        with os.scandir(root) as it:
            doors = sorted(e.name for e in it if e.is_dir(follow_symlinks=False))
    except OSError:
        return SpoolScan(requests, rejected, present, frozenset())
    for door in doors:
        fresh = visited = 0
        truncated = False
        try:
            with os.scandir(root / door) as it:
                for entry in it:
                    if not entry.name.endswith(".json"):
                        continue
                    visited += 1
                    if fresh >= MAX_FILES_PER_READ or visited > MAX_FILES_PER_READ * 4:
                        truncated = True
                        break
                    try:
                        key = (entry.path, entry.stat(follow_symlinks=False).st_mtime_ns)
                    except OSError:
                        continue
                    present.add(key)
                    if key in seen:
                        continue
                    fresh += 1
                    req = _read_one(Path(entry.path), door, key[1])
                    if req is None:
                        rejected.append(key)
                    else:
                        requests.append(req)
        except OSError:
            continue
        if truncated:
            log.warning("access requests: more than %d files in %s, the rest wait for a later tick",
                        MAX_FILES_PER_READ, door)
        else:
            complete.add(str(root / door))
    return SpoolScan(requests, rejected, present, frozenset(complete))


def read_requests(access_dir: Path) -> list[AccessRequest]:
    """Every valid request file (up to the per-door cap). A bad file is skipped with a log line, never raised."""
    return scan_requests(access_dir).requests


def discard_request(key: tuple[str, int]) -> None:
    """Best effort: collab-public may not be allowed to delete in a door-owned directory.

    Only the file that was read is removed: if the door replaced it since (a newer request from the same person, so a
    different mtime), the new one is left for the next pass."""
    try:
        if os.lstat(key[0]).st_mtime_ns != key[1]:
            return
        os.unlink(key[0])
    except OSError:
        pass
