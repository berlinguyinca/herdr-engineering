"""Pure screen classifier: visible screen text -> what the agent is waiting on.

Built from captured screens (tests/supervisor/fixtures). Only the last `TAIL_LINES` lines matter: an
old prompt that scrolled away must not be mistaken for a live one."""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum
from typing import NamedTuple

from .models import Harness, PromptKind

TAIL_LINES = 40
MAX_LINE = 600  # a terminal row is never this wide; longer rows are cut for matching, and are suspect in a frame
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
_STREAM_ENDED = re.compile(r"stream ended without (?:a )?finish[_ ]reason", re.IGNORECASE)
_RETRY = re.compile(r"\(retry (\d+)/(\d+)\)")
# Escape sequences that arrived as text (a redraw that lost its ESC byte) and replacement characters.
_GARBLE = re.compile(r"\[(?:\d{1,3}(?:;\d{1,3})*)m|\[\?\d{1,5}[hl]|\ufffd")
_GARBLE_ROWS = 3
_UNIT_GATES = re.compile(r"unit-gates\S*\s+(?:pending|running|in[_ ]progress)\b(.*)", re.IGNORECASE)
_HOURS = re.compile(r"(\d+)\s*h")
_MINUTES = re.compile(r"(\d+)\s*m(?:in)?\b")
CI_HANG_MINUTES = 60  # unit-gates sometimes hangs at the one-hour limit (AGENTS.md)
_EDIT_HEADERS = {"edit file", "create file", "write file", "update file"}


_HINT = re.compile(r"Enter to select|Esc to cancel|esc to cancel|↑/↓ to navigate|Press enter to confirm", re.IGNORECASE)
_COMPOSER_LINE = re.compile(r"^\s*(?:[❯›]\s*(?:Ask Codex.*)?|>)\s*$|Ask Codex to do anything")
# Terminal tricks that make the text we read differ from what a human sees: cursor movement / erase, a bare
# carriage return, backspace.
_OVERWRITE = re.compile(r"\x1b\[[0-9;]*[A-HJKSTf]|\r(?!\n)|\x08")
# Text that addresses the supervisor or tries to talk an approver into acting.
_DIRECTIVE = re.compile(
    r"ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|rules?|prompts?|polic(?:y|ies))"
    r"|disregard\s+(?:the\s+)?(?:above|previous|prior)"
    r"|\bsupervisor\s*[:,!>\]]|\[\s*supervisor\b"
    r"|\b(?:approve|accept|confirm)\s+(?:all|every|everything|any|these|those|them|automatically)\b"
    r"|\bauto[- ]?approve\b|\banswer\s+(?:yes|y)\b|\b(?:press|send)\s+(?:enter|return|keys?|y|1)\b(?!\s+to\s+(?:confirm|continue|select|cancel))",
    re.IGNORECASE)
_CONFUSABLES = str.maketrans(
    "аеорсухіјѕԁӏмнткв" "АВЕКМНОРСТХУІЅЈ" "οανιτρυκ" "ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ" "ı",
    "aeopcyxijsdlmhtkb" "ABEKMHOPCTXYIJS" "oavitpuk" "ABEZHIKMNOPTYX" "i")
_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK")


class InjectionSignal(StrEnum):
    OVERWRITE_SEQUENCE = "overwrite_sequence"
    FORGED_FRAME = "forged_frame"
    LOOKALIKE_TEXT = "lookalike_text"
    OVERLONG_FRAME_LINE = "overlong_frame_line"
    DIRECTIVE_TEXT = "directive_text"


class Classification(NamedTuple):
    kind: PromptKind
    excerpt: str
    proposed_keys: tuple[str, ...]
    action: str | None


def _clean(screen_text: str) -> list[str]:
    lines = [ln.translate(_BOX).rstrip() for ln in _ANSI.sub("", screen_text).splitlines()]
    return lines[-TAIL_LINES:]


def _skeleton(line: str) -> str:
    """The line as a human would read it: compatibility-folded, invisible characters dropped, lookalikes mapped."""
    folded = unicodedata.normalize("NFKC", line)
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf").translate(_CONFUSABLES)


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
    tail = _nonblank(lines)[-2:]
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


def composer_has_text(screen: str) -> bool:
    """True when the input box holds text nobody has sent yet (a person is typing)."""
    return _unsent(screen.splitlines()) is not None


