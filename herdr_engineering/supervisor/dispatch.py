"""Orchestrator dispatch plan: pure and deterministic, no LLM call.

A plan names one Opus orchestrator (orchestration only, it never executes) and correctly routed executor steps:
`/autospec-define` runs ONLY under claude, `/autospec-run` runs ONLY under pi with the qwen4 model. The routing validator
refuses anything else with a typed error (an escalation, never a quiet reroute); it runs on every plan that is built,
loaded or applied, so a hand-edited plan cannot launch a mis-routed executor.

Applying a plan only composes existing herdr CLI calls (tab create, agent start, agent prompt) through the `LaunchSink`
seam, and only when --apply is passed AND policy `dispatch.allow_apply` is true AND the supervisor is unpaused, alive,
under its pane cap and has no open breaker on a machine the plan uses. Every plan and launch is audited to JSONL."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from .audit import AuditLog
from .limits import OpenBreaker
from .models import LOCAL_MACHINE, Harness
from .placement import MachineCapacity, Requirement, choose_machine
from .policy import DispatchPolicy, Policy

LAUNCH_TIMEOUT_S = 90
_PANE_ID = re.compile(r"\bw[\w-]*:p[\w-]*\b")
_IDENT = re.compile(r"[A-Za-z0-9_][\w.@:-]*")  # ids and machine names: no spaces, newlines, leading dash
ORCHESTRATOR_ROLE = ("orchestration only: it never edits, builds or runs executor work; it dispatches and watches")
_SEGMENT = re.compile(r"[A-Za-z0-9_][\w.@+-]*")  # one path segment below the worktree root: plain characters only
_BRANCH = re.compile(r"[a-z]+/[a-z0-9][a-z0-9-]{0,80}")  # `<type>/<description>`, plain characters only
_HIGH_EFFORT = frozenset({"max", "ultra"})


class Command(StrEnum):
    DEFINE = "/autospec-define"
    RUN = "/autospec-run"


class ExecHarness(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    OPENCODE = "opencode"
    PI = "pi"


class Rung(StrEnum):
    RESTART = "restart"
    SONNET_TAKEOVER = "sonnet_takeover_after_2_blocked_rounds"
    ESCALATE = "escalate"


class DispatchError(Exception):
    """A plan or request the supervisor refuses; it is surfaced to the human, never worked around."""


class RoutingViolation(DispatchError):
    def __init__(self, command: Command, harness: ExecHarness, model: str, why: str) -> None:
        super().__init__(f"routing refused: {command.value} under {harness.value}/{model}: {why}; escalate to a human")
        self.command, self.harness, self.model = command, harness, model


class LimitViolation(DispatchError):
    pass


@dataclass(frozen=True)
class Orchestrator:
    id: str
    harness: ExecHarness
    model: str
    effort: str
    role: str
    cwd: str
    machine: str | None = None
    executes: bool = False


@dataclass(frozen=True)
class Step:
    id: str
    command: Command
    harness: ExecHarness
    model: str
    profile: str | None
    prompt: str
    worktree: str
    effort: str = "default"
    machine: str | None = None
    depends_on: tuple[str, ...] = ()
    new_tab: bool = True
    ladder: tuple[Rung, ...] = ()


@dataclass(frozen=True)
class DispatchPlan:
    goal: str
    repo: str
    orchestrators: tuple[Orchestrator, ...]
    steps: tuple[Step, ...]
    notes: tuple[str, ...] = ()
    escalations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        def enc(obj: Any) -> Any:
            if isinstance(obj, StrEnum):
                return obj.value
            if isinstance(obj, tuple):
                return [enc(x) for x in obj]
            return obj
        return {"goal": self.goal, "repo": self.repo, "notes": list(self.notes), "escalations": list(self.escalations),
                "orchestrators": [{k: enc(v) for k, v in o.__dict__.items()} for o in self.orchestrators],
                "steps": [{k: enc(v) for k, v in s.__dict__.items()} for s in self.steps]}

    @staticmethod
    def from_dict(data: Mapping[str, Any]) -> DispatchPlan:
        try:
            orchs = tuple(Orchestrator(**{**o, "harness": ExecHarness(o["harness"])}) for o in data["orchestrators"])
            steps = tuple(Step(**{**s, "command": Command(s["command"]), "harness": ExecHarness(s["harness"]),
                                  "depends_on": tuple(s.get("depends_on", ())),
                                  "ladder": tuple(Rung(r) for r in s.get("ladder", ()))}) for s in data["steps"])
            return DispatchPlan(str(data["goal"]), str(data["repo"]), orchs, steps, tuple(data.get("notes", ())),
                                tuple(data.get("escalations", ())))
        except (KeyError, TypeError, ValueError) as exc:
            raise DispatchError(f"not a dispatch plan: {exc}") from exc


# --- the routing rule -------------------------------------------------------------------------------------------

def validate_routing(command: Command, harness: ExecHarness, model: str, policy: DispatchPolicy) -> None:
    """`/autospec-define` only under claude (never the qwen4 model, never Opus: Opus is for orchestration);
    `/autospec-run` only under pi with the configured qwen4 model. Anything else raises RoutingViolation."""
    if command is Command.RUN:
        if harness is not ExecHarness.PI:
            raise RoutingViolation(command, harness, model, "autospec-run runs only under pi with qwen4")
        if model != policy.qwen4_model:
            raise RoutingViolation(command, harness, model, f"autospec-run needs the model {policy.qwen4_model}")
        return
    if harness is not ExecHarness.CLAUDE:
        raise RoutingViolation(command, harness, model, "autospec-define runs only under claude")
    if model == policy.qwen4_model:
        raise RoutingViolation(command, harness, model, "autospec-define never runs on the qwen4 model")
    if model.lower() in {"opus", policy.orchestrator_model.lower()}:
        raise RoutingViolation(command, harness, model, "Opus is for orchestration only")


def validate_plan(plan: DispatchPlan, policy: DispatchPolicy) -> None:
    """Every rule that does not need the live fleet: routing, Opus-only-orchestrates, effort/Fable flags, caps."""
    if len(plan.orchestrators) > policy.max_orchestrators:
        raise LimitViolation(f"{len(plan.orchestrators)} orchestrators > max_orchestrators {policy.max_orchestrators}")
    for o in plan.orchestrators:
        if o.harness is not ExecHarness.CLAUDE or o.model != policy.orchestrator_model or o.executes:
            raise LimitViolation(f"orchestrator {o.id} must be claude/{policy.orchestrator_model} and never execute")
        _check_effort_and_model(o.id, o.effort, o.model, policy)
        _check_names(o.id, o.machine)
        _check_path(o.id, o.cwd, policy, allow_root=True)
        if o.role != ORCHESTRATOR_ROLE:
            raise LimitViolation(f"orchestrator {o.id}: the role text is fixed and was edited")
    runs = [s for s in plan.steps if s.command is Command.RUN]
    if len(runs) > policy.max_executors:
        raise LimitViolation(f"{len(runs)} concurrent executors > max_executors {policy.max_executors}")
    for s in plan.steps:
        validate_routing(s.command, s.harness, s.model, policy)
        _check_effort_and_model(s.id, s.effort, s.model, policy)
        _check_names(s.id, s.machine)
        _check_path(s.id, s.worktree, policy, allow_root=False)
        _check_prompt(s, plan.goal, policy)


def _check_path(ident: str, value: str, policy: DispatchPolicy, *, allow_root: bool) -> None:
    """A cwd or worktree is an absolute, already-resolved path of plain segments strictly under the policy root (the
    root itself only for an orchestrator): no `..`, no symlink out, nothing a CLI could read as a flag."""
    root = Path(policy.worktree_root).expanduser().resolve()
    path = Path(value) if isinstance(value, str) else Path()
    why = None
    if not isinstance(value, str) or not value or not path.is_absolute():
        why = "is not an absolute path"
    elif str(path) != value or path.resolve() != path or "\x00" in value:
        why = "is not a resolved path (no `..`, `.`, symlinks or repeated slashes)"
    elif path == root:
        why = None if allow_root else "must be a worktree below the root, not the root itself"
    elif not path.is_relative_to(root):
        why = f"is outside the worktree root {root}"
    elif not all(_SEGMENT.fullmatch(part) for part in path.relative_to(root).parts):
        why = "has a path segment that is not plain"
    if why is not None:
        raise LimitViolation(f"{ident}: {value!r} {why} (policy dispatch.worktree_root)")


def _check_names(ident: str, machine: str | None) -> None:
    for value in (ident, machine):
        if value is not None and not _IDENT.fullmatch(value):
            raise LimitViolation(f"{ident}: {value!r} is not a plain id or machine name")


def _check_prompt(s: Step, goal: str, policy: DispatchPolicy) -> None:
    """The prompt typed into the launched agent is exactly what build_plan composes for its command, never free text."""
    if s.command is Command.RUN:
        if s.profile != policy.autospec_profile or s.prompt != f"{Command.RUN.value} --profile {policy.autospec_profile}":
            raise LimitViolation(f"{s.id}: a run step's prompt and profile are fixed by policy (autospec_profile)")
    elif s.prompt != f"{Command.DEFINE.value} {goal}":
        raise LimitViolation(f"{s.id}: a define step's prompt must be exactly `{Command.DEFINE.value} <goal>`")


def _check_effort_and_model(what: str, effort: str, model: str, policy: DispatchPolicy) -> None:
    if effort.lower() in _HIGH_EFFORT and not policy.allow_max_effort:
        raise LimitViolation(f"{what}: effort {effort} needs a human approval (policy dispatch.allow_max_effort)")
    if "fable" in model.lower() and not policy.allow_fable:
        raise LimitViolation(f"{what}: Fable needs a human approval (policy dispatch.allow_fable)")


# --- building a plan --------------------------------------------------------------------------------------------

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "work"


def branch_for(worktree: str) -> str:
    """The branch a step's worktree is created on: `feat/<slug of the worktree's directory name>`, always plain."""
    branch = f"feat/{_slug(Path(worktree).name)[-80:].lstrip('-')}"  # keep the distinguishing tail
    if not _BRANCH.fullmatch(branch):
        raise LimitViolation(f"{worktree!r}: cannot derive a plain branch name")
    return branch


def pane_room(c: MachineCapacity, max_panes: int) -> int:
    """Free pane slots on a machine. An unknown pane count has NO room (same answer as placement.py)."""
    return 0 if c.panes_by_harness is None else max_panes - sum(c.panes_by_harness.values())


def build_plan(goal: str, repo: str, policy: DispatchPolicy, caps: Sequence[MachineCapacity], *, executors: int,
               worktrees_root: Path, min_free_gb: float, max_panes: int, avoid: Mapping[str, str]) -> DispatchPlan:
    """One define step then `executors` parallel run steps, each placed through placement.py. Machines in `avoid`
    (open breaker, stall, conflict) are never used; an unplaced item is escalated, not forced onto a bad machine."""
    if not 1 <= executors <= policy.max_executors:
        raise LimitViolation(f"executors={executors} is outside 1..{policy.max_executors} (policy dispatch.max_executors)")
    notes = tuple(f"{m} avoided: {why}" for m, why in sorted(avoid.items()))
    pool = {c.machine: c for c in caps if c.machine not in avoid}
    escalations: list[str] = []
    req = Requirement(min_free_gb, max_panes)

    def place(what: str, harness: Harness) -> str | None:
        best = choose_machine(pool.values(), req).best
        if best is None:
            escalations.append(f"no machine can host {what}: " + choose_machine(pool.values(), req).reason)
            return None
        c = pool[best]
        counts = dict(c.panes_by_harness or {})
        counts[harness] = counts.get(harness, 0) + 1
        pool[best] = replace(c, panes_by_harness=counts)
        return best

    orch = Orchestrator("orchestrator-1", ExecHarness.CLAUDE, policy.orchestrator_model, "default",
                        ORCHESTRATOR_ROLE,
                        str(worktrees_root), place("the orchestrator", Harness.CLAUDE))
    base = _slug(repo)
    define_id = "step-1-define"
    define = Step(define_id, Command.DEFINE, ExecHarness.CLAUDE, policy.define_model, None,
                  f"{Command.DEFINE.value} {goal}", str(worktrees_root / f"{base}-define"),
                  machine=place("the define step", Harness.CLAUDE), ladder=(Rung.RESTART, Rung.ESCALATE))
    runs = tuple(
        Step(f"step-{n + 2}-run-{n + 1}", Command.RUN, ExecHarness.PI, policy.qwen4_model, policy.autospec_profile,
             f"{Command.RUN.value} --profile {policy.autospec_profile}", str(worktrees_root / f"{base}-run-{n + 1}"),
             machine=place(f"run executor {n + 1}", Harness.PI), depends_on=(define_id,),
             ladder=(Rung.RESTART, Rung.SONNET_TAKEOVER, Rung.ESCALATE))
        for n in range(executors))
    plan = DispatchPlan(goal, repo, (orch,), (define, *runs), notes, tuple(escalations))
    validate_plan(plan, policy)
    return plan


# --- applying a plan --------------------------------------------------------------------------------------------

class LaunchSink(Protocol):
    def create_tab(self, machine: str, cwd: str, label: str) -> str: ...
    def start_agent(self, machine: str, pane: str, name: str, kind: str, args: Sequence[str]) -> None: ...
    def send_prompt(self, machine: str, pane: str, text: str) -> None: ...


class WorktreeSink(Protocol):
    """Creates a step's worktree before its tab opens. It raises OSError when it cannot, or when the path already holds
    something that is not that worktree; the step is then refused and nothing is launched."""

    def create(self, repo: str, path: str, branch: str) -> None: ...


class GateLike(Protocol):
    def refusal(self) -> str | None: ...


@dataclass(frozen=True)
class RunOutcome:
    applied: bool
    refusal: str | None = None
    launched: tuple[str, ...] = ()
    deferred: tuple[Step, ...] = ()


class HerdrLaunchSink:
    """The real seam: existing `herdr [--machine M] tab create` / `agent start` / `agent prompt` calls, nothing else."""

    def __init__(self, herdr_bin: str = "herdr") -> None:
        self._bin = herdr_bin

    def _run(self, machine: str, args: Sequence[str]) -> str:
        cmd = [self._bin, *([] if machine == LOCAL_MACHINE else ["--machine", machine]), *args]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=LAUNCH_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"herdr {' '.join(args[:2])} timed out") from exc
        if done.returncode != 0:
            raise OSError(f"herdr {' '.join(args[:2])} failed: {done.stderr.strip()[:200]}")
        return done.stdout

    def create_tab(self, machine: str, cwd: str, label: str) -> str:
        out = self._run(machine, ["tab", "create", "--cwd", cwd, "--label", label, "--no-focus"])
        try:
            found = json.dumps(json.loads(out))
        except ValueError:
            found = out
        match = _PANE_ID.search(found)
        if match is None:
            raise OSError("tab create did not report a pane id")
        return match.group(0)

    def start_agent(self, machine: str, pane: str, name: str, kind: str, args: Sequence[str]) -> None:
        self._run(machine, ["agent", "start", name, "--kind", kind, "--pane", pane, *(["--", *args] if args else [])])

    def send_prompt(self, machine: str, pane: str, text: str) -> None:
        self._run(machine, ["agent", "prompt", pane, text])


class GitWorktreeSink:
    """The real seam: `git -C <repo> worktree add <path> -b <branch> <default branch>`. `repo` must be a local checkout."""

    def _git(self, repo: str, *args: str) -> str:
        try:
            done = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=LAUNCH_TIMEOUT_S,
                                  check=False)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"git {args[0]} timed out") from exc
        if done.returncode != 0:
            raise OSError(f"git {' '.join(args[:2])} failed: {done.stderr.strip()[:200]}")
        return done.stdout

    def _default_branch(self, repo: str) -> str:
        try:
            return self._git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
        except OSError:
            for name in ("main", "master"):
                try:
                    self._git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
                except OSError:
                    continue
                return name
        raise OSError(f"{repo}: no default branch (origin/HEAD, main or master)")

    def _is_that_worktree(self, repo: str, path: Path, branch: str) -> bool:
        current: Path | None = None
        for line in self._git(repo, "worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "):
                current = Path(line.removeprefix("worktree ")).resolve()
            elif line == f"branch refs/heads/{branch}" and current == path.resolve():
                return True
        return False

    def create(self, repo: str, path: str, branch: str) -> None:
        if not Path(repo).is_absolute() or not Path(repo).is_dir():
            raise OSError(f"{repo!r} is not a local git checkout (an absolute path is needed to create worktrees)")
        if not _BRANCH.fullmatch(branch) or not Path(path).is_absolute():
            raise OSError(f"refusing branch {branch!r} / path {path!r}")
        self._git(repo, "rev-parse", "--git-dir")
        target = Path(path)
        if target.exists():
            if self._is_that_worktree(repo, target, branch):
                return
            if not target.is_dir() or any(target.iterdir()):
                raise OSError(f"{path} already exists with unrelated content")
        target.parent.mkdir(parents=True, exist_ok=True)
        self._git(repo, "worktree", "add", path, "-b", branch, self._default_branch(repo))


def _machine_of(breaker: OpenBreaker) -> str:
    return breaker.pane.split("/", 1)[0]


def _refusal(plan: DispatchPlan, policy: Policy, gate: GateLike, breakers: Iterable[OpenBreaker],
             pane_room: Mapping[str, int] | None) -> str | None:
    if not policy.dispatch.allow_apply:
        return "refused: policy dispatch.allow_apply is false (set it true to let --apply launch anything)"
    if (stopped := gate.refusal()) is not None:
        return f"refused: {stopped}"
    placed = [x.machine for x in (*plan.orchestrators, *plan.steps)]
    if None in placed:
        return "refused: unplaced item(s) in the plan: " + ("; ".join(plan.escalations) or "no machine")
    used = {m for m in placed if m}
    if hit := [b for b in breakers if _machine_of(b) in used]:
        return f"refused: open breaker on {hit[0].pane} ({hit[0].reason}); reset it or re-plan"
    if pane_room is not None:
        for machine in sorted(used):
            if placed.count(machine) > pane_room.get(machine, 0):
                return f"refused: pane cap on {machine} (needs {placed.count(machine)}, room {pane_room.get(machine, 0)})"
    return None


def run_plan(plan: DispatchPlan, policy: Policy, sink: LaunchSink, audit: AuditLog, *, apply: bool,
             worktrees: WorktreeSink, gate: GateLike, breakers: Iterable[OpenBreaker] = (), pane_room: Mapping[str, int] | None = None,
             only: Sequence[str] = ()) -> RunOutcome:
    """Validate (always), audit, and launch only with `apply` and every gate open. Without `only`, the orchestrator and
    the steps with no dependencies launch; the rest are deferred to the orchestrator. With `only`, just those steps."""
    validate_plan(plan, policy.dispatch)
    audit.record_event("dispatch_plan", goal=plan.goal, repo=plan.repo, apply=apply, plan=plan.to_dict())
    if unknown := [i for i in only if i not in {s.id for s in plan.steps}]:
        why = f"--only names no step in the plan: {', '.join(unknown)}"
        audit.record_event("dispatch_refused", reason=why)
        raise DispatchError(why)
    if not apply:
        return RunOutcome(False)
    if (why := _refusal(plan, policy, gate, list(breakers), pane_room)) is not None:
        audit.record_event("dispatch_refused", reason=why)
        return RunOutcome(False, why)
    chosen = [s for s in plan.steps if s.id in only] if only else [s for s in plan.steps if not s.depends_on]
    items: list[tuple[str, str, str, str, str, list[str], str]] = []
    if not only:
        items += [(o.id, o.machine or "", o.cwd, o.harness.value, o.model, ["--model", o.model], f"{o.role}. Goal: {plan.goal}")
                  for o in plan.orchestrators]
    items += [(s.id, s.machine or "", s.worktree, s.harness.value, s.model, ["--model", s.model], s.prompt)
              for s in chosen]
    for s in chosen:  # every step's worktree exists before anything is launched; a failure refuses the lot
        try:
            worktrees.create(plan.repo, s.worktree, branch_for(s.worktree))
        except (OSError, LimitViolation) as exc:
            why = f"worktree for {s.id} refused: {exc}"
            audit.record_event("dispatch_refused", reason=why, item=s.id, worktree=s.worktree)
            return RunOutcome(False, why)
    launched: list[str] = []
    for ident, machine, cwd, kind, _model, args, prompt in items:
        try:
            pane = sink.create_tab(machine, cwd, ident)
            sink.start_agent(machine, pane, ident, kind, args)
            sink.send_prompt(machine, pane, prompt)
        except OSError as exc:
            audit.record_event("dispatch_failed", item=ident, machine=machine, error=str(exc))
            return RunOutcome(False, f"launch of {ident} failed: {exc}", tuple(launched))
        launched.append(ident)
        audit.record_event("dispatch_launch", item=ident, machine=machine, pane=pane, harness=kind, cwd=cwd)
    return RunOutcome(True, None, tuple(launched), tuple(s for s in plan.steps if s not in chosen and not only))
