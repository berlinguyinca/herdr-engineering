"""Per-message checkpoints of a pane's conversation, and restoring to before one (ADR-0009, issue 1237).

Restoring never rewrites anything: the harness gets a *new* session holding what came before the message, started in a new
tab, while the original pane and record stay as they are. Files are changed only when asked, after their present state has
been saved (``checkpoint_files``), and can be brought back. Every attempt is journalled under the gateway's state folder
before anything happens, so an interrupted one can be seen and undone.

A checkpoint id is the message and the state it was listed in: any further message, or any restore, makes it stale, so a
request can neither act on a conversation nobody looked at nor be repeated.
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
from .terminal_gateway_sessions import _SESSION_ID, SessionReader, _dict

log = logging.getLogger(__name__)

MODES = ("conversation", "conversation_and_files")
_OPERATION = re.compile(r"[0-9a-f]{24}")
History = claude.History | codex.History
UNSUPPORTED = {
    "pi": "Restore is not implemented for pi on this gateway.",
    "opencode": "Restore is not implemented for opencode on this gateway.",
}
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
    def __init__(self, reader: SessionReader, state: Path, env: Mapping[str, str] | None = None) -> None:
        self.reader, self.state, self.env = reader, state, env  # env: of the programs started here

    # -- the journal ---------------------------------------------------------------------------------------------------
    def _folder(self, owner: str) -> Path:
        return self.state / hashlib.sha256(owner.encode()).hexdigest()[:24]

    def operations(self, scope: Scope) -> list[dict[str, Any]]:
        """This owner's attempts on this checkout, newest first."""
        out = []
        for path in self._folder(scope.owner).glob("*/op.json"):
            try:
                found = json.loads(path.read_bytes())
            except (OSError, ValueError):
                log.warning("a checkpoint journal entry cannot be read: %s", path.parent.name)
                continue
            if found.get("checkout") == str(scope.root):
                out.append(found)
        return sorted(out, key=lambda op: op["at"], reverse=True)

    def _record(self, scope: Scope, operation: dict[str, Any]) -> None:
        folder = self._folder(scope.owner) / operation["id"]
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        files.private_write(folder / "op.json", json.dumps(operation).encode())

    def _new(self, scope: Scope, mode: str, **facts: Any) -> dict[str, Any]:
        operation = {"id": secrets.token_hex(12), "at": time.time(), "session_key": scope.key, "checkout": str(scope.root),
                     "mode": mode, "status": "applying", **facts}
        self._record(scope, operation)
        return operation

    def _saved(self, scope: Scope, operation: str) -> Path:
        return self._folder(scope.owner) / operation / "saved"

    # -- reading -------------------------------------------------------------------------------------------------------
    def _history(self, scope: Scope) -> History:
        agent = scope.pane.get("agent")
        if agent not in NOTES:
            raise files.Unrestorable(UNSUPPORTED.get(str(agent), "This agent has no conversation that can be restored."))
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
                raise files.Unrestorable("Claude Code's record of this session is not in this user's store.")
            history = claude.read(path)
        if not history.turns:
            raise files.Unrestorable("This session has no messages yet.")
        cwd = Path(history.cwd or "")
        if not cwd.is_absolute() or not cwd.is_dir() or not cwd.resolve().is_relative_to(scope.root):
            raise files.Unrestorable("The session was started outside the approved checkout.")
        return history

    def _state(self, scope: Scope, history: History) -> str:
        done = sum(op["session_key"] == scope.key for op in self.operations(scope))
        return hashlib.sha256(json.dumps([history.leaf, done]).encode()).hexdigest()[:16]

    def view(self, scope: Scope) -> dict[str, Any]:
        """What the review answer says about checkpoints. Reads files: use a thread."""
        operations = [{"id": op["id"], "at": op["at"], "mode": op["mode"], "status": op["status"],
                       "undo_available": self._undoable(scope, op)} for op in self.operations(scope)[:20]]
        try:
            history = self._history(scope)
            state = self._state(scope, history)
            diffs = history.changes(scope.root)
        except files.Unrestorable as exc:
            return {"restore": {"available": False, "reason": str(exc)}, "operations": operations}
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            log.warning("checkpoints could not be read: %s", type(exc).__name__)
            return {"restore": {"available": False, "reason": "The session record could not be read."}, "operations": operations}
        agent, recorded = str(scope.pane["agent"]), history.recorded
        restore: dict[str, Any] = {"available": True, "modes": list(MODES if recorded else MODES[:1]), "note": NOTES[agent]}
        if not recorded:
            restore["files_reason"] = codex.NO_FILES if agent == "codex" else "Claude Code recorded no file checkpoints for this session."
        return {"restore": restore, "operations": operations, "checkpoints": [
            {"id": f"{t.uuid}.{state}", "message": t.message.encode()[:4000].decode("utf-8", "ignore"), "diff": diffs[t.uuid]}
            for t in history.turns]}

    # -- changing ------------------------------------------------------------------------------------------------------
    @staticmethod
    def _quiet(scope: Scope) -> None:
        if scope.pane.get("agent_status") not in ("idle", "done"):
            raise Refused(409, "The agent is working or waiting for a decision. Restore when it is idle.")

    @staticmethod
    def _alone(scope: Scope) -> None:
        if scope.others_working:
            raise Refused(409, "Another agent is working in this checkout. No files were changed.")

    async def restore(self, scope: Scope, checkpoint: str, mode: str, launch: Launch) -> dict[str, Any]:
        for earlier in await asyncio.to_thread(self.operations, scope):
            if earlier.get("checkpoint") == checkpoint and earlier["mode"] == mode and earlier["status"] == "done":
                raise Refused(409, "This restore was already done. Nothing was changed again.",
                              operation=earlier["id"], pane_id=earlier.get("pane_id"))
        self._quiet(scope)
        if mode != "conversation":
            self._alone(scope)

        def prepare() -> tuple[History, str, claude.Targets | None]:
            history = self._history(scope)
            message, _, state = checkpoint.partition(".")
            if state != self._state(scope, history) or not any(t.uuid == message for t in history.turns):
                raise Refused(409, "The conversation changed. Reopen review. Nothing was changed.")
            return history, message, history.targets(scope.root, message) if mode != "conversation" else None

        try:
            history, message, targets = await asyncio.to_thread(prepare)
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
        changed: list[str] = []
        if targets is not None:
            try:
                changed = await asyncio.to_thread(files.apply, scope.root, targets.files, self._saved(scope, operation["id"]))
            except files.ApplyFailed as exc:
                await asyncio.to_thread(self._record, scope, {**operation, "status": "rolled_back" if exc.rolled_back else "failed"})
                raise Refused(500, f"{exc} " + ("Your files are as before." if exc.rolled_back else
                                                "Some files could not be put back; undo this operation."),
                              operation=operation["id"]) from None
        problem = None
        try:
            made, problem = await launch(str(history.cwd), argv)
        except Exception as exc:  # noqa: BLE001 - whatever failed, the files must go back
            log.warning("restore could not start the agent: %s", type(exc).__name__)
            made, problem = {}, "no new tab could be opened"
        if problem:
            status, said = "rolled_back", "No files were changed."
            if changed:
                try:
                    await asyncio.to_thread(files.apply, scope.root, files.saved(self._saved(scope, operation["id"])),
                                            self._folder(scope.owner) / operation["id"] / "rollback")
                    said = "Your files are as before."
                except files.ApplyFailed:
                    status, said = "failed", "The files could not all be put back; undo this operation."
            await asyncio.to_thread(self._record, scope, {**operation, "status": status, **made})
            raise Refused(502, f"The restored conversation was not started: {problem}. {said}",
                          operation=operation["id"], pane_id=made.get("pane_id"))
        await asyncio.to_thread(self._record, scope, {**operation, "status": "done", "files": changed, **made})
        return {"operation": operation["id"], "mode": mode, **made, "restored_files": changed,
                "skipped_files": targets.skipped if targets else {}}

    def _undoable(self, scope: Scope, operation: dict[str, Any]) -> bool:
        return (operation["status"] in ("done", "failed", "applying")
                and (self._saved(scope, operation["id"]) / "manifest.json").is_file())

    async def undo(self, scope: Scope, identifier: str) -> dict[str, Any]:
        """Bring the files back to what they were before the operation. The restored conversation stays where it is."""
        if not _OPERATION.fullmatch(identifier):
            raise Refused(404, "No such operation.")
        found = next((op for op in await asyncio.to_thread(self.operations, scope) if op["id"] == identifier), None)
        if found is None:
            raise Refused(404, "No such operation.")
        if not self._undoable(scope, found):
            raise Refused(409, "There are no files to bring back for this operation.")
        self._quiet(scope)
        self._alone(scope)

        def work() -> tuple[str, list[str]]:
            operation = self._new(scope, "undo", undoes=identifier)
            try:
                before = files.saved(self._saved(scope, identifier))
                wrote = found.get("files", before)  # an interrupted one did not say: all of them
                changed = files.apply(scope.root, {n: v for n, v in before.items() if n in wrote},
                                      self._saved(scope, operation["id"]))
            except files.ApplyFailed as exc:
                self._record(scope, {**operation, "status": "rolled_back" if exc.rolled_back else "failed"})
                raise Refused(500, str(exc), operation=operation["id"]) from None
            self._record(scope, {**operation, "status": "done", "files": changed})
            self._record(scope, {**found, "status": "undone"})
            return operation["id"], changed

        operation, changed = await asyncio.to_thread(work)
        return {"operation": operation, "undone": identifier, "restored_files": changed}
