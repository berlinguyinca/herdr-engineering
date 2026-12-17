"""Blast-radius caps and the circuit breaker, kept in `limits.json` so they survive restarts.

Every approval that sent keys is recorded (pane, excerpt hash, time). A send is refused when the pane or the whole
fleet is over its hourly cap, or when the same prompt was approved `breaker_threshold` times within the breaker
window: that pane's breaker opens and stays open until `supervisor breaker reset <pane>`."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .audit import excerpt_hash
from .models import Finding
from .policy import Limits

HOUR_S = 3600.0
ALL_PANES = "*"  # a breaker that blocks every machine (the state file itself is unreadable)
CORRUPT_REASON = "limits.json is unreadable, so caps and breakers cannot be trusted; failing closed (fix or remove it)"


@dataclass(frozen=True)
class Refusal:
    reason: str
    breaker: bool = False


@dataclass(frozen=True)
class OpenBreaker:
    pane: str
    since: float
    reason: str


class LimitGuard:
    def __init__(self, path: Path, limits: Limits, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self.limits = limits
        self._clock = clock

    def check(self, finding: Finding) -> Refusal | None:
        state = self._load()
        pane = finding.pane.key
        now = self._clock()
        if state.get("corrupt"):
            return Refusal(CORRUPT_REASON, True)
        if pane in state["breakers"]:
            return Refusal(f"circuit breaker is open for {pane}: {state['breakers'][pane]['reason']}", True)
        recent = [a for a in state["approvals"] if now - a["ts"] < HOUR_S]
        if sum(a["pane"] == pane for a in recent) >= self.limits.per_pane_per_hour:
            return Refusal(f"per-pane cap reached: {self.limits.per_pane_per_hour} approvals/hour for {pane}")
        if len(recent) >= self.limits.global_per_hour:
            return Refusal(f"global cap reached: {self.limits.global_per_hour} approvals/hour")
        digest = excerpt_hash(finding.excerpt)
        same = sum(a["pane"] == pane and a["hash"] == digest and now - a["ts"] < self.limits.breaker_window_s
                   for a in state["approvals"])
        if same >= self.limits.breaker_threshold:
            reason = (f"the same prompt was approved {same} times within "
                      f"{self.limits.breaker_window_s:.0f}s; a loop or an attacker is feeding it")
            state["breakers"][pane] = {"since": now, "reason": reason}
            self._save(state)
            return Refusal(f"circuit breaker opened for {pane}: {reason}", True)
        return None

    def check_action(self, pane: str, *, cooldown_s: float = 0.0, token: str = "") -> Refusal | None:
        """The same blast-radius checks for a non-finding action (a dispatch launch, a restart) on `pane`: an unreadable
        state file, an open breaker, the per-pane and global hourly caps, and an optional per-pane cooldown that
        counts only earlier actions with the same `token`."""
        state = self._load()
        now = self._clock()
        if state.get("corrupt"):
            return Refusal(CORRUPT_REASON, True)
        if pane in state["breakers"]:
            return Refusal(f"circuit breaker is open for {pane}: {state['breakers'][pane]['reason']}", True)
        recent = [a for a in state["approvals"] if now - a["ts"] < HOUR_S]
        if sum(a["pane"] == pane for a in recent) >= self.limits.per_pane_per_hour:
            return Refusal(f"per-pane cap reached: {self.limits.per_pane_per_hour} actions/hour for {pane}")
        if len(recent) >= self.limits.global_per_hour:
            return Refusal(f"global cap reached: {self.limits.global_per_hour} actions/hour")
        if cooldown_s > 0 and any(a["pane"] == pane and a["hash"] == token and now - a["ts"] < cooldown_s
                                  for a in state["approvals"]):
            return Refusal(f"cooldown: {pane} had a {token} action less than {cooldown_s:.0f}s ago")
        return None

    def record_action(self, pane: str, token: str) -> None:
        state = self._load()
        if state.get("corrupt"):
            return  # never overwrite an unreadable file: the next check fails closed until a human fixes it
        now = self._clock()
        keep = max(HOUR_S, self.limits.breaker_window_s)
        state["approvals"] = [a for a in state["approvals"] if now - a["ts"] < keep]
        state["approvals"].append({"pane": pane, "hash": token, "ts": now})
        self._save(state)

    def record(self, finding: Finding) -> None:
        state = self._load()
        if state.get("corrupt"):
            return
        now = self._clock()
        keep = max(HOUR_S, self.limits.breaker_window_s)
        state["approvals"] = [a for a in state["approvals"] if now - a["ts"] < keep]
        state["approvals"].append({"pane": finding.pane.key, "hash": excerpt_hash(finding.excerpt), "ts": now})
        self._save(state)

    def open_breakers(self) -> list[OpenBreaker]:
        if self._load().get("corrupt"):
            return [OpenBreaker(ALL_PANES, 0.0, CORRUPT_REASON)]
        return [OpenBreaker(p, float(b["since"]), str(b["reason"])) for p, b in self._load()["breakers"].items()]

    def reset(self, pane: str) -> bool:
        state = self._load()
        if state.get("corrupt") or pane not in state["breakers"]:
            return False
        del state["breakers"][pane]
        state["approvals"] = [a for a in state["approvals"] if a["pane"] != pane]
        self._save(state)
        return True

    def _load(self) -> dict[str, Any]:
        empty: dict[str, Any] = {"approvals": [], "breakers": {}}
        try:
            raw = json.loads(self._path.read_text())
            approvals = [a for a in raw["approvals"]
                         if isinstance(a, dict) and {"pane", "hash", "ts"} <= set(a)]
            breakers = {str(p): b for p, b in raw["breakers"].items()
                        if isinstance(b, dict) and {"since", "reason"} <= set(b)}
            return {"approvals": approvals, "breakers": breakers}
        except FileNotFoundError:
            return empty
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {**empty, "corrupt": True}  # fail closed: an unreadable file must not drop the open breakers

    def _save(self, state: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            with tmp.open("w") as handle:
                handle.write(json.dumps(state))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
        finally:
            tmp.unlink(missing_ok=True)
