"""Capacity-aware placement: where should a new pi/qwen4 executor go? Read-only throughout.

One read-only shell script is run locally with ``sh`` and on remote machines over ``ssh -o BatchMode``
(``herdr --machine`` only forwards herdr subcommands, not shell). Its marker-delimited output is parsed
by ``parse_probe``. Anything a probe cannot report is ``None`` / UNKNOWN, and an unknown machine is
never ranked first. Build occupancy comes from ``herdr-eng build-coordinate --status`` (build_coord),
not a re-implementation.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .models import LOCAL_MACHINE, Harness

DEFAULT_MAX_PANES = 12
PROBE_TIMEOUT_S = 40
QUARANTINE_FILE = "quarantined.txt"

PROBE_SCRIPT = r'''PATH="$HOME/.local/bin:$PATH"
echo "##uname"; uname -s
echo "##df"; df -Pk "$HOME"
echo "##mem"
if [ "$(uname -s)" = Darwin ]; then memory_pressure -Q 2>/dev/null; else free -b 2>/dev/null; fi
echo "##builds"
d="${HERDR_ENGINEERING_STATE:-$HOME/.local/share/herdr-engineering/state}/build-gates"
[ -d "$d" ] && herdr-eng build-coordinate --status --json 2>/dev/null
echo "##end"
'''


class MemoryPressure(StrEnum):
    NORMAL = "normal"
    WARN = "warn"
    CRITICAL = "critical"
    UNKNOWN = "unknown"

    @classmethod
    def from_free_pct(cls, pct: float | None) -> MemoryPressure:
        if pct is None:
            return cls.UNKNOWN
        if pct < 10:
            return cls.CRITICAL
        return cls.WARN if pct < 25 else cls.NORMAL


@dataclass(frozen=True)
class Probe:
    free_disk_gb: float | None
    memory_free_pct: float | None
    builds_running: int | None
    build_slots: int | None


@dataclass(frozen=True)
class MachineCapacity:
    machine: str
    reachable: bool | None
    free_disk_gb: float | None
    memory: MemoryPressure
    panes_by_harness: dict[Harness, int] | None
    builds_running: int | None
    build_slots: int | None
    quarantined: bool


@dataclass(frozen=True)
class Requirement:
    min_free_gb: float
    max_panes: int = DEFAULT_MAX_PANES


@dataclass(frozen=True)
class Ranked:
    machine: str
    eligible: bool
    reason: str


@dataclass(frozen=True)
class Placement:
    best: str | None
    reason: str
    ranked: tuple[Ranked, ...]


def _sections(text: str) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("##"):
            current = out.setdefault(line[2:].strip(), [])
        elif current is not None:
            current.append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def _disk_gb(text: str) -> float | None:
    for line in reversed(text.strip().splitlines()):
        fields = line.split()
        if len(fields) >= 4 and fields[3].isdigit():
            return int(fields[3]) / 1024 / 1024
    return None


def _memory_free_pct(text: str) -> float | None:
    mac = re.search(r"free percentage:\s*(\d+(?:\.\d+)?)%", text)
    if mac:
        return float(mac.group(1))
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] == ["Mem:"] and len(fields) >= 7 and fields[1].isdigit() and fields[6].isdigit() and int(fields[1]):
            return int(fields[6]) / int(fields[1]) * 100
    return None


def _builds(text: str) -> tuple[int | None, int | None]:
    try:
        data = json.loads(text)
        occupancy = data["occupancy"]
        held = sum(1 for slot in occupancy if slot.get("held") is True)
        slots = data.get("slots")
        return held, slots if isinstance(slots, int) else len(occupancy)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, None


def parse_probe(text: str) -> Probe:
    sec = _sections(text)
    running, slots = _builds(sec.get("builds", ""))
    return Probe(_disk_gb(sec.get("df", "")), _memory_free_pct(sec.get("mem", "")), running, slots)


class ShellProbeRunner:
    """Runs PROBE_SCRIPT locally, or over read-only ssh for a saved machine. Raises OSError on failure."""

    def __init__(self, targets: dict[str, str], ssh_bin: str = "ssh", timeout: int = PROBE_TIMEOUT_S) -> None:
        self._targets = targets
        self._ssh = ssh_bin
        self._timeout = timeout

    def run(self, machine: str) -> str:
        if machine == LOCAL_MACHINE:
            cmd = ["sh", "-c", PROBE_SCRIPT]
        else:
            cmd = [self._ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--",
                   self._targets.get(machine, machine), "sh", "-s"]
        try:
            done = subprocess.run(cmd, input=None if machine == LOCAL_MACHINE else PROBE_SCRIPT,
                                  capture_output=True, text=True, timeout=self._timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"probe of {machine} timed out") from exc
        if done.returncode != 0 or "##end" not in done.stdout:
            raise OSError(f"probe of {machine} failed: {done.stderr.strip()[:200]}")
        return done.stdout


def read_quarantined(state: Path) -> frozenset[str]:
    """Machines an operator parked: one label per line in <state>/quarantined.txt, '#' comments."""
    try:
        lines = (state / QUARANTINE_FILE).read_text().splitlines()
    except OSError:
        return frozenset()
    return frozenset(s for s in (ln.split("#", 1)[0].strip() for ln in lines) if s)


def _panes(fleet: Any, machine: str) -> dict[Harness, int] | None:
    try:
        panes = fleet.list_panes(machine)
    except Exception:  # noqa: BLE001 - any seam failure means "pane count unknown", never a crash
        return None
    counts: dict[Harness, int] = {}
    for p in panes:
        counts[p.harness] = counts.get(p.harness, 0) + 1
    return counts


def collect(fleet: Any, runner: Any, machines: Iterable[str], quarantined: frozenset[str]) -> list[MachineCapacity]:
    out = []
    for machine in machines:
        panes = _panes(fleet, machine)
        try:
            probe, reachable = parse_probe(runner.run(machine)), True
        except OSError:
            probe, reachable = Probe(None, None, None, None), False
        out.append(MachineCapacity(machine, reachable, probe.free_disk_gb,
                                   MemoryPressure.from_free_pct(probe.memory_free_pct), panes,
                                   probe.builds_running, probe.build_slots, machine in quarantined))
    return out


def _verdict(c: MachineCapacity, req: Requirement) -> str | None:
    """None when eligible, otherwise why not."""
    if c.quarantined:
        return "quarantined"
    if c.reachable is False:
        return "unreachable"
    if c.reachable is None or c.free_disk_gb is None or c.panes_by_harness is None:
        return "unknown: probe incomplete (disk, pane count or reachability)"
    if c.free_disk_gb < req.min_free_gb:
        return f"disk {c.free_disk_gb:.0f} GB free < {req.min_free_gb:.0f} GB headroom"
    panes = sum(c.panes_by_harness.values())
    if panes >= req.max_panes:
        return f"at pane cap ({panes}/{req.max_panes})"
    if c.memory is MemoryPressure.CRITICAL:
        return "memory pressure critical"
    if c.builds_running is not None and c.build_slots and c.builds_running >= c.build_slots:
        return f"all build slots busy ({c.builds_running}/{c.build_slots})"
    return None


def _sort_key(c: MachineCapacity) -> tuple[int, int, int, float]:
    unknowns = int(c.builds_running is None) + int(c.memory is MemoryPressure.UNKNOWN)
    panes = sum((c.panes_by_harness or {}).values())
    return (unknowns, c.builds_running or 0, panes, -(c.free_disk_gb or 0.0))


def choose_machine(candidates: Iterable[MachineCapacity], requirement: Requirement) -> Placement:
    """Pure ranking. Eligible machines first (fewest unknowns, idle builds, fewest panes, most disk),
    then the rest with the reason each was ruled out. Unknown machines are never eligible."""
    cands = list(candidates)
    why = {c.machine: _verdict(c, requirement) for c in cands}
    eligible = sorted((c for c in cands if why[c.machine] is None), key=_sort_key)
    rest = [c for c in cands if why[c.machine] is not None]
    ranked = tuple([Ranked(c.machine, True, _describe(c)) for c in eligible]
                   + [Ranked(c.machine, False, why[c.machine] or "") for c in rest])
    if not eligible:
        return Placement(None, "no machine qualifies: " + ("; ".join(f"{r.machine} {r.reason}" for r in ranked)
                                                           or "no candidates"), ranked)
    best = eligible[0]
    return Placement(best.machine, f"{best.machine}: {_describe(best)}", ranked)


def _describe(c: MachineCapacity) -> str:
    builds = "builds unknown" if c.builds_running is None else f"{c.builds_running} build(s) running"
    return (f"{c.free_disk_gb:.0f} GB free, {sum((c.panes_by_harness or {}).values())} panes, "
            f"memory {c.memory.value}, {builds}")


def capacity_dict(c: MachineCapacity, ranked: Ranked | None) -> dict[str, Any]:
    return {"machine": c.machine, "reachable": c.reachable,
            "free_disk_gb": None if c.free_disk_gb is None else round(c.free_disk_gb, 1),
            "memory_pressure": c.memory.value,
            "panes_by_harness": None if c.panes_by_harness is None else {h.value: n for h, n in c.panes_by_harness.items()},
            "builds_running": c.builds_running, "build_slots": c.build_slots, "quarantined": c.quarantined,
            "eligible": bool(ranked and ranked.eligible), "reason": ranked.reason if ranked else ""}
