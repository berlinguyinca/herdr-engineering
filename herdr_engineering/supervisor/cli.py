"""`herdr-eng supervisor`: read-only fleet view and (only with --apply) policy-approved key sending.

Exit codes: 0 ok; 2 invalid policy or usage; 3 no machine could be queried; 4 pane not found."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..attention import AttentionCenter
from ..stop_gate import StopGate
from . import audit as audit_mod
from .act import PEER_BURNING, ActOutcome, ActResult, EscalationLedger, act, refresher
from .ci_cache import CiCache
from .ci_watch import CiReader, LiveCiReader, TimingReader, collect_targets, render_ci, watch_ci
from .conflicts import render_conflicts, scan_conflicts
from .context import DEFAULT_TTL_S, ContextStore, branch_of_pane, load_context
from .control import DEFAULT_CYCLE_S, HEARTBEAT_CYCLES, Control, SendGate, pid_alive
from .digest import DEFAULT_SINCE_S, build_digest, cached_contexts, parse_duration, render_markdown
from .dispatch import (
    _IDENT,
    DispatchError,
    DispatchPlan,
    GitWorktreeSink,
    HerdrLaunchSink,
    build_plan,
    pane_room,
    run_plan,
    validate_goal,
)
from .drift import DEFAULT_MIN_PROMPTS, DEFAULT_THRESHOLD, DEFAULT_WINDOW, scan_drift
from .human import DEFAULT_PROBE_S, DEFAULT_QUIET_S, HumanGuard
from .learn import (
    PROPOSAL_PREFIX,
    ProposalRefused,
    ProposalStore,
    apply_proposal,
    learn_report,
    record_takeovers,
    render_learn,
)
from .ledger import PricingError, build_ledger, load_pricing, render_ledger
from .limits import LimitGuard
from .models import (
    LOCAL_MACHINE,
    STALL_KINDS,
    ContextRecord,
    Finding,
    Harness,
    PaneRef,
    PromptKind,
    Verdict,
)
from .notify import EscalationNotifier, default_notifier
from .peer import Granted, PeerError, PeerInbox, Pending, Request, approvers_file
from .permsync import DirSource, SshSource, build_permsync_plan, load_canonical
from .placement import (
    DEFAULT_MAX_PANES,
    Ranked,
    Requirement,
    ShellProbeRunner,
    capacity_dict,
    choose_machine,
    collect,
    read_quarantined,
)
from .policy import (
    PROTECTED_PATH,
    DispatchPolicy,
    Limits,
    Policy,
    PolicyError,
    init_user_policy,
    load_policy,
    resolve_policy_path,
    user_policy_file,
)
from .restart import (
    HANDLED_KINDS,
    HerdrRestartSink,
    RestartError,
    RestartPlan,
    build_restart_plan,
    read_durability,
    run_restart_plan,
)
from .scan import HerdrFleet, ScanResult, StallTracker, evaluate, scan_panes
from .state import JOURNAL, Followups, build_state, render_brief, render_journal

EXIT_OK = 0
EXIT_POLICY = 2
EXIT_NO_FLEET = 3
EXIT_NO_PANE = 4
EXIT_USAGE = 2
DEFAULT_STALL_MINUTES = 20.0
NOTIFY_RESULTS = frozenset({ActResult.ESCALATED, ActResult.BREAKER_OPEN})


@dataclass
class Services:
    fleet: Any
    state: Path
    load_context: Callable[[PaneRef], ContextRecord | None] = load_context
    branch_of_pane: Callable[[PaneRef], str | None] = branch_of_pane
    clock: Callable[[], float] = time.time
    pid: Callable[[], int] = os.getpid
    probe_runner: Any = None
    notifier: EscalationNotifier | None = None
    home: Path | None = None  # where claude/pi/codex transcripts live; None skips the token ledger
    ci_reader: CiReader | None = None  # read-only gh/Woodpecker reader; None means the live one
    launch_sink: Any = None  # dispatch LaunchSink; None means the real herdr CLI
    worktree_sink: Any = None  # dispatch WorktreeSink; None means real `git worktree add`
    config_sources: Callable[[str], Any] | None = None  # permsync: machine -> read-only ConfigSource; None means ssh
    approvers_file: Path | None = None  # owner-controlled peer-approver allowlist; None switches peer approvals off


def default_services() -> Services:
    state = audit_mod.state_dir()
    return Services(fleet=HerdrFleet(), state=state, notifier=default_notifier(state), home=Path.home(),
                    approvers_file=approvers_file())


def _finding_dict(f: Finding) -> dict[str, Any]:
    return {"pane": f.pane.key, "agent": f.pane.agent, "cwd": f.pane.cwd, "kind": f.kind.value,
            "verdict": f.verdict.value, "rule_id": f.rule_id, "reason": f.reason, "action": f.action,
            "proposed_keys": list(f.proposed_keys), "excerpt": f.excerpt,
            "recommended": f.recommended.value if f.recommended else None,
            "remediation": f.remediation.value if f.remediation else None,
            "excerpt_hash": audit_mod.excerpt_hash(f.excerpt),
            "context": asdict(f.context) if f.context else None}


def _collect(args, svc: Services) -> tuple[ScanResult, list[Finding], Policy] | int:
    try:
        policy = load_policy(args.policy)
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return EXIT_POLICY
    machines = list(args.machine) if args.machine else None
    if machines is None:
        machines = [LOCAL_MACHINE]
        try:
            machines += [m for m in svc.fleet.machines() if m != LOCAL_MACHINE]
        except Exception as exc:
            print(f"cannot list machines: {exc}", file=sys.stderr)
    stall = StallTracker(svc.state / "stall.json")
    result = scan_panes(svc.fleet, svc.fleet, machines, stall, args.stall_minutes)
    if not result.panes and result.errors and all(m in result.errors for m in machines):
        print("no machine could be queried: " + "; ".join(f"{k}: {v}" for k, v in result.errors.items()),
              file=sys.stderr)
        return EXIT_NO_FLEET
    store = ContextStore(svc.state / "context", ttl_s=args.context_ttl, loader=svc.load_context)
    context_for = None if args.no_context else store.get
    branch_for = None if args.no_context else svc.branch_of_pane
    return result, evaluate(result.panes, policy, context_for, branch_for=branch_for, clock=svc.clock), policy


def _summary(result: ScanResult, findings: list[Finding]) -> dict[str, Any]:
    return {"panes_read": len(result.panes), "working_skipped": result.working_skipped,
            "by_kind": dict(Counter(f.kind.value for f in findings)),
            "by_verdict": dict(Counter(f.verdict.value for f in findings)), "errors": result.errors}


def _table(findings: list[Finding]) -> str:
    rows = [("PANE", "AGENT", "KIND", "VERDICT", "RULE", "ACTION")]
    for f in findings:
        rows.append((f.pane.key, f.pane.agent, f.kind.value, f.verdict.value, f.rule_id,
                     (f.action or "-").replace("\n", " ⏎ ")[:60]))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in rows)


def _cmd_scan(args, svc: Services) -> int:
    got = _collect(args, svc)
    if isinstance(got, int):
        return got
    result, findings, _ = got
    audit = audit_mod.AuditLog(svc.state / "audit.jsonl")
    for f in findings:
        if f.verdict is not Verdict.IGNORE:
            audit.record_finding(f)
    if args.json:
        print(json.dumps({"summary": _summary(result, findings),
                          "findings": [_finding_dict(f) for f in findings]}, indent=1))
    else:
        shown = findings if args.all else [f for f in findings if f.verdict is not Verdict.IGNORE]
        print(_table(shown) if shown else "nothing is waiting")
        print(f"\n{json.dumps(_summary(result, findings))}")
    return EXIT_OK


def _note_takeovers(svc: Services, result: ScanResult, findings: list[Finding], audit: audit_mod.AuditLog) -> None:
    """Remember escalated prompts a human answered themselves. Best effort: it never fails a cycle."""
    try:
        live = {(f.pane.key, audit_mod.excerpt_hash(f.excerpt)) for f in findings}
        record_takeovers(svc.fleet, result.listed, svc.state, audit.read(), live, svc.clock(), unread=result.errors)
    except Exception:
        return


def _peer_inbox(svc: Services, policy: Policy, audit: audit_mod.AuditLog) -> PeerInbox | None:
    """The peer inbox, or None when the owner has not set up an approvers file (peer approvals stay off)."""
    if svc.approvers_file is None or not svc.approvers_file.exists():
        return None
    return PeerInbox(svc.state / "peer", svc.approvers_file, audit, ttl_s=policy.peer.ttl_s, clock=svc.clock)


def _request_row(inbox: PeerInbox, r: Request) -> dict[str, Any]:
    marker = inbox.done(r.id)
    state = marker.get("state") if marker else ("expired" if inbox._clock() >= r.expires else "open")
    return {**r.to_json(), "state": state}


def _cmd_approvals(args, svc: Services) -> int:
    """Peer approvals from another session: list, show, approve, deny, pending. Never sends keys itself."""
    if svc.approvers_file is None:
        print("peer approvals are off: no approvers file is configured", file=sys.stderr)
        return EXIT_USAGE
    inbox = PeerInbox(svc.state / "peer", svc.approvers_file, audit_mod.AuditLog(svc.state / "audit.jsonl", svc.clock),
                      clock=svc.clock)
    cmd = args.approvals_command
    try:
        inbox.ensure()
        if cmd in ("list", "pending"):
            rows = [_request_row(inbox, r) for r in inbox.requests()]
            if cmd == "pending":
                rows = [r for r in rows if r["state"] == "open"]
            if args.json:
                print(json.dumps(rows, indent=1))
            else:
                for r in rows:
                    print(f"{r['id']}  {r['state']:9}  {r['pane']}  hash {r['action_hash'][:12]}  {r['action'][:80]}")
                if not rows:
                    print("no requests")
            return EXIT_OK
        request = inbox.request(args.id)
        if request is None:
            print(f"no request {args.id}", file=sys.stderr)
            return EXIT_NO_PANE
        if cmd == "show":
            print(json.dumps(_request_row(inbox, request), indent=1))
            return EXIT_OK
        if cmd == "approve" and not args.hash:
            print(json.dumps(_request_row(inbox, request), indent=1), file=sys.stderr)
            print("approve needs --hash <action_hash> of exactly the action you read above", file=sys.stderr)
            return EXIT_USAGE
        path = inbox.respond(args.id, "approve" if cmd == "approve" else "deny", args.by, args.hash or "")
        print(f"{cmd} recorded for {args.id} by {args.by} ({path.name}); the supervisor loop applies it, once, after its own checks")
        return EXIT_OK
    except (PeerError, OSError) as exc:
        print(f"approvals refused: {exc}", file=sys.stderr)
        return EXIT_USAGE


def _run_once(args, svc: Services, attention: AttentionCenter,
              cycle: int = 1) -> tuple[int, list[Finding], list[tuple[Finding, ActOutcome]]]:
    control = Control(svc.state, svc.clock)
    interval = args.interval or DEFAULT_CYCLE_S
    control.beat(pid=svc.pid(), cycle=cycle, interval_s=interval, apply=bool(args.apply))
    gate = SendGate(control, args.heartbeat_max_age or HEARTBEAT_CYCLES * interval)
    human = HumanGuard(svc.state / "human.json", args.human_quiet, args.human_probe, svc.clock)
    got = _collect(args, svc)
    if isinstance(got, int):
        return got, [], []
    result, findings, policy = got
    limits = LimitGuard(svc.state / "limits.json", policy.limits, svc.clock)
    audit = audit_mod.AuditLog(svc.state / "audit.jsonl")
    ledger = EscalationLedger(svc.state / "escalated.json")
    peer = _peer_inbox(svc, policy, audit)
    stop = StopGate("supervisor-run")  # one cycle is one unit of work
    outcomes = []
    for f in findings:
        if f.verdict is Verdict.IGNORE:
            continue
        if not ledger.already(f):
            audit.record_finding(f)
        grant: Granted | None = None
        if peer is not None and f.verdict is Verdict.ESCALATE and f.peer_approvable:
            step = peer.step(f)
            if isinstance(step, Pending):
                outcomes.append((f, ActOutcome(ActResult.PEER_PENDING, f"waiting for another session: request {step.request.id}")))
                continue
            if isinstance(step, Granted):
                grant = step
                f = dataclasses.replace(f, verdict=Verdict.APPROVE, rule_id=f"peer-approved:{step.request.id}",
                                        reason=f"approved by {step.by} (request {step.request.id})")
        outcome = act(f, apply=args.apply, screens=svc.fleet, sink=svc.fleet, audit=audit,
                      attention=attention, ledger=ledger, gate=gate, human=human, limits=limits,
                      branch_reader=svc.branch_of_pane, pane_refresher=refresher(svc.fleet), stop=stop)
        if grant is not None and peer is not None:
            peer.settle(grant, burn=outcome.result in PEER_BURNING, result=outcome.result.value)
        outcomes.append((f, outcome))
        if svc.notifier and outcome.result in NOTIFY_RESULTS:
            svc.notifier.escalation(f)
    _note_takeovers(svc, result, findings, audit)
    return EXIT_OK, findings, outcomes


def _cmd_run(args, svc: Services) -> int:
    attention = AttentionCenter()
    cycle = 0
    while True:
        cycle += 1
        code, findings, outcomes = _run_once(args, svc, attention, cycle)
        if code != EXIT_OK:
            return code
        payload = {"apply": args.apply,
                   "actions": [{"pane": f.pane.key, "verdict": f.verdict.value, "rule_id": f.rule_id,
                                "result": o.result.value, "detail": o.detail, "keys": list(o.keys)}
                               for f, o in outcomes],
                   "attention_open": len(attention.open_items())}
        if args.json:
            print(json.dumps(payload, indent=1))
        else:
            mode = "APPLY" if args.apply else "dry-run"
            print(f"[{mode}] " + (", ".join(f"{o['pane']}:{o['result']}" for o in payload["actions"])
                                  or "nothing waiting"))
        stopped = next((o.detail for _, o in outcomes if o.result is ActResult.STOPPED), None)
        if stopped:
            print(stopped, file=sys.stderr)
        if args.once or not args.interval:
            return EXIT_USAGE if stopped else EXIT_OK
        sys.stdout.flush()
        time.sleep(args.interval)


def _status(svc: Services) -> dict[str, Any]:
    control = Control(svc.state, svc.clock)
    pause = control.pause_info()
    beat = control.heartbeat()
    return {"paused": pause is not None, "reason": pause.reason if pause else None,
            "paused_since": pause.since if pause else None,
            "heartbeat_age_s": round(control.now() - beat.ts, 1) if beat else None,
            "loop_pid": beat.pid if beat else None, "loop_cycle": beat.cycle if beat else None,
            "loop_alive": bool(beat and pid_alive(beat.pid)),
            "breakers": [{"pane": b.pane, "since": b.since, "reason": b.reason}
                         for b in LimitGuard(svc.state / "limits.json", Limits(), svc.clock).open_breakers()]}


def _cmd_pause(args, svc: Services) -> int:
    Control(svc.state, svc.clock).pause(args.reason)
    print(f"paused: no keys will be sent until `supervisor resume` ({args.reason or 'no reason given'})")
    return EXIT_OK


def _cmd_resume(args, svc: Services) -> int:
    Control(svc.state, svc.clock).resume()
    print("resumed: APPROVE findings may be sent again (subject to the heartbeat check)")
    return EXIT_OK


def _cmd_status(args, svc: Services) -> int:
    status = _status(svc)
    if args.json:
        print(json.dumps(status, indent=1))
        return EXIT_OK
    print(f"paused: {status['reason']}" if status["paused"] else "not paused")
    if status["loop_pid"] is None:
        print("loop: no heartbeat (no `supervisor run` has started here; sends fail closed)")
    else:
        print(f"loop: pid {status['loop_pid']} {'alive' if status['loop_alive'] else 'NOT alive'}, cycle "
              f"{status['loop_cycle']}, heartbeat {status['heartbeat_age_s']}s ago")
    for b in status["breakers"]:
        print(f"breaker open: {b['pane']}: {b['reason']} (clear with `supervisor breaker reset {b['pane']}`)")
    return EXIT_OK


def _cmd_breaker(args, svc: Services) -> int:
    pane = args.pane if "/" in args.pane else f"{LOCAL_MACHINE}/{args.pane}"
    if LimitGuard(svc.state / "limits.json", Limits(), svc.clock).reset(pane):
        print(f"breaker reset for {pane}")
        return EXIT_OK
    print(f"no open breaker for {pane}")
    return 1


def _tty_confirms(rule_id: str) -> bool:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    return input(f"merge {rule_id} into the policy? [y/N] ").strip().lower() in {"y", "yes"}


def _cmd_apply_proposal(args, svc: Services) -> int:
    if not args.proposal_id:
        print("apply-proposal needs a proposal id (see `supervisor learn`)", file=sys.stderr)
        return EXIT_USAGE
    rule_id = PROPOSAL_PREFIX + args.proposal_id
    if args.confirm_id != rule_id:
        print(f"refusing: a proposed rule changes what the supervisor may approve. Review it (`supervisor learn`), then "
              f"type its full rule id: --confirm-id {rule_id}", file=sys.stderr)
        return EXIT_USAGE
    if not args.yes and not _tty_confirms(rule_id):
        print("refusing without --yes (or an interactive yes on a terminal)", file=sys.stderr)
        return EXIT_USAGE
    policy_file = None
    if args.policy:
        policy_file = Path(args.policy).expanduser().resolve()
        owned = user_policy_file().parent.resolve()
        if policy_file.parent != owned:
            print(f"refusing --policy {args.policy}: only a file directly inside {owned} may be changed",
                  file=sys.stderr)
            return EXIT_USAGE
    try:
        target = apply_proposal(ProposalStore(svc.state / "proposals.json"), args.proposal_id, policy_file)
    except ProposalRefused as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    print(f"applied proposal {args.proposal_id} to {target}")
    return EXIT_OK


def _cmd_learn(args, svc: Services) -> int:
    got = _collect(args, svc)
    if isinstance(got, int):
        return got
    result, findings, _ = got
    live = {(f.pane.key, audit_mod.excerpt_hash(f.excerpt)) for f in findings}
    audit = audit_mod.AuditLog(svc.state / "audit.jsonl")
    new = record_takeovers(svc.fleet, result.listed, svc.state, audit.read(), live, svc.clock(), unread=result.errors)
    report = {**learn_report(svc.state), "new_takeovers": len(new)}
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print("\n".join(render_learn(report)))
    return EXIT_OK


def _cmd_policy(args, svc: Services) -> int:
    if args.policy_command == "apply-proposal":
        return _cmd_apply_proposal(args, svc)
    if args.policy_command == "init":
        dest = Path(args.to) if args.to else None
        target = dest or user_policy_file()
        if init_user_policy(dest):
            print(f"wrote {target}")
        else:
            print(f"{target} exists; not overwritten")
        return EXIT_OK
    path = resolve_policy_path(args.policy)
    try:
        policy = load_policy(path)
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return EXIT_POLICY
    if args.policy_command == "check":
        print(f"ok: {path} ({len(policy.rules)} rules, default escalate)")
        return EXIT_OK
    print(f"# {path}")
    for i, r in enumerate(policy.rules, 1):
        print(f"{i:2}. {r.verdict.value:8} {r.id:36} {r.reason}")
    print(f"{len(policy.rules) + 1:2}. escalate default                              no rule matched")
    return EXIT_OK


def _cmd_context(args, svc: Services) -> int:
    machine, _, pane_id = args.pane.rpartition("/")
    wanted_machine = machine or LOCAL_MACHINE
    try:
        panes = svc.fleet.list_panes(wanted_machine)
    except Exception as exc:
        print(f"cannot list {wanted_machine}: {exc}", file=sys.stderr)
        return EXIT_NO_FLEET
    pane = next((p for p in panes if p.pane_id == pane_id), None)
    if pane is None:
        print(f"pane {args.pane} not found", file=sys.stderr)
        return EXIT_NO_PANE
    record = ContextStore(svc.state / "context", ttl_s=args.context_ttl, loader=svc.load_context).get(pane)
    payload = {"pane": pane.key, "agent": pane.agent, "cwd": pane.cwd, "context": asdict(record) if record else None}
    if args.json:
        print(json.dumps(payload, indent=1))
    else:
        print(f"{pane.key} ({pane.agent}) {pane.cwd}")
        for k, v in (payload["context"] or {}).items():
            print(f"  {k}: {v}")
    return EXIT_OK


def _digest_extras(args, svc: Services, result: ScanResult, policy: Policy) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    if args.capacity:
        machines = [m for m in {sp.pane.machine for sp in result.panes}] or [LOCAL_MACHINE]
        caps = collect(svc.fleet, svc.probe_runner or _default_probe_runner(), machines, read_quarantined(svc.state))
        extras["capacity"] = {c.machine: {k: v for k, v in capacity_dict(c, Ranked(c.machine, True, "")).items()
                                          if k in ("free_disk_gb", "memory_pressure", "builds_running", "build_slots")}
                              for c in caps}
    if svc.home is not None:
        try:
            extras["ledger"] = _ledger(args, svc, parse_duration(args.since))
        except PricingError as exc:
            print(f"ledger skipped: {exc}", file=sys.stderr)
        extras["drift"] = scan_drift(svc.home, _local_panes(svc), min_prompts=args.drift_min_prompts,
                                     window=args.drift_window, threshold=args.drift_threshold)
    extras["conflicts"] = [c.to_dict() for c in scan_conflicts(_local_panes(svc), _recorded_branches(args, svc))]
    if not args.no_ci:
        extras["ci"] = _ci_report(args, svc, None, policy).to_dict()
    return extras


def _recorded_branches(args, svc: Services) -> dict[str, str | None]:
    if args.no_context:
        return {}
    store = ContextStore(svc.state / "context", ttl_s=args.context_ttl, loader=svc.load_context)
    return {p.key: (r.branch if (r := store.get(p)) else None) for p in _local_panes(svc)}


def _cmd_conflicts(args, svc: Services) -> int:
    found = [c.to_dict() for c in scan_conflicts(_local_panes(svc), _recorded_branches(args, svc))]
    if args.json:
        print(json.dumps({"conflicts": found}, indent=1))
    else:
        print(f"{len(found)} conflict(s); recommendations only, nothing is changed")
        print("\n".join(render_conflicts(found)) or "- none")
    return EXIT_OK


def _ci_report(args, svc: Services, repos: list[str] | None, policy: Policy | None = None):
    """PR and CI state for the repos the local panes work on. Read-only; proposed actions only.

    The policy is the caller's already-loaded one, else `args.policy` is loaded here; a policy that does not parse raises
    PolicyError (there is no fallback to the packaged default)."""
    panes = _local_panes(svc)
    store = ContextStore(svc.state / "context", ttl_s=args.context_ttl, loader=svc.load_context)
    links = {} if args.no_context else {p.key: (r.pr_links if (r := store.get(p)) else ()) for p in panes}
    policy = policy or load_policy(args.policy)
    targets = collect_targets(panes, links, repos)
    reader: CiReader = svc.ci_reader or LiveCiReader(call_timeout_s=getattr(args, "call_timeout", 20.0))
    timed = TimingReader(reader) if getattr(args, "timing", False) else None
    cache = None if getattr(args, "no_cache", False) else CiCache(svc.state / "ci-cache.json",
                                                                  getattr(args, "cache_ttl", 120.0))
    started = time.monotonic()
    report = watch_ci(targets, timed or reader, policy.ci, svc.clock(), workers=getattr(args, "workers", 8),
                      max_seconds=getattr(args, "max_seconds", None), cache=cache)
    if timed:
        report.timing = timed.summary(time.monotonic() - started)
    return report


def _cmd_ci(args, svc: Services) -> int:
    try:
        policy = load_policy(args.policy)
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return EXIT_POLICY
    report = _ci_report(args, svc, args.repo, policy).to_dict()
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(f"{report['prs']} open pull request(s) across {report['targets']} target(s); proposed actions only, "
              "nothing is executed")
        print("\n".join(render_ci(report)) or "- none")
        if report["unread"]:
            print("unread (gh found no pull request): " + ", ".join(report["unread"]))
        if report["partial"]:
            print("PARTIAL: time budget reached; not read: " + ", ".join(report["not_read"] + report["no_evidence"]))
        if report.get("timing"):
            t = report["timing"]
            print(f"timing: {t['wall_s']}s wall; " + ", ".join(
                f"{op} x{v['n']} {v['total_s']}s (max {v['max_s']}s)" for op, v in t["by_op"].items()))
    return EXIT_OK


def _local_panes(svc: Services) -> list[PaneRef]:
    try:
        return svc.fleet.list_panes(LOCAL_MACHINE)
    except Exception:
        return []


def _ledger(args, svc: Services, since_s: float) -> dict[str, Any]:
    assert svc.home is not None
    return build_ledger(svc.home, load_pricing(getattr(args, "pricing", None)), now=svc.clock(), since_s=since_s,
                        panes=_local_panes(svc))


def _cmd_ledger(args, svc: Services) -> int:
    try:
        since_s = parse_duration(args.since)
        ledger = _ledger(args, svc, since_s) if svc.home is not None else None
    except (ValueError, PricingError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    if ledger is None:
        print("no home directory to read transcripts from", file=sys.stderr)
        return EXIT_USAGE
    print(json.dumps(ledger, indent=1) if args.json else render_ledger(ledger), end="" if not args.json else "\n")
    return EXIT_OK


def _cmd_digest(args, svc: Services) -> int:
    try:
        since_s = parse_duration(args.since)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    got = _collect(args, svc)
    if isinstance(got, int):
        return got
    result, findings, policy = got
    now = svc.clock()
    guard = LimitGuard(svc.state / "limits.json", policy.limits, svc.clock)
    digest = build_digest(
        result=result, findings=findings, rows=audit_mod.AuditLog(svc.state / "audit.jsonl").read(),
        contexts=cached_contexts(svc.state / "context", now - since_s),
        breakers=[{"pane": b.pane, "since": b.since, "reason": b.reason} for b in guard.open_breakers()],
        now=now, since_s=since_s, **_digest_extras(args, svc, result, policy))
    print(json.dumps(digest, indent=1) if args.json else render_markdown(digest))
    return EXIT_OK


def _journal_state(args, svc: Services):
    st = build_state(svc.state, resolve_policy_path(args.policy), svc.clock)
    svc.state.mkdir(parents=True, exist_ok=True)
    (svc.state / JOURNAL).write_text(render_journal(st))
    return st


def _cmd_state(args, svc: Services) -> int:
    try:
        st = _journal_state(args, svc)
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return EXIT_POLICY
    if args.json:
        print(json.dumps({"state_dir": str(st.state_dir), "paused": st.paused, "pause_reason": st.pause_reason,
                          "loop_pid": st.loop_pid, "loop_alive": st.loop_alive, "loop_cycle": st.loop_cycle,
                          "breakers": [{"pane": p, "reason": r} for p, r in st.breakers],
                          "escalations": [asdict(e) for e in st.escalations],
                          "followups": [asdict(f) for f in st.followups], "rules": [asdict(r) for r in st.rules],
                          "audit_counts": st.audit_counts, "files": [asdict(f) for f in st.files]}, indent=1))
        return EXIT_OK
    print(f"state directory: {st.state_dir}")
    for f in st.files:
        print(f"  {f.name:16} {'present' if f.exists else 'absent ':7} {f.purpose}")
    print(f"open escalations {len(st.escalations)}, follow-ups {len(st.followups)}, rules {len(st.rules)}")
    return EXIT_OK


def _cmd_handoff_brief(args, svc: Services) -> int:
    try:
        print(render_brief(_journal_state(args, svc)))
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return EXIT_POLICY
    return EXIT_OK


def _cmd_followup(args, svc: Services) -> int:
    store = Followups(svc.state / "followups.json", svc.clock)
    if args.followup_command == "add":
        item = store.add(args.pane if "/" in args.pane else f"{LOCAL_MACHINE}/{args.pane}", args.note)
        print(f"follow-up #{item.id} added for {item.pane}")
    elif args.followup_command == "done":
        if not store.done(args.id):
            print(f"no open follow-up #{args.id}")
            return 1
        print(f"follow-up #{args.id} closed")
    else:
        for f in store.open():
            print(f"#{f.id} {f.pane}: {f.note}")
    return EXIT_OK


def _default_probe_runner() -> ShellProbeRunner:
    from ..herdr_adapter import NativeHerdrAdapter
    try:
        return ShellProbeRunner({m.label: m.target for m in NativeHerdrAdapter().list_machines()})
    except Exception:  # noqa: BLE001 - no machine list: probe by label, unreachable ones report unknown
        return ShellProbeRunner({})


def _cmd_placement(args, svc: Services) -> int:
    from ..disk_hygiene import load_policy
    machines = args.machine or [LOCAL_MACHINE, *[m for m in svc.fleet.machines() if m != LOCAL_MACHINE]]
    min_free = args.min_free_gb if args.min_free_gb is not None else load_policy().lowdisk_min_free_gb
    result = choose_machine(
        caps := collect(svc.fleet, svc.probe_runner or _default_probe_runner(), machines, read_quarantined(svc.state)),
        Requirement(min_free, args.max_panes))
    by_machine = {r.machine: r for r in result.ranked}
    rows = [capacity_dict(c, by_machine[c.machine]) for c in caps]
    if args.json:
        print(json.dumps({"best": result.best, "reason": result.reason, "machines": rows}, indent=1))
        return EXIT_OK
    for r in rows:
        panes = "unknown" if r["panes_by_harness"] is None else sum(r["panes_by_harness"].values())
        print(f"{'*' if r['machine'] == result.best else ' '} {r['machine']:<10} disk={r['free_disk_gb']} GB "
              f"mem={r['memory_pressure']} panes={panes} builds={r['builds_running']}/{r['build_slots']} "
              f"{'ok' if r['eligible'] else 'NO'}: {r['reason']}")
    print(f"\nplace a new pi/qwen4 executor on: {result.best or 'nowhere (see reasons)'}")
    return EXIT_OK


GOAL_FILE_MAX_BYTES = 8192
_GOAL_FILE_DENY = PROTECTED_PATH


def _goal_roots(worktree_root: str) -> tuple[Path, ...]:
    """The only places a goal file may be read from: the current directory's tree and the policy worktree root."""
    return (Path.cwd().resolve(), Path(worktree_root).expanduser().resolve())


