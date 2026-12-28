"""PR and CI watch: for the repos and branches the fleet's sessions work on, what state is each pull request in and what
would move it forward. Read-only and deterministic: `gh` (the user's own login) and Woodpecker reads, no model.

CI is per repo. Woodpecker (ci.metabolomics.us) is read through the `ci/woodpecker/...` status contexts that `gh pr view`
reports; GitHub Actions is never assumed, never read as a gate and never recommended. A finding carries a RECOMMENDED
action (what the rules say would help) and the EFFECTIVE one (what the `ci:` policy lets the supervisor propose; every
push or merge is ESCALATE by default). Nothing here executes anything: no push, no merge, no retrigger.

Hard rules: where `.herdr/pipeline.yaml` is `mode: on`, `herdr-eng ship` arms auto-merge, GitHub merges and nobody
merges by hand, so MERGE_WHEN_GREEN is never recommended there and a fix goes through `herdr-eng ship`; a held, draft,
conflicting or review-blocked PR (or one that would need --admin or a force) always ESCALATEs."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import yaml

from ..side_pane.ci_fetch import repo_slug
from .ci_cache import CiCache
from .models import LOCAL_MACHINE, CiAction, PaneRef
from .policy import CiPolicy
from .woodpecker import TOKEN_FILE, LogEvidence, WoodpeckerLogReader

PR_FIELDS = ("number,url,state,isDraft,mergeStateStatus,mergeable,reviewDecision,labels,headRefName,headRefOid,"
             "baseRefName,statusCheckRollup,autoMergeRequest,updatedAt,mergedAt,title")
PROTECTED = frozenset({"main", "master"})
HOLD_LABELS = frozenset({"hold", "on-hold", "held", "do-not-merge", "dont-merge", "wip", "blocked", "needs-human"})
CALL_TIMEOUT_S = 20.0
DEFAULT_WORKERS = 8
_PR_LINK = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_PIPELINE_URL = re.compile(r"/repos/(\d+)/pipeline/(\d+)(?:/(\d+))?")
_WOODPECKER_CONTEXT = "ci/woodpecker/"
_REVIEW_CONTEXT = re.compile(r"review", re.IGNORECASE)
_GIT_S = 8.0


class CiSystem(StrEnum):
    WOODPECKER = "woodpecker"
    NONE = "none"


class CiClass(StrEnum):
    GREEN = "converged_green"
    RED = "red"
    PENDING = "pending"
    PENDING_TOO_LONG = "pending_too_long"
    BLOCKED_ON_HUMAN = "blocked_on_human"
    NO_REQUIRED_CHECKS = "no_required_checks"


class RedCause(StrEnum):
    FLAKY_HANG = "flaky_hang"
    LINT = "lint"
    TEST = "test"
    INFRA = "infra"
    CI_UNREACHABLE = "ci_unreachable"
    UNKNOWN = "unknown"


class CheckState(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    PENDING = "pending"
    OTHER = "other"


_CHECK_STATE = {"SUCCESS": CheckState.SUCCESS, "FAILURE": CheckState.FAILURE, "ERROR": CheckState.FAILURE,
                "PENDING": CheckState.PENDING, "EXPECTED": CheckState.PENDING}


@dataclass(frozen=True)
class Check:
    name: str
    state: CheckState
    started_at: float | None = None
    url: str | None = None


@dataclass(frozen=True)
class PrFacts:
    repo: str
    number: int
    url: str
    branch: str
    title: str
    open: bool
    draft: bool
    labels: frozenset[str]
    review_decision: str
    merge_state: str
    mergeable: str
    auto_merge: bool
    woodpecker: tuple[Check, ...]
    reviews: tuple[Check, ...]
    other_checks: int
    actions_ignored: int
    pipeline_mode_on: bool


@dataclass(frozen=True)
class CiFinding:
    repo: str
    number: int
    url: str
    branch: str
    title: str
    ci_system: CiSystem
    klass: CiClass
    reason: str
    recommended: CiAction
    effective: CiAction
    pipeline_mode_on: bool
    cause: RedCause | None = None
    failing: tuple[str, ...] = ()
    evidence: LogEvidence | None = None
    panes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "pr": self.number, "url": self.url, "branch": self.branch, "title": self.title,
                "ci_system": self.ci_system.value, "class": self.klass.value, "reason": self.reason,
                "recommended": self.recommended.value, "effective": self.effective.value,
                "pipeline_mode_on": self.pipeline_mode_on, "cause": self.cause.value if self.cause else None,
                "failing": list(self.failing), "panes": list(self.panes),
                "evidence": ({"step": self.evidence.step, "truncated": self.evidence.truncated,
                              "tail": list(self.evidence.tail), "log_url": self.evidence.log_url,
                              "unreachable": self.evidence.unreachable} if self.evidence else None)}


# --- parsing the gh JSON -------------------------------------------------------------------------------------------

def _epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_pr(row: dict[str, Any], repo: str, *, pipeline_mode_on: bool = False) -> PrFacts:
    """Facts of one `gh pr view/list --json` row. Only `ci/woodpecker/*` status contexts are CI; review gates are
    contexts naming a review; GitHub Actions check runs are counted and ignored."""
    woodpecker: list[Check] = []
    reviews: list[Check] = []
    other = ignored = 0
    for item in row.get("statusCheckRollup") or []:
        if not isinstance(item, dict):
            continue
        if item.get("__typename") == "StatusContext":
            name = str(item.get("context") or "")
            check = Check(name, _CHECK_STATE.get(str(item.get("state")), CheckState.OTHER),
                          _epoch(item.get("startedAt")), item.get("targetUrl") or None)
            if name.startswith(_WOODPECKER_CONTEXT):
                woodpecker.append(check)
            elif _REVIEW_CONTEXT.search(name):
                reviews.append(check)
            else:
                other += 1
        elif item.get("workflowName"):
            ignored += 1  # a GitHub Actions run: not this fleet's CI, never a gate here
        else:
            other += 1  # a check run from an app (GitGuardian and the like)
    return PrFacts(
        repo=repo, number=int(row.get("number") or 0), url=str(row.get("url") or ""),
        branch=str(row.get("headRefName") or ""), title=str(row.get("title") or ""),
        open=row.get("state") == "OPEN", draft=bool(row.get("isDraft")),
        labels=frozenset(str(label.get("name", "")).lower() for label in row.get("labels") or []
                         if isinstance(label, dict)),
        review_decision=str(row.get("reviewDecision") or ""), merge_state=str(row.get("mergeStateStatus") or ""),
        mergeable=str(row.get("mergeable") or ""), auto_merge=bool(row.get("autoMergeRequest")),
        woodpecker=tuple(woodpecker), reviews=tuple(reviews), other_checks=other, actions_ignored=ignored,
        pipeline_mode_on=pipeline_mode_on)


def pipeline_ref(check: Check) -> tuple[int, int, int | None] | None:
    """(repo id, pipeline number, workflow id) from a Woodpecker context's target URL."""
    found = _PIPELINE_URL.search(check.url or "")
    if not found:
        return None
    return int(found.group(1)), int(found.group(2)), int(found.group(3)) if found.group(3) else None


