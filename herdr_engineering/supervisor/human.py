"""Human-first locking: a pane a person is using never receives keys from the supervisor.

Three signs of a human: the pane is focused, its screen changed between two reads a moment apart while the agent
was not working, or the composer holds unsent text. Any sign starts a quiet period, persisted in `human.json`,
during which the pane is not even read."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

from .classify import composer_has_text
from .models import PaneRef
from .scan import WORKING, ScreenSource

DEFAULT_QUIET_S = 120.0
DEFAULT_PROBE_S = 2.0


class HumanGuard:
    def __init__(self, path: Path, quiet_s: float = DEFAULT_QUIET_S, probe_s: float = DEFAULT_PROBE_S,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self._path = path
        self.quiet_s = quiet_s
        self.probe_s = probe_s
        self._clock = clock
        self._sleep = sleep

    def check(self, pane: PaneRef, screens: ScreenSource) -> str | None:
        """None when the pane is free; otherwise why it is not."""
        seen = self._load()
        now = self._clock()
        ago = now - seen.get(pane.key, float("-inf"))
        if ago < self.quiet_s:
            return (f"human was active {ago:.0f}s ago; backing off, re-check in "
                    f"{self.quiet_s - ago:.0f}s")
        reason = self._sign_of_human(pane, screens)
        if reason:
            seen[pane.key] = now
            self._save(seen)
        return reason

    def _sign_of_human(self, pane: PaneRef, screens: ScreenSource) -> str | None:
        if pane.focused:
            return "pane is focused: a person is looking at it"
        first = screens.read_screen(pane)
        self._sleep(self.probe_s)
        second = screens.read_screen(pane)
        if first != second and pane.status != WORKING:
            return "screen changed between two reads while the agent was not working"
        if composer_has_text(second):
            return "composer holds unsent text"
        return None

    def _load(self) -> dict[str, float]:
        try:
            raw = json.loads(self._path.read_text())
            return {str(k): float(v) for k, v in raw.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    def _save(self, seen: dict[str, float]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(seen))
        except OSError:
            pass
