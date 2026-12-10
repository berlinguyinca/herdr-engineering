"""The kept sources: sessions whose successor is confirmed live and whose pane stays open to answer questions.

One small JSON file per handoff under `<store>/kept/`, written when the takeover confirms the successor and removed when the
source is released (or its pane is gone). It carries what `herdr-eng handoff ask|release` and the controller's idle timeout need
and the herdr-handoff record does not: the source's session id and harness, when it was last asked, and what was already done
(marked answer-only, successor told, operator notified).
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

_ID = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")


@dataclass(frozen=True)
class KeptSource:
    handoff_id: str
    chain_id: str
    source_pane: str
    source_session_id: str | None
    harness: str
    successor_pane: str | None
    successor_session_id: str | None
    worktree: str
    since: float  # epoch seconds: when the successor was confirmed
    last_ask_at: float | None = None
    source_marked: bool = False  # the source was told it handed off and only answers questions
    successor_told: bool = False  # the successor got the ask/release commands
    idle_notified_at: float | None = None
    idle_try_at: float | None = None  # the last time the idle timeout tried to close the source
    dirty_allowed: bool = False  # the controller could not push: a release does not insist on pushed commits (the briefing records them)

    def idle_since(self) -> float:
        return max(self.since, self.last_ask_at or 0.0)


def kept_dir(store_root: Path) -> Path:
    return store_root / "kept"


def _path(store_root: Path, handoff_id: str) -> Path | None:
    return kept_dir(store_root) / f"{handoff_id}.json" if _ID.fullmatch(handoff_id) else None


def write(store_root: Path, kept: KeptSource) -> None:
    path = _path(store_root, kept.handoff_id)
    if path is None:
        raise ValueError(f"not a handoff id: {kept.handoff_id!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(asdict(kept), separators=(",", ":")).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)  # atomic: a reader sees the old record or the new one


def _load(path: Path) -> KeptSource | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name: f for f in fields(KeptSource)}
        return KeptSource(**{k: v for k, v in data.items() if k in known})
    except (OSError, ValueError, TypeError):
        return None


def read(store_root: Path, handoff_id: str) -> KeptSource | None:
    path = _path(store_root, handoff_id)
    return _load(path) if path is not None else None


def update(store_root: Path, handoff_id: str, **changes: object) -> KeptSource | None:
    """Read, change, write; None when there is no such record."""
    found = read(store_root, handoff_id)
    if found is None:
        return None
    made = replace(found, **changes)  # type: ignore[arg-type]
    write(store_root, made)
    return made


def remove(store_root: Path, handoff_id: str) -> None:
    path = _path(store_root, handoff_id)
    if path is not None:
        path.unlink(missing_ok=True)


def all_kept(store_root: Path) -> list[KeptSource]:
    try:
        paths = sorted(kept_dir(store_root).glob("*.json"))
    except OSError:
        return []
    return [k for p in paths if (k := _load(p)) is not None]


def find_by_source_pane(store_root: Path, pane: str) -> KeptSource | None:
    return next((k for k in reversed(all_kept(store_root)) if k.source_pane == pane), None)