# --- classification (pure) -----------------------------------------------------------------------------------------

_INFRA = re.compile(r"no space left on device|connection refused|connection reset|could not resolve|temporary failure in "
                    r"name resolution|tls handshake timeout|context deadline exceeded|imagepull|toomanyrequests|rate "
                    r"limit|oomkilled|exit code 137|agent (?:lost|disconnected)|i/o timeout|502 bad gateway|"
                    r"503 service unavailable|docker daemon", re.IGNORECASE)
_LINT = re.compile(r"ruff|would reformat|eslint|prettier|flake8|black --check|gofmt|clippy|mypy|pyright|\bE\d{3}\b",
                   re.IGNORECASE)
_TEST_FAIL = re.compile(r"\bFAILED\b|AssertionError|\d+ failed|FAIL:|Error: expect|assert ", re.IGNORECASE)
_TEST_DONE = re.compile(r"\d+ passed|=+ .* in [\d.]+s|^ok\s", re.IGNORECASE | re.MULTILINE)
_LINT_STEP = re.compile(r"lint|format|style|structural|typecheck|type-check", re.IGNORECASE)
_HANG_STEP = re.compile(r"unit-gates")


def step_name(check: Check) -> str:
    return check.name.removeprefix(_WOODPECKER_CONTEXT).removeprefix("pr/").removeprefix("push/")


