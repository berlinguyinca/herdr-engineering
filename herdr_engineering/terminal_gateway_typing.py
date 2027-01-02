"""Devices that ask the terminal gateway whether they may type. Kept in memory only, under the tailnet name of the identity that
asked, never one the client sent. A request gives nothing by itself: a device that may type answers it."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any

from .fabric_access import Identity

REQUEST_SECONDS = 600
MAX_REQUESTS = 16


class TooManyRequests(Exception):
    pass


def node_name(name: str) -> str:
    """As in ``control_nodes``."""
    return name.lower().rstrip(".")


class TypingRequests:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._waiting: dict[
            str, tuple[Identity, float]
        ] = {}  # node: who asked, and when the request ends
        self._declined: dict[str, float] = {}  # node: when that is forgotten

    def _expire(self) -> float:
        now = self._clock()
        self._waiting = {node: found for node, found in self._waiting.items() if found[1] > now}
        self._declined = {node: until for node, until in self._declined.items() if until > now}
        return now

    def _left(self, until: float, now: float) -> int:
        return math.ceil(until - now - 1e-6)  # the clock is a float: 600 seconds are not 601

    def ask(self, ident: Identity) -> int:
        """The seconds the request still waits. Asking again neither counts twice nor makes it wait longer."""
        now = self._expire()
        node = node_name(ident.node or "")
        if not node:
            raise ValueError("a device without a name cannot ask")
        if node not in self._waiting and len(self._waiting) >= MAX_REQUESTS:
            raise TooManyRequests
        until = self._waiting[node][1] if node in self._waiting else now + REQUEST_SECONDS
        self._waiting[node] = ident, until
        self._declined.pop(node, None)
        return self._left(until, now)

    def state(self, node: str) -> str:
        self._expire()
        return (
            "waiting" if node in self._waiting else "declined" if node in self._declined else "none"
        )

    def waiting(self) -> list[dict[str, Any]]:
        now = self._expire()
        return [
            {"node": node, "user": ident.user, "seconds_left": self._left(until, now)}
            for node, (ident, until) in self._waiting.items()
        ]

    def get(self, node: str) -> Identity | None:
        self._expire()
        found = self._waiting.get(node)
        return found[0] if found else None

    def take(self, node: str) -> Identity | None:
        ident = self.get(node)
        self._waiting.pop(node, None)
        return ident

    def decline(self, node: str) -> None:
        if self.take(node) is not None:
            self._declined[node] = self._clock() + REQUEST_SECONDS