def _goal_text(value: str, worktree_root: str = DispatchPolicy().worktree_root) -> str:
    """The goal text. A value that names an existing file is read only when that file is a small regular file inside the
    current directory or the worktree root and is not a credential or protected path; its whitespace is folded into one
    line. Anything else naming a file is refused, never read. The result passes `validate_goal`."""
    candidate = Path(value).expanduser() if "\n" not in value and len(value) < 512 else None
    if candidate is None or not candidate.is_file():
        return validate_goal(value.strip())
    path = candidate.resolve()
    home = str(Path.home().resolve())
    shown = str(path).replace(home, "~", 1) if str(path).startswith(home) else str(path)
    if not any(path.is_relative_to(root) for root in _goal_roots(worktree_root)) or _GOAL_FILE_DENY.search(shown):
        raise DispatchError(f"refusing to read {value!r} as a goal: only small files inside the current directory or "
                            "the worktree root, and never credential or protected paths")
    if path.stat().st_size > GOAL_FILE_MAX_BYTES:
        raise DispatchError(f"refusing to read {value!r}: larger than {GOAL_FILE_MAX_BYTES} bytes")
    return validate_goal(" ".join(path.read_text(encoding="utf-8", errors="replace").split()))


def _avoid_map(svc: Services, machines: list[str], policy: Policy) -> dict[str, str]:
    """Machines a new executor must not land on: an open breaker, a stalled pane, or a worktree/branch conflict."""
    avoid: dict[str, str] = {}
    for b in LimitGuard(svc.state / "limits.json", Limits(), svc.clock).open_breakers():
        avoid.setdefault(b.pane.split("/", 1)[0], f"open circuit breaker on {b.pane}")
    try:
        result = scan_panes(svc.fleet, svc.fleet, machines, StallTracker(svc.state / "stall.json"), DEFAULT_STALL_MINUTES)
        for f in evaluate(result.panes, policy, None, branch_for=svc.branch_of_pane, clock=svc.clock):
            if f.kind in STALL_KINDS:
                avoid.setdefault(f.pane.machine, f"stalled pane {f.pane.key} ({f.kind.value})")
        for c in scan_conflicts(_local_panes(svc), {}):
            avoid.setdefault(LOCAL_MACHINE, f"{c.kind.value} conflict on {c.where}")
    except Exception as exc:  # noqa: BLE001 - a failed look is reported, never silently treated as clean
        print(f"warning: stall/conflict scan failed: {exc}", file=sys.stderr)
    return avoid


