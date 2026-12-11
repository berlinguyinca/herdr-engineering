"""Big picture per pane: what the session works on and where it came from, cached on disk with a TTL.

Reads transcripts through `session_history` (read-only); never publishes a summary or opens a pane."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .. import session_history as sh
from .models import LOCAL_MACHINE, ContextRecord, PaneRef

DEFAULT_TTL_S = 900.0
_MAX_EVENTS = 400
_PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_HANDOFF = re.compile(r"hand(?:ed)?[ -]?off", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
Loader = Callable[[PaneRef], ContextRecord | None]


def _git(cwd: str, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def read_branch(cwd: str) -> str | None:
    """The branch checked out in `cwd` right now; None when detached, not a repo or unreadable."""
    return _git(cwd, "branch", "--show-current")


def same_checkout(pane: PaneRef) -> bool:
    """True when commands run in the pane's own checkout: the foreground directory is the start cwd, or sits inside it
    and has the same git toplevel (a nested repo or worktree has another one). Unknown for a remote pane: False."""
    fg = pane.foreground_cwd
    if not fg or fg == pane.cwd:
        return True
    if pane.machine != LOCAL_MACHINE or not pane.cwd or not Path(pane.cwd).is_dir() or not Path(fg).is_dir():
        return False
    start, here = Path(pane.cwd).resolve(), Path(fg).resolve()
    if here == start:
        return True
    if not here.is_relative_to(start):
        return False
    top, fg_top = _git(pane.cwd, "rev-parse", "--show-toplevel"), _git(fg, "rev-parse", "--show-toplevel")
    return top is not None and fg_top is not None and Path(top).resolve() == Path(fg_top).resolve()


def effective_cwd(pane: PaneRef) -> str | None:
    """The directory the pane's commands really run in: the foreground directory when set, else the start cwd.
    None (fail closed) when the foreground directory is gone or is not inside the pane's own checkout."""
    fg = pane.foreground_cwd
    if not fg:
        return pane.cwd
    return fg if Path(fg).is_dir() and same_checkout(pane) else None


def checkout_root(pane: PaneRef) -> str | None:
    """Real path of the pane's checkout root (git toplevel of the start cwd, else the start cwd itself)."""
    if not pane.cwd:
        return None
    top = _git(pane.cwd, "rev-parse", "--show-toplevel") if Path(pane.cwd).is_dir() else None
    return os.path.realpath(top or pane.cwd)


def branch_of_pane(pane: PaneRef) -> str | None:
    """Live branch of a local pane's checkout; a remote pane's checkout cannot be read from here.

    Commands run in the foreground process's directory, which may differ from the pane's start cwd. It must be the same
    checkout (see same_checkout), otherwise the branch is unknown."""
    if pane.machine != LOCAL_MACHINE or not pane.cwd or not Path(pane.cwd).is_dir():
        return None
    if not same_checkout(pane):
        return None
    return read_branch(pane.foreground_cwd or pane.cwd)


def _clip(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _sentence_with(text: str, pattern: re.Pattern[str]) -> str | None:
    return next((s for s in _SENTENCE.split(" ".join(text.split())) if pattern.search(s)), None)


def _last_sentence(events: list[dict[str, Any]]) -> str | None:
    for ev in reversed(events):
        if ev.get("kind") == "assistant" and ev.get("text"):
            sentences = [s for s in _SENTENCE.split(" ".join(str(ev["text"]).split())) if s]
            return _clip(sentences[-1], 240) if sentences else None
    return None


def _record(pane: PaneRef, history: dict[str, Any]) -> ContextRecord:
    events = [e for e in history.get("events", []) if isinstance(e, dict)]
    prompts = [str(e.get("text") or "") for e in events if e.get("kind") == "user"]
    human = [t for t in prompts if sh.is_human_prompt(t)]
    links: list[str] = []
    for ev in events:
        for link in _PR_LINK.findall(str(ev.get("text") or "")):
            if link not in links:
                links.append(link)
    handoff = next((s for t in human[:3] if (s := _sentence_with(t, _HANDOFF))), None)
    notes: list[str] = []
    session_cwd = history.get("cwd")
    if pane.cwd and isinstance(session_cwd, str) and session_cwd != pane.cwd:
        notes.append(f"session record cwd {session_cwd} differs from pane cwd {pane.cwd}")
    gaps = (history.get("coverage") or {}).get("gaps") or []
    notes.extend(str(g) for g in gaps[:2])
    return ContextRecord(
        objective=_clip(human[0] if human else None, 300),
        repo=None, branch=None, pr_links=tuple(links[-5:]),
        handed_off_from=_clip(handoff, 200), last_assistant_sentence=_last_sentence(events),
        drift_note="; ".join(notes) or None)


def _with_checkout(record: ContextRecord, cwd: str | None) -> ContextRecord:
    if not cwd or not Path(cwd).is_dir():
        return record
    top = _git(cwd, "rev-parse", "--show-toplevel")
    return ContextRecord(
        record.objective, Path(top).name if top else Path(cwd).name, read_branch(cwd),
        record.pr_links, record.handed_off_from, record.last_assistant_sentence, record.drift_note, time.time())


def load_context(pane: PaneRef, home: Path | None = None) -> ContextRecord | None:
    """Read the session's transcript and the checkout. None for a pane with no session id."""
    if not pane.session_id:
        return None
    unreadable = ContextRecord(None, None, None, (), None, None, "session record not readable from this host")
    if pane.machine != LOCAL_MACHINE:
        return unreadable
    resolution = sh.resolve(agent=pane.agent, session=pane.session_id, cwd=pane.cwd, home=home)
    if not resolution.path:
        return _with_checkout(unreadable, pane.cwd)
    history = sh.read_history(resolution, home=home, max_events=_MAX_EVENTS)
    return _with_checkout(_record(pane, history), pane.cwd)


class ContextStore:
    """Disk cache of context records keyed by harness + session id, valid for `ttl_s`."""

    def __init__(self, directory: Path, ttl_s: float = DEFAULT_TTL_S,
                 clock: Callable[[], float] = time.time, loader: Loader = load_context) -> None:
        self.directory = directory
        self.ttl_s = ttl_s
        self._clock = clock
        self._loader = loader

    def _path(self, pane: PaneRef) -> Path:
        digest = hashlib.sha256(f"{pane.machine}|{pane.harness.value}|{pane.session_id}".encode()).hexdigest()[:24]
        return self.directory / f"{digest}.json"

    def _cached(self, path: Path) -> tuple[bool, ContextRecord | None]:
        try:
            data = json.loads(path.read_text())
            if self._clock() - float(data["fetched_at"]) >= self.ttl_s:
                return False, None
            raw = data["record"]
            if raw is None:
                return True, None
            raw["pr_links"] = tuple(raw["pr_links"])
            return True, ContextRecord(**raw)
        except (OSError, ValueError, KeyError, TypeError):
            return False, None

    def get(self, pane: PaneRef) -> ContextRecord | None:
        if not pane.session_id:
            return None
        path = self._path(pane)
        hit, record = self._cached(path)
        if hit:
            return record
        record = self._loader(pane)
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = {"fetched_at": self._clock(), "record": asdict(record) if record else None}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(path)
        return record
