"""All durable supervisor state in one tree, a journal of what the supervisor tracks, and the handoff brief.

Everything lives in the state directory (`audit.state_dir()`): pause, heartbeat, limits, human, audit, context
cache, stall and escalation ledgers, `followups.json` and the generated `journal.md`. The brief is built from
that state alone so a successor agent can carry on; free text is redacted and screen excerpts are never copied."""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .audit import AuditLog
from .control import Control, pid_alive
from .limits import LimitGuard
from .policy import Limits, Policy, load_policy

ESCALATION_WINDOW_S = 24 * 3600.0
JOURNAL = "journal.md"
# What each file in the state directory is for; the order is the order `supervisor state` prints.
STATE_FILES: tuple[tuple[str, str], ...] = (
    ("pause.json", "kill switch"), ("heartbeat.json", "run loop heartbeat"), ("limits.json", "approval caps and breakers"),
    ("human.json", "panes a human used recently"), ("audit.jsonl", "every finding and action"),
    ("context", "cached session context"), ("stall.json", "per-pane state-change tracker"),
    ("escalated.json", "sticky escalations"), ("peer", "peer-approval requests, answers and single-use markers (0700)"), ("followups.json", "pending follow-ups"),
    (JOURNAL, "what the supervisor is tracking (generated)"))