def _fresh_capacity(args, svc: Services, machines: list[str]) -> list[Any]:
    return collect(svc.fleet, svc.probe_runner or _default_probe_runner(), machines, read_quarantined(svc.state))


def _cmd_dispatch_plan(args, svc: Services) -> int:
    from ..disk_hygiene import load_policy as disk_policy
    try:
        policy = load_policy(args.policy)
    except PolicyError as exc:
        print(f"policy error: {exc}", file=sys.stderr)
        return EXIT_POLICY
    machines = args.machine or [LOCAL_MACHINE, *[m for m in svc.fleet.machines() if m != LOCAL_MACHINE]]
    min_free = args.min_free_gb if args.min_free_gb is not None else disk_policy().lowdisk_min_free_gb
    try:
        root = Path(args.worktrees_root or policy.dispatch.worktree_root).expanduser().resolve()
        plan = build_plan(_goal_text(args.goal, policy.dispatch.worktree_root), args.repo or "unspecified",
                          policy.dispatch, _fresh_capacity(args, svc, machines), executors=args.executors,
                          worktrees_root=root, min_free_gb=min_free,
                          max_panes=args.max_panes, avoid=_avoid_map(svc, machines, policy))
    except DispatchError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        print(json.dumps(plan.to_dict(), indent=1))
        return EXIT_OK
    for o in plan.orchestrators:
        print(f"orchestrator {o.id}: {o.harness.value}/{o.model} on {o.machine or 'UNPLACED'} (orchestration only)")
    for st in plan.steps:
        print(f"{st.id}: {st.command.value} -> {st.harness.value}/{st.model} on {st.machine or 'UNPLACED'} in {st.worktree}"
              + (f" after {', '.join(st.depends_on)}" if st.depends_on else ""))
    print("\n".join([*(f"note: {n}" for n in plan.notes), *(f"ESCALATE: {e}" for e in plan.escalations)]))
    print("plan only: nothing was launched. Review it, then `supervisor dispatch run <plan.json>` (dry-run by default).")
    return EXIT_OK


