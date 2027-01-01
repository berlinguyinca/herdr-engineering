"""Session restart plans: pure and deterministic, no LLM call.

For each pane the scan found stalled, at a usage limit or needing a login, a plan proposes the minimal ladder: send a
resume prompt; clear and re-prompt from a handoff briefing; restart the harness in the pane through the handoff; spawn a
fresh pane on a better machine. Two checks come before anything destructive. Durability: a pane with uncommitted or
unpushed work (or work whose state is unknown) gets a handoff artifact first. Human first: a pane a person focused or
typed in recently is blocked and gets no action. A usage-limit pane is escalated, never restarted into the same limit;
the plan may propose moving the work to a harness whose context window is equal or larger, never smaller.

Applying a plan needs --apply AND policy `restart.allow_apply: true` AND an unpaused live supervisor, re-checks the human
lock and durability per pane at that moment, and executes only the first rung per pane, through the RestartSink seam."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from .audit import AuditLog
from .conflicts import _git
from .dispatch import GateLike
from .limits import LimitGuard
from .models import LOCAL_MACHINE, Finding, Harness, PaneRef, PromptKind
from .policy import Policy, RestartPolicy


class RestartRung(StrEnum):
    SEND_RESUME = "send_resume"
    HANDOFF_ARTIFACT = "handoff_artifact"
    CLEAR_REPROMPT = "clear_reprompt"
    RESTART_HARNESS = "restart_harness"
    SPAWN_FRESH = "spawn_fresh"
    ESCALATE = "escalate"


# Only a plain resume prompt has a known effect on a pane. The handoff skill has no documented non-interactive entry (it
# hands a pane over to a NEW pane and closes the old one), so every other rung is plan-only: shown, never executed.
EXECUTABLE = frozenset({RestartRung.SEND_RESUME})
DESTRUCTIVE = frozenset({RestartRung.CLEAR_REPROMPT, RestartRung.RESTART_HARNESS, RestartRung.SPAWN_FRESH})
_LADDERS: dict[PromptKind, tuple[RestartRung, ...]] = {
    PromptKind.WORKING_STALLED: (RestartRung.SEND_RESUME, RestartRung.CLEAR_REPROMPT, RestartRung.RESTART_HARNESS,
                                 RestartRung.SPAWN_FRESH),
    PromptKind.ERROR_STALL: (RestartRung.SEND_RESUME, RestartRung.CLEAR_REPROMPT, RestartRung.RESTART_HARNESS,
                             RestartRung.SPAWN_FRESH),
    PromptKind.STREAM_ENDED_LOOP: (RestartRung.CLEAR_REPROMPT, RestartRung.RESTART_HARNESS, RestartRung.SPAWN_FRESH),
    PromptKind.REDRAW_GARBLED: (RestartRung.CLEAR_REPROMPT, RestartRung.RESTART_HARNESS, RestartRung.SPAWN_FRESH),
    PromptKind.CI_UNIT_GATES_HANG: (RestartRung.ESCALATE,),
    PromptKind.USAGE_LIMIT: (RestartRung.ESCALATE,),
    PromptKind.AUTH_REQUIRED: (RestartRung.ESCALATE,),
}
HANDLED_KINDS = frozenset(_LADDERS)
RESTART_TOKEN = "restart"
ESCALATE_ONLY = frozenset({PromptKind.USAGE_LIMIT, PromptKind.AUTH_REQUIRED, PromptKind.CI_UNIT_GATES_HANG})
_NEVER_RESTART = ESCALATE_ONLY | {PromptKind.SUSPECT_INJECTION}
_IDENT = re.compile(r"[A-Za-z0-9_][\w.@:-]*")  # machine, pane and spawn-machine names: no spaces, newlines, leading dash
_SWITCH_ORDER = ("claude", "codex", "pi")


class RestartError(Exception):
    pass


class RestartViolation(RestartError):
    """A plan that breaks a restart safety rule; it is refused, never applied."""


@dataclass(frozen=True)
class Durability:
    """What would be lost if the pane's session ended. None means unknown, which counts as not safe."""

    dirty: bool | None
    unpushed: bool | None
    handoff_artifact: bool

    @property
    def safe(self) -> bool:
        return self.handoff_artifact or (self.dirty is False and self.unpushed is False)


