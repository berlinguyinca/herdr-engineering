"""A handed-off session stays open for questions: telling it and its successor so, asking it, releasing it, timing it out.

This module services kept sources: sources that a takeover confirmed a successor for but left open for follow-up questions.
A kept source is represented by a record in `<store>/kept/<handoff-id>.json` (the source pane, session, harness, successor
pane, worktree, and timestamp). The controller's tick loop calls `service_kept` on every tick, which walks every record and:

1. puts the source in answer-only mode (pi: the control socket's `handoff` op; any harness without it: a typed notice),
2. tells the successor the exact commands to ask the source follow-up questions and to release it,
3. closes nothing. The successor ends it with `herdr-eng handoff release <id>` (the `release_source` below, which reruns
   `herdr-handoff takeover` without `--keep-source`: the same dirty-worktree guard and exit-then-close path as a plain
   takeover), or after `source_keep_hours` without a question or a release the operator is notified and the source is
   closed only when its worktree is clean.

**Current status**: nothing writes kept records. The controller's `run_takeover` never passes `kept=True`, so the
`kept_store.write` call in `succeeded(kept=True)` is unreachable. The lifecycle code and the CLI commands (`ask`, `release`)
remain for a future manual-keep path or for reading old logs, but they are not exercised by any current workflow.

`ask_source` is the other half: pi answers over its control socket (`ask`, retried while it is `busy`); every other harness,
and a pi without the op, is prompted through Herdr and its answer is read from the pane between two marker lines.
"""
from __future__ import annotations

import re
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..handoff_adapters import adapter_for, pi_control
from ..handoff_adapters.base import READY_STATUSES, Harness
from ..handoff_subagent_gate import finish
from ..handoff_subagent_registry import status as subagent_status
from . import kept as kept_store
from .config import ControllerConfig
from .events import EventLog, HandoffEvent, iso
from .handoff_cli import HandoffCli
from .herdr_cli import AgentPane, HerdrCli, PromptResult
from .takeover import Outcome, classify

QUESTION_TAG = "HANDOFF QUESTION"
_RETRY_IDLE_CLOSE_S = 3600.0  # the idle timeout tries to close a source at most this often


def ask_command(handoff_id: str) -> str:
    return f'herdr-eng handoff ask {handoff_id} "<question>"'


def release_command(handoff_id: str) -> str:
    return f"herdr-eng handoff release {handoff_id}"


def successor_notice(kept: kept_store.KeptSource) -> str:
    """Typed to the successor after it is confirmed: who the source is and the two commands that talk to it."""
    return (f"HANDOFF Q&A: you took over handoff {kept.handoff_id} from session {kept.source_session_id or 'unknown'} in pane "
            f"{kept.source_pane}, which is still running and only answers questions. Read the briefing, then ask it anything "
            f"unclear, as many questions as you need: {ask_command(kept.handoff_id)}. When you have what you need, release it "
            f"(this closes the old pane): {release_command(kept.handoff_id)}")


def source_notice(kept: kept_store.KeptSource) -> str:
    """Typed to a source that has no control socket: it handed off and now only answers."""
    return (f"HANDOFF DONE: your work was handed off (handoff {kept.handoff_id}) to the session in pane "
            f"{kept.successor_pane or 'unknown'}. Do not edit files, run commands or start new work. Stay open only to answer "
            f"messages that start with \"{QUESTION_TAG}\", from your own context, briefly. You are closed when the successor "
            "releases you.")


def question_text(question_id: str, question: str) -> str:
    return (f"{QUESTION_TAG} {question_id} from the successor session: {question}\n"
            f"Answer from your own context. Put the answer between a line ANSWER-BEGIN {question_id} and a line "
            f"ANSWER-END {question_id}. Do not run commands or edit files.")


def parse_answer(screen: str, question_id: str) -> str | None:
    """The text between the two marker lines of the LAST answer to this question (the prompt itself names the markers in a
    sentence, never alone on a line); None when the end marker is not there yet."""
    found = None
    for match in re.finditer(rf"^[ \t]*ANSWER-BEGIN {re.escape(question_id)}[ \t]*$\n(.*?)^[ \t]*ANSWER-END {re.escape(question_id)}[ \t]*$",
                             screen, re.S | re.M):
        found = match.group(1)
    return found.strip() if found is not None else None