def _cmd_dispatch_run(args, svc: Services) -> int:
    try:
        policy = load_policy(args.policy)
        plan = DispatchPlan.from_dict(json.loads(Path(args.plan).read_text()))
    except (PolicyError, OSError, ValueError, DispatchError) as exc:
        print(f"cannot load: {exc}", file=sys.stderr)
        return EXIT_USAGE
    control = Control(svc.state, svc.clock)
    gate = SendGate(control, HEARTBEAT_CYCLES * DEFAULT_CYCLE_S)
    machines = sorted({x.machine for x in (*plan.orchestrators, *plan.steps) if x.machine})
    room = None
    if args.apply and machines:
        room = {c.machine: pane_room(c, args.max_panes) for c in _fresh_capacity(args, svc, machines)}
    guard = LimitGuard(svc.state / "limits.json", policy.limits, svc.clock)
    try:
        out = run_plan(plan, policy, svc.launch_sink or HerdrLaunchSink(), audit_mod.AuditLog(svc.state / "audit.jsonl"),
                       apply=args.apply, worktrees=svc.worktree_sink or GitWorktreeSink(), gate=gate,
                       only=args.only or (), breakers=guard.open_breakers(), pane_room=room, limits=guard,
                       stop=StopGate("supervisor-dispatch"))
    except DispatchError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if out.refusal:
        print(out.refusal, file=sys.stderr)
        if out.launched:
            print(f"launched: {', '.join(out.launched)}; relaunch the others with `--only <step>`", file=sys.stderr)
        return EXIT_USAGE
    if not args.apply:
        print("dry-run: validated and audited the plan; nothing was launched (pass --apply, with policy dispatch.allow_apply)")
        return EXIT_OK
    print(f"launched: {', '.join(out.launched)}; deferred to the orchestrator: {', '.join(s.id for s in out.deferred) or '-'}")
    return EXIT_OK


