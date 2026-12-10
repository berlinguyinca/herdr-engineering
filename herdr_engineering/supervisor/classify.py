"""Pure screen classifier: visible screen text -> what the agent is waiting on.

Built from captured screens (tests/supervisor/fixtures). Only the last `TAIL_LINES` lines matter: an
old prompt that scrolled away must not be mistaken for a live one."""

from __future__ import annotations

import re
from typing import NamedTuple

from .models import Harness, PromptKind

TAIL_LINES = 40
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_BOX = str.maketrans({c: " " for c in "│╭╮╰╯┃┏┓┗┛"})
_RULE = re.compile(r"^[\s─━▔▁-]+$")

_CLAUDE_PROMPT = re.compile(r"Do you want to (?:proceed|make this edit|create|overwrite|allow|run|apply)[^\n]*\?")
_CODEX_PROMPT = re.compile(r"Would you like to (?:run the following command|make the following edits|apply)[^\n]*\?")
_OPTION_ONE = re.compile(r"^\s*[❯›>]?\s*1\.\s+Yes")
_CHOICE_ROW = re.compile(r"^\s*[❯›>]?\s*\d+\.\s+\S")
_CHOICE_HINT = re.compile(r"Enter to select|Esc to cancel|↑/↓ to navigate")
_YN = re.compile(r"(?:\((?:y/n|Y/n|y/N|yes/no)\)|\[(?:y/n|Y/n|y/N)\])\s*[:?]?\s*$")
_PRESS_ENTER = re.compile(r"Press enter to continue", re.IGNORECASE)
_ERROR = re.compile(r"^\s*■ |retryable:|\(retry \d+/\d+\)|API Error:", re.IGNORECASE)
_USAGE = re.compile(
    r"You[’']ve hit your (?:usage|weekly|session|5-hour|monthly) limit|Goal hit usage limits"
    r"|Credit balance is too low", re.IGNORECASE)
_AUTH = re.compile(
    r"Paste code here|Browser didn't open|Please run /login|Not logged in|Invalid API key|Select login method"
    r"|oauth/authorize", re.IGNORECASE)
_UNSENT = re.compile(r"^[❯›>]\s+(?!\d+\.\s|Ask Codex)\S")
_COMPOSER = re.compile(r"^\s*(?:[❯›]\s*(?:Ask Codex.*)?|>)\s*$|ctx \d+k/\d+k|^Memory:|Ask Codex to do anything")
_HEADER = re.compile(r"^\s*(Bash command|Edit file|Create file|Write file|Read file|Update file|Fetch|Web Fetch|"
                     r"Web Search|Tool use|[A-Z][\w ]* command)\s*$")
_CHROME = re.compile(r"^\s*(?:⏵⏵|\? for shortcuts|✻|※|~/|GPT-|← for agents|Memory:|📊|Now:)|ctx \d+k/")
_EDIT_HEADERS = {"edit file", "create file", "write file", "update file"}


class Classification(NamedTuple):
    kind: PromptKind
    excerpt: str
    proposed_keys: tuple[str, ...]
    action: str | None


def _clean(screen_text: str) -> list[str]:
    lines = [ln.translate(_BOX).rstrip() for ln in _ANSI.sub("", screen_text).splitlines()]
    return lines[-TAIL_LINES:]


def _nonblank(lines: list[str]) -> list[str]:
    return [ln.strip() for ln in lines if ln.strip() and not _RULE.match(ln)]


def _claude_permission(lines: list[str]) -> Classification | None:
    for i in range(len(lines) - 1, -1, -1):
        if not _CLAUDE_PROMPT.search(lines[i]):
            continue
        options = lines[i + 1:i + 8]
        first = next((o for o in options if _CHOICE_ROW.match(o)), None)
        if first is None or not _OPTION_ONE.match(first):
            continue
        start = i
        header = None
        for j in range(i - 1, max(-1, i - 25), -1):
            if _HEADER.match(lines[j]):
                start, header = j, lines[j].strip()
                break
        body = [ln.strip() for ln in lines[(start + 1 if header else i):i] if ln.strip()]
        last_option = max(i + 1 + k for k, o in enumerate(options) if _CHOICE_ROW.match(o))
        excerpt = "\n".join(_nonblank(lines[start:last_option + 1]))
        selected = bool(re.match(r"^\s*❯\s*1\.", first))
        keys = ("enter",) if selected else ()
        if header is None:
            action = None
        elif header.lower() in _EDIT_HEADERS:
            action = f"edit {body[0]}" if body else None
        elif header == "Bash command":
            action = "\n".join(body) or None
        else:
            action = f"{header.lower()}: " + "\n".join(body)
        return Classification(PromptKind.PERMISSION, excerpt, keys, action)
    return None


