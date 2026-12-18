"""A small on-disk cache for the CI watch, kept in the supervisor state dir.

Three kinds of entry: pull-request rows (short TTL, so a re-run within a couple of minutes costs no network), the set
of pull requests known to be closed or merged (permanent, pruned after two weeks: they are never read again) and the
redacted log tail of a failing step (long TTL: a pipeline's log does not change; an unreachable result is never
stored). Nothing secret is stored: gh rows carry no credentials and log tails are redacted before they are written."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .state import redact
from .woodpecker import LogEvidence

DEFAULT_TTL_S = 120.0
EVIDENCE_TTL_S = 24 * 3600.0
CLOSED_KEEP_S = 14 * 24 * 3600.0


class CiCache:
    def __init__(self, path: Path, ttl_s: float = DEFAULT_TTL_S, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._prs: dict[str, dict[str, Any]] = {}
        self._closed: dict[str, float] = {}
        self._evidence: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        now = self._clock()
        prs, closed, evidence = data.get("prs"), data.get("closed"), data.get("evidence")
        if isinstance(prs, dict):
            self._prs = {k: v for k, v in prs.items() if isinstance(v, dict)}
        if isinstance(closed, dict):
            self._closed = {k: float(v) for k, v in closed.items()
                            if isinstance(v, (int, float)) and now - v < CLOSED_KEEP_S}
        if isinstance(evidence, dict):
            self._evidence = {k: v for k, v in evidence.items() if isinstance(v, dict)}

    def row(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._prs.get(key)
            if entry and isinstance(entry.get("row"), dict) and self._clock() - float(entry.get("t", 0)) < self._ttl_s:
                return entry["row"]
            return None

    def put_row(self, key: str, row: dict[str, Any]) -> None:
        with self._lock:
            self._prs[key] = {"t": self._clock(), "row": row}

    def is_closed(self, key: str) -> bool:
        with self._lock:
            return key in self._closed

    def mark_closed(self, key: str) -> None:
        with self._lock:
            self._closed[key] = self._clock()
            self._prs.pop(key, None)

    def evidence(self, key: str) -> LogEvidence | None:
        with self._lock:
            entry = self._evidence.get(key)
            if not entry or self._clock() - float(entry.get("t", 0)) >= EVIDENCE_TTL_S:
                return None
            tail = entry.get("tail")
            if not isinstance(tail, list):
                return None
            return LogEvidence(str(entry.get("step", "")), tuple(str(x) for x in tail), bool(entry.get("truncated")),
                               False, entry.get("log_url"))

    def put_evidence(self, key: str, ev: LogEvidence) -> None:
        if ev.unreachable:
            return
        with self._lock:
            self._evidence[key] = {"t": self._clock(), "step": ev.step, "truncated": ev.truncated,
                                   "tail": [redact(line) for line in ev.tail], "log_url": ev.log_url}

    def save(self) -> None:
        with self._lock:
            payload = json.dumps({"v": 1, "prs": self._prs, "closed": self._closed, "evidence": self._evidence})
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + f".{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(payload)
            os.replace(tmp, self._path)
        except OSError:
            return  # a cache that cannot be written is only a slower next run
