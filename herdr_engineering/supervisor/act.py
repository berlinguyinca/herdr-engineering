"""Apply a finding: send keys only for an APPROVE finding under --apply, after re-checking the screen."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..attention import AttentionCenter
from ..stop_gate import StopGate
from .audit import AuditLog, excerpt_hash
from .classify import classify
from .control import SendGate
from .human import HumanGuard
from .limits import LimitGuard
from .models import Finding, PaneRef, PromptKind, Verdict
from .scan import KeySink, PaneLister, ScreenSource

SAFE_KEYS = frozenset({"enter", "y", "1"})
# A login prompt or a usage limit stays on a stale pane for days and its text drifts; escalate once per pane.
STICKY_KINDS = frozenset({PromptKind.AUTH_REQUIRED, PromptKind.USAGE_LIMIT})
LEDGER_TTL_S = 24 * 3600.0
BranchReader = Callable[[PaneRef], str | None]
PaneRefresher = Callable[[PaneRef], PaneRef | None]


def refresher(lister: PaneLister) -> PaneRefresher:
    """Re-list one pane (same machine, same id) so act() sees its cwd, session and focus as of now, not of the scan."""
    def refresh(pane: PaneRef) -> PaneRef | None:
        return next((p for p in lister.list_panes(pane.machine) if p.pane_id == pane.pane_id), None)
    return refresh


class ActResult(StrEnum):
    DRY_RUN = "dry_run"
    NO_KEYS = "no_keys"
    KEYS_NOT_ALLOWED = "keys_not_allowed"
    ABORTED_SCREEN_CHANGED = "aborted_screen_changed"
    SEND_FAILED = "send_failed"
    SENT_VERIFIED = "sent_verified"
    SENT_UNVERIFIED = "sent_unverified"
    ESCALATED = "escalated"
    ALREADY_ESCALATED = "already_escalated"
    PAUSED = "paused"
    STOPPED = "stopped"  # Emergency STOP is engaged, or cannot be read
    SUPERVISOR_STALLED = "supervisor_stalled"
    HUMAN_ACTIVE = "human_active"
    ABORTED_BRANCH_CHANGED = "aborted_branch_changed"
    RATE_LIMITED = "rate_limited"
    BREAKER_OPEN = "breaker_open"
    IGNORED = "ignored"
    PEER_PENDING = "peer_pending"  # a peer-approval request is open; the human is not asked yet


# Results after which a peer approval is spent: keys went out, or the approved prompt is gone. Anything else (a pause, a
# cap, a human at the pane, a dry run) only deferred the send, so the approval stays usable until it expires.
PEER_BURNING = frozenset({ActResult.SENT_VERIFIED, ActResult.SENT_UNVERIFIED, ActResult.SEND_FAILED,
                          ActResult.ABORTED_SCREEN_CHANGED, ActResult.ABORTED_BRANCH_CHANGED,
                          ActResult.KEYS_NOT_ALLOWED, ActResult.NO_KEYS})


@dataclass(frozen=True)
class ActOutcome:
    result: ActResult
    detail: str = ""
    keys: tuple[str, ...] = ()


class EscalationLedger:
    """Persisted record of sticky escalations (pane + kind), so a new process does not raise them again."""

    def __init__(self, path: Path, ttl_s: float = LEDGER_TTL_S, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._ttl_s = ttl_s
        self._clock = clock

    def _load(self) -> dict[str, float]:
        try:
            raw = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in raw.items() if isinstance(v, (int, float))} if isinstance(raw, dict) else {}

    @staticmethod
    def _key(finding: Finding) -> str:
        return f"{finding.pane.key}|{finding.kind.value}"

    def already(self, finding: Finding) -> bool:
        if finding.kind not in STICKY_KINDS:
            return False
        since = self._load().get(self._key(finding))
        return since is not None and self._clock() - since < self._ttl_s

    def mark(self, finding: Finding) -> None:
        if finding.kind not in STICKY_KINDS:
            return
        entries = self._load()
        entries[self._key(finding)] = self._clock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(entries))


def escalation_key(finding: Finding) -> str:
    """The attention dedupe key of one live prompt: pane plus the hash of its excerpt."""
    return f"supervisor:{finding.pane.key}:{excerpt_hash(finding.excerpt)}"


def escalation_text(finding: Finding) -> tuple[str, str, str]:
    """(severity, title, summary) of the attention item an escalated finding raises."""
    severity = "error" if finding.kind in (PromptKind.ERROR_STALL, PromptKind.SUSPECT_INJECTION) else "warning"
    return (severity, f"{finding.pane.key} ({finding.pane.agent}) needs a human: {finding.kind.value}",
            f"{finding.reason}. Action: {(finding.action or 'n/a')[:200]}")


def _escalate(finding: Finding, attention: AttentionCenter | None) -> None:
    if attention is None:
        return
    ctx = finding.context
    severity, title, summary = escalation_text(finding)
    attention.raise_item(
        kind="supervisor_prompt", severity=severity, title=title, summary=summary,
        dedupe_key=escalation_key(finding),
        evidence={"rule_id": finding.rule_id, "excerpt_hash": excerpt_hash(finding.excerpt),
                  "objective": ctx.objective if ctx else None})


def act(finding: Finding, *, apply: bool, screens: ScreenSource, sink: KeySink, audit: AuditLog,
        attention: AttentionCenter | None = None, settle_s: float = 1.0, attempts: int = 3,
        ledger: EscalationLedger | None = None, gate: SendGate | None = None,
        human: HumanGuard | None = None, limits: LimitGuard | None = None,
        branch_reader: BranchReader | None = None, pane_refresher: PaneRefresher | None = None,
        stop: StopGate | None = None) -> ActOutcome:
    if ledger is not None and finding.verdict is Verdict.ESCALATE:
        if ledger.already(finding):
            return ActOutcome(ActResult.ALREADY_ESCALATED, "escalated earlier; not raised again")
        ledger.mark(finding)
    outcome = _decide(finding, apply, screens, sink, attention, settle_s, attempts, gate, human, limits, branch_reader,
                      pane_refresher, stop)
    if limits is not None and outcome.result in (ActResult.SENT_VERIFIED, ActResult.SENT_UNVERIFIED):
        limits.record(finding)
    if outcome.result is not ActResult.IGNORED:
        audit.record_action(finding, keys=outcome.keys, result=outcome.result.value, detail=outcome.detail)
    return outcome


def _decide(finding: Finding, apply: bool, screens: ScreenSource, sink: KeySink,
            attention: AttentionCenter | None, settle_s: float, attempts: int,
            gate: SendGate | None = None, human: HumanGuard | None = None,
            limits: LimitGuard | None = None, branch_reader: BranchReader | None = None,
            pane_refresher: PaneRefresher | None = None, stop: StopGate | None = None) -> ActOutcome:
    if finding.kind is PromptKind.SUSPECT_INJECTION:  # whatever the verdict says, this is never sent
        _escalate(finding, attention)
        return ActOutcome(ActResult.ESCALATED, finding.reason)
    if finding.verdict is Verdict.IGNORE:
        return ActOutcome(ActResult.IGNORED)
    if finding.verdict is Verdict.ESCALATE:
        _escalate(finding, attention)
        return ActOutcome(ActResult.ESCALATED, finding.reason)
    paused = gate.paused() if gate else None
    if paused:
        return ActOutcome(ActResult.PAUSED, paused + "; no keys sent")
    if not apply:
        return ActOutcome(ActResult.DRY_RUN, "would send; pass --apply", finding.proposed_keys)
    keys = finding.proposed_keys
    if not keys:
        return ActOutcome(ActResult.NO_KEYS, "classifier proposed no keys")
    if not set(keys) <= SAFE_KEYS:
        return ActOutcome(ActResult.KEYS_NOT_ALLOWED, f"keys outside allowlist: {sorted(set(keys) - SAFE_KEYS)}")
    try:
        fresh = classify(screens.read_screen(finding.pane), finding.pane.harness)
    except Exception:  # a remote read can raise; an unreadable pane never gets keys
        return ActOutcome(ActResult.ABORTED_SCREEN_CHANGED, "pane unreadable before sending; no keys sent")
    if fresh.kind is not finding.kind or excerpt_hash(fresh.excerpt) != excerpt_hash(finding.excerpt):
        return ActOutcome(ActResult.ABORTED_SCREEN_CHANGED, "prompt differs from the one that was approved")
    refusal = gate.refusal() if gate else None  # last look, right before the keys go out
    if refusal:
        return ActOutcome(ActResult.PAUSED if gate and gate.paused() else ActResult.SUPERVISOR_STALLED,
                          refusal + "; no keys sent")
    over = limits.check(finding) if limits else None
    if over:
        _escalate(finding, attention)  # a capped or looping approval needs a person
        return ActOutcome(ActResult.BREAKER_OPEN if over.breaker else ActResult.RATE_LIMITED,
                          over.reason + "; no keys sent")
    try:
        occupied = human.check(finding.pane, screens) if human else None
    except Exception:  # the probe reads the pane twice; if that fails nobody knows whether a person is typing
        return ActOutcome(ActResult.ABORTED_SCREEN_CHANGED, "pane unreadable during the human check; no keys sent")
    if occupied:
        return ActOutcome(ActResult.HUMAN_ACTIVE, occupied + "; no keys sent")
    if human is not None:  # the probe slept and read twice: look once more so the keys go to the approved prompt
        changed = _changed_since_approval(finding, screens)
        if changed:
            return ActOutcome(ActResult.ABORTED_SCREEN_CHANGED, changed + "; no keys sent")
    moved = _pane_moved(finding, pane_refresher)
    if moved:
        refused = ActResult.HUMAN_ACTIVE if moved == _FOCUSED else ActResult.ABORTED_SCREEN_CHANGED
        return ActOutcome(refused, moved + "; no keys sent")
    drifted = _branch_drift(finding, branch_reader)  # last check of all: nothing slow runs between it and the send
    if drifted:
        _escalate(finding, attention)
        return ActOutcome(ActResult.ABORTED_BRANCH_CHANGED, drifted + "; no keys sent")
    if stop is not None and (stopped := stop.refusal()) is not None:  # Emergency STOP, right before the send
        return ActOutcome(ActResult.STOPPED, stopped + "; no keys sent")
    if not sink.send_keys(finding.pane, keys):
        return ActOutcome(ActResult.SEND_FAILED, "herdr refused or failed to send keys", keys)
    return _verify(finding, screens, keys, settle_s, attempts)


_FOCUSED = "pane gained focus since the scan: a person is looking at it"


def _pane_moved(finding: Finding, refresher_fn: PaneRefresher | None) -> str | None:
    """None when the pane is still the one that was scanned (same agent, session and directories) and unfocused."""
    if refresher_fn is None:
        return None
    try:
        now = refresher_fn(finding.pane)
    except Exception:
        return "pane could not be listed right before sending"
    if now is None:
        return "pane is no longer listed"
    was = finding.pane
    if (now.agent, now.session_id, now.cwd, now.foreground_cwd) != (was.agent, was.session_id, was.cwd, was.foreground_cwd):
        return "pane's agent, session or directory changed since the scan"
    return _FOCUSED if now.focused else None


def _branch_drift(finding: Finding, branch_reader: BranchReader | None) -> str | None:
    """None when no branch gated the approval or the live branch is still the one it was decided on."""
    if finding.gated_branch is None:
        return None
    try:
        live = branch_reader(finding.pane) if branch_reader else None
    except Exception:
        live = None
    if live is None:
        return f"the live branch could not be read; the approval was gated on {finding.gated_branch}"
    if live != finding.gated_branch:
        return f"the branch changed from {finding.gated_branch} to {live} after the approval was decided"
    return None


def _changed_since_approval(finding: Finding, screens: ScreenSource) -> str | None:
    """None when the pane still shows exactly the approved prompt; otherwise why keys must not be sent."""
    try:
        fresh = classify(screens.read_screen(finding.pane), finding.pane.harness)
    except Exception:
        return "pane unreadable after the human check"
    if fresh.kind is not finding.kind or excerpt_hash(fresh.excerpt) != excerpt_hash(finding.excerpt):
        return "prompt changed during the human check"
    return None


def _verify(finding: Finding, screens: ScreenSource, keys: Sequence[str], settle_s: float,
            attempts: int) -> ActOutcome:
    original = excerpt_hash(finding.excerpt)
    for _ in range(attempts):
        time.sleep(settle_s)
        try:
            now = classify(screens.read_screen(finding.pane), finding.pane.harness)
        except Exception:  # the keys are already out: report that, so the caps and the audit log count them
            return ActOutcome(ActResult.SENT_UNVERIFIED, "pane unreadable after sending", tuple(keys))
        if now.kind is not finding.kind or excerpt_hash(now.excerpt) != original:
            return ActOutcome(ActResult.SENT_VERIFIED, "pane left the prompt", tuple(keys))
    return ActOutcome(ActResult.SENT_UNVERIFIED, "prompt still on screen after sending", tuple(keys))
