"""Per-message checkpoints of a pane's conversation, and restoring to before one (ADR-0009, issue 1237).

Restoring never rewrites anything: the harness gets a *new* session holding what came before the message, started in a new
tab, while the original pane and record stay as they are. Files are changed only when asked, after their present state has
been saved (``checkpoint_files``), and can be brought back. Every attempt is journalled under the gateway's state folder
before anything happens, so an interrupted one can be seen and undone.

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
from .terminal_gateway_sessions import _SESSION_ID, SessionReader, _dict

log = logging.getLogger(__name__)

MODES = ("conversation", "conversation_and_files")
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

    def _note(self, scope: Scope, operation: dict[str, Any]) -> bool:
        """Record what happened to an operation that has already changed things; False when the journal cannot be written,
        which must not hide what did happen."""
        try:
            self._record(scope, operation)
        except OSError as exc:
            log.error("a checkpoint journal entry could not be written: %s", exc)
            return False
        return True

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
            {"id": f"{t.uuid}.{state}{history.present(scope.root, t.uuid)}", "message": t.message.encode()[:4000].decode("utf-8", "ignore"), "diff": diffs[t.uuid]}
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
            if state[:16] != self._state(scope, history) or not any(t.uuid == message for t in history.turns):
                raise Refused(409, "The conversation changed. Reopen review. Nothing was changed.")
            if mode != "conversation" and state[16:] != history.present(scope.root, message):
                raise Refused(409, "A file this restore would write changed since the review. Reopen review. Nothing was changed.")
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
        saved = self._saved(scope, operation["id"])
        if targets is not None:
            # Said before anything is written, so an undo of an interrupted restore can tell its writes from later ones.
            operation["wrote"] = {name: files.digest(content) for name, content in targets.files.items()}
            try:
                await asyncio.to_thread(self._record, scope, operation)
                changed = await asyncio.to_thread(files.apply, scope.root, targets.files, saved)
            except files.ApplyFailed as exc:
                noted = await asyncio.to_thread(
                    self._note, scope, {**operation, "status": "rolled_back" if exc.rolled_back else "failed"})
                said = "Your files are as before." if exc.rolled_back else \
                    f"These files could not be put back: {', '.join(exc.left)}; undo this operation."
                raise Refused(500, f"{exc} {said}{'' if noted else _UNNOTED}", operation=operation["id"],
                              files_left=exc.left) from None
            except (OSError, ValueError) as exc:  # apply raises these only before it writes
                log.warning("restore could not save the present files: %s", type(exc).__name__)
                raise Refused(500, "The present files could not be saved first. Nothing was changed.",
                              operation=operation["id"]) from None
        problem = None
        try:
            made, problem = await launch(str(history.cwd), argv)
        except Exception as exc:  # noqa: BLE001 - whatever failed, the files must go back
            log.warning("restore could not start the agent: %s", type(exc).__name__)
            made, problem = {}, "no new tab could be opened"
        if problem:
            status, said, left = "rolled_back", "No files were changed.", []
            if changed and targets is not None:
                def back() -> list[str]:
                    before = files.saved(saved)
                    return files.put_back(scope.root, before, {name: targets.files[name] for name in changed})

                try:
                    left = await asyncio.to_thread(back)
                    said = "Your files are as before."
                    if left:
                        status = "failed"
                        said = (f"Not put back, because they changed after the restore wrote them or cannot be written: "
                                f"{', '.join(left)}. The other files it changed are as before. Undo this operation to bring "
                                "those back too; what they hold now is saved first.")
                except Exception as exc:  # noqa: BLE001 - the answer must still name the operation and its state
                    log.error("restore could not put the files back: %s", type(exc).__name__)
                    status, left = "failed", sorted(changed)
                    said = (f"The files could not be put back: the saved copies cannot be read. Still as the restore wrote "
                            f"them: {', '.join(left)}.")
            if not await asyncio.to_thread(self._note, scope, {**operation, "status": status, **made}):
                said += _UNNOTED
            raise Refused(502, f"The restored conversation was not started: {problem}. {said}",
                          operation=operation["id"], pane_id=made.get("pane_id"), files_left=left)
        noted = await asyncio.to_thread(self._note, scope, {**operation, "status": "done", "files": changed, **made})
        return {"operation": operation["id"], "mode": mode, **made, "restored_files": changed,
                "skipped_files": targets.skipped if targets else {},
                "overwritten_edits": [n for n in targets.overwritten if n in changed] if targets else [],
                **({} if noted else {"warning": _UNNOTED.strip()})}

    def _undoable(self, scope: Scope, operation: dict[str, Any]) -> bool:
        return (operation["status"] in ("done", "failed", "applying")
                and (self._saved(scope, operation["id"]) / "manifest.json").is_file())

    async def undo(self, scope: Scope, identifier: str) -> dict[str, Any]:
        """Bring the files back to what they were before the operation. The restored conversation stays where it is.

        Asked for by a person, this also overwrites what was changed since the operation: it is saved first, named in the
        answer, and undoing the undo brings it back. Only what happens by itself (``files.put_back``) never overwrites.
        """
        if not _OPERATION.fullmatch(identifier):
            raise Refused(404, "No such operation.")
        found = next((op for op in await asyncio.to_thread(self.operations, scope) if op["id"] == identifier), None)
        if found is None:
            raise Refused(404, "No such operation.")
        if not self._undoable(scope, found):
            raise Refused(409, "There are no files to bring back for this operation.")
        self._quiet(scope)
        self._alone(scope)

        def work() -> dict[str, Any]:
            try:
                before = files.saved(self._saved(scope, identifier))
            except (OSError, ValueError, KeyError, TypeError):
                raise Refused(409, "The saved copies of this operation cannot be read. Nothing was changed.",
                              operation=identifier) from None
            wrote: dict[str, str | None] = found.get("wrote", {})
            # An interrupted or failed one did not say what it changed: everything it set out to change.
            names = found.get("files", [n for n, v in before.items()
                                        if n not in wrote or wrote[n] != files.digest(v[0] if v else None)])
            skipped = files.refused(scope.root, names)
            targets = {n: before[n] for n in names if n not in skipped}
            if skipped and not targets:
                why = "; ".join(f"{name}: {reason}" for name, reason in sorted(skipped.items()))
                raise Refused(409, f"None of these files can be put back ({why}). Nothing was changed.",
                              operation=identifier, skipped_files=skipped)
            operation = self._new(scope, "undo", undoes=identifier,
                                  wrote={n: files.digest(v[0] if v else None) for n, v in targets.items()})
            try:
                changed = files.apply(scope.root, targets, self._saved(scope, operation["id"]))
            except files.ApplyFailed as exc:
                noted = self._note(scope, {**operation, "status": "rolled_back" if exc.rolled_back else "failed"})
                said = "Nothing was changed." if exc.rolled_back else \
                    f"Not put back: {', '.join(exc.left)}; undo the operation named here."
                raise Refused(500, f"{exc} {said}{'' if noted else _UNNOTED}", operation=operation["id"],
                              files_left=exc.left) from None
            overwritten: list[str] = []
            try:
                present = files.saved(self._saved(scope, operation["id"]))
                overwritten = sorted(n for n in changed
                                     if n in wrote and files.digest(v[0] if (v := present[n]) else None) != wrote[n])
            except (OSError, ValueError, KeyError, TypeError):
                log.error("the saved copies of an undo cannot be read")
            noted = self._note(scope, {**operation, "status": "done", "files": changed})
            if not skipped:  # else the operation stays offered: what was skipped may be possible later
                noted = self._note(scope, {**found, "status": "undone"}) and noted
            return {"operation": operation["id"], "undone": identifier, "restored_files": changed, "skipped_files": skipped,
                    "overwritten_edits": overwritten, **({} if noted else {"warning": _UNNOTED.strip()})}

        return await asyncio.to_thread(work)
