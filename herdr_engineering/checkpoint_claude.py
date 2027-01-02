"""Claude Code's own session record as per-message checkpoints (observed with Claude Code 2.1.358).

Messages are the typed user records on the conversation's active branch. Claude Code backs a file up before its editing tools
change it (``file-history-snapshot`` for a turn, ``file-history-delta`` for files first edited in it, contents under
``file-history/<session>/``): that is what its ``/rewind`` uses, and all this reads. Changes made by shell commands are not
recorded by Claude Code, so they are neither shown nor restored.

A snapshot lists every file tracked so far, and its backup versions move with anyone's changes, so neither says who changed a
file. Only an editing tool's call (here or a subagent's) or a ``file-history-delta`` does, and only such files are restored.

A conversation is restored by writing a *new* session file with the records before the message; the original is not opened
for writing. The transform follows ``fork_session`` of Anthropic's claude-agent-sdk-python (MIT,
``_internal/session_mutations.py``). The CLI's ``--resume-session-at`` does the same only with ``--print``.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property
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
_EDITORS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


class _NotUnderstood(files.Unrestorable):
    """A record this does not understand. It says nothing about the file, least of all that there was none."""


@dataclass(frozen=True)
class Turn:
    uuid: str
    parent: str | None
    message: str


@dataclass(frozen=True)
class Targets:
    files: dict[str, bytes | None]
    skipped: dict[str, str]
    overwritten: list[str] = field(
        default_factory=list
    )  # also changed by someone else since: restoring overwrites that


@dataclass
class Edit:
    """One call of an editing tool."""

    at: int  # among the main record's entries; a subagent's has none
    when: str
    path: str
    tool: str
    given: dict[str, Any]
    ok: bool | None = None  # None: no result was recorded
    result: dict[str, Any] = field(default_factory=dict)
    subagent: bool = False


@dataclass
class History:
    path: Path
    entries: list[dict[str, Any]]
    replacements: list[Any]
    turns: list[Turn]
    snapshots: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # message uuid -> path -> backup, before that turn
    cwd: str | None = None
    edits: list[Edit] = field(default_factory=list)
    backups: list[tuple[int, str, Any]] = field(
        default_factory=list
    )  # every recorded backup: where, path, backup
    deltas: list[tuple[int, str]] = field(
        default_factory=list
    )  # files an editing tool began to track
    # What one answer looks up again and again: backups read, paths named, files asked of git and read from the checkout.
    _read: dict[str, bytes] = field(default_factory=dict)
    _named: dict[tuple[Path, str], str] = field(default_factory=dict)
    _tracked: dict[Path, dict[str, list[tuple[int, Any]]]] = field(default_factory=dict)
    _turn_backups: dict[tuple[Path, str], dict[str, Any]] = field(default_factory=dict)
    _judged: dict[tuple[Path, str], str | None] = field(default_factory=dict)
    _present: dict[tuple[Path, str], bytes | None] = field(default_factory=dict)
    _digests: dict[tuple[Path, str], str | None] = field(default_factory=dict)
    _targets: dict[tuple[Path, str], Targets] = field(default_factory=dict)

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

    def _name(self, root: Path, recorded: str) -> str:
        """A recorded path as the name it has in the checkout ``root``; absolute when it lies outside."""
        if (root, recorded) not in self._named:
            full = Path(os.path.normpath(Path(self.cwd or root) / recorded))
            self._named[root, recorded] = (
                str(full.relative_to(root)) if full.is_relative_to(root) else str(full)
            )
        return self._named[root, recorded]

    def _refused(self, root: Path, names: list[str]) -> dict[str, str]:
        """``files.refused``, asking about each name once."""
        if unknown := [n for n in names if (root, n) not in self._judged]:
            found = files.refused(root, unknown)
            self._judged.update({(root, n): found.get(n) for n in unknown})
        return {n: reason for n in names if (reason := self._judged[root, n]) is not None}

    def _current(self, root: Path, name: str) -> bytes | None:
        """What the file holds now."""
        if (root, name) not in self._present:
            found = files.read(root, name)
            self._present[root, name] = found[0] if found else None
        return self._present[root, name]

    def _backup(self, backup: Any) -> bytes | None:
        """The content Claude Code saved; None when the file did not exist. Raises when it cannot be had."""
        name = (
            backup.get("backupFileName", "") if isinstance(backup, dict) else ""
        )  # only an explicit null: no file
        if name is None:
            return None
        if isinstance(name, str) and name in self._read:
            return self._read[name]
        if not isinstance(name, str) or not _BACKUP.fullmatch(name):
            raise _NotUnderstood("Claude Code's record of a file backup is not understood.")
        # Resolve every directory through a no-follow descriptor, including the session folder.
        try:
            saved = files.read(
                self.path.parent.parent.parent, f"file-history/{self.path.stem}/{name}"
            )
            if saved is None:
                raise FileNotFoundError
            data, _ = saved
        except OSError:
            raise files.Unrestorable(
                "Claude Code no longer has a file backup for this message."
            ) from None
        self._read[name] = data
        return data

    @cached_property
    def _positions(self) -> dict[str, int]:
        return {e["uuid"]: i for i, e in enumerate(self.entries)}

    def _edited(
        self, root: Path, index: int, end: int | None
    ) -> tuple[dict[str, list[Edit]], dict[str, str]]:
        """The files Claude's editing tools changed from turn ``index`` up to turn ``end``, with those calls, and the files
        of which that cannot be told, each with the reason."""
        positions = self._positions
        start = positions[self.turns[index].uuid]
        stop = (
            len(self.entries) + 1
            if end is None or end >= len(self.turns)
            else positions[self.turns[end].uuid]
        )
        since = str(self.entries[start].get("timestamp", ""))
        until = "~" if stop > len(self.entries) else str(self.entries[stop].get("timestamp", "~"))
        calls: dict[str, list[Edit]] = {}
        for edit in self.edits:
            if since <= edit.when < until if edit.subagent else start < edit.at < stop:
                calls.setdefault(self._name(root, edit.path), []).append(edit)
        tracked = {self._name(root, recorded) for at, recorded in self.deltas if start < at <= stop}
        edited = {
            name: [e for e in found if e.ok]
            for name, found in calls.items()
            if any(e.ok for e in found)
        }
        edited.update(
            {name: [] for name in tracked if name not in calls}
        )  # the record of the call is lost, not its backup
        unsure = {
            name: "an edit of it was interrupted, so it is not known whether Claude changed it"
            for name, found in calls.items()
            if name not in edited and any(e.ok is None for e in found)
        }
        return edited, unsure

    def _of_turn(self, root: Path, uuid: str) -> dict[str, Any]:
        """The backups of one turn's snapshot, by name."""
        if (root, uuid) not in self._turn_backups:
            self._turn_backups[root, uuid] = {
                self._name(root, r): b for r, b in self.snapshots.get(uuid, {}).items()
            }
        return self._turn_backups[root, uuid]

    def _before(self, root: Path, index: int, name: str) -> tuple[bool, Any]:
        """The backup that says what ``name`` was before turn ``index``: that turn's, else the first one recorded after it."""
        uuid = self.turns[index].uuid
        if name in (found := self._of_turn(root, uuid)):
            return True, found[name]
        if root not in self._tracked:
            tracked: dict[str, list[tuple[int, Any]]] = {}
            for at, recorded, backup in self.backups:
                tracked.setdefault(self._name(root, recorded), []).append((at, backup))
            self._tracked[root] = tracked
        start = self._positions[uuid]
        return next(
            ((True, b) for at, b in self._tracked[root].get(name, []) if at > start), (False, None)
        )

    def _next(self, root: Path, index: int, name: str) -> tuple[bool, Any]:
        """The backup of the first turn after ``index`` that has one."""
        for turn in self.turns[index + 1 :]:
            if name in (found := self._of_turn(root, turn.uuid)):
                return True, found[name]
        return False, None

    def _changed_by_others(
        self, root: Path, name: str, edits: list[Edit], before: bytes | None, present: bytes | None
    ) -> bool:
        """Whether, as far as the record can tell, someone besides these calls changed ``name`` since ``before``."""
        state: bytes | None = before
        known = True
        for edit in sorted(edits, key=lambda e: (e.when, e.at)):
            original = edit.result.get("originalFile")
            if known and isinstance(original, str) and _plain(original.encode()) != _plain(state):
                return True
            after = _after(edit)
            known, state = after is not None, after
        if (
            not known and edits
        ):  # what Claude left is not recorded: what the file was at the next message is the nearest
            positions = self._positions
            last = max(e.at for e in edits)
            for index, turn in enumerate(self.turns):
                if positions[turn.uuid] > last:
                    found, backup = self._before(root, index, name)
                    if found:
                        try:
                            known, state = True, self._backup(backup)
                        except files.Unrestorable:
                            pass  # this only decides whether to warn
                    break
        return known and _plain(present) != _plain(state)

    def present(self, root: Path, message: str) -> str:
        """Of the files a restore to before ``message`` would write, as they are now; empty where it cannot write any."""
        try:
            names = sorted(self.targets(root, message).files)
        except files.Unrestorable:
            return ""
        held = []
        for name in names:
            if (root, name) not in self._digests:
                self._digests[root, name] = files.digest(self._current(root, name))
            held.append((name, self._digests[root, name]))
        return hashlib.sha256(json.dumps(held).encode()).hexdigest()[:16]

    def targets(self, root: Path, message: str) -> Targets:
        """What the files Claude edited from ``message`` on were before it."""
        if (root, message) not in self._targets:
            self._targets[root, message] = self._judge(root, message)
        return self._targets[root, message]

    def _judge(self, root: Path, message: str) -> Targets:
        index = next((i for i, t in enumerate(self.turns) if t.uuid == message), None)
        if index is None:
            raise files.Unrestorable("That message is not part of the conversation.")
        if any(t.uuid not in self.snapshots for t in self.turns[index:]):
            raise files.Unrestorable(
                "Claude Code did not record file checkpoints for these messages."
            )
        edited, unsure = self._edited(root, index, None)
        skipped = {**unsure, **self._refused(root, [*edited, *unsure])}
        at_message = self._of_turn(root, message)
        out: dict[str, bytes | None] = {}
        overwritten = []
        for name, edits in edited.items():
            if name in skipped:
                continue
            found, backup = self._before(root, index, name)
            if name not in at_message and any(e.subagent for e in edits):
                skipped[name] = (
                    "a subagent edited it and Claude Code kept no checkpoint from before that"
                )
            elif not found:
                skipped[name] = "Claude Code kept no checkpoint of it from before this message"
            else:
                try:
                    out[name] = self._backup(backup)
                except _NotUnderstood:
                    skipped[name] = "Claude Code's record of its backup is not understood"
                    continue
                try:
                    current = self._current(root, name)
                except (OSError, files.Unrestorable):
                    skipped[name] = "it cannot be read"
                    del out[name]
                    continue
                if self._changed_by_others(root, name, edits, out[name], current):
                    overwritten.append(name)
        return Targets(out, skipped, sorted(overwritten))

    def changes(self, root: Path) -> dict[str, str]:
        """For each message, the diff of what Claude's editing tools changed in its turn (the last one: against the files
        now), and before it a line for each file a restore would take someone else's change from."""
        out: dict[str, str] = {}
        room = MAX_ALL_DIFFS
        for index in range(
            len(self.turns) - 1, -1, -1
        ):  # the newest matter most when there is no room for all
            turn = self.turns[index]
            if turn.uuid not in self.snapshots:
                out[turn.uuid] = "File changes were not recorded for this message."
                continue
            edited, unsure = self._edited(root, index, index + 1)
            skipped = self._refused(root, list(edited))
            parts = [f"# {name}: {reason}; not shown\n" for name, reason in sorted(unsure.items())]
            for name in sorted(edited):
                if name in skipped:
                    parts.append(f"# {name}: {skipped[name]}; not shown or restored\n")
                    continue
                found, backup = self._before(root, index, name)
                if not found:
                    parts.append(
                        f"# {name}: Claude Code kept no checkpoint of it; not shown or restored\n"
                    )
                    continue
                try:
                    before = self._backup(backup)
                    known, later = self._next(root, index, name)
                    if known:
                        after = self._backup(later)
                    else:
                        after = self._current(root, name)
                except (files.Unrestorable, OSError):
                    parts.append(f"# {name}: the earlier content is not available\n")
                    continue
                if before != after:
                    parts.append(_diff(name, before, after))
            try:
                overwritten = self.targets(root, turn.uuid).overwritten
            except files.Unrestorable:
                overwritten = []
            notes = "".join(
                f"# {name}: also changed outside Claude's editing tools since this message; "
                "a historical snapshot excludes later edits and leaves the original intact\n"
                for name in overwritten
            )
            text = notes + "".join(parts)
            if len(text) > min(MAX_TURN_DIFF, room):
                text = text[: max(0, min(MAX_TURN_DIFF, room))] + "\n# diff cut short\n"
            room -= len(text)
            out[turn.uuid] = text
        return out