def tail_after_question(screen: str, question_id: str) -> str:
    """Fallback when the source answered without the markers: everything after its echo of the question."""
    head = f"{QUESTION_TAG} {question_id}"
    at = screen.rfind(head)
    if at < 0:
        return ""
    lines = screen[at:].splitlines()[1:]
    kept = [line for line in lines if line.strip() and not set(line.strip()) <= {"─", "│"}
            and not line.lstrip(" ●").startswith("Answer from your own context")]  # our own instruction line, echoed
    return "\n".join(kept).strip()


# --- events ---------------------------------------------------------------------------------------------------------

def emit(log: EventLog, kept: kept_store.KeptSource, name: str, reason: str | None, now: float) -> None:
    log.append(HandoffEvent(name, iso(now), kept.chain_id, kept.source_pane, kept.source_session_id, Harness(kept.harness),
                            kept.handoff_id, None, None, None, reason, None, kept.successor_pane, kept.successor_session_id))


def notify(herdr: HerdrCli, log: EventLog, kept: kept_store.KeptSource, title: str, body: str, reason: str, now: float) -> None:
    """Tell the operator (event first: it is the record; the Herdr notification may fail)."""
    emit(log, kept, "handoff.notified", f"{reason}: {body}"[:300], now)
    herdr.notify(title, body[:300])


# --- marking the source, telling the successor ------------------------------------------------------------------------

def mark_source(kept: kept_store.KeptSource, herdr: HerdrCli, env: Mapping[str, str]) -> str | None:
    """Put the source in answer-only mode; the way it was done (`pi_socket`, `typed_notice`) or None when it could not be yet."""
    if kept.harness == Harness.PI.value and pi_control.supports_handoff_ops(pi_control.status(kept.source_session_id, env)):
        successor = {k: v for k, v in (("paneId", kept.successor_pane), ("sessionId", kept.successor_session_id),
                                       ("handoffId", kept.handoff_id)) if v}
        if pi_control.mark_handoff(kept.source_session_id, "handed_off", env, successor=successor).ok:
            return "pi_socket"
    if herdr.agent_status(kept.source_pane) in READY_STATUSES and herdr.prompt(kept.source_pane, source_notice(kept)) is PromptResult.SENT:
        return "typed_notice"
    return None


def service_kept(store_root: Path, cfg: ControllerConfig, herdr: HerdrCli, handoff: HandoffCli, log: EventLog,
                 panes: Sequence[AgentPane], env: Mapping[str, str], now: float,
                 tried: dict[str, float] | None = None) -> None:
    """One tick over the kept sources: mark, tell the successor, notice a source that is gone, apply the idle timeout.
    Nothing here raises for one source's failure; `tried` throttles the retry of a step that could not be done yet."""
    listed = {p.pane_id: p for p in panes}
    tried = tried if tried is not None else {}
    for kept in kept_store.all_kept(store_root):
        try:
            _service_one(store_root, cfg, herdr, handoff, log, listed, env, now, kept, tried)
        except Exception:  # noqa: BLE001 - one source's trouble never stops the others
            continue


def _throttled(tried: dict[str, float], key: str, now: float, every_s: float = 30.0) -> bool:
    if now - tried.get(key, -every_s) < every_s:
        return True
    tried[key] = now
    return False


