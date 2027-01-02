"""A pane's conversation as text, from its agent's own session record (ADR-0009).

Human and agent text with aggregate activity counts, and what the harness itself said about limits and errors: no thinking, tool calls or results, injected reminders and
wrappers, compaction summaries or subagents. Only files inside the harness's own store are opened, large ones at their end.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .terminal_gateway_sessions import (
    _SESSION_ID,
    SessionReader,
    _dict,
    _object,
    _session_key,
    _tail,
)

DEFAULT_MESSAGES, MAX_MESSAGES = 30, 100
MAX_MESSAGE_BYTES = 64 * 1024
MAX_ANSWER_BYTES = 1024 * 1024
WINDOWS = (512 * 1024, 4 * 1024 * 1024, 16 * 1024 * 1024)  # of a record's end, never more
# A user turn that starts like this was put there by a program, not typed.
_INJECTED = (
    "<system-reminder",
    "<task-notification",
    "<command-",
    "<local-command",
    "<bash-",
    "<cross-session-message",
    "<teammate-message",
    "<artifact-content",
    "<environment_context",
    "<user_instructions",
    "<codex_internal_context",
    "<send_user_message_question_reply",
    "<user_action",
    "<turn_aborted",
    "<subagent_notification",
    "<skill",
    "<permissions",
    "<collaboration_mode",
    "# AGENTS.md instructions",
    "[Request interrupted by user",
    "Caveat: The messages below",
    "[Image: original",
    "[Image: source:",
)
# Of the notices that are no warnings: why the agent does not go on, or does again.
_PAUSES = ("Usage limit", "Automatic continue", "Goal paused")
_REMINDER = re.compile(r"<system-reminder[^>]*>.*?</system-reminder[^>]*>", re.DOTALL)
_PASTED = re.compile(r"</?pasted_content[^>]*>")

Message = dict[str, Any]


def _at(value: Any) -> float | None:
    """Seconds since 1970 from ISO text or milliseconds."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value / 1000 if value > 1e11 else float(value)
        return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else None
    except (ValueError, OverflowError):
        return None


def _texts(content: Any, kinds: tuple[str, ...] = ("text",)) -> list[str]:
    if isinstance(content, str):
        return [content]
    blocks = content if isinstance(content, list) else []
    return [
        b["text"]
        for b in blocks
        if isinstance(b, dict) and b.get("type") in kinds and isinstance(b.get("text"), str)
    ]


def _typed(text: str) -> str:
    """What of a user turn a person wrote."""
    text = _PASTED.sub("", _REMINDER.sub("", text)).strip()
    return "" if text.startswith(_INJECTED) else text


def _add(out: list[Message], ident: Any, role: str, text: str, at: Any, line: bytes) -> None:
    if text := text.strip():
        if not isinstance(ident, str) or not ident:
            ident = hashlib.sha256(line).hexdigest()[:32]
        out.append({"id": ident[:128], "role": role, "text": text, "at": _at(at)})


def _notice(out: list[Message], record: dict, text: str, line: bytes) -> None:
    """Said by the harness, not by the agent. An app that does not know the mark shows it as the agent's."""
    before = len(out)
    _add(out, record.get("uuid"), "assistant", text, record.get("timestamp"), line)
    if len(out) > before:
        out[-1]["notice"] = True


def _count(work: dict[str, int], name: object) -> None:
    """Count calls, never return tool names, arguments, results or inferred success."""
    if not isinstance(name, str) or not name:
        return
    kind = {
        "edit": "edits",
        "write": "edits",
        "multiedit": "edits",
        "apply_patch": "edits",
        "bash": "commands",
        "shell": "commands",
        "exec_command": "commands",
        "shell_command": "commands",
        "read": "reads",
        "read_file": "reads",
        "grep": "searches",
        "glob": "searches",
        "websearch": "searches",
    }.get(name.lower(), "other")
    work[kind] = work.get(kind, 0) + 1


def _blocks(work: dict[str, int], content: object, kind: str) -> None:
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == kind:
                _count(work, block.get("name"))


