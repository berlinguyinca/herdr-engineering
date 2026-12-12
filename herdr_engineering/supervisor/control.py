"""Kill switch and dead-man heartbeat: files in the state directory that decide whether keys may be sent.

`pause.json` survives restarts. `heartbeat.json` is rewritten by the `run` loop at the start of every cycle;
a send is refused when the heartbeat is missing, older than the allowed age, or its pid is gone."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_CYCLE_S = 60.0
HEARTBEAT_CYCLES = 3  # a loop that misses this many cycles is treated as stalled


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


@dataclass(frozen=True)
class PauseInfo:
    since: float
    reason: str


@dataclass(frozen=True)
class Heartbeat:
    pid: int
    ts: float
    cycle: int
    interval_s: float
    apply: bool = True  # False: the loop that beat is a dry run, so it proves nothing about an applying supervisor


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, path)


class Control:
    def __init__(self, state: Path, clock: Callable[[], float] = time.time) -> None:
        self._pause = state / "pause.json"
        self._beat = state / "heartbeat.json"
        self._clock = clock

    def now(self) -> float:
        return self._clock()

    def pause(self, reason: str | None) -> None:
        _write_json(self._pause, {"since": self._clock(), "reason": reason or "no reason given"})

    def resume(self) -> None:
        self._pause.unlink(missing_ok=True)

    def pause_info(self) -> PauseInfo | None:
        if not self._pause.exists():
            return None
        try:
            raw = json.loads(self._pause.read_text())
            return PauseInfo(float(raw["since"]), str(raw["reason"]))
        except (OSError, ValueError, KeyError, TypeError):
            return PauseInfo(0.0, "pause file unreadable; treating the supervisor as paused")

    def beat(self, *, pid: int, cycle: int, interval_s: float, apply: bool = True) -> None:
        _write_json(self._beat, {"pid": pid, "ts": self._clock(), "cycle": cycle, "interval_s": interval_s,
                                 "apply": apply})

    def heartbeat(self) -> Heartbeat | None:
        try:
            raw = json.loads(self._beat.read_text())
            return Heartbeat(int(raw["pid"]), float(raw["ts"]), int(raw["cycle"]), float(raw["interval_s"]),
                             raw.get("apply", False) is not False)
        except (OSError, ValueError, KeyError, TypeError):
            return None


class SendGate:
    """Asked right before a key is sent: `refusal()` is None only for an unpaused, live, fresh supervisor."""

    def __init__(self, control: Control, max_age_s: float) -> None:
        self._control = control
        self.max_age_s = max_age_s

    def paused(self) -> str | None:
        info = self._control.pause_info()
        return None if info is None else f"supervisor is paused: {info.reason}"

    def refusal(self) -> str | None:
        paused = self.paused()
        if paused:
            return paused
        beat = self._control.heartbeat()
        if beat is None:
            return "no heartbeat from a running supervisor loop; failing closed"
        if not beat.apply:
            return "the last heartbeat is from a dry run (no --apply); failing closed"
        age = self._control.now() - beat.ts
        if age > self.max_age_s:
            return f"heartbeat is stale ({age:.0f}s old, limit {self.max_age_s:.0f}s); failing closed"
        if not pid_alive(beat.pid):
            return f"supervisor loop pid {beat.pid} is not alive; failing closed"
        return None