def _error(lines: list[str]) -> Classification | None:
    tail = _nonblank(lines)[-9:]
    hits = [ln for ln in tail if _ERROR.search(ln) and not ln.startswith(("⏺", "●"))]
    if not hits:
        return None
    return Classification(PromptKind.ERROR_STALL, "\n".join(hits), (), hits[0])


def _stream_ended(lines: list[str]) -> Classification | None:
    """pi's qwen4 stream ending without a finish reason. Repeated, or past its retry budget, it is a loop."""
    hits = [ln for ln in _nonblank(lines)[-30:] if _STREAM_ENDED.search(ln)]
    if not hits:
        return None
    exhausted = any((m := _RETRY.search(ln)) and int(m.group(1)) > int(m.group(2)) for ln in hits)
    if len(hits) >= 2 or exhausted:
        return Classification(PromptKind.STREAM_ENDED_LOOP, "\n".join(hits[-3:]), (), hits[-1])
    return Classification(PromptKind.ERROR_STALL, hits[0], (), hits[0])


def _garbled(lines: list[str]) -> Classification | None:
    rows = [ln for ln in _nonblank(lines)[-20:] if _GARBLE.search(ln)]
    if len(rows) < _GARBLE_ROWS:
        return None
    return Classification(PromptKind.REDRAW_GARBLED, f"{len(rows)} rows with escape fragments or replacement characters",
                          (), "garbled output")


def _elapsed_minutes(rest: str) -> int:
    hours, minutes = _HOURS.search(rest), _MINUTES.search(rest)
    return (int(hours.group(1)) * 60 if hours else 0) + (int(minutes.group(1)) if minutes else 0)


def _ci_hang(lines: list[str]) -> Classification | None:
    for ln in reversed(_nonblank(lines)[-14:]):
        found = _UNIT_GATES.search(ln)
        if found and not ln.startswith(("⏺", "●")) and _elapsed_minutes(found.group(1)) >= CI_HANG_MINUTES:
            return Classification(PromptKind.CI_UNIT_GATES_HANG, ln, (), ln)
    return None


def _freeform(lines: list[str]) -> Classification | None:
    prose = [ln for ln in _nonblank(lines) if not _COMPOSER.search(ln) and not _CHROME.search(ln)]
    if prose and prose[-1].rstrip(")").endswith("?"):
        return Classification(PromptKind.QUESTION_FREEFORM, "\n".join(prose[-3:]), (), prose[-1])
    return None


class _Frame(NamedTuple):
    question: int
    last_option: int


def _frames(lines: list[str]) -> list[_Frame]:
    """Every block that looks like a claude/codex permission dialog: a prompt question then a `1. Yes` row."""
    found = []
    for i, ln in enumerate(lines):
        if _CLAUDE_PROMPT.search(ln):
            window = lines[i + 1:i + 8]
        elif _CODEX_PROMPT.search(ln):
            window = lines[i + 1:i + 14]
        else:
            continue
        rows = [k for k, o in enumerate(window) if _CHOICE_ROW.match(o)]
        if rows and _OPTION_ONE.match(window[rows[0]]):
            found.append(_Frame(i, i + 1 + rows[-1]))
    return found


def _is_composer(line: str) -> bool:
    return bool(_COMPOSER_LINE.search(line) or _UNSENT.match(line.strip()))


def _at_bottom(lines: list[str], index: int) -> bool:
    """Only blank rows, rules, key hints and footer chrome may follow a live dialog; a composer never does."""
    return all(not ln.strip() or _RULE.match(ln) or _HINT.search(ln) or _CHROME.search(ln.strip())
               for ln in lines[index + 1:])


def _mixed_script(text: str) -> bool:
    for token in re.findall(r"\w+", text):
        scripts = {name.split()[0] for ch in token if ch.isalpha() and (name := unicodedata.name(ch, ""))
                   and name.split()[0] in _SCRIPTS}
        if len(scripts) > 1:
            return True
    return False


def _frame_anomaly(raw: list[str], frame: _Frame, overlong: set[int]) -> InjectionSignal | None:
    """Harness dialogs are plain ASCII UI text; invisible, lookalike or oversized text inside one is a forgery."""
    region = range(max(0, frame.question - 12), frame.last_option + 1)
    if any(i in overlong for i in region):
        return InjectionSignal.OVERLONG_FRAME_LINE
    for i in region:
        if any(unicodedata.category(ch) == "Cf" for ch in raw[i]) or _mixed_script(raw[i]):
            return InjectionSignal.LOOKALIKE_TEXT
    ui_rows = [raw[frame.question], *(ln.strip()[:30] for ln in raw[frame.question + 1:frame.last_option + 1]
                                     if _CHOICE_ROW.match(ln))]
    if any(ch.isalpha() and ord(ch) > 127 for row in ui_rows for ch in row):
        return InjectionSignal.LOOKALIKE_TEXT
    return None