def classify_cause(step: str, evidence: LogEvidence | None) -> RedCause:
    """Why a CI step failed, from its name and the tail of its log. `unit-gates` that ends without a test summary, in a
    log that was cut short, is the known hang (see AGENTS.md): retrigger, do not assume a code failure."""
    if evidence is not None and evidence.unreachable:
        return RedCause.CI_UNREACHABLE
    text = "\n".join(evidence.tail) if evidence else ""
    if text and _TEST_FAIL.search(text) and _TEST_DONE.search(text):
        return RedCause.TEST
    if _INFRA.search(text):
        return RedCause.INFRA
    if _HANG_STEP.search(step) and evidence is not None and (evidence.truncated or not _TEST_DONE.search(text)):
        return RedCause.FLAKY_HANG
    if _LINT.search(text) or _LINT_STEP.search(step):
        return RedCause.LINT
    if text and _TEST_FAIL.search(text):
        return RedCause.TEST
    return RedCause.UNKNOWN


def _blocked_reason(facts: PrFacts) -> str | None:
    held = sorted(facts.labels & HOLD_LABELS)
    if held:
        return f"held by label {', '.join(held)}"
    if facts.draft:
        return "draft pull request"
    if facts.mergeable == "CONFLICTING" or facts.merge_state == "DIRTY":
        return "merge conflict: a human resolves it"
    if facts.review_decision == "CHANGES_REQUESTED":
        return "changes requested by a reviewer"
    return None


def _pending_age_s(checks: Sequence[Check], now: float) -> float:
    starts = [c.started_at for c in checks if c.state is CheckState.PENDING and c.started_at]
    return now - min(starts) if starts else 0.0


@dataclass(frozen=True)
class _Verdict:
    klass: CiClass
    reason: str
    action: CiAction
    cause: RedCause | None = None
    failing: tuple[str, ...] = ()
    evidence: LogEvidence | None = None


def primary_failure(failing: Sequence[Check]) -> Check:
    """The failing check to read a log for: a shard or gate step before the aggregate `unit-gates` roll-up."""
    return next((c for c in failing if c.name.rsplit("/", 1)[-1] != "unit-gates"), failing[0])


def _red(facts: PrFacts, failing: list[Check], evidence: dict[str, LogEvidence]) -> _Verdict:
    first = primary_failure(failing)
    step = step_name(first)
    log = evidence.get(first.name)
    cause = classify_cause(step, log)
    names = tuple(step_name(c) for c in failing)
    if cause is RedCause.FLAKY_HANG:
        action, why = CiAction.RETRIGGER_EMPTY_COMMIT, f"{step} looks hung (log cut short, no test summary): retrigger with an empty commit"
    elif cause in (RedCause.LINT, RedCause.TEST):
        action = CiAction.SHIP_VIA_HERDR_ENG if facts.pipeline_mode_on else CiAction.FIX_AND_PUSH
        why = f"{step} failed on {cause.value}: fix and push"
    elif cause is RedCause.CI_UNREACHABLE:
        action, why = CiAction.ESCALATE, f"{step} failed; Woodpecker is unreachable from here, so the log was not read"
    else:
        action, why = CiAction.ESCALATE, f"{step} failed, cause {cause.value}: a human looks"
    return _Verdict(CiClass.RED, why, action, cause, names, log)