def _service_one(store_root: Path, cfg: ControllerConfig, herdr: HerdrCli, handoff: HandoffCli, log: EventLog,
                 listed: Mapping[str, AgentPane], env: Mapping[str, str], now: float, kept: kept_store.KeptSource,
                 tried: dict[str, float]) -> None:
    if kept.source_pane not in listed:  # closed by hand, by a release elsewhere, or its harness ended
        emit(log, kept, "handoff.released", "source_gone", now)
        kept_store.remove(store_root, kept.handoff_id)
        return
    if source_identity_problem(kept, listed[kept.source_pane]):  # another session took the pane: nothing to tell or close
        emit(log, kept, "handoff.released", "source_replaced", now)
        kept_store.remove(store_root, kept.handoff_id)
        return
    if not kept.source_marked and not _throttled(tried, f"mark:{kept.handoff_id}", now):
        how = mark_source(kept, herdr, env)
        if how is not None:
            kept = kept_store.update(store_root, kept.handoff_id, source_marked=True) or kept
            emit(log, kept, "handoff.source_kept", how, now)
    child = listed.get(kept.successor_pane or "")
    if (not kept.successor_told and kept.last_ask_at is None and child is not None and child.status in READY_STATUSES
            and _successor_is_recorded_session(kept, child, log, tried, now)
            and not _throttled(tried, f"tell:{kept.handoff_id}", now)
            and herdr.prompt(child.pane_id, successor_notice(kept)) is PromptResult.SENT):
        kept = kept_store.update(store_root, kept.handoff_id, successor_told=True) or kept
    if now - kept.idle_since() < cfg.source_keep_hours * 3600:
        return
    _idle_timeout(store_root, herdr, handoff, log, env, now, kept, cfg)


def _successor_is_recorded_session(kept: kept_store.KeptSource, child: AgentPane, log: EventLog, tried: dict[str, float],
                                   now: float) -> bool:
    """The notice is typed only into the successor that was confirmed: the pane must show the recorded successor session.
    A different session, or no session in the pane when one was recorded, gets nothing typed; the skip is logged at most
    once an hour. A record without a successor session id (herdr-handoff did not report one) has nothing to compare: the
    notice goes to the confirmed successor pane as before."""
    if not kept.successor_session_id or child.session == kept.successor_session_id:
        return True
    if not _throttled(tried, f"skip:{kept.handoff_id}", now, 3600.0):
        emit(log, kept, "handoff.notified", f"successor_notice_skipped: pane {child.pane_id} shows "
             f"{child.session or 'no session'}, recorded {kept.successor_session_id or 'none'}", now)
    return False


def _idle_timeout(store_root: Path, herdr: HerdrCli, handoff: HandoffCli, log: EventLog, env: Mapping[str, str], now: float,
                  kept: kept_store.KeptSource, cfg: ControllerConfig) -> None:
    """Nobody asked or released for `source_keep_hours`: tell the operator once, then close the source only when it is clean."""
    if kept.idle_try_at is not None and now - kept.idle_try_at < _RETRY_IDLE_CLOSE_S:
        return
    hours = cfg.source_keep_hours
    if kept.idle_notified_at is None:
        notify(herdr, log, kept, "Handoff source still open",
               f"pane {kept.source_pane} was handed off to {kept.successor_pane} {hours:g}h ago with no question or release "
               f"({kept.handoff_id}); closing it if its worktree is clean", "source_idle_timeout", now)
    kept = kept_store.update(store_root, kept.handoff_id, idle_try_at=now, idle_notified_at=kept.idle_notified_at or now) or kept
    if now - kept.idle_since() < hours * 3600:  # the fresh record has an ask this tick's copy did not: not idle after all
        return
    done = release_source(store_root, kept.handoff_id, force=False, handoff=handoff, herdr=herdr, env=env, log=log,
                          reason="idle_timeout", now=now, honour_recorded=False,
                          authorised_last_ask_at=kept.last_ask_at)
    if not done.ok:
        notify(herdr, log, kept, "Handoff source kept open",
               f"pane {kept.source_pane} was not closed: {done.reason or done.status}. Commit or push, then "
               f"`{release_command(kept.handoff_id)}` (add --force to discard)", "source_idle_kept", now)


# --- release --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ReleaseResult:
    ok: bool
    status: str  # herdr-handoff's status word (`source_closed`, `source_dirty`, ...) or `not_found`
    reason: str = ""