@dataclass(frozen=True)
class Switch:
    harness: str
    context_tokens: int


@dataclass(frozen=True)
class PanePlan:
    pane: str
    machine: str
    pane_id: str
    harness: str
    kind: str
    rungs: tuple[RestartRung, ...]
    durable: bool
    context_tokens: int
    blocked: str | None = None
    escalation: str | None = None
    switch: Switch | None = None
    spawn_machine: str | None = None


@dataclass(frozen=True)
class RestartPlan:
    panes: tuple[PanePlan, ...]

    def to_dict(self) -> dict[str, Any]:
        def one(p: PanePlan) -> dict[str, Any]:
            data = {k: v for k, v in p.__dict__.items() if k not in ("rungs", "switch")}
            return {**data, "rungs": [r.value for r in p.rungs],
                    "switch": None if p.switch is None else dict(p.switch.__dict__)}
        return {"panes": [one(p) for p in self.panes]}

    @staticmethod
    def from_dict(data: Mapping[str, Any]) -> RestartPlan:
        try:
            plan = RestartPlan(tuple(
                PanePlan(**{**p, "rungs": tuple(RestartRung(r) for r in p["rungs"]),
                            "switch": Switch(**p["switch"]) if p.get("switch") else None})
                for p in data["panes"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise RestartError(f"not a restart plan: {exc}") from exc
        for p in plan.panes:
            _check_typed_fields(p)
            _check_kind_and_rungs(p)
        return plan


# --- facts -----------------------------------------------------------------------------------------------------------

def read_durability(pane: PaneRef, policy: RestartPolicy, now: Callable[[], float] = time.time) -> Durability:
    """Dirty/unpushed state and a fresh handoff artifact for a local pane's checkout. Anything unreadable, and every
    remote pane, is unknown (None): the plan then asks for a handoff artifact first."""
    cwd = pane.foreground_cwd or pane.cwd
    if pane.machine != LOCAL_MACHINE or not cwd or not Path(cwd).is_dir():
        return Durability(None, None, False)
    top = (_git(cwd, "rev-parse", "--show-toplevel") or "").strip()
    if not top:
        return Durability(None, None, False)
    status = _git(cwd, "status", "--porcelain")
    ahead = _git(cwd, "rev-list", "--count", "HEAD", "--not", "--remotes")
    fresh = any(f.is_file() and now() - f.stat().st_mtime <= policy.handoff_max_age_s
                for f in (Path(top) / ".herdr" / "handoffs").glob("*"))
    return Durability(None if status is None else bool(status.strip()),
                      None if ahead is None or not ahead.strip().isdigit() else int(ahead) > 0, fresh)


# --- building and validating ------------------------------------------------------------------------------------------

def _switch_target(harness: str, policy: RestartPolicy) -> tuple[Switch | None, str]:
    current = policy.context_tokens(harness)
    if current > 0:
        for candidate in _SWITCH_ORDER:
            size = policy.context_tokens(candidate)
            if candidate != harness and size >= current:
                return Switch(candidate, size), f"propose a handoff to {candidate} ({size} >= {current} tokens)"
    return None, "no equal-or-larger context target is known (work never moves to a smaller context)"


def _ladder(kind: PromptKind, durable: bool, spawn: str | None) -> tuple[RestartRung, ...]:
    rungs = [r for r in _LADDERS[kind] if r is not RestartRung.SPAWN_FRESH or spawn]
    if not durable and (first := next((i for i, r in enumerate(rungs) if r in DESTRUCTIVE), None)) is not None:
        rungs.insert(first, RestartRung.HANDOFF_ARTIFACT)
    return tuple(rungs)


def build_restart_plan(findings: Sequence[Finding], durability: Mapping[str, Durability],
                       human: Mapping[str, str | None], policy: RestartPolicy, *, spawn_machine: str | None) -> RestartPlan:
    panes: list[PanePlan] = []
    for f in findings:
        if f.kind not in HANDLED_KINDS:
            continue
        key, harness = f.pane.key, f.pane.harness.value
        dur = durability.get(key, Durability(None, None, False))
        base = PanePlan(key, f.pane.machine, f.pane.pane_id, harness, f.kind.value, (), dur.safe,
                        policy.context_tokens(harness), spawn_machine=spawn_machine)
        if f.kind in ESCALATE_ONLY:
            why = {PromptKind.USAGE_LIMIT: "usage limit: a restart would hit the same limit",
                   PromptKind.AUTH_REQUIRED: "needs a login that only a person can complete",
                   PromptKind.CI_UNIT_GATES_HANG: "a CI hang, not a pane problem (re-trigger CI instead)"}[f.kind]
            switch, note = (_switch_target(harness, policy) if f.kind is PromptKind.USAGE_LIMIT else (None, ""))
            panes.append(replace(base, rungs=(RestartRung.ESCALATE,), switch=switch,
                                 escalation="; ".join(x for x in (why, note) if x)))
        elif (busy := human.get(key)) is not None:
            panes.append(replace(base, blocked=f"human first: {busy}"))
        else:
            panes.append(replace(base, rungs=_ladder(f.kind, dur.safe, spawn_machine)))
    return RestartPlan(tuple(panes))


def _check_typed_fields(p: PanePlan) -> None:
    """Plan-file strings that reach `herdr` arguments or the text typed into the pane must be plain names and a known
    harness, never free text a hand-edited plan could smuggle a command through."""
    for name, value in (("machine", p.machine), ("pane_id", p.pane_id), ("spawn_machine", p.spawn_machine)):
        if value is not None and not _IDENT.fullmatch(value):
            raise RestartViolation(f"{p.pane}: {name} {value!r} is not a plain name")
    if p.harness not in {h.value for h in Harness}:
        raise RestartViolation(f"{p.pane}: {p.harness!r} is not a known harness")
    if RestartRung.SPAWN_FRESH in p.rungs and not (p.spawn_machine and _IDENT.fullmatch(p.spawn_machine)):
        raise RestartViolation(f"{p.pane}: spawn_fresh needs a plain spawn machine name (got {p.spawn_machine!r})")


def _check_kind_and_rungs(p: PanePlan) -> None:
    """The kind must be one the restart ladder handles (never suspect_injection, a permission or a question), and every
    rung must be one that kind's ladder permits (plus the handoff artifact the durability rule inserts)."""
    handled = {k.value: k for k in HANDLED_KINDS}
    if p.kind not in handled:
        raise RestartViolation(f"{p.pane}: {p.kind!r} is not a restartable kind")
    allowed = {*_LADDERS[handled[p.kind]], RestartRung.HANDOFF_ARTIFACT}
    if bad := [r.value for r in p.rungs if r not in allowed]:
        raise RestartViolation(f"{p.pane}: rung(s) {', '.join(bad)} not permitted for {p.kind}")


def validate_restart_plan(plan: RestartPlan, policy: RestartPolicy) -> None:
    for p in plan.panes:
        _check_typed_fields(p)
        _check_kind_and_rungs(p)
        if p.pane != f"{p.machine}/{p.pane_id}":
            raise RestartViolation(f"{p.pane}: pane key does not match the targeted pane {p.machine}/{p.pane_id}")
        if p.kind in {k.value for k in ESCALATE_ONLY} and p.rungs != (RestartRung.ESCALATE,):
            raise RestartViolation(f"{p.pane}: {p.kind} is escalated, never restarted")
        if p.blocked and p.rungs:
            raise RestartViolation(f"{p.pane}: blocked by a human but has actions")
        for i, rung in enumerate(p.rungs):
            if rung in DESTRUCTIVE and not p.durable and RestartRung.HANDOFF_ARTIFACT not in p.rungs[:i]:
                raise RestartViolation(f"{p.pane}: {rung.value} without a durability check or handoff artifact first")
        if p.switch is not None and (p.context_tokens <= 0 or p.switch.context_tokens < p.context_tokens):
            raise RestartViolation(f"{p.pane}: a switch must go to an equal or larger context, never smaller")


# --- applying -------------------------------------------------------------------------------------------------------------

class RestartSink(Protocol):
    def send_resume(self, machine: str, pane: str, text: str) -> None: ...
    def handoff(self, machine: str, pane: str, mode: str, target_harness: str) -> None: ...


@dataclass(frozen=True)
class RestartOutcome:
    applied: bool
    refusal: str | None = None
    actions: tuple[tuple[str, RestartRung], ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()


class HerdrRestartSink:
    """The real seam. A resume prompt is a plain `herdr agent prompt` call into the pane. Handoff rungs are plan-only:
    there is no documented non-interactive handoff entry, so `handoff` refuses instead of typing a guessed slash text."""

    def __init__(self, herdr_bin: str = "herdr") -> None:
        from .dispatch import HerdrLaunchSink
        self._sink = HerdrLaunchSink(herdr_bin)

    def send_resume(self, machine: str, pane: str, text: str) -> None:
        self._sink.send_prompt(machine, pane, text)

    def handoff(self, machine: str, pane: str, mode: str, target_harness: str) -> None:
        raise OSError(f"handoff ({mode}) is plan-only: the handoff skill has no documented non-interactive entry")


_MODES = {RestartRung.HANDOFF_ARTIFACT: "artifact", RestartRung.CLEAR_REPROMPT: "reprompt",
          RestartRung.RESTART_HARNESS: "restart"}


def _execute(sink: RestartSink, policy: RestartPolicy, p: PanePlan, rung: RestartRung) -> None:
    if rung is RestartRung.SEND_RESUME:
        sink.send_resume(p.machine, p.pane_id, policy.resume_prompt)
    elif rung is RestartRung.SPAWN_FRESH:
        sink.handoff(p.machine, p.pane_id, f"fresh:{p.spawn_machine}", p.harness)
    else:
        sink.handoff(p.machine, p.pane_id, _MODES[rung], p.harness)


def run_restart_plan(plan: RestartPlan, policy: Policy, sink: RestartSink, audit: AuditLog, *, apply: bool,
                     gate: GateLike, human_check: Callable[[str], str | None],
                     durability_now: Callable[[str], Durability],
                     live_kind: Callable[[str], PromptKind | None],
                     live_harness: Callable[[str], str | None], limits: LimitGuard | None = None,
                     stop: GateLike | None = None) -> RestartOutcome:
    """Validate (always) and audit. With `apply`, and every gate open, run the first rung of each pane's ladder.
    `live_kind` re-derives the pane's CURRENT kind from its live screen; a pane whose live kind is not the plan's kind
    (recovered, unreadable, or escalate-only such as a usage limit) gets nothing sent. `live_harness` re-reads the
    pane's CURRENT harness: a plan whose harness differs (or is unreadable) is refused before it becomes a handoff target.
    Only SEND_RESUME runs; every other rung is plan-only. Remote panes are refused. Each action re-checks the gate and the
    limits (caps, breaker, per-pane cooldown) and is recorded in them."""
    validate_restart_plan(plan, policy.restart)
    audit.record_event("restart_plan", apply=apply, plan=plan.to_dict())
    if not apply:
        return RestartOutcome(False)
    why = None
    if not policy.restart.allow_apply:
        why = "refused: policy restart.allow_apply is false (set it true to let --apply restart anything)"
    elif (stopped := gate.refusal() or (stop.refusal() if stop else None)) is not None:
        why = f"refused: {stopped}"
    if why:
        audit.record_event("restart_refused", reason=why)
        return RestartOutcome(False, why)
    actions: list[tuple[str, RestartRung]] = []
    skipped: list[tuple[str, str]] = []
    for p in plan.panes:
        key = f"{p.machine}/{p.pane_id}"  # the pane actually targeted, whatever the plan file says
        rung = p.rungs[0] if p.rungs else None
        skip = p.blocked if rung is None else None
        if rung is RestartRung.ESCALATE:
            audit.record_event("restart_escalate", pane=key, kind=p.kind, reason=p.escalation,
                               switch=None if p.switch is None else dict(p.switch.__dict__))
            actions.append((key, rung))
            continue
        if rung is not None and rung not in EXECUTABLE:
            reason = f"{rung.value} is plan-only: no documented non-interactive entry exists, so --apply never runs it"
            audit.record_event("restart_refused", pane=key, rung=rung.value, reason=reason)
            skipped.append((key, reason))
            continue
        if rung is not None and p.machine != LOCAL_MACHINE:
            reason = f"{p.machine} is not the local machine: restart --apply acts on local panes only"
            audit.record_event("restart_refused", pane=key, reason=reason)
            skipped.append((key, reason))
            continue
        if rung is not None:
            if (stopped := gate.refusal()) is not None:  # a pause or a dead loop mid-run stops the rest
                why = f"refused before {key}: {stopped}"
                audit.record_event("restart_refused", pane=key, reason=why)
                return RestartOutcome(bool(actions), why, tuple(actions), tuple(skipped))
            if limits is not None and (cap := limits.check_action(
                    key, cooldown_s=policy.restart.cooldown_s, token=RESTART_TOKEN)) is not None:
                audit.record_event("restart_skipped", pane=key, reason=cap.reason)
                skipped.append((key, cap.reason))
                continue
            live = live_kind(key)
            if live not in HANDLED_KINDS or live in _NEVER_RESTART or live != PromptKind(p.kind):
                reason = (f"live screen is {live.value if live else 'unreadable'}, not the planned {p.kind}: "
                          "no rung applies")
                audit.record_event("restart_refused" if live in _NEVER_RESTART else "restart_skipped",
                                   pane=key, reason=reason)
                skipped.append((key, reason))
                continue
            if (now := live_harness(key)) != p.harness:
                reason = f"live harness is {now or 'unreadable'}, not the planned {p.harness}: nothing sent"
                audit.record_event("restart_refused", pane=key, reason=reason)
                skipped.append((key, reason))
                continue
            skip = human_check(key)
            if skip is None and rung in DESTRUCTIVE and not durability_now(key).safe:
                skip = "not durable now: uncommitted or unpushed work and no handoff artifact"
        if skip is not None or rung is None:
            skipped.append((key, skip or "no action"))
            audit.record_event("restart_skipped", pane=key, reason=skip or "no action")
            continue
        if stop is not None and (stopped := stop.refusal()) is not None:  # Emergency STOP, right before the send
            why = f"refused before {key}: {stopped}"
            audit.record_event("restart_refused", pane=key, reason=why)
            return RestartOutcome(bool(actions), why, tuple(actions), tuple(skipped))
        try:
            _execute(sink, policy.restart, p, rung)
        except OSError as exc:
            audit.record_event("restart_failed", pane=key, rung=rung.value, error=str(exc))
            return RestartOutcome(False, f"{rung.value} on {key} failed: {exc}", tuple(actions), tuple(skipped))
        actions.append((key, rung))
        if limits is not None:
            limits.record_action(key, RESTART_TOKEN)
        audit.record_event("restart_action", pane=key, machine=p.machine, rung=rung.value)
    return RestartOutcome(True, None, tuple(actions), tuple(skipped))