_SECRETS = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|xox[abprs]-[A-Za-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|(?i:(?:password|passwd|secret|token|api[_-]?key|authorization)\s*[=:]\s*(?:(?i:bearer)\s+)?)\S{6,}")


def redact(text: str) -> str:
    return _SECRETS.sub("[redacted]", text)


@dataclass(frozen=True)
class Followup:
    id: int
    pane: str
    note: str
    ts: float


class Followups:
    """Things the supervisor promised to check later, per pane."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock

    def open(self) -> list[Followup]:
        try:
            raw = json.loads(self._path.read_text())
            return [Followup(int(r["id"]), str(r["pane"]), str(r["note"]), float(r["ts"])) for r in raw["items"]]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def add(self, pane: str, note: str) -> Followup:
        items = self.open()
        item = Followup(max((i.id for i in items), default=0) + 1, pane, redact(note), self._clock())
        self._save([*items, item])
        return item

    def done(self, followup_id: int) -> bool:
        items = self.open()
        kept = [i for i in items if i.id != followup_id]
        if len(kept) == len(items):
            return False
        self._save(kept)
        return True

    def _save(self, items: list[Followup]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps({"items": [i.__dict__ for i in items]}))
        os.replace(tmp, self._path)


@dataclass(frozen=True)
class StateFile:
    name: str
    purpose: str
    exists: bool
    size: int
    age_s: float | None


@dataclass(frozen=True)
class Escalation:
    pane: str
    kind: str
    rule_id: str
    reason: str
    age_s: float


@dataclass(frozen=True)
class RuleInForce:
    rule_id: str
    verdict: str
    reason: str


@dataclass(frozen=True)
class SupervisorState:
    state_dir: Path
    paused: bool
    pause_reason: str | None
    loop_pid: int | None
    loop_alive: bool
    loop_cycle: int | None
    heartbeat_age_s: float | None
    breakers: list[tuple[str, str]]
    escalations: list[Escalation]
    followups: list[Followup]
    rules: list[RuleInForce]
    limits: Limits
    audit_counts: dict[str, int]
    files: list[StateFile]
    now: float


def _file_info(state: Path, now: float) -> list[StateFile]:
    out = []
    for name, purpose in STATE_FILES:
        path = state / name
        if path.exists():
            stat = path.stat()
            out.append(StateFile(name, purpose, True, stat.st_size, max(0.0, now - stat.st_mtime)))
        else:
            out.append(StateFile(name, purpose, False, 0, None))
    return out


def open_escalations(rows: list[dict[str, Any]], now: float) -> list[Escalation]:
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if row.get("event") == "finding" and row.get("verdict") == "escalate" \
                and now - float(row.get("ts", 0)) < ESCALATION_WINDOW_S:
            latest[(str(row.get("pane")), str(row.get("kind")))] = row
    return [Escalation(p, k, str(r.get("rule_id")), redact(str(r.get("reason", ""))), now - float(r["ts"]))
            for (p, k), r in latest.items()]


def build_state(state: Path, policy_path: Path | str | None, clock: Callable[[], float] = time.time) -> SupervisorState:
    now = clock()
    control = Control(state, clock)
    pause, beat = control.pause_info(), control.heartbeat()
    policy: Policy = load_policy(policy_path)
    rows = AuditLog(state / "audit.jsonl", clock).read()
    counts = Counter(str(r["result"]) for r in rows if r.get("event") == "action" and "result" in r)
    return SupervisorState(
        state_dir=state, paused=pause is not None, pause_reason=redact(pause.reason) if pause else None,
        loop_pid=beat.pid if beat else None, loop_alive=bool(beat and pid_alive(beat.pid)),
        loop_cycle=beat.cycle if beat else None, heartbeat_age_s=now - beat.ts if beat else None,
        breakers=[(b.pane, redact(b.reason)) for b in LimitGuard(state / "limits.json", policy.limits, clock).open_breakers()],
        escalations=open_escalations(rows, now), followups=Followups(state / "followups.json", clock).open(),
        rules=[RuleInForce(r.id, r.verdict.value, r.reason) for r in policy.rules], limits=policy.limits,
        audit_counts=dict(counts), files=_file_info(state, now), now=now)


def _age(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h" if seconds >= 3600 else f"{seconds / 60:.0f}m"


def _escalation_lines(st: SupervisorState) -> list[str]:
    return [f"- {e.pane} {e.kind} (rule {e.rule_id}, {_age(e.age_s)} ago): {e.reason}" for e in st.escalations] \
        or ["- none in the last 24h"]


def _followup_lines(st: SupervisorState) -> list[str]:
    return [f"- #{f.id} {f.pane}: {f.note} (added {_age(st.now - f.ts)} ago)" for f in st.followups] or ["- none"]


def _rule_lines(st: SupervisorState) -> list[str]:
    lim = st.limits
    return [*(f"- {r.verdict:8} {r.rule_id}" for r in st.rules),
            f"- limits: {lim.per_pane_per_hour}/pane/h, {lim.global_per_hour}/fleet/h, breaker after "
            f"{lim.breaker_threshold} identical approvals in {lim.breaker_window_s:.0f}s"]


def render_journal(st: SupervisorState) -> str:
    return "\n".join([
        "# Supervisor journal", "", "Generated from the state directory; do not edit by hand.", "",
        "## Open escalations", *_escalation_lines(st), "",
        "## Pending follow-ups", *_followup_lines(st), "",
        "## Rules in force", *_rule_lines(st), ""])


def render_brief(st: SupervisorState) -> str:
    loop = ("no `supervisor run` heartbeat" if st.loop_pid is None else
            f"loop pid {st.loop_pid} {'alive' if st.loop_alive else 'NOT alive'}, cycle {st.loop_cycle}, "
            f"heartbeat {_age(st.heartbeat_age_s or 0)} ago")
    actions = ", ".join(f"{k} {v}" for k, v in sorted(st.audit_counts.items())) or "none yet"
    breakers = [f"- {p}: {r}" for p, r in st.breakers] or ["- none"]
    return "\n".join([
        "# Supervisor handoff brief", "",
        "You are taking over as the fleet supervisor. Everything below comes from the state directory "
        f"`{st.state_dir}`; no screen text or credentials are included.", "",
        "## Current state",
        f"- {'PAUSED: ' + (st.pause_reason or '') if st.paused else 'not paused'}",
        f"- {loop}", f"- actions in the audit log: {actions}", "",
        "## Open circuit breakers", *breakers, "",
        "## Open escalations (verify with a fresh scan; they may be resolved)", *_escalation_lines(st), "",
        "## Pending follow-ups (close with `herdr-eng supervisor followup done <id>`)", *_followup_lines(st), "",
        "## Rules in force", *_rule_lines(st), "",
        "## How to continue",
        "1. Run `herdr-eng supervisor status`, then `herdr-eng supervisor run --once --json` (add `--apply` only if "
        "the human enabled it).",
        "2. Re-check every escalation and follow-up above against the fresh scan; report with "
        "`herdr-eng supervisor digest`.",
        "3. Read `templates/supervisor-agent-prompt.md`; its rules still apply. Never resume a pause or reset a "
        "breaker yourself, never edit the policy, never send keys by hand.",
        "4. Check `herdr-eng handoff context` each round and hand off again at 50% or more.", ""])