def release_source(store_root: Path, handoff_id: str, *, force: bool, handoff: HandoffCli, herdr: HerdrCli,
                   env: Mapping[str, str], log: EventLog, reason: str = "released", now: float | None = None,
                   confirm_timeout_s: float = 25.0, idle_wait_s: float = 60.0, honour_recorded: bool = True,
                   authorised_last_ask_at: float | None = None) -> ReleaseResult:
    """Ask the source harness to exit and close its pane (and terminal) through `herdr-handoff takeover` without
    `--keep-source`: its `source_dirty` guard refuses a worktree with uncommitted or unpushed work unless `force`, or (a
    release the operator asked for, `honour_recorded`) unless the controller could not push, so unpushed commits are in the
    briefing instead. The idle timeout never relies on that: it closes only a clean source, and only while the record still
    shows the last ask (`authorised_last_ask_at`) that the timeout's decision was made on."""
    kept = kept_store.read(store_root, handoff_id)
    if kept is None:
        return ReleaseResult(False, "not_found", f"no kept source for {handoff_id}")
    listed = herdr.agents()
    if listed is None:
        return ReleaseResult(False, "herdr_unavailable", "herdr could not list its agents; nothing was closed")
    problem = source_identity_problem(kept, next((a for a in listed if a.pane_id == kept.source_pane), None))
    if problem:
        return ReleaseResult(False, "source_replaced", problem)
    live = subagent_status(kept.source_pane, env).live
    if live and not force:  # closing the pane would kill them; a kept source may still run subagents
        return ReleaseResult(False, "subagents_running", f"{live} subagent(s) of pane {kept.source_pane} are still running; "
                             "wait for them, or pass --force")
    plan = adapter_for(Harness(kept.harness)).exit_plan()
    if not herdr.wait_idle(kept.source_pane, idle_wait_s):  # the exit text is typed only into a pane that is not mid-answer
        return ReleaseResult(False, "source_busy", f"pane {kept.source_pane} is still working; release it once it is idle")
    fresh = kept_store.read(store_root, handoff_id)
    if fresh is None:
        return ReleaseResult(False, "not_found", f"{handoff_id} was released or dropped meanwhile")
    if not honour_recorded and fresh.last_ask_at != authorised_last_ask_at:  # the idle timeout: an ask after its decision keeps it
        return ReleaseResult(False, "asked_meanwhile", "the successor asked after the idle timeout decided; the source stays")
    # The wait was long: who holds the pane and what runs in it can have changed since the checks above. Check again,
    # right before the closing takeover.
    listed = herdr.agents()
    if listed is None:
        return ReleaseResult(False, "herdr_unavailable", "herdr could not list its agents; nothing was closed")
    problem = source_identity_problem(fresh, next((a for a in listed if a.pane_id == fresh.source_pane), None))
    if problem:
        return ReleaseResult(False, "source_replaced", problem)
    live = subagent_status(fresh.source_pane, env).live
    if live and not force:
        return ReleaseResult(False, "subagents_running", f"{live} subagent(s) of pane {fresh.source_pane} are still running; "
                             "wait for them, or pass --force")
    # A controller that could not push leaves unpushed commits, which the briefing records; an uncommitted edit is never waived.
    waive = force or (honour_recorded and kept.dirty_allowed and not uncommitted_changes(Path(kept.worktree)))
    timeout_s = confirm_timeout_s + plan.process_end_timeout_s + 60.0
    result = classify(handoff.takeover(store_root, handoff_id, parent_pane=kept.source_pane, worktree=Path(kept.worktree),
                                       exit_plan=plan, allow_dirty=waive, confirm_timeout_s=confirm_timeout_s,
                                       keep_source=False, timeout_s=timeout_s))
    when = time.time() if now is None else now
    if result.outcome is Outcome.CLOSED:
        emit(log, kept, "handoff.released", reason + (" (force)" if force else ""), when)
        kept_store.remove(store_root, handoff_id)
        try:
            finish(kept.source_pane, env)  # the closed pane's subagent record
        except Exception:  # noqa: BLE001 - cleanup must not change the outcome
            pass
        return ReleaseResult(True, "source_closed")
    return ReleaseResult(False, result.status or "failed", result.reason)


def source_identity_problem(kept: kept_store.KeptSource, pane: AgentPane | None) -> str | None:
    """Why the pane may no longer hold the kept source, or None: no agent there, another harness, or (when herdr reported
    one both times) another agent session. A release must never close a session that replaced the kept one."""
    if pane is None:
        return f"pane {kept.source_pane} runs no agent herdr can see; nothing was closed"
    if harness_for_name(pane.name) is not Harness(kept.harness):
        return f"pane {kept.source_pane} now runs {pane.name or 'another program'}, not the kept {kept.harness} session"
    if kept.source_agent_session and pane.session and pane.session != kept.source_agent_session:
        return f"pane {kept.source_pane} holds another {kept.harness} session than the one that handed off"
    return None


