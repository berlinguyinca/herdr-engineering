"""Shared door reader for the operator's access snapshot (``access.json``).

Stdlib only, and kept byte-identical with the control plane's copy (the artifact host image copies only its
own package). Every door asks ``AccessRegistry.verdict``; any doubt about the snapshot
(missing, malformed, stale, written in the future) is ``UNAVAILABLE``, which doors treat as closed.
"""
from __future__ import annotations

import enum
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_CACHE_SECONDS = 60.0
MAX_FUTURE_SKEW = 300.0
_STATUSES = frozenset({"pending", "approved", "denied", "disabled", "kicked", "revoked"})


class Verdict(enum.Enum):
    ADMIT = "admit"
    PENDING = "pending"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class AccessSnapshot:
    written: float
    operator: str
    trusted_groups: frozenset[str]
    people: Mapping[str, str]


def parse_snapshot(raw: bytes) -> AccessSnapshot:
    """Parse and validate one snapshot; ValueError on anything malformed."""
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ValueError("snapshot too large")
    try:
        doc = json.loads(raw)
    except (UnicodeDecodeError, RecursionError, ValueError) as e:
        raise ValueError(f"not json: {e}") from None
    if not isinstance(doc, dict):
        raise ValueError("snapshot is not an object")
    if doc.get("version") != SNAPSHOT_VERSION or isinstance(doc.get("version"), bool):
        raise ValueError("unsupported version")
    written = doc.get("written")
    if isinstance(written, bool) or not isinstance(written, (int, float)) or not math.isfinite(written):
        raise ValueError("bad written")
    operator = doc.get("operator")
    if not isinstance(operator, str) or not operator.strip():
        raise ValueError("bad operator")
    groups = doc.get("trusted_groups")
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        raise ValueError("bad trusted_groups")
    people = doc.get("people")
    if not isinstance(people, dict):
        raise ValueError("bad people")
    for uid, status in people.items():
        if not isinstance(uid, str) or not isinstance(status, str):
            raise ValueError("bad person entry")
        if status not in _STATUSES:
            raise ValueError("unknown status")
    return AccessSnapshot(float(written), operator, frozenset(groups), dict(people))


class AccessRegistry:
    def __init__(self, path: Path, *, max_age: float = 300.0, cache_seconds: float = 15.0,
                 now: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._max_age = max_age
        self._cache_seconds = min(max(float(cache_seconds), 0.0), MAX_CACHE_SECONDS)
        self._now = now
        self._lock = threading.Lock()
        self._loaded_at: float | None = None
        self._sig: tuple[int, int, int] | None = None
        self._parsed: AccessSnapshot | None = None
        self._logged: str | None = None

    def _fail(self, reason: str) -> None:
        if reason != self._logged:
            self._logged = reason
            log.warning("access snapshot %s unusable: %s", self._path, reason)

    def _load(self, now: float, sig: tuple[int, int, int] | None) -> None:
        self._loaded_at, self._sig, self._parsed = now, sig, None
        try:
            with open(self._path, "rb") as f:
                raw = f.read(MAX_SNAPSHOT_BYTES + 1)
            self._parsed = parse_snapshot(raw)
        except FileNotFoundError:
            self._fail("missing")
        except OSError as e:
            self._fail(f"unreadable ({type(e).__name__})")
        except ValueError as e:
            self._fail(str(e))

    def snapshot(self) -> AccessSnapshot | None:
        """The current snapshot, or None when missing, malformed, stale or from the future. Never raises."""
        try:
            now = self._now()
            try:
                st = os.stat(self._path)
                sig: tuple[int, int, int] | None = (st.st_ino, st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
            with self._lock:
                if (self._loaded_at is None or now - self._loaded_at >= self._cache_seconds
                        or now < self._loaded_at or sig != self._sig):
                    self._load(now, sig)
                snap = self._parsed
            if snap is None:
                return None
            if snap.written > now + MAX_FUTURE_SKEW:
                with self._lock:
                    self._fail("written in the future")
                return None
            if now - snap.written > self._max_age:
                with self._lock:
                    self._fail("stale")
                return None
            with self._lock:
                self._logged = None
            return snap
        except Exception as e:  # a door must fail closed, never crash
            log.warning("access snapshot read failed: %s", type(e).__name__)
            return None

    def verdict(self, user: str, groups: Iterable[str]) -> Verdict:
        snap = self.snapshot()
        if snap is None:
            return Verdict.UNAVAILABLE
        if not user or not user.strip():
            return Verdict.BLOCKED
        if user == snap.operator:
            return Verdict.ADMIT
        state = snap.people.get(user)
        if state == "approved":
            return Verdict.ADMIT
        if state == "pending":
            return Verdict.PENDING
        if state is not None:
            return Verdict.BLOCKED
        if snap.trusted_groups.intersection(groups):
            return Verdict.ADMIT
        return Verdict.PENDING