def _codex_permission(lines: list[str]) -> Classification | None:
    for i in range(len(lines) - 1, -1, -1):
        if not _CODEX_PROMPT.search(lines[i]):
            continue
        rows = lines[i + 1:i + 14]
        if not any(re.match(r"^\s*[›>]?\s*1\.\s+Yes", r) for r in rows):
            continue
        commands = [r.strip()[2:].strip() for r in rows if r.strip().startswith("$ ")]
        excerpt = "\n".join(_nonblank(lines[i:i + 14]))
        if "following command" in lines[i]:
            action = "\n".join(commands) or None
        else:
            action = "edit " + " ".join(r.strip() for r in rows if r.strip() and not _CHOICE_ROW.match(r))[:200]
        return Classification(PromptKind.PERMISSION, excerpt, ("y",), action)
    return None


def _choice(lines: list[str]) -> Classification | None:
    rows = [i for i, ln in enumerate(lines) if _CHOICE_ROW.match(ln)]
    if len(rows) < 2 or not any(_CHOICE_HINT.search(ln) for ln in lines[rows[0]:]):
        return None
    question = next((ln.strip() for ln in lines[:rows[0]][::-1] if ln.strip() and not _RULE.match(ln)), None)
    block = _nonblank(lines[max(0, rows[0] - 3):])
    return Classification(PromptKind.QUESTION_CHOICE, "\n".join(block), (), question)


def _confirm(lines: list[str]) -> Classification | None:
    tail = _nonblank(lines)[-6:]
    for ln in reversed(tail):
        if _YN.search(ln):
            return Classification(PromptKind.CONTINUE_CONFIRM, ln, ("y", "enter"), ln)
        if _PRESS_ENTER.search(ln):
            return Classification(PromptKind.CONTINUE_CONFIRM, ln, ("enter",), ln)
    return None


def _tail_hits(lines: list[str], pattern: re.Pattern[str], size: int) -> list[str]:
    return [ln for ln in _nonblank(lines)[-size:] if pattern.search(ln) and not ln.startswith(("⏺", "●"))]


def _auth(lines: list[str]) -> Classification | None:
    hits = _tail_hits(lines, _AUTH, 14)
    return Classification(PromptKind.AUTH_REQUIRED, "\n".join(hits), (), hits[0]) if hits else None


def _usage(lines: list[str]) -> Classification | None:
    hits = _tail_hits(lines, _USAGE, 9)
    return Classification(PromptKind.USAGE_LIMIT, "\n".join(hits), (), hits[0]) if hits else None


def _unsent(lines: list[str]) -> Classification | None:
    body = [ln for ln in _nonblank(lines) if not _CHROME.search(ln)]
    if body and _UNSENT.match(body[-1]):
        return Classification(PromptKind.UNSENT_INPUT, "", (), None)  # the human's text is never copied
    return None


def _error(lines: list[str]) -> Classification | None:
    tail = _nonblank(lines)[-9:]
    hits = [ln for ln in tail if _ERROR.search(ln) and not ln.startswith(("⏺", "●"))]
    if not hits:
        return None
    return Classification(PromptKind.ERROR_STALL, "\n".join(hits), (), hits[0])


def _freeform(lines: list[str]) -> Classification | None:
    prose = [ln for ln in _nonblank(lines) if not _COMPOSER.search(ln) and not _CHROME.search(ln)]
    if prose and prose[-1].rstrip(")").endswith("?"):
        return Classification(PromptKind.QUESTION_FREEFORM, "\n".join(prose[-3:]), (), prose[-1])
    return None


def classify(screen_text: str, harness: Harness = Harness.OTHER) -> Classification:
    """Classify a visible screen. `harness` is a hint only; every detector runs on every screen."""
    lines = _clean(screen_text)
    for detector in (_claude_permission, _codex_permission, _choice, _confirm, _auth, _usage, _error, _unsent,
                     _freeform):
        found = detector(lines)
        if found is not None:
            return found
    if any(_COMPOSER.search(ln) for ln in lines):
        return Classification(PromptKind.DONE_IDLE, "", (), None)
    return Classification(PromptKind.NONE, "", (), None)