def _cmd_dispatch(args, svc: Services) -> int:
    return {"plan": _cmd_dispatch_plan, "run": _cmd_dispatch_run}[args.dispatch_command](args, svc)


def _spawn_machine(args, svc: Services) -> str | None:
    from ..disk_hygiene import load_policy as disk_policy
    machines = [LOCAL_MACHINE, *[m for m in svc.fleet.machines() if m != LOCAL_MACHINE]]
    best = choose_machine(_fresh_capacity(args, svc, machines),
                          Requirement(disk_policy().lowdisk_min_free_gb, DEFAULT_MAX_PANES)).best
    return best


def _live_pane(svc: Services, key: str) -> PaneRef | None:
    machine, _, pane_id = key.partition("/")
    try:
        return next((p for p in svc.fleet.list_panes(machine) if p.pane_id == pane_id), None)
    except Exception:  # noqa: BLE001 - an unreadable machine means the pane cannot be shown to be free
        return None


def _cmd_restart_plan(args, svc: Services) -> int:
    got = _collect(args, svc)
    if isinstance(got, int):
        return got
    result, findings, policy = got
    wanted = [f for f in findings if f.kind in HANDLED_KINDS and (not args.pane or args.pane in (f.pane.key, f.pane.pane_id))]
    human = HumanGuard(svc.state / "human.json", policy.restart.human_quiet_s, args.human_probe, svc.clock)
    plan = build_restart_plan(
        wanted, {f.pane.key: read_durability(f.pane, policy.restart, svc.clock) for f in wanted},
        {f.pane.key: human.check(f.pane, svc.fleet) for f in wanted}, policy.restart,
        spawn_machine=_spawn_machine(args, svc) if wanted else None)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=1))
        return EXIT_OK
    for p in plan.panes:
        print(f"{p.pane} ({p.harness}, {p.kind}): "
              + (p.blocked or " -> ".join(r.value for r in p.rungs))
              + (f"  [{p.escalation}]" if p.escalation else ""))
    print(f"{len(plan.panes)} pane(s). plan only: nothing was sent. `supervisor restart run <plan.json>` is a dry-run by default.")
    return EXIT_OK