def _plain(content: bytes | None) -> bytes | None:
    """Without what the editing tools do not keep apart: a byte order mark and the kind of line ending."""
    return (
        None if content is None else content.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
    )


def _after(edit: Edit) -> bytes | None:
    """The content ``edit`` left, None when the record does not say."""
    if edit.tool == "Write":
        content = edit.result.get("content", edit.given.get("content"))
        return content.encode() if isinstance(content, str) else None
    original = edit.result.get("originalFile")
    old = edit.result.get("oldString", edit.given.get("old_string"))
    new = edit.result.get("newString", edit.given.get("new_string"))
    if (
        edit.tool != "Edit"
        or not isinstance(original, str)
        or not isinstance(old, str)
        or not isinstance(new, str)
    ):
        return None
    if not old or old not in original:
        return None
    every = edit.result.get("replaceAll", edit.given.get("replace_all")) is True
    return original.replace(old, new, -1 if every else 1).encode()


def _calls(
    record: dict[str, Any], at: int, subagent: bool, edits: list[Edit], asked: dict[str, Edit]
) -> None:
    """Note the editing tools' calls and results that ``record`` holds."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if (
            block.get("type") == "tool_use"
            and block.get("name") in _EDITORS
            and isinstance(given := block.get("input"), dict)
        ):
            path = given.get("file_path") or given.get("notebook_path")
            if isinstance(path, str) and path and "\0" not in path:
                edit = Edit(
                    at,
                    str(record.get("timestamp", "")),
                    path,
                    block["name"],
                    given,
                    subagent=subagent,
                )
                edits.append(edit)
                asked[str(block.get("id"))] = edit
        elif block.get("type") == "tool_result" and (
            answered := asked.get(str(block.get("tool_use_id")))
        ):
            answered.ok = block.get("is_error") is not True
            if isinstance(record.get("toolUseResult"), dict):
                answered.result = record["toolUseResult"]


def _subagents(path: Path) -> list[Edit]:
    """What the session's subagents edited; Claude Code records each in a file of its own."""
    edits: list[Edit] = []
    room = MAX_RECORD_BYTES
    for each in sorted((path.with_suffix("") / "subagents").rglob("*.jsonl")):
        if each.is_symlink() or not each.is_file() or (room := room - each.stat().st_size) < 0:
            continue
        asked: dict[str, Edit] = {}
        for line in each.read_bytes().split(b"\n"):
            if b'"tool_use' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                _calls(record, 0, True, edits, asked)
    return edits


