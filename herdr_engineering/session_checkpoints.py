"""Per-message checkpoints of a pane's conversation, and restoring to before one (ADR-0009, issue 1237).

Optional private snapshots export historical files separately. In-place changes stay disabled.

A checkpoint id is the message and the state it was listed in: any further message, or any restore, makes it stale, so a
request can neither act on a conversation nobody looked at nor be repeated. It also holds what the files a restore of them
would write held then: the checkout's revision does not cover the content of untracked files.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import checkpoint_claude as claude
from . import checkpoint_codex as codex
from . import checkpoint_files as files
from . import historical_snapshots as snapshots
from .terminal_gateway_sessions import _SESSION_ID, SessionReader, _dict

log = logging.getLogger(__name__)

NO_EXCLUSIVE_ACCESS = (
    "File restore and undo require exclusive checkout access. No files were changed."
)
MODES = ("conversation", "conversation_and_files", snapshots.MODE)
_OPERATION = re.compile(r"[0-9a-f]{24}")
History = claude.History | codex.History
UNSUPPORTED = {
    "pi": "Restore is not implemented for pi on this gateway.",
    "opencode": "Restore is not implemented for opencode on this gateway.",
}
_UNNOTED = " The journal of this operation could not be written."
KEPT = "Restoring opens a new tab with the earlier conversation; this one is kept."
NOTES = {
    "claude": f"{KEPT} Only files Claude Code's editing tools changed can be shown or restored, not changes made by shell commands.",
    "codex": f"{KEPT} The diffs are of Codex's own edits, not of changes made by shell commands. {codex.NO_FILES}",
}
#: Opens a new tab in the pane's workspace and starts the agent: (folder, agent arguments) -> (ids of the new pane, problem).
Launch = Callable[[str, tuple[str, ...]], Awaitable[tuple[dict[str, Any], str | None]]]


class Refused(Exception):
    def __init__(self, status: int, message: str, **more: Any) -> None:
        super().__init__(message)
        self.status, self.body = status, {"error": message, **more}


@dataclass(frozen=True)
class Scope:
    """Who asks, about which session, in which checkout."""

    owner: str
    key: str
    pane: dict[str, Any]  # of Herdr's snapshot
    root: Path  # the approved checkout the pane works in
    others_working: bool = False  # another agent is at work in that checkout


class Checkpoints:
    def __init__(
        self,
        reader: SessionReader,
        state: Path,
        env: Mapping[str, str] | None = None,
        *,
        file_snapshots: bool = False,
    ) -> None:
        self.file_snapshots = file_snapshots
        self.reader, self.state, self.env = reader, state, env  # env: of the programs started here

    # -- the journal ---------------------------------------------------------------------------------------------------
    def _folder(self, owner: str) -> Path:
        return self.state / hashlib.sha256(owner.encode()).hexdigest()[:24]

    def _snapshot_store(self, scope: Scope) -> bool:
        try:
            return (
                bool(scope.owner)
                and self.state.is_absolute()
                and not self.state.is_symlink()
                and not self._folder(scope.owner).is_symlink()
                and not self.state.resolve().is_relative_to(scope.root.resolve())
            )
        except (OSError, RuntimeError):
            return False

    def operations(self, scope: Scope) -> list[dict[str, Any]]:
        """This owner's attempts on this checkout, newest first."""
        out: list[dict[str, Any]] = []
        if self.file_snapshots and not self._snapshot_store(scope):
            return out
        for path in self._folder(scope.owner).glob("*/op.json"):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            try:
                found = json.loads(path.read_bytes())
            except (OSError, ValueError):
                log.warning("a checkpoint journal entry cannot be read: %s", path.parent.name)
                continue
            if (
                path.parent.name == found.get("id")
                and _OPERATION.fullmatch(path.parent.name)
                and found.get("checkout") == str(scope.root)
                and found.get("session_key") == scope.key
                and found.get("source_pane") == scope.pane.get("pane_id")
            ):
                out.append(found)
        return sorted(out, key=lambda op: op["at"], reverse=True)

    def _record(self, scope: Scope, operation: dict[str, Any]) -> None:
        folder = self._folder(scope.owner) / operation["id"]
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        files.private_write(folder / "op.json", json.dumps(operation).encode())

    def _new(self, scope: Scope, mode: str, **facts: Any) -> dict[str, Any]:
        operation = {
            "id": secrets.token_hex(12),
            "at": time.time(),
            "session_key": scope.key,
            "checkout": str(scope.root),
            "source_pane": scope.pane["pane_id"],
            "mode": mode,
            "status": "applying",
            **facts,
        }
        self._record(scope, operation)
        return operation

    def _note(self, scope: Scope, operation: dict[str, Any]) -> bool:
        """Record what happened to an operation that has already changed things; False when the journal cannot be written,
        which must not hide what did happen."""
        try:
            self._record(scope, operation)
        except OSError as exc:
            log.error("a checkpoint journal entry could not be written: %s", exc)
            return False
        return True

    # -- reading -------------------------------------------------------------------------------------------------------
    def _history(self, scope: Scope) -> History:
        agent = scope.pane.get("agent")
        if agent not in NOTES:
            raise files.Unrestorable(
                UNSUPPORTED.get(str(agent), "This agent has no conversation that can be restored.")
            )
        session = _dict(scope.pane.get("agent_session"))
        kind, value = session.get("kind"), session.get("value")
        history: History
        if agent == "codex":
            if kind != "id" or not isinstance(value, str) or not _SESSION_ID.fullmatch(value):
                raise files.Unrestorable("Herdr does not know this Codex session's id.")
            history = codex.read(value, self.env)
        else:
            path = self.reader._file("claude", kind, value) if isinstance(value, str) else None
            if path is None:
                raise files.Unrestorable(
                    "Claude Code's record of this session is not in this user's store."
                )
            history = claude.read(path)
        if not history.turns:
            raise files.Unrestorable("This session has no messages yet.")
        cwd = Path(history.cwd or "")
        if (
            not cwd.is_absolute()
            or not cwd.is_dir()
            or not cwd.resolve().is_relative_to(scope.root)
        ):
            raise files.Unrestorable("The session was started outside the approved checkout.")
        return history

    def _state(self, scope: Scope, history: History) -> str:
        done = sum(op["session_key"] == scope.key for op in self.operations(scope))
        return hashlib.sha256(json.dumps([history.leaf, done]).encode()).hexdigest()[:16]

    def view(self, scope: Scope) -> dict[str, Any]:
        """What the review answer says about checkpoints. Reads files: use a thread."""
        operations = []
        for op in self.operations(scope)[:20]:
            view = {key: op[key] for key in ("id", "at", "mode", "status")}
            view["undo_available"] = False
            if self.file_snapshots and op["mode"] == snapshots.MODE and op["status"] == "failed":
                # Incomplete files may remain after a write failure. Only their owner sees
                # the path, and no archive action is offered for an unsealed directory.
                partial = self._folder(scope.owner) / op["id"] / "files"
                if not partial.is_symlink() and partial.is_dir():
                    view["snapshot_path"] = str(partial)
            if self.file_snapshots and op["mode"] == snapshots.MODE and op.get("manifest"):
                folder = self._folder(scope.owner) / op["id"]
                if op["status"] == "archived" or (
                    op["status"] == "done" and snapshots.archived(folder, op["manifest"])
                ):
                    # Read-only recovery. A subsequent explicit undo can finish the journal.
                    view["status"] = "archived"
                    view["snapshot_path"] = str(folder / "archive" / "files")
                elif op["status"] == "done":
                    view["undo_available"] = snapshots.untouched(folder, op["manifest"])
                    source = folder / "files"
                    if not source.is_symlink() and source.is_dir():
                        view["snapshot_path"] = str(source)
            operations.append(view)
        try:
            history = self._history(scope)
            state = self._state(scope, history)
            diffs = history.changes(scope.root)
        except files.Unrestorable as exc:
            return {"restore": {"available": False, "reason": str(exc)}, "operations": operations}
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            log.warning("checkpoints could not be read: %s", type(exc).__name__)
            return {
                "restore": {"available": False, "reason": "The session record could not be read."},
                "operations": operations,
            }
        agent = str(scope.pane["agent"])
        restore: dict[str, Any] = {
            "available": True,
            "modes": ["conversation"],
            "note": NOTES[agent],
        }
        restore["files_reason"] = codex.NO_FILES if agent == "codex" else NO_EXCLUSIVE_ACCESS
        points = []
        checked: dict[bytes, str | None] = {}
        for turn in history.turns:
            identifier = f"{turn.uuid}.{state}{history.present(scope.root, turn.uuid)}"
            point: dict[str, Any] = {
                "id": identifier,
                "message": turn.message.encode()[:4000].decode("utf-8", "ignore"),
                "diff": diffs[turn.uuid],
            }
            if (
                self.file_snapshots
                and self._snapshot_store(scope)
                and isinstance(history, claude.History)
            ):
                try:
                    snapshot = snapshots.prepare(
                        history.targets(scope.root, turn.uuid), checked=checked
                    )
                except (files.Unrestorable, ValueError, OSError):
                    pass
                else:
                    point.update(id=identifier + snapshot.seal(), snapshot=snapshot.preview())
            points.append(point)
        if any("snapshot" in point for point in points):
            restore["modes"].append(snapshots.MODE)
            restore["files_reason"] = (
                "Historical files only. The gateway saves a private copy and leaves your checkout untouched."
            )
        return {"restore": restore, "operations": operations, "checkpoints": points}

    def _export(self, scope: Scope, checkpoint: str) -> dict[str, Any]:
        if not self.file_snapshots or scope.pane.get("agent") != "claude":
            raise Refused(409, "File snapshots are unavailable for this session.")
        if not self._snapshot_store(scope):
            raise Refused(409, "A private snapshot directory outside the checkout is required.")
        try:
            history = self._history(scope)
            message, _, _ = checkpoint.partition(".")
            snapshot = snapshots.prepare(history.targets(scope.root, message))
            expected = f"{message}.{self._state(scope, history)}{history.present(scope.root, message)}{snapshot.seal()}"
            if checkpoint != expected:
                raise Refused(409, "The file preview changed. Reopen review.")
            operation = self._new(scope, snapshots.MODE, checkpoint=checkpoint)
            folder = self._folder(scope.owner) / operation["id"]
            try:
                manifest = snapshots.export(folder, snapshot)
            except (OSError, files.Unrestorable):
                self._note(scope, {**operation, "status": "failed"})
                raise
            result = {
                "operation": operation["id"],
                "mode": snapshots.MODE,
                "snapshot_path": str(folder / "files"),
                "restored_files": sorted(snapshot.data),
                "absent_files": snapshot.absent,
                "skipped_files": snapshot.skipped,
                "overwritten_edits": [],
            }
            if not self._note(scope, {**operation, "status": "done", "manifest": manifest}):
                result["warning"] = _UNNOTED.strip()
            return result
        except files.Unrestorable as exc:
            raise Refused(409, str(exc)) from None
        except OSError:
            raise Refused(
                503, "The snapshot could not be saved. Your checkout was not changed."
            ) from None

    # -- changing ------------------------------------------------------------------------------------------------------
    @staticmethod
    def _quiet(scope: Scope) -> None:
        if scope.pane.get("agent_status") not in ("idle", "done"):
            raise Refused(
                409, "The agent is working or waiting for a decision. Restore when it is idle."
            )

    @staticmethod
    def _alone(scope: Scope) -> None:
        if scope.others_working:
            raise Refused(409, "Another agent is working in this checkout. No files were changed.")

    async def restore(
        self, scope: Scope, checkpoint: str, mode: str, launch: Launch
    ) -> dict[str, Any]:
        for earlier in await asyncio.to_thread(self.operations, scope):
            if (
                earlier.get("checkpoint") == checkpoint
                and earlier["mode"] == mode
                and earlier["status"] == "done"
            ):
                raise Refused(
                    409,
                    "This restore was already done. Nothing was changed again.",
                    operation=earlier["id"],
                    pane_id=earlier.get("pane_id"),
                )
        self._quiet(scope)
        if mode != "conversation":
            self._alone(scope)
            if mode == snapshots.MODE:
                return await asyncio.to_thread(self._export, scope, checkpoint)
            raise Refused(
                409, codex.NO_FILES if scope.pane.get("agent") == "codex" else NO_EXCLUSIVE_ACCESS
            )

        def prepare() -> tuple[History, str]:
            history = self._history(scope)
            message, _, state = checkpoint.partition(".")
            if state[:16] != self._state(scope, history) or not any(
                t.uuid == message for t in history.turns
            ):
                raise Refused(409, "The conversation changed. Reopen review. Nothing was changed.")
            return history, message

        try:
            history, message = await asyncio.to_thread(prepare)
            operation = await asyncio.to_thread(self._new, scope, mode, checkpoint=checkpoint)
            try:
                new, argv = await asyncio.to_thread(history.fork, message)
            except (files.Unrestorable, OSError):
                await asyncio.to_thread(self._record, scope, {**operation, "status": "failed"})
                raise
        except files.Unrestorable as exc:
            raise Refused(409, f"{exc} Nothing was changed.") from None
        except OSError as exc:
            log.warning("restore could not be prepared: %s", type(exc).__name__)
            raise Refused(500, "The restore could not be prepared. Nothing was changed.") from None
        operation["new_session"] = new
        problem = None
        try:
            made, problem = await launch(str(history.cwd), argv)
        except Exception as exc:  # noqa: BLE001 - whatever failed, the files must go back
            log.warning("restore could not start the agent: %s", type(exc).__name__)
            made, problem = {}, "no new tab could be opened"
        if problem:
            status, said = "rolled_back", "No files were changed."
            if not await asyncio.to_thread(
                self._note, scope, {**operation, "status": status, **made}
            ):
                said += _UNNOTED
            raise Refused(
                502,
                f"The restored conversation was not started: {problem}. {said}",
                operation=operation["id"],
                pane_id=made.get("pane_id"),
                files_left=[],
            )
        noted = await asyncio.to_thread(
            self._note, scope, {**operation, "status": "done", "files": [], **made}
        )
        return {
            "operation": operation["id"],
            "mode": mode,
            **made,
            "restored_files": [],
            "skipped_files": {},
            "overwritten_edits": [],
            **({} if noted else {"warning": _UNNOTED.strip()}),
        }

    async def undo(self, scope: Scope, identifier: str) -> dict[str, Any]:
        """Never overwrite edits made after restore, even for an older journal entry."""
        if not _OPERATION.fullmatch(identifier):
            raise Refused(404, "No such operation.")
        found = next(
            (
                op
                for op in await asyncio.to_thread(self.operations, scope)
                if op["id"] == identifier
            ),
            None,
        )
        if found is None:
            raise Refused(404, "No such operation.")
        if found["mode"] != snapshots.MODE or not self.file_snapshots:
            raise Refused(409, NO_EXCLUSIVE_ACCESS, operation=identifier)
        if found["status"] != "done" or not found.get("manifest"):
            raise Refused(409, "This operation has no active snapshot.")
        try:
            path = await asyncio.to_thread(
                snapshots.archive, self._folder(scope.owner) / identifier, found["manifest"]
            )
        except (files.Unrestorable, OSError):
            raise Refused(
                409,
                "The snapshot changed or could not be archived. Inspect its folder before continuing.",
            ) from None
        noted = await asyncio.to_thread(self._note, scope, {**found, "status": "archived"})
        return {
            "operation": identifier,
            "undone": identifier,
            "snapshot_path": str(path),
            "restored_files": [],
            "skipped_files": {},
            **({} if noted else {"warning": _UNNOTED.strip()}),
        }