def classify_pr(facts: PrFacts, now: float, policy: CiPolicy | None = None,
                evidence: dict[str, LogEvidence] | None = None) -> CiFinding | None:
    """One finding for an open pull request; None for a merged or closed one. See the module docstring for the rules."""
    if not facts.open:
        return None
    policy = policy or CiPolicy()
    evidence = evidence or {}
    system = CiSystem.WOODPECKER if facts.woodpecker else CiSystem.NONE
    failing = [c for c in facts.woodpecker if c.state is CheckState.FAILURE]
    pending = [c for c in facts.woodpecker if c.state is CheckState.PENDING]
    blocked = _blocked_reason(facts)
    hard = blocked is not None
    if blocked:
        verdict = _Verdict(CiClass.BLOCKED_ON_HUMAN, blocked, CiAction.ESCALATE)
    elif failing:
        verdict = _red(facts, failing, evidence)
    elif pending:
        too_long = _pending_age_s(pending, now) >= policy.pending_too_long_minutes * 60
        hang = any(_HANG_STEP.search(step_name(c)) for c in pending)
        if too_long and hang:
            verdict = _Verdict(CiClass.PENDING_TOO_LONG, f"{', '.join(step_name(c) for c in pending)} pending for "
                               f"{_pending_age_s(pending, now) / 60:.0f} min: the known unit-gates hang, retrigger "
                               "with an empty commit", CiAction.RETRIGGER_EMPTY_COMMIT, RedCause.FLAKY_HANG,
                               tuple(step_name(c) for c in pending))
        elif too_long:
            verdict = _Verdict(CiClass.PENDING_TOO_LONG, f"pending for {_pending_age_s(pending, now) / 60:.0f} min",
                               CiAction.ESCALATE, None, tuple(step_name(c) for c in pending))
        else:
            verdict = _Verdict(CiClass.PENDING, "CI still running", CiAction.NONE)
    elif any(c.state is CheckState.FAILURE for c in facts.reviews):
        verdict = _Verdict(CiClass.BLOCKED_ON_HUMAN, "a review gate failed: " + ", ".join(
            c.name for c in facts.reviews if c.state is CheckState.FAILURE), CiAction.ESCALATE)
        hard = True
    elif not facts.woodpecker:
        verdict = _Verdict(CiClass.NO_REQUIRED_CHECKS, "no Woodpecker check is reported for this pull request "
                           "(not assumed to be GitHub Actions): merging without checks is a human call",
                           CiAction.ESCALATE)
    elif any(c.state is CheckState.PENDING for c in facts.reviews):
        verdict = _Verdict(CiClass.PENDING, "CI green, review gate still running", CiAction.NONE)
    elif facts.merge_state in {"BLOCKED", "BEHIND"}:
        verdict = _Verdict(CiClass.BLOCKED_ON_HUMAN, f"CI green but GitHub reports the PR {facts.merge_state.lower()} "
                           "(a missing approval or a stale branch: only --admin or a rebase moves it)",
                           CiAction.ESCALATE)
        hard = True
    elif facts.pipeline_mode_on and facts.auto_merge:
        verdict = _Verdict(CiClass.GREEN, "converged and green; .herdr/pipeline.yaml is mode on and auto-merge is "
                           "armed: GitHub merges, nobody merges by hand", CiAction.NONE)
    elif facts.pipeline_mode_on:
        verdict = _Verdict(CiClass.GREEN, "converged and green, but auto-merge is not armed, so GitHub will not merge "
                           "it: run `herdr-eng ship` again (.herdr/pipeline.yaml is mode on, nobody merges by hand)",
                           CiAction.SHIP_VIA_HERDR_ENG)
    elif facts.auto_merge:
        verdict = _Verdict(CiClass.GREEN, "converged and green; auto-merge is already armed", CiAction.NONE)
    else:
        verdict = _Verdict(CiClass.GREEN, "converged with green required checks: arm `gh pr merge --auto --squash` "
                           "(the repo's documented path)", CiAction.MERGE_WHEN_GREEN)
    effective = CiAction.ESCALATE if hard else policy.effective(verdict.action)
    return CiFinding(facts.repo, facts.number, facts.url, facts.branch, facts.title, system, verdict.klass,
                     verdict.reason, verdict.action, effective, facts.pipeline_mode_on, verdict.cause, verdict.failing,
                     verdict.evidence)