def _diff(name: str, before: bytes | None, after: bytes | None) -> str:
    head = f"diff --git a/{name} b/{name}\n"
    if b"\0" in (before or b"")[:8000] + (after or b"")[:8000]:
        return head + "Binary files differ\n"
    lines = difflib.unified_diff(
        (before or b"").decode("utf-8", "replace").splitlines(),
        (after or b"").decode("utf-8", "replace").splitlines(),
        "/dev/null" if before is None else f"a/{name}",
        "/dev/null" if after is None else f"b/{name}",
        lineterm="",
    )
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
    edits: list[Edit] = []
    asked: dict[str, Edit] = {}
    backups: list[tuple[int, str, Any]] = []
    deltas: list[tuple[int, str]] = []
    for line in path.read_bytes().split(b"\n"):  # not splitlines: U+2028 may stand inside a message
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        kind, ident = record.get("type"), record.get("uuid")
        if kind in ("assistant", "user"):
            _calls(record, len(entries), False, edits, asked)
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
        elif (
            kind == "content-replacement"
            and record.get("sessionId") == path.stem
            and isinstance(record.get("replacements"), list)
        ):
            replacements.extend(record["replacements"])
        elif kind == "file-history-snapshot" and isinstance(record.get("snapshot"), dict):
            message, tracked = record.get("messageId"), record["snapshot"].get("trackedFileBackups")
            if isinstance(message, str) and isinstance(tracked, dict):
                backups += [(len(entries), name, backup) for name, backup in tracked.items()]
                if record.get("isSnapshotUpdate"):
                    snapshots.setdefault(message, {}).update(tracked)
                else:
                    snapshots[message] = {**tracked, **snapshots.get(message, {})}
        elif kind == "file-history-delta":
            message, recorded = record.get("snapshotMessageId"), record.get("trackingPath")
            if isinstance(message, str) and isinstance(recorded, str):
                snapshots.setdefault(message, {})[recorded] = record.get("backup")
                backups.append((len(entries), recorded, record.get("backup")))
                deltas.append((len(entries), recorded))
    by_id = {e["uuid"]: e for e in entries}
    active: set[str] = set()
    at = entries[-1]["uuid"] if entries else None
    while at is not None and at in by_id and at not in active:
        active.add(at)
        at = by_id[at].get("parentUuid") or by_id[at].get("logicalParentUuid")
    turns = [
        Turn(e["uuid"], e.get("parentUuid"), typed[e["uuid"]])
        for e in entries
        if e["uuid"] in typed and e["uuid"] in active
    ]
    return History(
        path,
        entries,
        replacements,
        turns[-MAX_TURNS:],
        snapshots,
        cwd,
        edits + _subagents(path),
        backups,
        deltas,
    )


