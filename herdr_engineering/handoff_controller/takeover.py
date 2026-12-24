"""Hand the source session over to its successor with `herdr-handoff takeover`, and retry.

herdr-handoff does the work (launch the same harness in a pane below, wait for proof it is live) and records every step
in the handoff record, so a rerun for the same handoff id continues from the record: it reuses the recorded child pane and
never launches a second one. The source pane exits at the end of the turn that requested the handoff. The controller only
decides whether to call takeover again and what the chain's terminal event is. It never closes a pane itself.

A session is never compacted in place: when no successor can be confirmed the source keeps running untouched, the chain
ends `handoff.stuck` with the reason, and the operator is notified.

One limit to know when reading an event: an agent that turns `blocked` right after a failed prompt is still reported as
typed: the screen shows a dialog, not whether the text went in.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

from ..handoff_adapters.base import HarnessAdapter, SessionRef
from ..handoff_subagent_gate import finish
from . import kept as kept_store
from .config import ControllerConfig
from .events import ATTEMPT, Colour, EventLog, HandoffEvent, StuckReason, now_iso
from .handoff_cli import HandoffCli, HandoffCliResult
from .herdr_cli import AgentPane, HerdrCli, harness_for_agent_name
from .proc import detail_line, log_output, run_group

SOURCE_KEPT = "source_kept"  # the `reason` of a `handoff.succeeded` whose source pane stays open; only a takeover
# run with `--keep-source` produces one, and `run_takeover` never does (keep_source=False), so this module never emits it
_CLOSED_PHASES = frozenset({"source_closed", "already_closed"})
_CONFIRMED_PHASES = frozenset({"confirmed", "source_exit_failed"})  # the child is proven live; the source stays open


class Action(Enum):
    LAUNCH = auto()  # run `herdr-handoff takeover`: it launches, or continues the recorded move and reuses the child
    DONE = auto()  # the record says the source pane is closed
    STUCK = auto()  # a successor is recorded without a launched child: launching again could make a second one
    LAUNCH_UNKNOWN = auto()  # a takeover died between placing the pane and recording it: a child may exist
    SUCCESSOR_LIVE = auto()  # after the attempts: the child is confirmed live, but the record never reached a
    # closed phase: only the close failed, and the chain ends stuck (SOURCE_NOT_CLOSED_SUCCESSOR_LIVE)
    FAILED = auto()  # after the attempts: no confirmed child; the source keeps running untouched


@dataclass(frozen=True)
class RecordView:
    successor_id: str | None
    phase: str | None
    child_pane: str | None
    child_session_id: str | None
    child_confirmed: bool = False  # launched and confirmed by herdr-handoff, whether or not the source closed


def record_view(record: Mapping[str, object] | None) -> RecordView:
    """What the controller needs of a handoff record; anything missing or malformed reads as absent."""
    record = record or {}
    block = record.get("takeover")
    target = record.get("target")

    def text(source: object, key: str) -> str | None:
        value = source.get(key) if isinstance(source, dict) else None
        return value if isinstance(value, str) and value else None

    phase, child = text(block, "phase"), text(block, "child_pane")
    return RecordView(text(record, "successor_id"), phase, child, text(target, "session_id"),
                      bool(child) and (phase in _CONFIRMED_PHASES or phase in _CLOSED_PHASES))


def next_action(view: RecordView) -> Action:
    """The idempotency rule, before every attempt. A rerun after `child confirmed, source not yet closed` is LAUNCH on
    purpose: herdr-handoff reuses the child and finishes by closing the source."""
    if view.phase in _CLOSED_PHASES and view.child_pane:
        return Action.DONE
    if view.phase == "launching" and not view.child_pane:  # killed after placing the pane, before recording it
        return Action.LAUNCH_UNKNOWN
    if view.successor_id and not view.child_pane:
        return Action.STUCK
    return Action.LAUNCH


def deadline_reason(view: RecordView) -> str:
    if view.child_confirmed:
        return stuck_reason(StuckReason.SOURCE_NOT_CLOSED_SUCCESSOR_LIVE,
                            f"successor is live in {view.child_pane}, source still working", None)
    return StuckReason.SOURCE_STILL_WORKING.value


def next_after_attempts(view: RecordView) -> Action:
    """What follows when no attempt closed the source: the record decides, never the last refusal. A confirmed child
    means the handoff happened and compacting the source would make two sessions work on one task."""
    base = next_action(view)
    if base is not Action.LAUNCH:
        return base
    return Action.SUCCESSOR_LIVE if view.child_confirmed else Action.FAILED


class Outcome(Enum):
    CLOSED = auto()  # the successor is confirmed and the source pane is closed
    KEPT = auto()  # the successor is confirmed and the source pane is kept open (`--keep-source`)
    REFUSED = auto()  # herdr-handoff reported a refusal status; the source pane is untouched
    FAILED = auto()  # no usable answer: timed out, could not start, exited with a message and no JSON


@dataclass(frozen=True)
class TakeoverResult:
    outcome: Outcome
    reason: str
    child_pane: str | None = None
    status: str | None = None  # herdr-handoff's status word, when it answered with one


def first_prompt_note(handoff_id: str, source_pane: str) -> str:
    """A short note for the successor's first prompt (`herdr-handoff takeover --successor-note`); kept under
    herdr-handoff's 900-byte typed-command limit.

    It must not offer ask/release: the source is taken over WITHOUT `--keep-source`, so herdr-handoff sends
    `--source-exit-text`/`--source-exit-key` and the source pane exits at the end of the turn that requested the
    handoff. Telling the successor to ask that pane anything would send it to a pane that is closing.
    """
    return (f"This handoff ({handoff_id}) replaces pane {source_pane}, which exits at the end of its turn. "
            f"Carry on from the briefing; the source pane is no longer there to ask.")


def retry_can_help(result: TakeoverResult) -> bool:
    """`source_dirty` repeats until the work is committed or pushed, which nothing here does: do not ask again."""
    return result.status != "source_dirty"


def classify(done: HandoffCliResult) -> TakeoverResult:
    """The result of one `herdr-handoff takeover` call: its JSON on stdout, exit 1 for a refusal status."""
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or not isinstance(reply.get("status"), str):
        what = f"herdr-handoff exit {done.returncode}"
        log_output(what, done.stderr)
        return TakeoverResult(Outcome.FAILED, f"{what}: {detail_line(done.stderr)}")
    status = reply["status"]
    pane = reply.get("pane_id") if isinstance(reply.get("pane_id"), str) else None
    if status in ("source_closed", "already_closed") and reply.get("source_closed") is True and done.returncode == 0:
        return TakeoverResult(Outcome.CLOSED, "", pane, status)
    if status == "confirmed" and reply.get("source_closed") is False and done.returncode == 0:
        return TakeoverResult(Outcome.KEPT, "", pane, status)
    detail = reply.get("reason")
    return TakeoverResult(Outcome.REFUSED, f"{status}: {detail_line(detail)}" if isinstance(detail, str) and detail.strip() else status, pane,
                          status)


def stuck_reason(head: StuckReason, detail: StuckReason | str | None, last_takeover: str | None) -> str:
    """`head: detail` plus the last takeover refusal, so one string says what failed and what came before."""
    parts = [head.value + (f": {detail.value if isinstance(detail, StuckReason) else detail}" if detail else "")]
    if last_takeover:
        parts.append(f"last takeover result: {last_takeover}")
    return "; ".join(parts)


def allow_dirty_source(*, keep_source: bool, push_allowed: bool, confirmed: bool = False) -> bool:
    """The first closing attempt must use the CLI's worktree check after child startup."""
    return not push_allowed and (keep_source or confirmed)