# --- targets: which repos, branches and PRs the fleet works on ---------------------------------------------------

@dataclass(frozen=True)
class Target:
    repo: str
    branch: str | None
    number: int | None
    worktree: Path | None
    panes: tuple[str, ...]


def _git(cwd: str | Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True, text=True,
                              timeout=_GIT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def collect_targets(panes: Sequence[PaneRef], pr_links: dict[str, Sequence[str]] | None = None,
                    repos: Sequence[str] | None = None) -> list[Target]:
    """One target per (repo, PR) or (repo, branch) the local panes sit on, from read-only git facts in each pane's
    directory plus the PR links recorded in the session contexts (`pr_links`, keyed by pane key)."""
    found: dict[tuple[str, str | int], tuple[Target, list[str]]] = {}
    wanted = {r.lower() for r in repos or ()}

    def add(repo: str, branch: str | None, number: int | None, worktree: Path | None, pane: str) -> None:
        if wanted and repo.lower() not in wanted:
            return
        key = (repo.lower(), number if number is not None else branch or "")
        if key in found:
            found[key][1].append(pane)
            return
        found[key] = (Target(repo, branch, number, worktree, ()), [pane])

    for pane in panes:
        if pane.machine == LOCAL_MACHINE and pane.cwd and Path(pane.cwd).is_dir():
            remote = _git(pane.cwd, "remote", "get-url", "origin")
            slug = repo_slug(remote) if remote else None
            branch = _git(pane.cwd, "branch", "--show-current")
            top = _git(pane.cwd, "rev-parse", "--show-toplevel")
            if slug and branch and branch not in PROTECTED:
                add(slug, branch, None, Path(top) if top else None, pane.key)
        for link in (pr_links or {}).get(pane.key, ()):
            m = _PR_LINK.fullmatch(link)
            if m:
                add(m.group(1), None, int(m.group(2)), None, pane.key)
    return [Target(t.repo, t.branch, t.number, t.worktree, tuple(dict.fromkeys(p))) for t, p in found.values()]


# --- the reader seam and its real implementation -------------------------------------------------------------------

class CiReader(Protocol):
    def read_pr(self, target: Target) -> dict[str, Any] | None: ...
    def pipeline_mode_on(self, target: Target) -> bool: ...
    def failure_evidence(self, repo: str, check: Check) -> LogEvidence | None: ...


class LiveCiReader:
    """`gh` with the user's own login (read-only verbs only), the checkout's `.herdr/pipeline.yaml`, and the stored log
    of a failing Woodpecker step read by a `WoodpeckerLogReader` (read-only token file, allowed origin only). The token
    is never printed, stored or put in a finding: tails are redacted twice. Every call has a timeout."""

    def __init__(self, token_file: Path = TOKEN_FILE, *, logs: LogTail | None = None,
                 call_timeout_s: float = CALL_TIMEOUT_S) -> None:
        self._call_timeout_s = call_timeout_s
        self._logs: LogTail = logs or WoodpeckerLogReader(token_file, timeout_s=min(call_timeout_s, 6.0))

    def _gh(self, *args: str) -> Any:
        try:
            done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=self._call_timeout_s,
                                  check=False)
            return json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else None
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    def read_pr(self, target: Target) -> dict[str, Any] | None:
        if target.number is not None:
            data = self._gh("pr", "view", str(target.number), "--repo", target.repo, "--json", PR_FIELDS)
            return data if isinstance(data, dict) else None
        data = self._gh("pr", "list", "--repo", target.repo, "--head", target.branch or "", "--state", "open",
                        "--limit", "1", "--json", PR_FIELDS)
        return data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None

    def pipeline_mode_on(self, target: Target) -> bool:
        return pipeline_mode_on(target.worktree)

    def failure_evidence(self, repo: str, check: Check) -> LogEvidence | None:
        if not check.url:
            return None
        try:
            return self._logs.tail(check.url)
        except Exception:  # an unreadable log only means no evidence
            return None


