"""A real in-memory implementation of the dispatch LaunchSink / restart RestartSink seams: it records every call and
hands out pane ids, the way MemoryFleet records keys."""

from __future__ import annotations

from collections.abc import Sequence


class MemoryWorktreeSink:
    """A real in-memory WorktreeSink: records created worktrees; `unrelated` paths already exist with other content."""

    def __init__(self, timeline: list[str] | None = None) -> None:
        self.created: dict[str, tuple[str, str]] = {}  # path -> (repo, branch)
        self.unrelated: set[str] = set()
        self.fail = False
        self.fail_ensure = False
        self.ensured: list[str] = []
        self.timeline = timeline if timeline is not None else []

    def ensure_dir(self, path: str) -> None:
        if self.fail_ensure:
            raise OSError(f"cannot create {path}")
        self.ensured.append(path)

    def create(self, repo: str, path: str, branch: str) -> None:
        if self.fail:
            raise OSError("worktree add failed")
        if path in self.unrelated or (path in self.created and self.created[path] != (repo, branch)):
            raise OSError(f"{path} already exists with unrelated content")
        self.created[path] = (repo, branch)
        self.timeline.append(f"worktree:{path}")


class MemoryLaunchSink:
    def __init__(self, timeline: list[str] | None = None) -> None:
        self.timeline = timeline if timeline is not None else []
        self.calls: list[tuple[str, ...]] = []
        self._next = 0
        self.fail_on: str | None = None

    def _do(self, name: str, *args: str) -> None:
        if self.fail_on == name:
            raise OSError(f"{name} failed")
        self.calls.append((name, *args))
        if name == "create_tab":
            self.timeline.append(f"tab:{args[1]}")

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
