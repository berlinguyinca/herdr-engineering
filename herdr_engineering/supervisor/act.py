"""Apply a finding: send keys only for an APPROVE finding under --apply, after re-checking the screen."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from ..attention import AttentionCenter
from .audit import AuditLog, excerpt_hash
from .classify import classify
from .models import Finding, Verdict
from .scan import KeySink, ScreenSource

SAFE_KEYS = frozenset({"enter", "y", "1"})


class ActResult(StrEnum):
    DRY_RUN = "dry_run"
    NO_KEYS = "no_keys"
    KEYS_NOT_ALLOWED = "keys_not_allowed"
    ABORTED_SCREEN_CHANGED = "aborted_screen_changed"
    SEND_FAILED = "send_failed"
    SENT_VERIFIED = "sent_verified"
    SENT_UNVERIFIED = "sent_unverified"
    ESCALATED = "escalated"
    IGNORED = "ignored"


@dataclass(frozen=True)
class ActOutcome:
    result: ActResult
    detail: str = ""
    keys: tuple[str, ...] = ()


def _escalate(finding: Finding, attention: AttentionCenter | None) -> None:
    if attention is None:
        return
    digest = excerpt_hash(finding.excerpt)
    ctx = finding.context
    attention.raise_item(
        kind="supervisor_prompt", severity="warning" if finding.kind.value != "error_stall" else "error",
        title=f"{finding.pane.key} ({finding.pane.agent}) needs a human: {finding.kind.value}",
        summary=f"{finding.reason}. Action: {(finding.action or 'n/a')[:200]}",
        dedupe_key=f"supervisor:{finding.pane.key}:{digest}",
        evidence={"rule_id": finding.rule_id, "excerpt_hash": digest,
                  "objective": ctx.objective if ctx else None})


def act(finding: Finding, *, apply: bool, screens: ScreenSource, sink: KeySink, audit: AuditLog,
        attention: AttentionCenter | None = None, settle_s: float = 1.0, attempts: int = 3) -> ActOutcome:
    outcome = _decide(finding, apply, screens, sink, attention, settle_s, attempts)
    if outcome.result is not ActResult.IGNORED:
        audit.record_action(finding, keys=outcome.keys, result=outcome.result.value, detail=outcome.detail)
    return outcome


def _decide(finding: Finding, apply: bool, screens: ScreenSource, sink: KeySink,
            attention: AttentionCenter | None, settle_s: float, attempts: int) -> ActOutcome:
    if finding.verdict is Verdict.IGNORE:
        return ActOutcome(ActResult.IGNORED)
    if finding.verdict is Verdict.ESCALATE:
        _escalate(finding, attention)
        return ActOutcome(ActResult.ESCALATED, finding.reason)
    if not apply:
        return ActOutcome(ActResult.DRY_RUN, "would send; pass --apply", finding.proposed_keys)
    keys = finding.proposed_keys
    if not keys:
        return ActOutcome(ActResult.NO_KEYS, "classifier proposed no keys")
    if not set(keys) <= SAFE_KEYS:
        return ActOutcome(ActResult.KEYS_NOT_ALLOWED, f"keys outside allowlist: {sorted(set(keys) - SAFE_KEYS)}")
    fresh = classify(screens.read_screen(finding.pane), finding.pane.harness)
    if fresh.kind is not finding.kind or excerpt_hash(fresh.excerpt) != excerpt_hash(finding.excerpt):
        return ActOutcome(ActResult.ABORTED_SCREEN_CHANGED, "prompt differs from the one that was approved")
    if not sink.send_keys(finding.pane, keys):
        return ActOutcome(ActResult.SEND_FAILED, "herdr refused or failed to send keys", keys)
    return _verify(finding, screens, keys, settle_s, attempts)


def _verify(finding: Finding, screens: ScreenSource, keys: Sequence[str], settle_s: float,
            attempts: int) -> ActOutcome:
    original = excerpt_hash(finding.excerpt)
    for _ in range(attempts):
        time.sleep(settle_s)
        now = classify(screens.read_screen(finding.pane), finding.pane.harness)
        if now.kind is not finding.kind or excerpt_hash(now.excerpt) != original:
            return ActOutcome(ActResult.SENT_VERIFIED, "pane left the prompt", tuple(keys))
    return ActOutcome(ActResult.SENT_UNVERIFIED, "prompt still on screen after sending", tuple(keys))