class LogTail(Protocol):
    def tail(self, url: str | None) -> LogEvidence | None: ...


class TimingReader:
    """Wraps a CiReader and records how long every call took (thread-safe), for `supervisor ci --timing`."""

    def __init__(self, inner: CiReader) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self._calls: list[dict[str, Any]] = []

    def _timed(self, op: str, target: str, fn: Any, *args: Any) -> Any:
        started = time.monotonic()
        result = None
        try:
            result = fn(*args)
            return result
        finally:
            took = round(time.monotonic() - started, 3)
            with self._lock:
                self._calls.append({"op": op, "target": target, "seconds": took, "ok": result is not None})

    def read_pr(self, target: Target) -> dict[str, Any] | None:
        return self._timed("read_pr", _label(target), self._inner.read_pr, target)

    def pipeline_mode_on(self, target: Target) -> bool:
        return self._timed("pipeline_mode_on", _label(target), self._inner.pipeline_mode_on, target)

    def failure_evidence(self, repo: str, check: Check) -> LogEvidence | None:
        return self._timed("failure_evidence", f"{repo} {step_name(check)}", self._inner.failure_evidence, repo, check)

    def summary(self, wall_s: float) -> dict[str, Any]:
        with self._lock:
            calls = sorted(self._calls, key=lambda c: -c["seconds"])
        by_op: dict[str, dict[str, Any]] = {}
        for c in calls:
            o = by_op.setdefault(c["op"], {"n": 0, "total_s": 0.0, "max_s": 0.0})
            o["n"] += 1
            o["total_s"] = round(o["total_s"] + c["seconds"], 3)
            o["max_s"] = max(o["max_s"], c["seconds"])
        return {"wall_s": round(wall_s, 3), "by_op": by_op, "calls": calls}