def outside_repository(worktree: Path) -> bool:
    """True only when git says that no repository contains `worktree`: there is nothing to commit or push there. A
    `.git` anywhere above it, a damaged one included, or any other git answer is False."""
    from ..cleanup_command import _outside_repository

    try:
        here = worktree.resolve(strict=True)
        if any(os.path.lexists(place / ".git") for place in (here, *here.parents)):
            return False
    except (OSError, RuntimeError):
        return False
    return _outside_repository(run_group(["git", "-C", str(here), "rev-parse", "--git-dir"], 30.0,
                                         env={**os.environ, "LC_ALL": "C"}))


def unsafe_waiver(worktree: Path, *, push_allowed: bool) -> bool:
    # Use the same tracked-work check as an explicit source release.
    from .qa import uncommitted_changes

    return not push_allowed and uncommitted_changes(worktree) and not outside_repository(worktree)


def run_takeover(ref: SessionRef, adapter: HarnessAdapter, handoff_id: str, cfg: ControllerConfig, log: EventLog,
                 handoff: HandoffCli, herdr: HerdrCli, *, store_root: Path, worktree: Path, push_allowed: bool,
                 env: Mapping[str, str], ready: Callable[[], bool], attempts_made: int = 0, chain_id: str | None = None,
                 predecessor_id: str | None = None, context_pct: float | None = None, started: bool = False,
                 confirm_timeout_s: float = 25.0, call_margin_s: float = 60.0, retry_delay_s: float = 2.0,
                 keep_source: bool = False, deadline_passed: bool = False, sleep: Callable[[float], None] = time.sleep) -> HandoffEvent | None:
    """Up to `cfg.max_attempts` takeovers (each preceded by a look at the record), with the source pane exiting at the end
    of the turn that requested the handoff. The returned event, `handoff.succeeded` (the successor is confirmed and the source
    pane has exited) or `handoff.stuck` (no successor: the source runs on untouched and the operator is notified), is appended
    to `log` exactly once, after `handoff.takeover_started`. `started`: the chain's `handoff.takeover_started` is already in
    the log. `ready` is asked right before every call to herdr-handoff, after the look at the record; when it says no, nothing
    is called and None is returned with no terminal event: the chain goes on waiting, and the next call starts over.
    `attempts_made`: the calls the log already counts for this chain; only the rest of `cfg.max_attempts` is made."""
    chain = chain_id or handoff_id
    # Outside a repository there is nothing to push, and herdr-handoff refuses the close because git cannot vouch for the
    # directory: treat it as push-not-allowed, whose close is retried with the waiver once the successor is confirmed.
    push_allowed = push_allowed and not outside_repository(worktree)

    def event(name: str, *, colour: Colour | None = None, reason: str | None = None,
              view: RecordView | None = None, pane: str | None = None) -> HandoffEvent:
        """`successor_id` is the record's successor handoff id; the child's pane and session ride in their own fields."""
        view = view or RecordView(None, None, None, None)
        made = HandoffEvent(name, now_iso(), chain, ref.pane_id, ref.session_id, ref.harness, handoff_id, predecessor_id,
                            view.successor_id, colour, reason, context_pct, view.child_pane or pane,
                            view.child_session_id)
        log.append(made)
        if colour is Colour.GREEN:  # only a closed source may drop its subagents' record
            try:
                finish(ref.pane_id, env)
            except Exception:  # noqa: BLE001 - cleanup must not change the outcome
                pass
        return made

    # The note names the handoff and the pane it replaces, and says the pane exits at the end of its turn. It must not
    # offer ask/release: the source is taken over without `--keep-source`, so it is closing.
    note = first_prompt_note(handoff_id, ref.pane_id) if not keep_source and handoff.supports_successor_note() else None

    def source_agent(pane_agents: Sequence[AgentPane] | None) -> AgentPane | None:
        return next((a for a in pane_agents or [] if a.pane_id == ref.pane_id
                     and harness_for_agent_name(a.name) is ref.harness), None)  # never another harness's identity

    # The session that asked for the handoff, read before any takeover starts: a session that replaces it while the
    # successor is launched must not be recorded as the source a later release may close.
    before = source_agent(herdr.agents())
    asked_by = before.session if before else None

    def succeeded(view: RecordView, pane: str | None, *, kept: bool) -> HandoffEvent:
        if kept:  # recorded before the event: a crash in between leaves a record the next tick services
            listed = source_agent(herdr.agents())
            same = asked_by if listed is not None and listed.session == asked_by else None  # still that session, or unknown
            kept_store.write(store_root, kept_store.KeptSource(
                handoff_id, chain, ref.pane_id, ref.session_id, ref.harness.value, view.child_pane or pane,
                view.child_session_id, str(worktree), time.time(), dirty_allowed=not push_allowed,
                source_agent_session=same))
        made = HandoffEvent("handoff.succeeded", now_iso(), chain, ref.pane_id, ref.session_id, ref.harness, handoff_id,
                            predecessor_id, view.successor_id, Colour.GREEN, SOURCE_KEPT if kept else None, context_pct,
                            view.child_pane or pane, view.child_session_id)
        log.append(made)
        if not kept:
            try:
                finish(ref.pane_id, env)
            except Exception:  # noqa: BLE001
                pass
        return made

    def stuck(why: str, view: RecordView | None = None, pane: str | None = None) -> HandoffEvent:
        made = event("handoff.stuck", colour=Colour.RED, reason=why, view=view, pane=pane)
        herdr.notify("Handoff failed, session left running", f"pane {ref.pane_id} ({ref.harness.value}): {why}"[:300])
        return made

    if not started:
        event("handoff.takeover_started")
    exit_plan = adapter.exit_plan()
    timeout_s = confirm_timeout_s + call_margin_s
    last: str | None = None
    last_pane: str | None = None
    for attempt in range(max(cfg.max_attempts - attempts_made, 0)):
        if attempt:
            sleep(retry_delay_s)
        record = handoff.inspect(store_root, handoff_id)
        if record is None:  # an unreadable record says nothing: never launch on it
            return stuck(StuckReason.RECORD_UNREADABLE.value)
        view = record_view(record)
        if next_action(view) is not Action.LAUNCH:
            break
        if not ready():
            if deadline_passed:
                return stuck(deadline_reason(view), view, view.child_pane)
            return None
        if not keep_source and unsafe_waiver(worktree, push_allowed=push_allowed):
            current = record_view(handoff.inspect(store_root, handoff_id))
            if current.child_confirmed:
                if next_after_attempts(current) is Action.DONE:
                    return succeeded(current, current.child_pane, kept=False)
                return stuck(deadline_reason(current), current, current.child_pane)
            return stuck("source_dirty", view, view.child_pane)
        event("handoff.takeover_started", reason=ATTEMPT)  # counted in the log: a later call never exceeds `max_attempts`
        result = classify(handoff.takeover(store_root, handoff_id, parent_pane=ref.pane_id, worktree=worktree,
                                           exit_plan=exit_plan, allow_dirty=allow_dirty_source(
                                               keep_source=keep_source, push_allowed=push_allowed,
                                               confirmed=view.child_confirmed),
                                           confirm_timeout_s=confirm_timeout_s, keep_source=keep_source, timeout_s=timeout_s,
                                           successor_note=note))
        if result.status == "source_dirty" and not keep_source and not push_allowed and not view.child_confirmed:
            # A checkpoint may be local only. Re-read the confirmed record and tracked tree after
            # the slow launch, before retrying closure with the same child.
            current = record_view(handoff.inspect(store_root, handoff_id))
            if current.child_confirmed and current.child_pane and not unsafe_waiver(worktree, push_allowed=False):
                if not ready():
                    if deadline_passed:
                        return stuck(deadline_reason(current), current, current.child_pane)
                    return None
                result = classify(handoff.takeover(
                    store_root, handoff_id, parent_pane=ref.pane_id, worktree=worktree,
                    exit_plan=exit_plan, allow_dirty=True, confirm_timeout_s=confirm_timeout_s,
                    keep_source=False, timeout_s=timeout_s))
        if note is not None and result.outcome is not Outcome.CLOSED and "--successor-note" in (result.reason or ""):
            note = None  # the note made the typed command too long: the next attempt goes without it
        if result.outcome is Outcome.CLOSED:
            return succeeded(record_view(handoff.inspect(store_root, handoff_id)), result.child_pane, kept=False)
        if result.outcome is Outcome.KEPT and keep_source:
            return succeeded(record_view(handoff.inspect(store_root, handoff_id)), result.child_pane, kept=True)
        if result.outcome is Outcome.KEPT:
            # The successor is confirmed but the source is still open, which `keep_source=False` does not plan for
            # (herdr-handoff could not send the exit text). Retrying cannot help: a second takeover reuses the
            # recorded child and would not close the source either. Leave the chain for post-loop resolution, which
            # reports the successor as live and names the source as still open.
            last = result.reason or last  # keep herdr-handoff's refusal text for the SOURCE_NOT_CLOSED_SUCCESSOR_LIVE detail
            last_pane = result.child_pane or last_pane
            break
        last, last_pane = result.reason, result.child_pane or last_pane
        if not retry_can_help(result):
            break
    record = handoff.inspect(store_root, handoff_id)
    if record is None:
        return stuck(stuck_reason(StuckReason.RECORD_UNREADABLE, None, last), pane=last_pane)
    view = record_view(record)
    pane = view.child_pane or last_pane
    match next_after_attempts(view):
        case Action.DONE:
            return succeeded(view, pane, kept=False)
        case Action.SUCCESSOR_LIVE:
            if keep_source:
                return succeeded(view, pane, kept=True)
            # The child is proven live but the record never reached a closed phase, so the source pane is still
            # open. Report it as stuck with SOURCE_NOT_CLOSED_SUCCESSOR_LIVE: the successor is running, only the
            # close failed, and events.source_is_handed_off treats that as a handoff that happened. `detail` is the
            # descriptive message and `last` is the previous refusal, in that order.
            return stuck(stuck_reason(StuckReason.SOURCE_NOT_CLOSED_SUCCESSOR_LIVE,
                                      f"successor {view.successor_id or 'unknown'} is live in {pane or 'an unknown pane'}, "
                                      f"but the record reached phase {view.phase or 'none'} instead of a closed one; "
                                      f"the source pane was left open",
                                      last),
                         view, pane)
        case Action.STUCK:
            return stuck(stuck_reason(StuckReason.SUCCESSOR_WITHOUT_TAKEOVER, view.successor_id, last), view, pane)
        case Action.LAUNCH_UNKNOWN:
            return stuck(stuck_reason(StuckReason.LAUNCH_STATE_UNKNOWN, "a takeover ended before recording its pane",
                                      last), view, pane)
        case _:
            return stuck(stuck_reason(StuckReason.TAKEOVER_FAILED_SOURCE_KEPT, None, last), view, pane)
