"""Escalation notifications: a file row always, a herdr toast unless quiet, a phone channel only if configured.

An escalated finding is announced once per prompt (pane + excerpt hash, the attention center's dedupe key),
remembered in `notified.json` so a new `run --once` process does not announce it again. The attention center's
own policy (`notifications:` in the herdr-eng config: enabled, minimum_severity, quiet_hours) decides whether the
push sinks fire; the file row is written regardless so nothing is lost during quiet hours. Everything that is not
an escalation goes only into the digest. Notification text is redacted and never holds screen text.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from ..attention import AttentionCenter, NotificationPolicy
from .act import escalation_key, escalation_text
from .models import Finding
from .state import redact

NOTIFIED_FILE = "notified.json"
NOTIFICATIONS_FILE = "notifications.jsonl"
DEDUPE_TTL_S = 24 * 3600.0
HERDR_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Notification:
    key: str
    title: str
    body: str
    severity: str
    ts: float


class Notifier(Protocol):
    """A sink for notifications. Returns whether it delivered."""

    def notify(self, n: Notification) -> bool: ...


class Delivery(StrEnum):
    DELIVERED = "delivered"    # file row written and the push sinks were fired
    SUPPRESSED = "suppressed"  # file row only: quiet hours, severity floor or notifications disabled
    DEDUPED = "deduped"        # this prompt was announced already


class FileSink:
    """Appends one JSON row per notification to a file in the state directory."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def notify(self, n: Notification) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(n), sort_keys=True) + "\n")
        except OSError:
            return False
        return True


class HerdrSink:
    """A herdr toast through `herdr notification show`."""

    def __init__(self, herdr_bin: str = "herdr", timeout_s: float = HERDR_TIMEOUT_S) -> None:
        self._bin = herdr_bin
        self._timeout_s = timeout_s

    def notify(self, n: Notification) -> bool:
        argv = [self._bin, "notification", "show", n.title, "--body", n.body, "--sound", "request"]
        try:
            done = subprocess.run(argv, capture_output=True, timeout=self._timeout_s, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0


class PhoneSink:
    """Extension point for a phone push. OFF: herdr-eng has no configured push channel for the supervisor to
    reuse (the attention center only hands items to an in-process callback), and this package never talks to an
    external service on its own. A future channel implements `Notifier` and is added to `default_notifier`."""

    def configured(self) -> bool:
        return False

    def notify(self, n: Notification) -> bool:
        return False


class EscalationNotifier:
    def __init__(self, state: Path, always: Notifier, push: Sequence[Notifier], policy: NotificationPolicy,
                 clock: Callable[[], float] = time.time) -> None:
        self._notified = state / NOTIFIED_FILE
        self._always = always
        self._push = list(push)
        self._policy = policy
        self._clock = clock

    def _load(self) -> dict[str, float]:
        try:
            raw = json.loads(self._notified.read_text())
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in raw.items() if isinstance(v, (int, float))} if isinstance(raw, dict) else {}

    def _remember(self, key: str, now: float) -> None:
        entries = {k: v for k, v in self._load().items() if now - v < DEDUPE_TTL_S}
        entries[key] = now
        self._notified.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._notified.with_name(self._notified.name + ".tmp")
        tmp.write_text(json.dumps(entries))
        os.replace(tmp, self._notified)

    def escalation(self, finding: Finding) -> Delivery:
        key, now = escalation_key(finding), self._clock()
        seen = self._load().get(key)
        if seen is not None and now - seen < DEDUPE_TTL_S:
            return Delivery.DEDUPED
        severity, title, summary = escalation_text(finding)
        note = Notification(key, redact(title), redact(summary), severity, now)
        self._always.notify(note)
        self._remember(key, now)
        fired: list[bool] = []
        AttentionCenter(self._policy, notifier=lambda item: fired.append(True)).raise_item(
            kind="supervisor_prompt", severity=severity, title=note.title, summary=note.body, dedupe_key=key)
        if not fired:
            return Delivery.SUPPRESSED
        for sink in self._push:
            sink.notify(note)
        return Delivery.DELIVERED


def policy_from_config() -> NotificationPolicy:
    """The attention center's settings from the herdr-eng config (`notifications:`); defaults when unreadable."""
    try:
        from ..config import load_config
        raw = load_config().get("notifications") or {}
        quiet = raw.get("quiet_hours")
        return NotificationPolicy(
            minimum_severity=str(raw.get("minimum_severity", "notice")),
            dedupe_window_seconds=int(raw.get("dedupe_window_seconds", 300)),
            quiet_hours=quiet if isinstance(quiet, dict) else None, enabled=bool(raw.get("enabled", True)))
    except Exception:  # noqa: BLE001 - a broken config must not stop the supervisor; fall back to the defaults
        return NotificationPolicy()


def default_notifier(state: Path) -> EscalationNotifier:
    return EscalationNotifier(state, FileSink(state / NOTIFICATIONS_FILE), [HerdrSink(), PhoneSink()],
                              policy_from_config())