def pipeline_mode_on(worktree: Path | None) -> bool:
    """True when the checkout's `.herdr/pipeline.yaml` says `mode: on`; anything unreadable is not on."""
    if worktree is None:
        return False
    try:
        data = yaml.safe_load((worktree / ".herdr" / "pipeline.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return False
    return isinstance(data, dict) and data.get("mode") in (True, "on")  # YAML 1.1 reads a bare `on` as true


# --- the watch -----------------------------------------------------------------------------------------------------

def _label(target: Target) -> str:
    return f"{target.repo}#{target.number}" if target.number else f"{target.repo}@{target.branch}"


def _key(target: Target) -> str:
    return f"{target.repo.lower()}#{target.number}" if target.number else f"{target.repo.lower()}@{target.branch}"


@dataclass
class CiReport:
    findings: list[CiFinding] = field(default_factory=list)
    targets: int = 0
    unread: list[str] = field(default_factory=list)
    skipped_closed: int = 0
    skipped_closed_known: int = 0
    cache_hits: int = 0
    partial: bool = False
    not_read: list[str] = field(default_factory=list)
    no_evidence: list[str] = field(default_factory=list)
    timing: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        classes: dict[str, int] = {}
        for f in self.findings:
            classes[f.klass.value] = classes.get(f.klass.value, 0) + 1
        out: dict[str, Any] = {
            "targets": self.targets, "prs": len(self.findings), "by_class": classes, "unread": self.unread,
            "skipped_closed": self.skipped_closed, "skipped_closed_known": self.skipped_closed_known,
            "cache_hits": self.cache_hits, "partial": self.partial, "not_read": self.not_read,
            "no_evidence": self.no_evidence,
            "ci_unreachable": sum(1 for f in self.findings if f.cause is RedCause.CI_UNREACHABLE),
            "findings": [f.to_dict() for f in self.findings]}
        if self.timing is not None:
            out["timing"] = self.timing
        return out


def _result(future: Future[Any]) -> Any:
    try:
        return future.result()
    except Exception:  # a reader that raises is an unread target, not a crashed watch
        return None


def watch_ci(targets: Sequence[Target], reader: CiReader, policy: CiPolicy | None = None, now: float | None = None,
             *, workers: int = DEFAULT_WORKERS, max_seconds: float | None = None,
             cache: CiCache | None = None) -> CiReport:
    """Read every target on a bounded worker pool in two phases (pull-request rows, then the log of each red one) and
    classify in input order, so the result is deterministic. With `max_seconds` the phases stop waiting at the deadline:
    whatever was not read is listed (`not_read`, `no_evidence`) and the report is flagged `partial`."""
    now = time.time() if now is None else now
    report = CiReport(targets=len(targets))
    deadline = None if max_seconds is None else time.monotonic() + max_seconds

    def left() -> float | None:
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="ci-watch")
    try:
        slots: list[tuple[Target, dict[str, Any] | Future[Any] | None, bool]] = []
        for target in targets:
            key = _key(target)
            if cache and target.number and cache.is_closed(key):
                report.skipped_closed += 1
                report.skipped_closed_known += 1
                continue
            cached = cache.row(key) if cache else None
            if cached is not None:
                report.cache_hits += 1
                slots.append((target, cached, False))
            else:
                slots.append((target, pool.submit(reader.read_pr, target), True))
        wait([s for _, s, _ in slots if isinstance(s, Future)], timeout=left())

        seen: set[tuple[str, int]] = set()
        resolved: list[tuple[Target, PrFacts]] = []
        for target, slot, fresh in slots:
            if isinstance(slot, Future):
                if not slot.done():
                    report.not_read.append(_label(target))
                    report.partial = True
                    continue
                slot = _result(slot)
            if slot is None:
                report.unread.append(_label(target))
                continue
            facts = parse_pr(slot, target.repo, pipeline_mode_on=reader.pipeline_mode_on(target))
            if not facts.open:
                if cache and target.number:
                    cache.mark_closed(_key(target))
            elif cache and fresh:
                cache.put_row(_key(target), slot)
            if (dedupe := (target.repo.lower(), facts.number)) in seen:
                continue
            seen.add(dedupe)
            resolved.append((target, facts))

        evidence_jobs: dict[int, tuple[Check, str, Future[Any]]] = {}
        evidence: dict[int, dict[str, LogEvidence]] = {}
        for i, (target, facts) in enumerate(resolved):
            failing = [c for c in facts.woodpecker if c.state is CheckState.FAILURE]
            if not (failing and facts.open):
                continue
            check = primary_failure(failing)
            ekey = f"{target.repo.lower()}#{facts.number}|{check.name}|{check.url or ''}"
            if cache and (hit := cache.evidence(ekey)) is not None:
                evidence[i] = {check.name: hit}
            else:
                evidence_jobs[i] = (check, ekey, pool.submit(reader.failure_evidence, target.repo, check))
        wait([f for _, _, f in evidence_jobs.values()], timeout=left())
        for i, (check, ekey, future) in evidence_jobs.items():
            if not future.done():
                report.no_evidence.append(_label(resolved[i][0]))
                report.partial = True
                continue
            got = _result(future)
            if got is not None:
                evidence[i] = {check.name: got}
                if cache:
                    cache.put_evidence(ekey, got)

        for i, (target, facts) in enumerate(resolved):
            finding = classify_pr(facts, now, policy, evidence.get(i))
            if finding is None:
                report.skipped_closed += 1
                continue
            report.findings.append(CiFinding(**{**finding.__dict__, "panes": target.panes}))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        if cache:
            cache.save()
    report.findings.sort(key=lambda f: (f.klass is CiClass.GREEN, f.repo, f.number))
    return report


def render_ci(report: dict[str, Any]) -> list[str]:
    lines = []
    for f in report["findings"]:
        detail = f"{f['class']}: {f['reason']}"
        if f["cause"]:
            detail += f" [cause {f['cause']}]"
        lines.append(f"- {f['repo']}#{f['pr']} ({f['branch']}) {detail} | recommended {f['recommended']}, "
                     f"policy allows {f['effective']}")
    return lines
