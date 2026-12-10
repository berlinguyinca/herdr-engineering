"""A real in-memory implementation of the dispatch LaunchSink / restart RestartSink seams: it records every call and
hands out pane ids, the way MemoryFleet records keys."""

from __future__ import annotations

from collections.abc import Sequence


class MemoryLaunchSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self._next = 0
        self.fail_on: str | None = None

    def _do(self, name: str, *args: str) -> None:
        if self.fail_on == name:
            raise OSError(f"{name} failed")
        self.calls.append((name, *args))

    def create_tab(self, machine: str, cwd: str, label: str) -> str:
        self._do("create_tab", machine, cwd, label)
        self._next += 1
        return f"w9:p{self._next}"

    def start_agent(self, machine: str, pane: str, name: str, kind: str, args: Sequence[str]) -> None:
        self._do("start_agent", machine, pane, name, kind, *args)

    def send_prompt(self, machine: str, pane: str, text: str) -> None:
        self._do("send_prompt", machine, pane, text)

    # restart seam
    def send_resume(self, machine: str, pane: str, text: str) -> None:
        self._do("send_resume", machine, pane, text)

    def handoff(self, machine: str, pane: str, mode: str, target_harness: str) -> None:
        self._do("handoff", machine, pane, mode, target_harness)
