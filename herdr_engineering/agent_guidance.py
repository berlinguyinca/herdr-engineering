"""Pure guidance for the managed Claude Code hooks that steer a stuck agent.

Nothing here denies or blocks. Each function returns text for ``hookSpecificOutput.additionalContext``
or ``None``. Field names follow the Claude Code hooks reference (code.claude.com/docs/en/hooks):
every event carries ``session_id``, ``cwd``, ``hook_event_name``, ``tool_name`` and ``tool_input``;
``PostToolUse`` adds ``tool_response`` (Bash: ``{stdout, stderr, interrupted, isImage}``);
``PostToolUseFailure`` adds ``error`` (Bash: first line ``Exit code N`` followed by the output) and
``is_interrupt``. A non-zero Bash exit arrives as ``PostToolUseFailure``, so ``gh pr checks``
exit 8 is read from ``error``. Evidence and ownership: docs/operations/agent-guidance.md.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path

WAIT_GUIDANCE = (
    "Never sleep-and-poll. Start long builds/tests in the background and wait once on a condition "
    "(Claude: run_in_background + one Monitor `until <check>; do sleep 5; done`); CI: "
    "`gh pr checks <n> --watch --fail-fast` or `gh run watch --exit-status` once, with a long timeout. "
    "`gh pr checks` exit 8 means pending, not failed.")
REPEAT_GUIDANCE = ("Same call twice in a row with the same result. Change approach: read the error, "
                   "check --help/docs/code, or report it.")
PENDING_GUIDANCE = "exit 8 = checks pending; wait with `gh pr checks <n> --watch`"
REPEAT_AT = 2

_SLEEP = re.compile(r"(?<![\w./-])sleep\s+(\d+(?:\.\d+)?)([smhd]?)(?![\w.])")
_LOOP = re.compile(r"\b(?:while|until|for)\b[^\n]*?[;\n]\s*do\b|\bwhile\b|\buntil\b")
_WATCH = re.compile(r"(?<![\w./-])watch\s+(?:-\w*\s+)*-n\s*\d|(?<![\w./-])watch\s+-n\d")
_CHAIN = re.compile(r"&&|\|\||;|\||\n")
_FLAG_ERRORS = re.compile(r"invalid choice|unrecognized arguments|unknown option|No such option|unrecognized option", re.I)
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")


def _strip_heredocs(command: str) -> str:
    out: list[str] = []
    ends: list[str] = []
    for line in command.split("\n"):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        out.append(line)
        ends = [m.group(2) for m in _HEREDOC.finditer(line) if m.group(0) != "<<<"]
    return "\n".join(out)


def is_sleep_poll(command: str) -> bool:
    """True for ``watch -n``, a loop containing ``sleep N`` (N >= 5 s) or ``sleep N`` chained to other commands."""
    text = _strip_heredocs(command)
    if _WATCH.search(text):
        return True
    long_sleeps = [m for m in _SLEEP.finditer(text) if float(m.group(1)) * _UNITS[m.group(2) or ""] >= 5]
    if not long_sleeps:
        return False
    if _LOOP.search(text):
        return True
    segments = [seg.strip() for seg in _CHAIN.split(text) if seg.strip()]
    return len(segments) >= 2 and any(not _SLEEP.fullmatch(seg) for seg in segments)


def pre_tool_guidance(payload: object) -> str | None:
    """PreToolUse: waiting guidance for a foreground Bash sleep-and-poll; ``None`` otherwise."""
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return None
    inp = payload.get("tool_input")
    if not isinstance(inp, dict) or inp.get("run_in_background") is True:
        return None
    command = inp.get("command")
    return WAIT_GUIDANCE if isinstance(command, str) and is_sleep_poll(command) else None


# -- PostToolUse / PostToolUseFailure ---------------------------------------------------------

def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME", "").strip()
    return (Path(base) if base else Path.home() / ".local" / "state") / "herdr-engineering" / "hooks"


def signature(tool_name: str, tool_input: object) -> str:
    """Stable hash of the tool and its input; Bash commands are whitespace-normalised."""
    inp = tool_input
    if isinstance(inp, dict) and isinstance(inp.get("command"), str):
        inp = {**inp, "command": " ".join(inp["command"].split())}
    blob = json.dumps([tool_name, inp], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:20]


def _session_file(session_id: str, root: Path) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:80] or "unknown"
    return root / f"{safe}.json"


def _prune(root: Path, keep: Path, max_age_s: float = 7 * 86400) -> None:
    now = time.time()
    for f in [*root.glob("*.json"), *root.glob("*.lock"), *root.glob("*.tmp")]:
        try:
            if f.suffix == ".tmp" or f.stem != keep.stem:
                if now - f.stat().st_mtime > max_age_s:
                    f.unlink()
        except OSError:
            pass


def count_call(session_id: str, key: str, root: Path | None = None) -> int:
    """Return how many consecutive times ``key`` (call signature plus result hash) has now been seen.

    Only the last key is kept: a different call or a different result starts the count again at 1.
    """
    root = root or state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _session_file(session_id, root)
    lock = path.with_suffix(".lock")
    with open(lock, "a") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)  # serialise read-modify-write across concurrent hook processes
        os.utime(lock_fh.fileno())  # keep a live session's lock young so _prune never unlinks it
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            state = state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            state = {}
        n = int(state.get("n", 0)) + 1 if state.get("key") == key else 1
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"key": key, "n": n}), encoding="utf-8")
        os.replace(tmp, path)  # atomic: readers never see a partial file
    _prune(root, path)
    return n


def result_hash(payload: dict) -> str:
    """Hash of the tool's result or failure text (``error`` for failures, else ``tool_response``)."""
    err = payload.get("error")
    blob = ("error", err) if isinstance(err, str) else ("response", payload.get("tool_response"))
    return hashlib.sha256(json.dumps(blob, sort_keys=True, default=str).encode()).hexdigest()[:20]