def _claude(
    record: dict, line: bytes, out: list[Message], by_id: dict[str, Message], work: dict[str, int]
) -> None:
    kind, at = record.get("type"), record.get("timestamp")
    if record.get("isSidechain") or record.get("isMeta"):
        return
    message = _dict(record.get("message"))
    if kind == "assistant":
        if record.get("isApiErrorMessage"):
            _notice(out, record, "\n\n".join(_texts(message.get("content"))), line)
            return
        if str(message.get("model", "")).startswith("<"):
            return
        _blocks(work, message.get("content"), "tool_use")
        text = "\n\n".join(t.strip() for t in _texts(message.get("content")) if t.strip())
        ident = message.get("id")
        if (
            text and isinstance(ident, str) and (known := by_id.get(ident))
        ):  # one message, a record for each block
            if work:
                counts = known.setdefault("work", {})
                for key, count in work.items():
                    counts[key] = counts.get(key, 0) + count
                work.clear()
            known["text"] += f"\n\n{text}"
            return
        _add(out, ident or record.get("uuid"), "assistant", text, at, line)
        if text and isinstance(ident, str):
            by_id[ident] = out[-1]
    elif kind == "user":
        if (
            any(
                record.get(k)
                for k in (
                    "isCompactSummary",
                    "isVisibleInTranscriptOnly",
                    "toolUseResult",
                    "sourceToolUseID",
                )
            )
            or record.get("promptSource") == "system"
            or _dict(record.get("origin")).get("kind", "human") != "human"
        ):
            return
        content = message.get("content")
        if isinstance(content, list) and any(
            _dict(b).get("type") == "tool_result" for b in content
        ):
            return
        _add(
            out,
            record.get("uuid"),
            "user",
            "\n".join(filter(None, map(_typed, _texts(content)))),
            at,
            line,
        )
    elif kind == "system" and record.get("subtype") == "informational":
        notice = record.get("content")
        if isinstance(notice, str) and (
            record.get("level") in ("warning", "error") or notice.startswith(_PAUSES)
        ):
            _notice(out, record, notice, line)
    elif kind == "attachment":  # typed while the agent was busy
        queued = _dict(record.get("attachment"))
        if (
            queued.get("type") == "queued_command"
            and queued.get("commandMode") == "prompt"
            and not queued.get("isMeta")
            and _dict(queued.get("origin")).get("kind") == "human"
        ):
            _add(
                out,
                record.get("uuid"),
                "user",
                "\n".join(filter(None, map(_typed, _texts(queued.get("prompt"))))),
                at,
                line,
            )


def _codex(
    record: dict, line: bytes, out: list[Message], by_id: dict[str, Message], work: dict[str, int]
) -> None:
    payload = _dict(record.get("payload"))
    if record.get("type") == "response_item" and payload.get("type") in (
        "function_call",
        "custom_tool_call",
    ):
        _count(work, payload.get("name"))
        return
    role = payload.get("role")
    if (
        record.get("type") != "response_item"
        or payload.get("type") != "message"
        or role not in ("user", "assistant")
    ):
        return
    if role == "user":
        texts = [
            _typed(t)
            for t in _texts(payload.get("content"), ("input_text",))
            if not t.startswith(("<image", "</image"))
        ]
    else:
        texts = _texts(payload.get("content"), ("output_text",))
    _add(
        out, payload.get("id"), role, "\n".join(filter(None, texts)), record.get("timestamp"), line
    )


def _pi(
    record: dict, line: bytes, out: list[Message], by_id: dict[str, Message], work: dict[str, int]
) -> None:
    message = _dict(record.get("message"))
    role = message.get("role")
    if record.get("type") != "message" or role not in ("user", "assistant"):
        return
    if role == "assistant":
        _blocks(work, message.get("content"), "toolCall")
    texts = _texts(message.get("content"))
    _add(
        out,
        record.get("id"),
        role,
        "\n".join(filter(None, map(_typed, texts) if role == "user" else texts)),
        record.get("timestamp"),
        line,
    )


_PARSERS: dict[str, Callable] = {"claude": _claude, "codex": _codex, "pi": _pi}


def _from_file(parse: Callable, path: Path, limit: int) -> tuple[list[Message], bool]:
    """The messages of the smallest window that holds more than ``limit``, and whether there are older ones unread."""
    size = path.stat().st_size
    for window in WINDOWS:
        out: list[Message] = []
        by_id: dict[str, Message] = {}
        work: dict[str, int] = {}
        for line in _tail(path, window):
            if line:
                before = len(out)
                parse(_object(line), line, out, by_id, work)
                if len(out) > before:
                    if work and out[-1]["role"] == "assistant" and "notice" not in out[-1]:
                        out[-1]["work"] = work
                    work = {}
        if len(out) > limit or size <= window:
            break
    return out, size > window