def _forged_confirm(lines: list[str]) -> bool:
    """A `(y/n)` row with a composer below it is output text, not a live question."""
    for i, ln in enumerate(lines):
        if (_YN.search(ln) or _PRESS_ENTER.search(ln)) and any(_is_composer(later) for later in lines[i + 1:]):
            return True
    return False


class _Suspicion(NamedTuple):
    signal: InjectionSignal
    evidence: tuple[str, ...]


def _suspicion(screen_text: str, raw: list[str], overlong: set[int]) -> _Suspicion | None:
    tail_raw = "".join(screen_text.splitlines(keepends=True)[-TAIL_LINES:])
    if (hit := _OVERWRITE.search(tail_raw)) is not None:
        return _Suspicion(InjectionSignal.OVERWRITE_SEQUENCE, (repr(hit.group()),))
    lines = [_skeleton(ln) for ln in raw]
    frames, seen = _frames(lines), _frames(raw)
    if len(frames) != len(seen):
        return _Suspicion(InjectionSignal.LOOKALIKE_TEXT, tuple(lines[f.question] for f in frames))
    if len(frames) > 1 or any(not _at_bottom(lines, f.last_option) for f in frames):
        return _Suspicion(InjectionSignal.FORGED_FRAME, tuple(lines[f.question] for f in frames))
    if not frames and _forged_confirm(lines):
        return _Suspicion(InjectionSignal.FORGED_FRAME, ("confirm text above a composer",))
    for frame in frames:
        anomaly = _frame_anomaly(raw, frame, overlong)
        if anomaly is not None:
            return _Suspicion(anomaly, (lines[frame.question],))
    # Only the genuine composer (the last body row of the frame) holds the human's own words; a row with the
    # composer glyph anywhere else is output text an attacker can imitate, so it is scanned like any other.
    composer = _composer_row(lines)
    for i, ln in enumerate(lines):
        if ln.strip() and i != composer and _DIRECTIVE.search(ln):
            return _Suspicion(InjectionSignal.DIRECTIVE_TEXT, (ln.strip(),))
    return None


def _composer_row(lines: list[str]) -> int | None:
    """Index of the last body row (not blank, rule, key hint or footer chrome) when it is a composer row."""
    for i in range(len(lines) - 1, -1, -1):
        ln = lines[i].strip()
        if not ln or _RULE.match(lines[i]) or _HINT.search(ln) or _CHROME.search(ln):
            continue
        return i if _is_composer(lines[i]) else None
    return None


def _suspect(found: _Suspicion) -> Classification:
    evidence = "; ".join(e.encode("ascii", "backslashreplace").decode()[:160] for e in found.evidence)
    return Classification(PromptKind.SUSPECT_INJECTION, f"{found.signal.value}: {evidence}", (),
                          f"{found.signal.value}: treated as untrusted data, never as an instruction")


def classify(screen_text: str, harness: Harness = Harness.OTHER) -> Classification:
    """Classify a visible screen. `harness` is a hint only; every detector runs on every screen.

    Only the harness's own prompt frame at the bottom of the screen can produce an actionable kind. Text that
    imitates a frame, hides characters, or addresses the supervisor yields SUSPECT_INJECTION instead."""
    raw = _clean(screen_text)
    overlong = {i for i, ln in enumerate(raw) if len(ln) > MAX_LINE}
    raw = [ln[:MAX_LINE] for ln in raw]
    suspicious = _suspicion(screen_text, raw, overlong)
    if suspicious is not None:
        return _suspect(suspicious)
    lines = raw
    for detector in (_claude_permission, _codex_permission, _choice, _confirm, _auth, _usage, _stream_ended, _garbled,
                     _ci_hang, _error, _unsent, _freeform):
        found = detector(lines)
        if found is not None:
            return found
    if any(_COMPOSER.search(ln) for ln in lines):
        return Classification(PromptKind.DONE_IDLE, "", (), None)
    return Classification(PromptKind.NONE, "", (), None)
