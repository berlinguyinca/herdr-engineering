"""Append-only JSONL audit log: every finding and every action the supervisor takes."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .models import Finding

_EXCERPT_CHARS = 400


def state_dir() -> Path:
    """Supervisor state (audit log, context cache, stall tracker); outside the checkout, so never committed."""
    base = os.environ.get("HERDR_ENGINEERING_STATE") or str(Path.home() / ".local/share/herdr-engineering/state")
    return Path(base) / "supervisor"


def _redacted(node: Any) -> Any:
    """Every string in a record passes through `redact` (tokens and keys never reach the audit log)."""
    from .state import redact
    if isinstance(node, str):
        return redact(node)
    if isinstance(node, dict):
        return {k: _redacted(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_redacted(v) for v in node]
    return node


def excerpt_hash(excerpt: str) -> str:
    """Whitespace-insensitive digest of a prompt excerpt (the identity of one live prompt)."""
    return hashlib.sha256(" ".join(excerpt.split()).encode()).hexdigest()[:16]


class AuditLog:
    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self.path = path or state_dir() / "audit.jsonl"
        self._clock = clock

    def _append(self, row: dict[str, Any]) -> None:
        row = {"ts": self._clock(), **row}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    def record_finding(self, finding: Finding) -> None:
        self._append({
            "event": "finding", "pane": finding.pane.key, "kind": finding.kind.value,
            "excerpt_hash": excerpt_hash(finding.excerpt), "excerpt": finding.excerpt[:_EXCERPT_CHARS],
            "action": finding.action, "rule_id": finding.rule_id, "verdict": finding.verdict.value,
            "reason": finding.reason})

    def record_action(self, finding: Finding, *, keys: Sequence[str], result: str, detail: str = "") -> None:
        self._append({
            "event": "action", "pane": finding.pane.key, "kind": finding.kind.value,
            "excerpt_hash": excerpt_hash(finding.excerpt), "rule_id": finding.rule_id,
            "verdict": finding.verdict.value, "keys": list(keys), "result": result, "detail": detail})

    def record_event(self, event: str, **fields: Any) -> None:
        """A non-finding record (a v2 plan, a launch, a refusal): `event` names it, `fields` must be JSON values."""
        self._append({"event": event, **_redacted(fields)})

    def read(self, limit: int | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows[-limit:] if limit else rows