def _from_database(db: Path, session: str, limit: int) -> tuple[list[Message], bool] | None:
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.5)
    try:
        if con.execute("select 1 from session where id = ?", (session,)).fetchone() is None:
            return None
        out: list[Message] = []
        rows = con.execute(
            "select id, time_created, data from message where session_id = ? order by time_created desc, id desc",
            (session,),
        )
        for ident, created, raw in rows:
            info = _object(str(raw).encode())
            role = info.get("role")
            if (
                role not in ("user", "assistant")
                or info.get("summary") is True
                or info.get("mode") == "compaction"
            ):
                continue
            texts = []
            work: dict[str, int] = {}
            for (data,) in con.execute(
                "select data from part where message_id = ? order by time_created, id", (ident,)
            ):
                part = _object(str(data).encode())
                if (
                    part.get("type") == "tool"
                    and role == "assistant"
                    and not part.get("ignored")
                    and not part.get("synthetic")
                ):
                    _count(work, part.get("tool"))
                if (
                    part.get("type") == "text"
                    and not part.get("synthetic")
                    and not part.get("ignored")
                    and isinstance(part.get("text"), str)
                ):
                    texts.append(_typed(part["text"]) if role == "user" else part["text"])
            before = len(out)
            _add(out, ident, role, "\n".join(filter(None, texts)), created, str(ident).encode())
            if work and len(out) > before:
                out[-1]["work"] = work
            if len(out) > limit:
                break
        return out[::-1], False
    finally:
        con.close()


def conversation(
    reader: SessionReader, agent: str | None, session: Any, limit: int = DEFAULT_MESSAGES
) -> dict[str, Any] | None:
    """``{messages, more}``, oldest first, or None when there is no record to read."""
    limit = max(1, min(limit, MAX_MESSAGES))
    session = _dict(session)
    kind, value = session.get("kind"), session.get("value")
    if agent not in reader.stores or not isinstance(value, str):
        return None
    try:
        if agent == "opencode":
            db = reader._inside_database()
            found = (
                _from_database(db, value, limit)
                if db and kind == "id" and _SESSION_ID.fullmatch(value)
                else None
            )
        else:
            path = reader._file(agent, kind, value)
            found = _from_file(_PARSERS[agent], path, limit) if path else None
    except (OSError, sqlite3.Error):
        return None
    if found is None:
        return None
    messages, older = found
    kept: list[Message] = []
    size = 0
    for message in reversed(messages[-limit:]):
        text = (
            message["text"].encode("utf-8", "replace")[:MAX_MESSAGE_BYTES].decode("utf-8", "ignore")
        )
        size += len(text.encode())
        if size > MAX_ANSWER_BYTES:
            break
        kept.append({**message, "text": text})
    return {"messages": kept[::-1], "more": older or len(kept) < len(messages)}


def of_pane(snapshot: dict, pane: str, reader: SessionReader, limit: int) -> dict[str, Any]:
    """The answer for one pane, or ``{"error": {"code": ...}}`` in Herdr's manner."""
    panes = snapshot.get("panes")
    found = (
        next((p for p in panes if isinstance(p, dict) and p.get("pane_id") == pane), None)
        if isinstance(panes, list)
        else None
    )
    if found is None:
        return {"error": {"code": "pane_not_found"}}
    answer = conversation(reader, found.get("agent"), found.get("agent_session"), limit)
    if answer is None:
        return {"error": {"code": "no_conversation"}}
    return {**answer, "session_key": _session_key(found)}


def command(arguments: list[str]) -> int:
    """``conversation PANE LIMIT HERDR...`` on the host of the agents."""
    pane, limit, *herdr = arguments
    done = subprocess.run(
        [*herdr, "api", "snapshot"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=8,
        check=False,
    )
    if done.returncode:
        sys.stderr.buffer.write(done.stderr)
        return 1
    answer = of_pane(
        json.loads(done.stdout)["result"]["snapshot"], pane, SessionReader(Path.home()), int(limit)
    )
    print(json.dumps(answer), file=sys.stderr if "error" in answer else sys.stdout)
    return 1 if "error" in answer else 0
