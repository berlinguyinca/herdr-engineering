"""Claude Code's own session record as per-message checkpoints (observed with Claude Code 2.1.358).

Messages are the typed user records on the conversation's active branch. Claude Code backs a file up before its editing tools
change it (``file-history-snapshot`` for a turn, ``file-history-delta`` for files first edited in it, contents under
``file-history/<session>/``): that is what its ``/rewind`` uses, and all this reads. Changes made by shell commands are not
recorded by Claude Code, so they are neither shown nor restored.

A conversation is restored by writing a *new* session file with the records before the message; the original is not opened
for writing. The transform follows ``fork_session`` of Anthropic's claude-agent-sdk-python (MIT,
``_internal/session_mutations.py``). The CLI's ``--resume-session-at`` does the same only with ``--print``.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import checkpoint_files as files
from .terminal_gateway_conversation import _claude

MAX_RECORD_BYTES = 64 * 1024 * 1024
MAX_TURNS = 200
MAX_TURN_DIFF = 60_000
MAX_ALL_DIFFS = 1_200_000
_TRANSCRIPT = ("user", "assistant", "attachment", "system", "progress")
_BACKUP = re.compile(r"[0-9a-f]{8,64}@v[0-9]{1,6}")


@dataclass(frozen=True)
class Turn:
    uuid: str
    parent: str | None
    message: str


@dataclass(frozen=True)
class Targets:
    files: dict[str, bytes | None]
    skipped: dict[str, str]


@dataclass
class History:
    path: Path
    entries: list[dict[str, Any]]
    replacements: list[Any]
    turns: list[Turn]
    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)  # message uuid -> path -> backup, before that turn
    cwd: str | None = None

    @property
    def recorded(self) -> bool:
        """Whether Claude Code recorded file checkpoints for any message."""
        return any(t.uuid in self.snapshots for t in self.turns)

    def fork(self, message: str) -> tuple[str | None, tuple[str, ...]]:
        """The new session's id, and how to open it."""
        new = fork(self.path, self, message)
        return new, ("--resume", new) if new else ()

    @property
    def leaf(self) -> str:
        return self.entries[-1]["uuid"] if self.entries else ""

    def _names(self, root: Path) -> dict[str, str]:
        """Each recorded path as the name it has in the checkout ``root``; absolute when it lies outside."""
        base = Path(self.cwd or root)
        out = {}
        for snapshot in self.snapshots.values():
            for recorded in snapshot:
                full = Path(os.path.normpath(base / recorded))
                out[recorded] = str(full.relative_to(root)) if full.is_relative_to(root) else str(full)
        return out

    def _backup(self, backup: Any) -> bytes | None:
        """The content Claude Code saved; None when the file did not exist. Raises when it cannot be had."""
        name = backup.get("backupFileName") if isinstance(backup, dict) else ""
        if name is None:
            return None
        if not isinstance(name, str) or not _BACKUP.fullmatch(name):
            raise files.Unrestorable("Claude Code's record of a file backup is not understood.")
        folder = self.path.parent.parent.parent / "file-history" / self.path.stem
        try:
            with os.fdopen(os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise OSError
                data = stream.read(files.MAX_FILE_BYTES + 1)
        except OSError:
            raise files.Unrestorable("Claude Code no longer has a file backup for this message.") from None
        if len(data) > files.MAX_FILE_BYTES:
            raise files.Unrestorable("A file backup is too large.")
        return data

    def _first(self, index: int, recorded: str) -> tuple[bool, Any]:
        """The backup that says what ``recorded`` was before turn ``index``: that turn's, else the first later one."""
        for turn in self.turns[index:]:
            if recorded in self.snapshots.get(turn.uuid, {}):
                return True, self.snapshots[turn.uuid][recorded]
        return False, None

    def targets(self, root: Path, message: str) -> Targets:
        """What the files Claude edited from ``message`` on were before it."""
        index = next((i for i, t in enumerate(self.turns) if t.uuid == message), None)
        if index is None:
            raise files.Unrestorable("That message is not part of the conversation.")
        if any(t.uuid not in self.snapshots for t in self.turns[index:]):
            raise files.Unrestorable("Claude Code did not record file checkpoints for these messages.")
        names = self._names(root)
        touched = {r: names[r] for t in self.turns[index:] for r in self.snapshots[t.uuid]}
        skipped = files.refused(root, touched.values())
        out = {name: self._backup(self._first(index, recorded)[1]) for recorded, name in touched.items() if name not in skipped}
        return Targets(out, skipped)

    def changes(self, root: Path) -> dict[str, str]:
        """For each message, the diff of what its turn changed (the last one: against the files now)."""
        names = self._names(root)
        skipped = files.refused(root, set(names.values()))
        present: dict[str, bytes | None] = {}
        out: dict[str, str] = {}
        room = MAX_ALL_DIFFS
        for index in range(len(self.turns) - 1, -1, -1):  # the newest matter most when there is no room for all
            turn = self.turns[index]
            if turn.uuid not in self.snapshots:
                out[turn.uuid] = "File changes were not recorded for this message."
                continue
            later = {r for t in self.turns[index:] for r in self.snapshots.get(t.uuid, {})}
            parts = []
            for recorded in sorted(later):
                name = names[recorded]
                if name in skipped:
                    if recorded in self.snapshots[turn.uuid]:
                        parts.append(f"# {name}: {skipped[name]}; not shown or restored\n")
                    continue
                try:
                    before = self._backup(self._first(index, recorded)[1])
                    known, backup = self._first(index + 1, recorded)
                    if known:
                        after = self._backup(backup)
                    else:
                        if name not in present:
                            found = files.read(root, name)
                            present[name] = found[0] if found else None
                        after = present[name]
                except (files.Unrestorable, OSError):
                    parts.append(f"# {name}: the earlier content is not available\n")
                    continue
                if before != after:
                    parts.append(_diff(name, before, after))
            text = "".join(parts)
            if len(text) > min(MAX_TURN_DIFF, room):
                text = text[: max(0, min(MAX_TURN_DIFF, room))] + "\n# diff cut short\n"
            room -= len(text)
            out[turn.uuid] = text
        return out


def _diff(name: str, before: bytes | None, after: bytes | None) -> str:
    head = f"diff --git a/{name} b/{name}\n"
    if b"\0" in (before or b"")[:8000] + (after or b"")[:8000]:
        return head + "Binary files differ\n"
    lines = difflib.unified_diff(
        (before or b"").decode("utf-8", "replace").splitlines(), (after or b"").decode("utf-8", "replace").splitlines(),
        "/dev/null" if before is None else f"a/{name}", "/dev/null" if after is None else f"b/{name}", lineterm="")
    return head + "".join(line + "\n" for line in lines)


def read(path: Path) -> History:
    """The record at ``path`` (already checked to lie inside Claude Code's store)."""
    if path.stat().st_size > MAX_RECORD_BYTES:
        raise files.Unrestorable("The session record is too large to restore from.")
    entries: list[dict[str, Any]] = []
    replacements: list[Any] = []
    snapshots: dict[str, dict[str, Any]] = {}
    typed: dict[str, str] = {}
    cwd = None
    for line in path.read_bytes().split(b"\n"):  # not splitlines: U+2028 may stand inside a message
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        kind, ident = record.get("type"), record.get("uuid")
        if kind in _TRANSCRIPT and isinstance(ident, str):
            if record.get("isSidechain"):
                continue
            entries.append(record)
            cwd = cwd or (record.get("cwd") if isinstance(record.get("cwd"), str) else None)
            if kind == "user":
                said: list[dict[str, Any]] = []
                _claude(record, line, said, {}, {})
                if said and said[-1]["role"] == "user":
                    typed[ident] = said[-1]["text"]
        elif kind == "content-replacement" and record.get("sessionId") == path.stem and isinstance(record.get("replacements"), list):
            replacements.extend(record["replacements"])
        elif kind == "file-history-snapshot" and isinstance(record.get("snapshot"), dict):
            message, tracked = record.get("messageId"), record["snapshot"].get("trackedFileBackups")
            if isinstance(message, str) and isinstance(tracked, dict):
                if record.get("isSnapshotUpdate"):
                    snapshots.setdefault(message, {}).update(tracked)
                else:
                    snapshots[message] = {**tracked, **snapshots.get(message, {})}
        elif kind == "file-history-delta":
            message, recorded = record.get("snapshotMessageId"), record.get("trackingPath")
            if isinstance(message, str) and isinstance(recorded, str):
                snapshots.setdefault(message, {})[recorded] = record.get("backup")
    by_id = {e["uuid"]: e for e in entries}
    active: set[str] = set()
    at = entries[-1]["uuid"] if entries else None
    while at in by_id and at not in active:
        active.add(at)
        at = by_id[at].get("parentUuid") or by_id[at].get("logicalParentUuid")
    turns = [Turn(e["uuid"], e.get("parentUuid"), typed[e["uuid"]]) for e in entries if e["uuid"] in typed and e["uuid"] in active]
    return History(path, entries, replacements, turns[-MAX_TURNS:], snapshots, cwd)


def fork(path: Path, history: History, message: str) -> str | None:
    """A new session with what came before ``message``, beside the original; None when nothing did."""
    turn = next((t for t in history.turns if t.uuid == message), None)
    if turn is None:
        raise files.Unrestorable("That message is not part of the conversation.")
    if turn.parent is None:
        return None
    end = next((i for i, e in enumerate(history.entries) if e["uuid"] == turn.parent), None)
    if end is None:
        raise files.Unrestorable("The conversation before this message is incomplete in Claude Code's record.")
    cut = history.entries[: end + 1]
    by_id = {e["uuid"]: e for e in cut}
    renamed = {e["uuid"]: str(uuid.uuid4()) for e in cut}
    written = [e for e in cut if e.get("type") != "progress"]
    new = str(uuid.uuid4())
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    lines = []
    for index, original in enumerate(written):
        parent = original.get("parentUuid")
        while parent in by_id and by_id[parent].get("type") == "progress":
            parent = by_id[parent].get("parentUuid")
        copy = {**original, "uuid": renamed[original["uuid"]], "parentUuid": renamed.get(parent),
                "logicalParentUuid": renamed.get(original.get("logicalParentUuid"), original.get("logicalParentUuid")),
                "sessionId": new, "isSidechain": False,
                "timestamp": now if index == len(written) - 1 else original.get("timestamp", now),  # the newest is the leaf
                "forkedFrom": {"sessionId": path.stem, "messageUuid": original["uuid"]}}
        if isinstance(original.get("compactMetadata"), dict):
            copy["compactMetadata"] = _kept(original["compactMetadata"], renamed, turn.parent)
        for leaks in ("teamName", "agentName", "slug", "sourceToolAssistantUUID"):
            copy.pop(leaks, None)
        lines.append(copy)
    if history.replacements:
        lines.append({"type": "content-replacement", "sessionId": new, "replacements": history.replacements,
                      "uuid": str(uuid.uuid4()), "timestamp": now})
    title = next((t.message for t in history.turns), "Conversation")[:60]
    lines.append({"type": "custom-title", "sessionId": new, "customTitle": f"{title} (restored)", "uuid": str(uuid.uuid4()),
                  "timestamp": now})
    fd = os.open(path.with_name(f"{new}.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write("".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines).encode())
        stream.flush()
        os.fsync(stream.fileno())
    return new


def _kept(meta: dict[str, Any], renamed: dict[str, str], end: str) -> dict[str, Any]:
    """A compaction's lists of kept messages, pointed at the copy's ids."""
    def rename(value: Any) -> Any:
        if isinstance(value, list):
            return [rename(item) for item in value]
        return renamed.get(value, value) if isinstance(value, str) else value

    out = dict(meta)
    for key in ("preservedMessages", "preservedSegment"):
        kept = meta.get(key)
        if isinstance(kept, dict) and kept.get("anchorUuid") in renamed and kept.get("anchorUuid") != end:
            out[key] = {name: rename(value) for name, value in kept.items()}
    return out
