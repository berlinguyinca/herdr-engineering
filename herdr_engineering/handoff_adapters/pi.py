"""Pi adapter: context from the session record, drain and exit by typing into the pane."""
import glob
import json
import re
import time
from collections.abc import Mapping
from pathlib import Path

from .base import (
    READY_STATUSES,
    ContextReading,
    ExitPlan,
    Harness,
    SessionRef,
    TypedInput,
    WindowSource,
)
from .herdr_session import herdr_agent_session, is_safe_session_id
from .records import records_newest_first
from .screen import screen_rows
from .windows import lookup_window

EDITOR_RULE = "─"  # Pi draws its input editor as a blank line between two rows of these; live pane, Pi 1.3.0, 2026-11-18
_LINES_BELOW_EDITOR = 3  # the footer rows under the closing rule; anything more means the editor is not last
_UUID_AT_END = re.compile(r"_([0-9A-Fa-f-]{36})$")  # <timestamp>_<uuid>.jsonl


def _slug(cwd: Path) -> str:
    """Pi's session directory name: one leading separator dropped, / \\ : as "-", wrapped in "--"."""
    return "--" + re.sub(r"[/\\:]", "-", re.sub(r"^[/\\]", "", str(cwd))) + "--"


def session_id_from_record_path(path: str) -> str | None:
    """The session uuid in a Pi record's file name (Herdr reports Pi sessions by path), else None."""
    match = _UUID_AT_END.search(Path(path).stem)
    return match.group(1) if match else None


def session_id_from_agent_session(kind: str, value: str) -> str | None:
    """The session uuid from Herdr's agent_session (kind, value): an id as is, a record path by its file name."""
    if kind == "id":
        return value
    return session_id_from_record_path(value) if kind == "path" else None


def _usage(record: object) -> tuple[int, str | None, str | None] | None:
    """(context tokens, provider, model) of an assistant message that carries usage, else None.

    totalTokens is input + output + cacheRead + cacheWrite of the latest reply: the context with
    that reply in it, which is what the next request starts from. Aborted and errored replies
    record all zeros.
    """
    message = record.get("message") if isinstance(record, dict) and record.get("type") == "message" else None
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    usage = message.get("usage")
    total = usage.get("totalTokens") if isinstance(usage, dict) else None
    if not isinstance(total, int) or total <= 0:
        return None  # no usage recorded; never read as 0%
    provider, model = message.get("provider"), message.get("model")
    return total, provider if isinstance(provider, str) else None, model if isinstance(model, str) else None


def last_usage(path: Path) -> tuple[int, str | None, str | None] | None:
    """The latest usage entry; a half-written line is skipped.

    A compaction after it makes it stale (the context just shrank): no reading until the next reply.
    """
    for record in records_newest_first(path):
        if record.get("type") == "compaction":
            return None
        if found := _usage(record):
            return found
    return None


def _configured_model(models_json: Path, provider: str | None, model: str | None) -> tuple[int, int | None] | None:
    """(contextWindow, maxTokens or None) Pi's models.json lists for the provider's model, else None."""
    try:
        providers = json.loads(models_json.read_text(encoding="utf-8"))["providers"]
        entries = providers[provider]["models"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(entries, list):
        return None
    for entry in entries:  # one malformed entry must not hide the others
        if isinstance(entry, dict) and entry.get("id") == model:
            window, limit = entry.get("contextWindow"), entry.get("maxTokens")
            if isinstance(window, int) and not isinstance(window, bool) and window > 0:
                return window, limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else None
    return None


def _configured_window(models_json: Path, provider: str | None, model: str | None) -> int | None:
    """contextWindow Pi's models.json lists for the provider's model, else None."""
    found = _configured_model(models_json, provider, model)
    return found[0] if found else None


def compaction_reserve_tokens(window: int, max_tokens: int | None) -> int:
    """The tokens pi-engineering's autoTune keeps free: clamp(max(min(maxTokens, 32768), round(window x 0.125)), 16384, 65536).
    Pi compacts when the context passes `window - reserve`."""
    allowance = min(max_tokens, 32_768) if max_tokens else 0
    return min(65_536, max(16_384, max(allowance, round(window * 0.125))))


def compaction_point_tokens(window: int, max_tokens: int | None) -> int:
    """Where pi compacts a session of this window: `window - reserve`."""
    return max(1, window - compaction_reserve_tokens(window, max_tokens))


def handoff_at_tokens(window: int, max_tokens: int | None, margin_tokens: int = 8192) -> int:
    """Where a session must hand off so that pi never compacts it: its compaction point minus a margin (at least 1)."""
    return max(1, compaction_point_tokens(window, max_tokens) - margin_tokens)


class PiAdapter:
    harness = Harness.PI

    def __init__(self, home: Path | None = None, env: Mapping[str, str] | None = None) -> None:
        self._home = home if home is not None else Path.home()
        self._env = env  # environment for the herdr call; None inherits the process environment

    def locate_session(self, session_id: str | None, cwd: Path, pane_id: str) -> SessionRef | None:
        if not is_safe_session_id(session_id):
            return None  # the id comes from outside; never let it leave the sessions tree or act as a glob
        sessions = self._home / ".pi" / "agent" / "sessions"
        # the cwd's directory first and alone if it matches; else any one directory (the pane cwd may have moved)
        for pattern in (f"{glob.escape(_slug(cwd))}/*_{session_id}.jsonl", f"*/*_{session_id}.jsonl"):
            matches = sorted(sessions.glob(pattern))
            if len(matches) == 1:
                return SessionRef(self.harness, pane_id, cwd, session_id, matches[0])
        return None

    def locate(self, pane_id: str, cwd: Path) -> SessionRef | None:
        session = herdr_agent_session(pane_id, self._env)
        if session is None:
            return None
        return self.locate_session(session_id_from_agent_session(*session), cwd, pane_id)

    def read_context(self, ref: SessionRef) -> ContextReading | None:
        if ref.record_path is None:
            return None
        try:
            found = last_usage(ref.record_path)
        except OSError:
            return None
        if found is None:
            return None
        used, provider, model = found
        configured = _configured_model(self._home / ".pi" / "agent" / "models.json", provider, model)
        window_source: WindowSource
        if configured is not None:  # Pi's own configuration for that model, not a figure written with the usage entry
            window, window_source = configured[0], "recorded"
        else:
            window, window_source = lookup_window(model)
        # Without pi's control socket (an older pi) the trigger is computed from the same formula pi compacts by.
        point = compaction_point_tokens(window, configured[1] if configured else None)
        return ContextReading(used, window, "pi-session", window_source, time.time(), compaction_tokens=point)

    def drain_input(self, order: str) -> TypedInput:
        return TypedInput(order, ("Enter",))

    def is_ready_for_input(self, screen: str, agent_status: str) -> bool:
        if agent_status not in READY_STATUSES:
            return False
        lines = [plain for _, plain in screen_rows(screen)]  # a pane screen is padded with blank rows and coloured
        for index in range(len(lines) - 1, 1, -1):
            if lines[index] and set(lines[index]) == {EDITOR_RULE}:  # the closing rule: a bare row of rule characters
                return (not lines[index - 1] and set(lines[index - 2]) == {EDITOR_RULE}
                        and len(lines) - 1 - index <= _LINES_BELOW_EDITOR)
        return False

    def exit_plan(self) -> ExitPlan:
        return ExitPlan("/quit", ("Enter",), 15.0)

    def compact_input(self) -> TypedInput:
        return TypedInput("/compact", ("Enter",))