def _cmd_restart_run(args, svc: Services) -> int:
    try:
        policy = load_policy(args.policy)
        plan = RestartPlan.from_dict(json.loads(Path(args.plan).read_text()))
    except (PolicyError, OSError, ValueError, RestartError) as exc:
        print(f"cannot load: {exc}", file=sys.stderr)
        return EXIT_USAGE
    human = HumanGuard(svc.state / "human.json", policy.restart.human_quiet_s, args.human_probe, svc.clock)

    def free(key: str) -> str | None:
        pane = _live_pane(svc, key)
        return "pane not found or machine unreadable" if pane is None else human.check(pane, svc.fleet)

    def durable(key: str):
        pane = _live_pane(svc, key)
        return read_durability(pane, policy.restart, svc.clock) if pane else read_durability(
            PaneRef(key.partition("/")[0], "", "", Harness.OTHER, None, None, ""), policy.restart, svc.clock)

    def live_kind(key: str) -> PromptKind | None:
        machine = key.partition("/")[0]
        try:
            scanned = scan_panes(svc.fleet, svc.fleet, [machine], StallTracker(svc.state / "stall.json"),
                                 DEFAULT_STALL_MINUTES)
            hit = [f for f in evaluate(scanned.panes, load_policy(args.policy), None, branch_for=svc.branch_of_pane,
                                         clock=svc.clock) if f.pane.key == key]
        except Exception:  # noqa: BLE001 - a pane that cannot be re-read is not restarted
            return None
        if hit:
            return hit[0].kind
        listed = machine in scanned.listed and key not in scanned.errors
        return PromptKind.NONE if listed and _live_pane(svc, key) is not None else None  # working again: recovered

    def live_harness(key: str) -> str | None:
        pane = _live_pane(svc, key)
        return None if pane is None else pane.harness.value

    try:
        out = run_restart_plan(plan, policy, svc.launch_sink or HerdrRestartSink(),
                               audit_mod.AuditLog(svc.state / "audit.jsonl"), apply=args.apply,
                               gate=SendGate(Control(svc.state, svc.clock), HEARTBEAT_CYCLES * DEFAULT_CYCLE_S),
                               human_check=free, durability_now=durable, live_kind=live_kind, live_harness=live_harness,
                               limits=LimitGuard(svc.state / "limits.json", policy.limits, svc.clock),
                               stop=StopGate("supervisor-restart"))
    except RestartError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if out.refusal:
        print(out.refusal, file=sys.stderr)
        if out.actions:
            print(f"did before that: {', '.join(f'{k}:{r.value}' for k, r in out.actions)}", file=sys.stderr)
        return EXIT_USAGE
    if not args.apply:
        print("dry-run: validated and audited the plan; nothing was sent (pass --apply, with policy restart.allow_apply)")
        return EXIT_OK
    print(f"did: {', '.join(f'{k}:{r.value}' for k, r in out.actions) or '-'}; "
          f"skipped: {', '.join(f'{k} ({why})' for k, why in out.skipped) or '-'}")
    return EXIT_OK


def _cmd_restart(args, svc: Services) -> int:
    return {"plan": _cmd_restart_plan, "run": _cmd_restart_run}[args.restart_command](args, svc)


def _cmd_permsync_plan(args, svc: Services) -> int:
    home = Path(args.home) if args.home else (svc.home or Path.home())
    repo = Path(args.sync_repo) if args.sync_repo else Path.home() / ".ai-sync"
    sources: dict[str, Any] = {LOCAL_MACHINE: DirSource(home)}
    if not args.local_only:
        names = [m for m in (args.machines.split(",") if args.machines else svc.fleet.machines())
                 if m and m != LOCAL_MACHINE]
        factory = svc.config_sources or SshSource
        sources.update({m: factory(m) for m in names})
    plan = build_permsync_plan(load_canonical(repo), sources)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=1))
        return EXIT_POLICY if plan.refused else EXIT_OK
    if plan.refused:
        print(plan.refused, file=sys.stderr)
        return EXIT_POLICY
    for m in plan.machines:
        state = "in sync" if m.in_sync else f"add {len(m.add)}, remove {len(m.remove)}"
        print(f"{m.machine}/{m.harness.value}: {state if m.present else 'not present'}"
              f"; {len(m.harness_specific)} harness-specific" + (f"; {m.note}" if m.note else ""))
    for m in plan.unreachable:
        print(f"{m}: unreachable, not compared")
    print("plan only: nothing was changed. Apply with `ai-sync`; `supervisor permsync apply` refuses.")
    return EXIT_OK


def _cmd_permsync_apply(args, svc: Services) -> int:
    print("permsync apply is not implemented and is gated by policy permsync.allow_apply (default false): "
          "use the existing `ai-sync` tool (push/pull) to change permission config", file=sys.stderr)
    return EXIT_USAGE


def _cmd_permsync(args, svc: Services) -> int:
    return {"plan": _cmd_permsync_plan, "apply": _cmd_permsync_apply}[args.permsync_command](args, svc)