def _output_text(payload: dict) -> str:
    if isinstance(payload.get("error"), str):
        return payload["error"]
    resp = payload.get("tool_response")
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        return "\n".join(str(resp.get(k, "")) for k in ("stdout", "stderr") if resp.get(k))
    return ""


def _command_head(command: str) -> str:
    """The CLI and subcommands of the first command (``gh pr checks``), flags and arguments dropped."""
    try:
        words = shlex.split(command.split("\n")[0].split("&&")[0].split(";")[0].split("|")[0])
    except ValueError:
        words = command.split()
    while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
        words = words[1:]
    head: list[str] = []
    for w in words[:4]:
        if w.startswith("-") or "/" in w and head or "=" in w:
            break
        head.append(w)
    return " ".join(head) or "<cmd>"


def post_tool_guidance(payload: object, root: Path | None = None) -> str | None:
    """PostToolUse/PostToolUseFailure: repeat, unknown-flag and pending-CI guidance (joined) or ``None``."""
    if not isinstance(payload, dict):
        return None
    tool, inp = payload.get("tool_name"), payload.get("tool_input")
    if not isinstance(tool, str):
        return None
    notes: list[str] = []
    session = payload.get("session_id")
    if isinstance(session, str) and session and payload.get("is_interrupt") is not True:
        if count_call(session, f"{signature(tool, inp)}:{result_hash(payload)}", root) % REPEAT_AT == 0:
            notes.append(REPEAT_GUIDANCE)
    command = inp.get("command") if isinstance(inp, dict) else None
    if tool == "Bash" and isinstance(command, str):
        text = _output_text(payload)
        if _FLAG_ERRORS.search(text):
            notes.append(f"Read `{_command_head(command)} --help` before retrying.")
        if re.search(r"\bgh\s+pr\s+checks\b", command) and re.match(r"\s*Exit code 8\b", text):
            notes.append(PENDING_GUIDANCE)
    return " ".join(notes) or None