def uncommitted_changes(worktree: Path) -> bool:
    """True when tracked files differ from HEAD, or git cannot tell (then nothing is waived)."""
    try:
        done = subprocess.run(["git", "-C", str(worktree), "status", "--porcelain", "--untracked-files=no"],
                              capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return True
    return done.returncode != 0 or bool(done.stdout.strip())


# --- ask ------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class AskResult:
    ok: bool
    answer: str = ""
    via: str = ""  # `pi_socket` or `pane`
    error: str = ""


def _ask_pi(kept: kept_store.KeptSource, question: str, env: Mapping[str, str], timeout_s: float,
            sleep: Callable[[float], None], clock: Callable[[], float], backoff_s: float) -> AskResult | None:
    """Over pi's control socket; None when this pi cannot be asked that way (no socket, or an older build)."""
    if not pi_control.supports_handoff_ops(pi_control.status(kept.source_session_id, env)):
        return None
    deadline = clock() + timeout_s
    delay = backoff_s
    while True:
        done = pi_control.ask(kept.source_session_id, question, env, timeout_s=max(1.0, deadline - clock()))
        if done.ok:
            return AskResult(True, done.answer or "", "pi_socket")
        if done.error == pi_control.BUSY:
            if clock() + delay >= deadline:
                return AskResult(False, via="pi_socket", error="busy: the source stayed busy until the timeout")
            sleep(delay)  # busy means: retry later, with a growing pause
            delay = min(delay * 2, 10.0)
            continue
        if done.error == "unreachable":
            return None
        return AskResult(False, via="pi_socket", error=done.error or "error")


def _ask_pane(kept: kept_store.KeptSource, question: str, herdr: HerdrCli, timeout_s: float,
              sleep: Callable[[float], None], clock: Callable[[], float], poll_s: float) -> AskResult:
    """By typing the question into the source's pane and reading the answer between its marker lines."""
    qid = uuid.uuid4().hex[:8]
    deadline = clock() + timeout_s
    text = question_text(qid, question)
    while True:  # the source may be mid-answer to someone else, or blocked on a dialog: wait for it, bounded
        pane = next((a for a in herdr.agents() or [] if a.pane_id == kept.source_pane), None)
        problem = source_identity_problem(kept, pane)
        if problem:  # checked on every look, right before typing: never into a session that replaced the kept one
            return AskResult(False, via="pane", error=problem)
        if pane is not None and pane.status in READY_STATUSES:
            sent = herdr.prompt(kept.source_pane, text)
            if sent is PromptResult.SENT:
                break
        if clock() >= deadline:
            return AskResult(False, via="pane", error="the source pane was never ready for a question")
        sleep(poll_s)
    while clock() < deadline:
        sleep(poll_s)
        screen = herdr.read_recent(kept.source_pane)
        answer = parse_answer(screen, qid)
        if answer is not None:
            return AskResult(True, answer, "pane")
        if herdr.agent_status(kept.source_pane) in READY_STATUSES and f"{QUESTION_TAG} {qid}" in screen:
            fallback = tail_after_question(screen, qid)  # idle again, no markers: what it printed after the question
            if fallback:
                return AskResult(True, fallback, "pane")
    return AskResult(False, via="pane", error="timeout: the source did not answer in time")


def ask_source(store_root: Path, kept: kept_store.KeptSource, question: str, *, herdr: HerdrCli, env: Mapping[str, str],
               log: EventLog | None = None, timeout_s: float = 600.0, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic, backoff_s: float = 0.5, poll_s: float = 1.0) -> AskResult:
    """One question to a kept source. Records the ask (it restarts the idle timeout) before and after."""
    if len(question.encode()) > pi_control.MAX_TEXT_BYTES:
        return AskResult(False, error=f"the question is over {pi_control.MAX_TEXT_BYTES} bytes")
    if kept.handoff_id:
        kept_store.update(store_root, kept.handoff_id, last_ask_at=time.time())
        if log is not None:
            emit(log, kept, "handoff.asked", question[:200], time.time())
    result = None
    if kept.harness == Harness.PI.value:
        result = _ask_pi(kept, question, env, timeout_s, sleep, clock, backoff_s)
    if result is None:
        result = _ask_pane(kept, question, herdr, timeout_s, sleep, clock, poll_s)
    if kept.handoff_id:
        kept_store.update(store_root, kept.handoff_id, last_ask_at=time.time())
    return result


# --- the two commands -----------------------------------------------------------------------------------------------

RECORD_WAIT_S = 30.0  # the successor's first prompt names the commands before the controller has written the record


def wait_for_record(store_root: Path, handoff_id: str, wait_s: float = RECORD_WAIT_S,
                    sleep: Callable[[float], None] = time.sleep) -> kept_store.KeptSource | None:
    """The kept record of a handoff id, waiting up to `wait_s` for one that is being published (the takeover writes it right
    after the successor is confirmed, and the successor may already be running the command)."""
    deadline = time.monotonic() + wait_s
    while True:
        found = kept_store.read(store_root, handoff_id)
        if found is not None or not handoff_id.startswith("handoff_") or time.monotonic() >= deadline:
            return found
        sleep(0.5)


def _resolve(store_root: Path, target: str, herdr: HerdrCli, env: Mapping[str, str]) -> kept_store.KeptSource | None:
    """The kept source for a handoff id or a source pane; a pane that is not a recorded source still works when its agent is
    one of the managed harnesses (no handoff id then: nothing to update, and no release)."""
    found = kept_store.find_by_source_pane(store_root, target) or wait_for_record(store_root, target)
    if found is not None:
        return found
    agents = herdr.agents() or []
    pane = next((p for p in agents if p.pane_id == target), None)
    harness = harness_for_name(pane.name) if pane else None
    if pane is None or harness is None:
        return None
    ref = adapter_for(harness).locate(pane.pane_id, pane.cwd) if pane.cwd else None
    return kept_store.KeptSource("", "", pane.pane_id, ref.session_id if ref else None, harness.value, None, None,
                                 str(pane.cwd or ""), time.time())


def harness_for_name(name: str | None) -> Harness | None:
    from .herdr_cli import harness_for_agent_name
    return harness_for_agent_name(name)


def _out(as_json: bool, ok: bool, text: str, **extra: object) -> None:
    import json
    import sys
    if as_json:
        print(json.dumps({"ok": ok, **extra}))
    else:
        print(text, file=sys.stdout if ok else sys.stderr)


def ask_for_cli(env: Mapping[str, str], target: str, question: str, timeout_s: float, as_json: bool) -> int:
    """`herdr-eng handoff ask`: prints the answer; exit 0 answered, 1 not answered (busy to the end, timeout, ...), 2 unknown source."""
    from .store import shared_store_root
    store = shared_store_root(env)
    herdr = HerdrCli(env=dict(env))
    kept = _resolve(store, target, herdr, env)
    if kept is None:
        _out(as_json, False, f"no kept source for {target!r} (a handoff id, or the pane of a session that is still running)", error="not_found")
        return 2
    result = ask_source(store, kept, question, herdr=herdr, env=env, log=EventLog(store), timeout_s=timeout_s)
    if result.ok:
        _out(as_json, True, result.answer, answer=result.answer, via=result.via)
        return 0
    _out(as_json, False, f"no answer: {result.error}", error=result.error, via=result.via)
    return 1


def release_for_cli(env: Mapping[str, str], handoff_id: str, force: bool, as_json: bool) -> int:
    """`herdr-eng handoff release`: exit 0 released, 1 refused (`source_dirty`: commit or push, or `--force`), 2 unknown handoff."""
    from .store import shared_store_root
    store = shared_store_root(env)
    wait_for_record(store, handoff_id)
    done = release_source(store, handoff_id, force=force, handoff=HandoffCli(env=dict(env)), herdr=HerdrCli(env=dict(env)),
                          env=env, log=EventLog(store))
    if done.ok:
        _out(as_json, True, f"released {handoff_id}: the source pane is closed", status=done.status)
        return 0
    hint = " Commit or push the work (git -C <worktree> status), then release again, or pass --force to close anyway." \
        if done.status == "source_dirty" else ""
    _out(as_json, False, f"not released ({done.status}): {done.reason}.{hint}", status=done.status, reason=done.reason)
    return 2 if done.status == "not_found" else 1
