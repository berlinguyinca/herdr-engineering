"""Codex conversations as per-message checkpoints, through Codex's own ``codex app-server`` (observed with codex-cli 0.177).

Listing is ``thread/turns/list``; a restore is ``thread/fork`` with ``lastTurnId``, which writes a new thread and leaves the
source as it was. No record of Codex is read or written here. Codex keeps the diff of every edit but no file backups, so
files are never restored.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import checkpoint_files as files
from .checkpoint_claude import MAX_ALL_DIFFS, MAX_TURN_DIFF, MAX_TURNS, Turn
from .terminal_gateway_conversation import _typed

NO_FILES = "Codex keeps no file backups, so only the conversation can be restored."
_SECONDS = 30
_MAX_ANSWER = 32 * 1024 * 1024
_PAGES = 40


@dataclass
class History:
    cwd: str
    turns: list[Turn]
    leaf: str
    items: dict[str, list[dict[str, Any]]]  # turn id -> its file changes
    thread: str = ""
    env: Mapping[str, str] | None = None
    recorded = False

    def changes(self, root: Path) -> dict[str, str]:
        out: dict[str, str] = {}
        room = MAX_ALL_DIFFS
        for turn in reversed(self.turns):
            names = {}
            for change in self.items.get(turn.uuid, []):
                full = Path(os.path.normpath(Path(self.cwd) / str(change.get("path"))))
                names[str(full.relative_to(root)) if full.is_relative_to(root) else str(full)] = (
                    change
                )
            skipped = files.refused(root, names)
            text = "".join(
                f"# {name}: {skipped[name]}; not shown\n"
                if name in skipped
                else _diff(name, change)
                for name, change in names.items()
            )
            if len(text) > min(MAX_TURN_DIFF, room):
                text = text[: max(0, min(MAX_TURN_DIFF, room))] + "\n# diff cut short\n"
            room -= len(text)
            out[turn.uuid] = text
        return out

    def present(self, root: Path, message: str) -> str:
        return ""  # no files are restored

    def targets(self, root: Path, message: str) -> Any:
        raise files.Unrestorable(NO_FILES)

    def fork(self, message: str) -> tuple[str | None, tuple[str, ...]]:
        """A new thread ending before ``message``: its id, and how to open it. Nothing to fork before the first one."""
        turn = next(t for t in self.turns if t.uuid == message)
        if turn.parent is None:
            return None, ()
        with _server(self.env) as call:
            new = call(
                "thread/fork",
                {"threadId": self.thread, "lastTurnId": turn.parent, "excludeTurns": True},
            )["thread"]["id"]
            ids = [t["id"] for t in _turns(call, new)]
        if (
            not ids or ids[-1] != turn.parent or message in ids
        ):  # an older Codex ignores what it does not know
            raise files.Unrestorable("This version of Codex did not fork at the chosen message.")
        return new, ("resume", new)


def _diff(name: str, change: dict[str, Any]) -> str:
    kind = change.get("kind")
    kind = kind.get("type") if isinstance(kind, dict) else kind
    body = str(change.get("diff", ""))
    old, new = (f"a/{name}", f"b/{name}")
    if kind in ("add", "delete"):
        lines = body.splitlines()
        count = str(len(lines)) if len(lines) != 1 else ""
        span = f"1,{count}" if count else "1"
        head = f"@@ -0,0 +{span} @@" if kind == "add" else f"@@ -{span} +0,0 @@"
        mark = "+" if kind == "add" else "-"
        body = head + "\n" + "".join(f"{mark}{line}\n" for line in lines)
        old, new = ("/dev/null", new) if kind == "add" else (old, "/dev/null")
    return f"diff --git a/{name} b/{name}\n--- {old}\n+++ {new}\n{body.rstrip(chr(10))}\n"


def from_turns(cwd: str, turns: list[dict[str, Any]]) -> History:
    listed: list[Turn] = []
    changes: dict[str, list[dict[str, Any]]] = {}
    before = None
    for turn in turns:
        said = []
        for item in turn.get("items", []):
            if item.get("type") == "userMessage":
                said += [
                    _typed(c["text"]) for c in item.get("content", []) if c.get("type") == "text"
                ]
            elif item.get("type") == "fileChange" and item.get("status") == "completed":
                changes.setdefault(turn["id"], []).extend(item.get("changes", []))
        if text := "\n".join(filter(None, said)).strip():
            listed.append(Turn(turn["id"], before, text))
        before = turn["id"]
    return History(cwd, listed[-MAX_TURNS:], before or "", changes)


Call = Any


@contextmanager
def _server(env: Mapping[str, str] | None) -> Iterator[Call]:
    """One ``codex app-server`` on its standard streams, for as long as the block runs."""
    environment = dict(os.environ if env is None else env)
    program = shutil.which("codex", path=environment.get("PATH", os.defpath))
    if not program:
        raise files.Unrestorable("Codex is not installed where the gateway runs.")
    with subprocess.Popen(
        [program, "app-server"],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=environment.get("HOME") or None,
    ) as process:
        held = bytearray()
        deadline = time.monotonic() + _SECONDS
        number = 0

        def send(message: dict[str, Any]) -> None:
            assert process.stdin is not None
            process.stdin.write(json.dumps(message).encode() + b"\n")
            process.stdin.flush()

        def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal number
            number += 1
            send({"id": number, "method": method, "params": params})
            assert process.stdout is not None
            while True:
                while (end := held.find(b"\n")) < 0:
                    left = deadline - time.monotonic()
                    if (
                        left <= 0
                        or len(held) > _MAX_ANSWER
                        or not select.select([process.stdout], [], [], left)[0]
                    ):
                        raise files.Unrestorable("Codex did not answer.")
                    if not (chunk := os.read(process.stdout.fileno(), 65536)):
                        raise files.Unrestorable("Codex stopped before it answered.")
                    held.extend(chunk)
                line = bytes(held[:end])
                del held[: end + 1]
                answer = json.loads(line)
                if answer.get("id") == number and "method" not in answer:
                    if "error" in answer:
                        raise files.Unrestorable("Codex could not read or fork this conversation.")
                    return answer["result"]

        try:
            call("initialize", {"clientInfo": {"name": "herdr-terminal-gateway", "version": "1"}})
            send({"method": "initialized"})
            yield call
        except (BrokenPipeError, ValueError, KeyError, TypeError) as exc:
            raise files.Unrestorable("Codex's answer was not understood.") from exc
        finally:
            process.kill()


def _turns(call: Call, thread: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cursor = None
    for _ in range(_PAGES):
        page = call(
            "thread/turns/list",
            {
                "threadId": thread,
                "limit": 100,
                "sortDirection": "asc",
                "itemsView": "full",
                **({"cursor": cursor} if cursor else {}),
            },
        )
        out += page["data"]
        if not (cursor := page.get("nextCursor")):
            return out
    raise files.Unrestorable("The conversation is too long to restore from.")


def read(thread: str, env: Mapping[str, str] | None) -> History:
    with _server(env) as call:
        cwd = call("thread/read", {"threadId": thread})["thread"]["cwd"]
        history = from_turns(cwd, _turns(call, thread))
    history.thread, history.env = thread, env
    return history