_HANDLERS = {"permsync": _cmd_permsync, "restart": _cmd_restart, "dispatch": _cmd_dispatch, "placement": _cmd_placement, "state": _cmd_state, "handoff-brief": _cmd_handoff_brief, "followup": _cmd_followup, "scan": _cmd_scan, "run": _cmd_run, "policy": _cmd_policy, "context": _cmd_context,
             "digest": _cmd_digest, "learn": _cmd_learn, "ci": _cmd_ci, "conflicts": _cmd_conflicts, "ledger": _cmd_ledger, "pause": _cmd_pause, "resume": _cmd_resume, "status": _cmd_status,
             "breaker": _cmd_breaker, "approvals": _cmd_approvals}


def execute(args, services: Services) -> int:
    return _HANDLERS[args.supervisor_command](args, services)


def _dispatch(args) -> int:
    try:
        return execute(args, default_services())
    except KeyboardInterrupt:
        return 130


def _machine_name(value: str) -> str:
    """A machine label at the CLI boundary: a plain name, never something ssh or herdr could read as an option."""
    if not _IDENT.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a plain machine name (letters, digits, . _ @ : -; no leading dash)")
    return value


def _machine_list(value: str) -> str:
    for name in value.split(","):
        _machine_name(name)
    return value


def _common(p, *, machine: bool = True) -> None:
    p.add_argument("--policy", default=None, help="policy YAML (default ~/.config/herdr-eng/supervisor-policy.yaml, else the packaged default)")
    if machine:
        p.add_argument("--machine", action="append", metavar="LABEL", type=_machine_name,
                       help="only this machine ('local' or a saved label); repeatable")
        p.add_argument("--stall-minutes", type=float, default=DEFAULT_STALL_MINUTES,
                       help="read a 'working' pane only when its state has not changed this long")
        p.add_argument("--no-context", action="store_true", help="skip session-context lookups")
        p.add_argument("--context-ttl", type=float, default=DEFAULT_TTL_S, help="context cache TTL seconds")
        p.add_argument("--json", action="store_true")


