"""Enumerate agents across local + saved machines, read idle panes' screens, classify, apply policy."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..handoff_controller.herdr_cli import HerdrCli
from ..herdr_adapter import NativeHerdrAdapter
from .classify import classify
from .models import LOCAL_MACHINE, ContextRecord, Finding, Harness, PaneRef, PromptKind, recommend
from .policy import Policy

WORKING = "working"
_QUIET = (PromptKind.DONE_IDLE, PromptKind.NONE, PromptKind.UNSENT_INPUT)


class PaneLister(Protocol):
    def machines(self) -> list[str]: ...
    def list_panes(self, machine: str) -> list[PaneRef]: ...


class ScreenSource(Protocol):
    def read_screen(self, pane: PaneRef) -> str: ...


class KeySink(Protocol):
    def send_keys(self, pane: PaneRef, keys: Sequence[str]) -> bool: ...


class HerdrFleet:
    """The real seam implementation: the herdr CLI, locally and through `--machine <label>`."""

    def __init__(self, adapter: NativeHerdrAdapter | None = None, cli: HerdrCli | None = None) -> None:
        self._adapter = adapter or NativeHerdrAdapter()
        self._cli = cli or HerdrCli()

    def machines(self) -> list[str]:
        return [LOCAL_MACHINE] + [m.label for m in self._adapter.list_machines() if m.enabled]

    def list_panes(self, machine: str) -> list[PaneRef]:
        remote = None if machine == LOCAL_MACHINE else machine
        panes = []
        for a in self._adapter.list_agents(machine=remote):
            value = (a.agent_session or {}).get("value")
            panes.append(PaneRef(machine, a.pane_id or "", a.agent, Harness.from_agent(a.agent), a.cwd,
                                 a.terminal_title, a.status, value if isinstance(value, str) else None,
                                 a.state_change_seq, a.focused is True, a.foreground_cwd))
        return [p for p in panes if p.pane_id]

    def read_screen(self, pane: PaneRef) -> str:
        if pane.machine == LOCAL_MACHINE:
            return self._cli.read_visible(pane.pane_id)
        return self._adapter.machine_targeted(
            pane.machine, ["agent", "read", pane.pane_id, "--source", "visible"], timeout=30)

    def send_keys(self, pane: PaneRef, keys: Sequence[str]) -> bool:
        if pane.machine == LOCAL_MACHINE:
            return self._cli.send_keys(pane.pane_id, keys)
        try:
            self._adapter.machine_targeted(pane.machine, ["agent", "send-keys", pane.pane_id, *keys], timeout=30)
        except Exception:
            return False
        return True


class StallTracker:
    """Minutes a pane's `state_change_seq` has stayed the same, persisted between scans."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock
        try:
            raw = json.loads(path.read_text())
            self._seen: dict[str, dict[str, float]] = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            self._seen = {}

    def minutes_unchanged(self, pane: PaneRef) -> float:
        now = self._clock()
        seq = float(pane.state_change_seq if pane.state_change_seq is not None else -1)
        entry = self._seen.get(pane.key)
        if entry is None or entry.get("seq") != seq:
            self._seen[pane.key] = {"seq": seq, "since": now}
            self._save()
            return 0.0
        return (now - entry["since"]) / 60

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._seen))
        except OSError:
            pass


@dataclass(frozen=True)
class ScannedPane:
    pane: PaneRef
    screen: str
    stalled_minutes: float = 0.0


@dataclass
class ScanResult:
    panes: list[ScannedPane] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    working_skipped: int = 0
    listed: list[str] = field(default_factory=list)  # machines whose pane list was read


def scan_panes(lister: PaneLister, screens: ScreenSource, machines: Sequence[str],
               stall: StallTracker, stall_minutes: float) -> ScanResult:
    result = ScanResult()
    for machine in machines:
        try:
            panes = lister.list_panes(machine)
        except Exception as exc:  # one unreachable machine must not hide the rest of the fleet
            result.errors[machine] = str(exc)[:200]
            continue
        result.listed.append(machine)
        for pane in panes:
            idle_for = stall.minutes_unchanged(pane)
            if pane.status == WORKING and idle_for < stall_minutes:
                result.working_skipped += 1
                continue
            try:
                screen = screens.read_screen(pane)
            except Exception as exc:
                result.errors[pane.key] = str(exc)[:200]
                continue
            result.panes.append(ScannedPane(pane, screen, idle_for if pane.status == WORKING else 0.0))
    return result


def _branch_and_age(pane: PaneRef, context: ContextRecord | None, branch_for: Callable[[PaneRef], str | None] | None,
                    now: float) -> tuple[str | None, float | None]:
    """The branch to gate on and its age. A live reader wins over the (up to 15 minutes old) cached context branch."""
    if branch_for is not None:
        live = branch_for(pane)
        return (live, 0.0) if live else (None, None)
    if context is None or context.branch is None or context.branch_read_at is None:
        return None, None
    return context.branch, now - context.branch_read_at


def evaluate(scanned: Sequence[ScannedPane], policy: Policy,
             context_for: Callable[[PaneRef], ContextRecord | None] | None = None, *,
             branch_for: Callable[[PaneRef], str | None] | None = None,
             clock: Callable[[], float] = time.time) -> list[Finding]:
    findings = []
    for item in scanned:
        c = classify(item.screen, item.pane.harness)
        kind = c.kind
        if item.stalled_minutes and kind in (PromptKind.DONE_IDLE, PromptKind.NONE):
            kind, c = PromptKind.WORKING_STALLED, c._replace(excerpt=f"working but silent {item.stalled_minutes:.0f} min")
        context = context_for(item.pane) if context_for and kind not in _QUIET else None
        branch, age = _branch_and_age(item.pane, context, branch_for, clock()) if kind not in _QUIET else (None, None)
        decision = policy.decide(item.pane, kind, c.action, branch, age)
        findings.append(Finding(item.pane, kind, c.excerpt, c.proposed_keys, decision.verdict,
                                decision.rule_id, decision.reason, c.action, context,
                                recommend(kind, item.pane.harness), policy.remediation_for(kind),
                                decision.gated_branch, decision.peer_approvable))
    return findings
