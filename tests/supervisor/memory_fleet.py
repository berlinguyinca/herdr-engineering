"""Real in-memory implementations of the supervisor's ScreenSource / PaneLister / KeySink seams."""

from __future__ import annotations

from collections.abc import Sequence

from herdr_engineering.supervisor.models import LOCAL_MACHINE, Harness, PaneRef


def make_pane(pane_id="w1:p1", machine=LOCAL_MACHINE, agent="claude", status="idle", cwd="/work/proj",
              seq=1, session="s-1") -> PaneRef:
    return PaneRef(machine, pane_id, agent, Harness.from_agent(agent), cwd, "title", status,
                   session_id=session, state_change_seq=seq)


class MemoryFleet:
    """Panes and a queue of screens per pane; reading pops until one screen is left. Sending keys
    advances the pane to its `after_keys` screen when one is registered."""

    def __init__(self) -> None:
        self.panes: dict[str, list[PaneRef]] = {}
        self.screens: dict[str, list[str]] = {}
        self.after_keys: dict[str, str] = {}
        self.sent: list[tuple[str, tuple[str, ...]]] = []
        self.reads: list[str] = []
        self.broken: set[str] = set()
        self.send_ok = True

    def add(self, pane: PaneRef, *screens: str, after_keys: str | None = None) -> PaneRef:
        self.panes.setdefault(pane.machine, []).append(pane)
        self.screens[pane.key] = list(screens)
        if after_keys is not None:
            self.after_keys[pane.key] = after_keys
        return pane

    def machines(self) -> list[str]:
        return [m for m in self.panes if m != LOCAL_MACHINE] if LOCAL_MACHINE in self.panes else list(self.panes)

    def list_panes(self, machine: str) -> list[PaneRef]:
        if machine in self.broken:
            raise OSError(f"{machine} unreachable")
        return list(self.panes.get(machine, []))

    def read_screen(self, pane: PaneRef) -> str:
        self.reads.append(pane.key)
        queue = self.screens[pane.key]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def send_keys(self, pane: PaneRef, keys: Sequence[str]) -> bool:
        self.sent.append((pane.key, tuple(keys)))
        if self.send_ok and pane.key in self.after_keys:
            self.screens[pane.key] = [self.after_keys[pane.key]]
        return self.send_ok