def register(sub) -> None:
    p = sub.add_parser("supervisor", help="fleet supervisor: see which agents wait on a human and what to answer (dry-run by default)")
    ssub = p.add_subparsers(dest="supervisor_command", required=True)
    sc = ssub.add_parser("scan", help="enumerate agents, classify prompts, apply policy (never sends keys)")
    _common(sc)
    sc.add_argument("--all", action="store_true", help="include idle panes with nothing waiting")
    sc.set_defaults(func=_dispatch)
    ru = ssub.add_parser("run", help="scan, classify, decide, then act or escalate (dry-run unless --apply)")
    _common(ru)
    mode = ru.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="one pass (default when no --interval)")
    mode.add_argument("--interval", type=float, default=None, metavar="SECONDS", help="loop forever")
    ru.add_argument("--apply", action="store_true", help="really send keys for APPROVE findings")
    ru.add_argument("--human-quiet", type=float, default=DEFAULT_QUIET_S, metavar="SECONDS",
                    help="back off a pane this long after a sign of a human (focus, typing, screen churn)")
    ru.add_argument("--human-probe", type=float, default=DEFAULT_PROBE_S, metavar="SECONDS",
                    help="gap between the two screen reads that detect a human typing")
    ru.add_argument("--heartbeat-max-age", type=float, default=None, metavar="SECONDS",
                    help="refuse to send when this loop's heartbeat is older (default 3 cycles)")
    ru.set_defaults(func=_dispatch)
    po = ssub.add_parser("policy", help="validate or print the policy")
    po.add_argument("policy_command", choices=("check", "show", "init", "apply-proposal"))
    po.add_argument("proposal_id", nargs="?", default=None, help="apply-proposal: the id shown by `supervisor learn`")
    po.add_argument("--confirm-id", default=None, metavar="RULE_ID",
                    help="apply-proposal: the full rule id (learned-<id>), typed to confirm which rule is merged")
    po.add_argument("--yes", action="store_true",
                    help="apply-proposal: confirm the merge without a terminal prompt (still needs --confirm-id)")
    po.add_argument("--policy", default=None)
    po.add_argument("--to", default=None, help="init: destination (default ~/.config/herdr-eng/supervisor-policy.yaml)")
    po.set_defaults(func=_dispatch)
    cx = ssub.add_parser("context", help="print one pane's big-picture record")
    cx.add_argument("pane", help="pane id, or <machine>/<pane id>")
    cx.add_argument("--json", action="store_true")
    cx.add_argument("--context-ttl", type=float, default=DEFAULT_TTL_S)
    cx.set_defaults(func=_dispatch)
    pa = ssub.add_parser("pause", help="kill switch: refuse to send any key until `resume` (scan/digest still work)")
    pa.add_argument("--reason", default=None)
    pa.set_defaults(func=_dispatch)
    ssub.add_parser("resume", help="lift the pause").set_defaults(func=_dispatch)
    st = ssub.add_parser("status", help="pause state and the run loop's heartbeat")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=_dispatch)
    br = ssub.add_parser("breaker", help="circuit breaker for a pane that keeps getting the same approval")
    bsub = br.add_subparsers(dest="breaker_command", required=True)
    rs = bsub.add_parser("reset", help="close a pane's open breaker and forget its approval history")
    rs.add_argument("pane", help="pane key, e.g. local/w1:p1 (a bare w1:p1 means local)")
    br.set_defaults(func=_dispatch)
    ap = ssub.add_parser("approvals", help="peer approvals: answer another pane's escalated prompt from one of your own sessions")
    asub = ap.add_subparsers(dest="approvals_command", required=True)
    for name, text in (("list", "every request and its state"), ("pending", "open requests only (use --json)")):
        sp = asub.add_parser(name, help=text)
        sp.add_argument("--json", action="store_true")
    asp = asub.add_parser("show", help="one request: pane, exact action, rule, action hash, expiry")
    asp.add_argument("id")
    aap = asub.add_parser("approve", help="approve exactly one request; needs your session name and the action hash")
    aap.add_argument("id")
    aap.add_argument("--by", required=True, metavar="SESSION", help="your session name, as listed in supervisor-approvers.yaml")
    aap.add_argument("--hash", default=None, help="the request's action_hash (shown by `approvals show`)")
    adp = asub.add_parser("deny", help="deny one request; the human then decides")
    adp.add_argument("id")
    adp.add_argument("--by", required=True, metavar="SESSION")
    adp.add_argument("--hash", default=None, help=argparse.SUPPRESS)
    ap.set_defaults(func=_dispatch)
    dg = ssub.add_parser("digest", help="periodic digest (markdown, or --json): shipped, blocked, escalations, counts, stalls, load")
    _common(dg)
    dg.add_argument("--since", default=f"{DEFAULT_SINCE_S:.0f}", metavar="DURATION", help="window, e.g. 90m, 24h, 2d (default 24h)")
    dg.add_argument("--capacity", action="store_true", help="also probe each machine's disk, memory and builds (ssh for saved machines)")
    dg.add_argument("--drift-min-prompts", type=int, default=DEFAULT_MIN_PROMPTS, metavar="N", help="only sessions with at least N prompts are checked for topic drift")
    dg.add_argument("--drift-window", type=int, default=DEFAULT_WINDOW, metavar="N", help="compare the last N prompts with the first")
    dg.add_argument("--drift-threshold", type=float, default=DEFAULT_THRESHOLD, metavar="SIM", help="flag a session when the similarity (0 to 1) falls below this")
    dg.add_argument("--no-ci", action="store_true", help="skip the read-only PR and CI watch")
    dg.add_argument("--max-seconds", type=float, default=80.0, help="wall-clock budget for the CI section (as `supervisor ci`); unread targets are flagged")
    dg.set_defaults(func=_dispatch)
    ci = ssub.add_parser("ci", help="read-only PR and CI watch for the repos the fleet works on; PROPOSED actions only")
    _common(ci, machine=False)
    ci.add_argument("--repo", action="append", metavar="OWNER/NAME", help="only this repo; repeatable")
    ci.add_argument("--no-context", action="store_true", help="skip session-context lookups (PR links)")
    ci.add_argument("--context-ttl", type=float, default=DEFAULT_TTL_S, help="context cache TTL seconds")
    ci.add_argument("--timing", action="store_true", help="record the duration of every gh/Woodpecker call")
    ci.add_argument("--max-seconds", type=float, default=80.0, help="wall-clock budget; unread targets are flagged")
    ci.add_argument("--workers", type=int, default=8, help="concurrent read workers")
    ci.add_argument("--call-timeout", type=float, default=20.0, help="timeout seconds for one gh call")
    ci.add_argument("--cache-ttl", type=float, default=120.0, help="pull-request row cache TTL seconds")
    ci.add_argument("--no-cache", action="store_true", help="do not read or write the CI cache")
    ci.add_argument("--json", action="store_true")
    ci.set_defaults(func=_dispatch)
    lp = ssub.add_parser("learn", help="record human takeovers of escalated prompts and write PROPOSED policy rules (never applied)")
    _common(lp)
    lp.set_defaults(func=_dispatch)
    cf = ssub.add_parser("conflicts", help="read-only: agent panes that share a worktree, branch or uncommitted files; recommendations only")
    _common(cf, machine=False)
    cf.add_argument("--no-context", action="store_true", help="skip session-context lookups (recorded branches)")
    cf.add_argument("--context-ttl", type=float, default=DEFAULT_TTL_S, help="context cache TTL seconds")
    cf.add_argument("--json", action="store_true")
    cf.set_defaults(func=_dispatch)
    lg = ssub.add_parser("ledger", help="read-only token usage and cost estimate per session, harness and model (orchestrator vs executor)")
    lg.add_argument("--json", action="store_true")
    lg.add_argument("--since", default=f"{DEFAULT_SINCE_S:.0f}", metavar="DURATION", help="window, e.g. 90m, 24h, 2d (default 24h)")
    lg.add_argument("--pricing", default=None, metavar="FILE", help="pricing YAML (default ~/.config/herdr-eng/supervisor-pricing.yaml, else the packaged default)")
    lg.set_defaults(func=_dispatch)
    sta = ssub.add_parser("state", help="all durable supervisor state in one tree; refreshes journal.md")
    sta.add_argument("--policy", default=None)
    sta.add_argument("--json", action="store_true")
    sta.set_defaults(func=_dispatch)
    pl = ssub.add_parser("placement", help="read-only: rank machines for a new pi/qwen4 executor (disk, memory, panes, builds)")
    pl.add_argument("--machine", action="append", metavar="LABEL", type=_machine_name, help="only this machine; repeatable")
    pl.add_argument("--min-free-gb", type=float, default=None, help="disk headroom (default: disk-hygiene lowdisk_min_free_gb)")
    pl.add_argument("--max-panes", type=int, default=DEFAULT_MAX_PANES, help="pane cap per machine")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(func=_dispatch)
    dp = ssub.add_parser("dispatch", help="orchestrator dispatch: plan (read-only) and run (dry-run unless --apply)")
    dsub = dp.add_subparsers(dest="dispatch_command", required=True)
    dpp = dsub.add_parser("plan", help="deterministic plan: Opus orchestrator + routed executor steps; launches nothing")
    _common(dpp)
    dpp.add_argument("--goal", required=True,
                     help="one line of goal text (max 500 chars), or a small file inside the cwd or the worktree root")
    dpp.add_argument("--repo", default=None,
                     help="absolute path of the local checkout the goal targets (--apply refuses anything else)")
    dpp.add_argument("--executors", type=int, default=1, help="parallel /autospec-run executors")
    dpp.add_argument("--min-free-gb", type=float, default=None)
    dpp.add_argument("--max-panes", type=int, default=DEFAULT_MAX_PANES)
    dpp.add_argument("--worktrees-root", default=None,
                     help="default: policy dispatch.worktree_root (resolved)")
    dpr = dsub.add_parser("run", help="validate and audit a saved plan; launch only with --apply and policy dispatch.allow_apply")
    _common(dpr, machine=False)
    dpr.add_argument("plan", help="plan.json from `dispatch plan --json`")
    dpr.add_argument("--apply", action="store_true", help="actually launch (also needs policy dispatch.allow_apply: true)")
    dpr.add_argument("--only", action="append", metavar="STEP_ID", help="launch just this step (repeatable)")
    dpr.add_argument("--max-panes", type=int, default=DEFAULT_MAX_PANES)
    dp.set_defaults(func=_dispatch)
    rs = ssub.add_parser("restart", help="restart plans for stalled panes (plan is read-only; run is dry-run unless --apply)")
    rsub = rs.add_subparsers(dest="restart_command", required=True)
    rsp = rsub.add_parser("plan", help="minimal restart ladder per stalled pane, after a durability check and the human lock")
    _common(rsp)
    rsp.add_argument("--pane", default=None, help="only this pane (key or pane id)")
    rsp.add_argument("--human-probe", type=float, default=DEFAULT_PROBE_S, help="seconds between the two human-activity reads")
    rsr = rsub.add_parser("run", help="validate and audit a saved plan; sends only with --apply and policy restart.allow_apply")
    _common(rsr, machine=False)
    rsr.add_argument("plan", help="plan.json from `restart plan --json`")
    rsr.add_argument("--apply", action="store_true", help="actually act (also needs policy restart.allow_apply: true)")
    rsr.add_argument("--human-probe", type=float, default=DEFAULT_PROBE_S)
    rs.set_defaults(func=_dispatch)
    ps = ssub.add_parser("permsync", help="compare harness permission allow lists against the canonical ai-sync policy")
    psub = ps.add_subparsers(dest="permsync_command", required=True)
    psp = psub.add_parser("plan", help="read-only diff plan per machine and harness (never broadens beyond canonical)")
    _common(psp, machine=False)
    psp.add_argument("--json", action="store_true")
    psp.add_argument("--sync-repo", default=None, help="the ai-sync repo holding policy/permissions.yaml (default ~/.ai-sync)")
    psp.add_argument("--home", default=None, help="home directory to read for this machine (default: the real one)")
    psp.add_argument("--local-only", action="store_true", help="read only this machine's files")
    psp.add_argument("--machines", default=None, type=_machine_list, help="comma-separated saved machines (default: all)")
    psub.add_parser("apply", help="refuses: points at the existing ai-sync tool")
    ps.set_defaults(func=_dispatch)
    hb = ssub.add_parser("handoff-brief", help="print a self-sufficient, secret-free briefing for a successor supervisor")
    hb.add_argument("--policy", default=None)
    hb.set_defaults(func=_dispatch)
    fu = ssub.add_parser("followup", help="things to check later, per pane (shown in the journal and the brief)")
    fsub = fu.add_subparsers(dest="followup_command", required=True)
    fa = fsub.add_parser("add")
    fa.add_argument("pane", help="pane key, e.g. bender/w1:p2")
    fa.add_argument("note")
    fd = fsub.add_parser("done")
    fd.add_argument("id", type=int)
    fsub.add_parser("list")
    fu.set_defaults(func=_dispatch)