def fork(path: Path, history: History, message: str) -> str | None:
    """A new session with what came before ``message``, beside the original; None when nothing did."""
    turn = next((t for t in history.turns if t.uuid == message), None)
    if turn is None:
        raise files.Unrestorable("That message is not part of the conversation.")
    if turn.parent is None:
        return None
    end = next((i for i, e in enumerate(history.entries) if e["uuid"] == turn.parent), None)
    if end is None:
        raise files.Unrestorable(
            "The conversation before this message is incomplete in Claude Code's record."
        )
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
        copy = {
            **original,
            "uuid": renamed[original["uuid"]],
            "parentUuid": renamed.get(parent),
            "logicalParentUuid": renamed.get(
                original.get("logicalParentUuid"), original.get("logicalParentUuid")
            ),
            "sessionId": new,
            "isSidechain": False,
            "timestamp": now
            if index == len(written) - 1
            else original.get("timestamp", now),  # the newest is the leaf
            "forkedFrom": {"sessionId": path.stem, "messageUuid": original["uuid"]},
        }
        if isinstance(original.get("compactMetadata"), dict):
            copy["compactMetadata"] = _kept(original["compactMetadata"], renamed, turn.parent)
        for leaks in ("teamName", "agentName", "slug", "sourceToolAssistantUUID"):
            copy.pop(leaks, None)
        lines.append(copy)
    if history.replacements:
        lines.append(
            {
                "type": "content-replacement",
                "sessionId": new,
                "replacements": history.replacements,
                "uuid": str(uuid.uuid4()),
                "timestamp": now,
            }
        )
    title = next((t.message for t in history.turns), "Conversation")[:60]
    lines.append(
        {
            "type": "custom-title",
            "sessionId": new,
            "customTitle": f"{title} (restored)",
            "uuid": str(uuid.uuid4()),
            "timestamp": now,
        }
    )
    fd = os.open(
        path.with_name(f"{new}.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "wb") as stream:
        stream.write(
            "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines).encode()
        )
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
        if (
            isinstance(kept, dict)
            and kept.get("anchorUuid") in renamed
            and kept.get("anchorUuid") != end
        ):
            out[key] = {name: rename(value) for name, value in kept.items()}
    return out
