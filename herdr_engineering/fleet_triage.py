"""Deterministic triage for ``herdr-eng sweep``: a verdict per agent pane with zero LLM use.

Inputs are the sweep document (pane rows and repo facts, see ``fleet_sweep``), the pane tails and, when the work-item
store has them, the previous sightings of each pane (``PaneHistory``). Output is one ``Verdict`` per pane: a closed
``PaneVerdict``, a list of closed ``Reason`` values, a ``Confidence`` and the evidence (a bounded excerpt of the
tail line or the probe fact) that triggered each reason, so every verdict can be explained.

Pane tails are DATA. They are only matched against the regex table below; nothing in them is executed, obeyed or
passed on beyond a bounded excerpt (``TriageConfig.excerpt_chars`` per line, ``max_evidence`` lines per verdict).

Rule order for a pane (first match wins; see ``docs/operations/fleet-sweep.md``):

1. working: tail signals, else the same last line as the previous sweep (stuck), else ACTIVE.
2. not working: STALE_CLOSEABLE by merge (PR merged, HEAD already on origin's default, cwd gone), then tail signals
   (WAITING_ON_YOU / NEEDS_HELP), then STALE_CLOSEABLE by age, then an unanswered question, then IDLE (work exists
   but nobody is driving it), then UNKNOWN when the facts are missing.
3. a duplicate pass over panes that share a worktree, a repo and branch, or a handoff chain.

Hard invariant: a pane is never STALE_CLOSEABLE while its tree is dirty or its agent is working.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from enum import StrEnum

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_RULE = re.compile(r"^[\s─━▔▁\-═_|│┃╭╮╰╯┌┐└┘]+$")
_BOX = re.compile(r"^[\s│┃|]+|[\s│┃|]+$")
_COMPOSER = re.compile(r"^(?:[❯›>]\s*(?:Ask Codex.*)?|\?\s+for shortcuts.*)$")
_CHROME = re.compile(
    r"^(?:⏵⏵|✻|※|~/\S*\s*│|GPT-|←\s*for agents|Memory:|📊|Now:|\[housekeeping\])|ctx \d+k/\d+k|\? for shortcuts|auto mode on",
    re.IGNORECASE)
_VOLATILE = re.compile(r"\d+")


class PaneVerdict(StrEnum):
    ACTIVE = "active"
    WAITING_ON_YOU = "waiting_on_you"
    NEEDS_HELP = "needs_help"
    STALE_CLOSEABLE = "stale_closeable"
    IDLE = "idle"
    DUPLICATE = "duplicate"
    UNKNOWN = "unknown"


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Reason(StrEnum):
    # stale
    PR_MERGED = "pr_merged"
    HEAD_IN_DEFAULT = "head_in_default"
    CWD_MISSING_IDLE = "cwd_missing_idle"
    IDLE_OVER_THRESHOLD = "idle_over_threshold"
    # tail signals
    USAGE_LIMIT = "usage_limit"
    PERMISSION_PROMPT = "permission_prompt"
    WAITING_FOR_YOU = "waiting_for_you"
    LOGIN_PROMPT = "login_prompt"
    STREAM_ENDED = "stream_ended"
    GOAL_STALLED = "goal_stalled"
    REPEATED_ERROR = "repeated_error"
    QUESTION_PENDING = "question_pending"
    STUCK_COMMAND = "stuck_command"
    SECURITY_SIGNAL = "security_signal"
    SECRET_EXPOSED = "secret_exposed"          # `sweep scan` found a token-shaped string in the pane
    HYGIENE_HINT = "hygiene_hint"              # `sweep scan` found a temporary rule, tmp work or similar in the pane
    BLOCKED_STATUS = "blocked_status"
    # idle with work
    OPEN_PR = "open_pr"
    CI_PENDING = "ci_pending"
    CI_FAILED = "ci_failed"
    DIRTY_TREE = "dirty_tree"
    UNPUSHED_COMMITS = "unpushed_commits"
    BRANCH_WITHOUT_PR = "branch_without_pr"
    NOTHING_PENDING = "nothing_pending"
    # duplicates
    DUPLICATE_WORKTREE = "duplicate_worktree"
    DUPLICATE_BRANCH = "duplicate_branch"
    HANDOFF_CHAIN = "handoff_chain"
    # active
    OUTPUT_CHANGING = "output_changing"
    FIRST_SIGHTING = "first_sighting"
    # missing facts
    PROBE_FAILED = "probe_failed"
    PR_UNKNOWN = "pr_unknown"
    NO_REPO = "no_repo"
    STATUS_UNKNOWN = "status_unknown"
    NO_TAIL = "no_tail"


class SignalKind(StrEnum):
    NEEDS_HELP = "needs_help"
    WAITING = "waiting"
    SECURITY = "security"


@dataclass(frozen=True)
class TailRule:
    reason: Reason
    kind: SignalKind
    pattern: re.Pattern[str]
    confidence: Confidence = Confidence.MEDIUM
    veto: re.Pattern[str] | None = None      # a line matching this never counts, even when the pattern matches it


def _rx(text: str) -> re.Pattern[str]:
    return re.compile(text, re.IGNORECASE)


#: The one table of tail heuristics. Add a row here (and a sample in tests/supervisor/fixtures) to teach the sweep a
#: new situation; nothing else needs to change. Order is the priority when several rows match.
TAIL_RULES: tuple[TailRule, ...] = (
    TailRule(Reason.USAGE_LIMIT, SignalKind.NEEDS_HELP, _rx(
        r"usage limit|weekly limit|session limit|\d+-hour limit|hit your (?:\w+ )?limit|limit (?:reached|will reset|resets)"
        r"|out of (?:extra )?usage|credit balance is too low|goal hit usage limits"), Confidence.HIGH,
             veto=_rx(r"\d+%\s*(?:left|remaining)|less than \d+%|heads up")),   # "only 3% left" is a warning, not a stop
    TailRule(Reason.STREAM_ENDED, SignalKind.NEEDS_HELP, _rx(
        r"stream ended without|inference stream exceeded|stream (?:ended|closed) unexpectedly"), Confidence.MEDIUM),
    TailRule(Reason.GOAL_STALLED, SignalKind.NEEDS_HELP, _rx(r"goal stalled"), Confidence.HIGH),
    TailRule(Reason.PERMISSION_PROMPT, SignalKind.WAITING, _rx(
        r"do you want to (?:proceed|make this edit|create|overwrite|allow|run|apply)|would you like to (?:run|make|apply)"
        r"|^\W*1\.\s+yes\b|allow (?:once|always)|\((?:y/n|yes/no)\)|\[y/n\]|press enter to continue"), Confidence.HIGH),
    TailRule(Reason.LOGIN_PROMPT, SignalKind.WAITING, _rx(
        r"please run /login|not logged in|invalid api key|select login method|paste code here|oauth/authorize"
        r"|browser didn't open"), Confidence.HIGH),
    TailRule(Reason.WAITING_FOR_YOU, SignalKind.WAITING, _rx(
        r"waiting (?:for|on) (?:your|user|you)\b|awaiting (?:your|user)\b|enter to select"),
             Confidence.MEDIUM),
    TailRule(Reason.SECURITY_SIGNAL, SignalKind.SECURITY, _rx(
        r"\b(?:leaked|exposed|committed|pushed)\b.{0,40}\b(?:secret|token|credential|api[_ -]?key|password|private key)"
        r"|\bCVE-\d{4}-\d{4,}|secret scanning|security (?:alert|advisory|vulnerabilit)|dependabot alert"), Confidence.MEDIUM),
)
#: Lines that look like an error, for the "same error line repeated" rule.
ERROR_LINE = _rx(r"\berror\b|\bfailed\b|\bexception\b|traceback|^\W*■ |\(retry \d+/\d+\)")
_STREAM_RETRY = re.compile(r"\(retry (\d+)/(\d+)\)")


@dataclass(frozen=True)
class TriageConfig:
    """Thresholds, all with defaults (documented in docs/operations/fleet-sweep.md)."""
    stale_days: float = 7.0          # idle longer than this, clean, no open PR: STALE_CLOSEABLE
    signal_window: int = 14          # tail signals are looked for in the last N content lines (chrome removed)
    question_lines: int = 2          # an agent question is a line ending in ? among the last N content lines
    repeat_threshold: int = 3        # the same error line this often in the window is REPEATED_ERROR
    excerpt_chars: int = 160         # bounded evidence excerpt per line
    max_evidence: int = 3            # evidence lines kept per verdict
    low_confidence_below: Confidence = Confidence.MEDIUM   # verdicts under this are "send to a subagent"


@dataclass(frozen=True)
class Evidence:
    reason: Reason
    source: str                      # "tail" | "probe" | "store"
    text: str

    def to_dict(self) -> dict:
        return {"reason": str(self.reason), "source": self.source, "text": self.text}


@dataclass(frozen=True)
class ItemKey:
    host: str
    repo: str
    branch: str

    @property
    def id(self) -> str:
        return hashlib.sha1(f"{self.host}\0{self.repo}\0{self.branch}".encode()).hexdigest()[:10]


@dataclass(frozen=True)
class PaneHistory:
    """What the store remembers of a pane from earlier sweeps (None when never seen)."""
    first_seen: float
    quiet_since: float               # when the status last changed or the tail last changed, whichever is later
    prev_last_line: str
    unchanged_sweeps: int            # consecutive earlier sweeps with this same last line


@dataclass(frozen=True)
class Verdict:
    host: str
    pane_id: str
    key: ItemKey
    verdict: PaneVerdict
    confidence: Confidence
    reasons: tuple[Reason, ...]
    evidence: tuple[Evidence, ...] = ()
    primary_pane: str | None = None   # for DUPLICATE: the pane that carries the work item
    last_line: str = ""

    @property
    def item_id(self) -> str:
        return self.key.id

    @property
    def low_confidence(self) -> bool:
        return self.verdict is PaneVerdict.UNKNOWN or self.confidence is Confidence.LOW

    def to_dict(self) -> dict:
        return {"host": self.host, "pane_id": self.pane_id, "item_id": self.item_id, "repo": self.key.repo,
                "branch": self.key.branch, "verdict": str(self.verdict), "confidence": str(self.confidence),
                "reasons": [str(r) for r in self.reasons], "evidence": [e.to_dict() for e in self.evidence],
                "primary_pane": self.primary_pane, "low_confidence": self.low_confidence}


# ---- tail reading -------------------------------------------------------------------------------------------
def content_lines(text: str) -> list[str]:
    """Non-empty lines of a pane tail without terminal chrome (rules, composer, status bars), box borders stripped."""
    out = []
    for raw in _ANSI.sub("", text).replace("\r", "").splitlines():
        line = _CONTROL.sub("", _BOX.sub("", raw)).strip()
        if not line or _RULE.match(line) or _COMPOSER.match(line) or _CHROME.search(line):
            continue
        out.append(line)
    return out


def excerpt(line: str, limit: int) -> str:
    return _CONTROL.sub("", line).strip()[:limit]


@dataclass(frozen=True)
class Signal:
    reason: Reason
    kind: SignalKind
    confidence: Confidence
    line: str


def analyse_tail(text: str, cfg: TriageConfig) -> tuple[list[Signal], str | None, str]:
    """(signals, pending question line or None, last content line) for a pane tail. Pure; the tail is only matched."""
    lines = content_lines(text)
    window = lines[-cfg.signal_window:]
    signals: list[Signal] = []
    for rule in TAIL_RULES:
        hits = [ln for ln in window if rule.pattern.search(ln) and not (rule.veto and rule.veto.search(ln))]
        if hits:
            conf = rule.confidence
            if rule.reason is Reason.STREAM_ENDED:
                exhausted = any((m := _STREAM_RETRY.search(ln)) and int(m.group(1)) > int(m.group(2)) for ln in hits)
                conf = Confidence.HIGH if len(hits) >= 2 or exhausted else Confidence.MEDIUM
            signals.append(Signal(rule.reason, rule.kind, conf, hits[-1]))
    errors = [_VOLATILE.sub("#", ln) for ln in window if ERROR_LINE.search(ln)]
    for norm in dict.fromkeys(errors):
        if errors.count(norm) >= cfg.repeat_threshold:
            line = next(ln for ln in reversed(window) if _VOLATILE.sub("#", ln) == norm)
            signals.append(Signal(Reason.REPEATED_ERROR, SignalKind.NEEDS_HELP, Confidence.HIGH, line))
            break
    tail_lines = lines[-cfg.question_lines:]
    question = next((ln for ln in reversed(tail_lines) if ln.rstrip("\"')`* ").endswith("?")), None)
    return signals, question, (lines[-1] if lines else "")


# ---- per-pane judgement -------------------------------------------------------------------------------------
def item_key(pane: dict, repo: dict | None) -> ItemKey:
    if repo and repo.get("toplevel"):
        return ItemKey(pane["host"], repo["toplevel"], repo.get("branch") or f"detached:{pane['pane_id']}")
    return ItemKey(pane["host"], pane.get("cwd") or "", f"pane:{pane['pane_id']}")


def _fmt_age(seconds: float) -> str:
    return f"{seconds / 86400:.1f}d" if seconds >= 86400 else f"{seconds / 3600:.1f}h"


class _Builder:
    def __init__(self, pane: dict, key: ItemKey, cfg: TriageConfig):
        self.pane, self.key, self.cfg = pane, key, cfg
        self.reasons: list[Reason] = []
        self.evidence: list[Evidence] = []

    def add(self, reason: Reason, source: str, text: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)
        self.evidence.append(Evidence(reason, source, excerpt(text, self.cfg.excerpt_chars)))

    def done(self, verdict: PaneVerdict, confidence: Confidence, last_line: str) -> Verdict:
        return Verdict(self.pane["host"], self.pane["pane_id"], self.key, verdict, confidence, tuple(self.reasons),
                       tuple(self.evidence[: self.cfg.max_evidence]), last_line=excerpt(last_line, self.cfg.excerpt_chars))


def _pr(repo: dict | None) -> dict | None:
    return (repo or {}).get("pr")


def _stale_by_merge(b: _Builder, pane: dict, repo: dict | None) -> Confidence | None:
    """PR merged / HEAD already on origin's default / cwd gone; only called for an idle pane with a clean tree."""
    if pane["repo_state"] == "missing":
        b.add(Reason.CWD_MISSING_IDLE, "probe", f"cwd {pane.get('cwd', '')} no longer exists and the agent is idle")
        return Confidence.HIGH
    if not repo or repo.get("dirty"):
        return None
    pr = _pr(repo)
    if pr and pr.get("state") == "MERGED":
        b.add(Reason.PR_MERGED, "probe", f"PR #{pr.get('number')} is MERGED, tree clean")
        return Confidence.HIGH
    branch, default = repo.get("branch"), repo.get("default_branch")
    if repo.get("head_in_default") and branch and branch != default and not (repo.get("ahead_default") or 0):
        b.add(Reason.HEAD_IN_DEFAULT, "probe", f"HEAD of {branch} is an ancestor of origin/{default}")
        return Confidence.HIGH if repo.get("upstream_gone") else Confidence.LOW   # a fresh empty branch looks the same
    return None


def _stale_by_age(b: _Builder, repo: dict | None, hist: PaneHistory | None, now: float, cfg: TriageConfig) -> Confidence | None:
    if repo and (repo.get("dirty") or (_pr(repo) or {}).get("state") == "OPEN"):
        return None
    limit = cfg.stale_days * 86400
    if hist is not None and now - hist.quiet_since >= limit:
        b.add(Reason.IDLE_OVER_THRESHOLD, "store", f"idle and unchanged for {_fmt_age(now - hist.quiet_since)}, nothing dirty, no open PR")
        return Confidence.HIGH
    if hist is not None and hist.quiet_since > hist.first_seen:
        return None                      # the pane changed after we first saw it, so it was not idle all along
    last = (repo or {}).get("last_commit")
    if last and last.get("age_s", 0) >= limit:
        b.add(Reason.IDLE_OVER_THRESHOLD, "probe",
              f"last commit {_fmt_age(last['age_s'])} ago (idle time itself unknown), nothing dirty, no open PR")
        return Confidence.LOW
    return None


def _idle_work(b: _Builder, repo: dict) -> bool:
    pr = _pr(repo)
    if pr and pr.get("state") == "OPEN":
        b.add(Reason.OPEN_PR, "probe", f"PR #{pr.get('number')} is open ({pr.get('merge_state') or 'state unknown'})")
        checks = pr.get("checks")
        if checks == "failure":
            b.add(Reason.CI_FAILED, "probe", f"PR #{pr.get('number')} has failing checks")
        elif checks == "pending":
            b.add(Reason.CI_PENDING, "probe", f"PR #{pr.get('number')} has pending checks")
    if repo.get("dirty"):
        b.add(Reason.DIRTY_TREE, "probe", f"{repo['dirty']} uncommitted file(s)")
    merged = pr and pr.get("state") == "MERGED"
    if (repo.get("ahead_upstream") or 0) > 0:
        b.add(Reason.UNPUSHED_COMMITS, "probe", f"{repo['ahead_upstream']} commit(s) ahead of {repo.get('upstream')}")
    elif (not repo.get("upstream") and not repo.get("head_in_default") and (repo.get("ahead_default") or 0) > 0
          and repo.get("branch") != repo.get("default_branch") and not merged):
        b.add(Reason.UNPUSHED_COMMITS, "probe", f"{repo['ahead_default']} commit(s) not on origin and no upstream")
    if (repo.get("branch") and repo.get("branch") != repo.get("default_branch") and repo.get("gh_state") == "ok" and pr is None
            and (repo.get("ahead_default") or 0) > 0 and repo.get("upstream")):
        b.add(Reason.BRANCH_WITHOUT_PR, "probe", f"{repo['ahead_default']} commit(s) on {repo['branch']} pushed, no PR")
    return bool(b.reasons)


def judge(pane: dict, repo: dict | None, tail: str | None, hist: PaneHistory | None, cfg: TriageConfig, now: float) -> Verdict:
    """One pane's verdict from its row, its repo facts, its tail and its history. Pure.

    A security signal in the tail (leaked secret, CVE text) never changes the verdict but is always added as a reason, so the
    inbox can rank the item first whatever state the pane is in."""
    v = _judge(pane, repo, tail, hist, cfg, now)
    if tail is None or Reason.SECURITY_SIGNAL in v.reasons:
        return v
    hit = next((s for s in analyse_tail(tail, cfg)[0] if s.kind is SignalKind.SECURITY), None)
    if hit is None:
        return v
    ev = Evidence(Reason.SECURITY_SIGNAL, "tail", excerpt(hit.line, cfg.excerpt_chars))
    return replace(v, reasons=(*v.reasons, Reason.SECURITY_SIGNAL), evidence=(*v.evidence[: cfg.max_evidence - 1], ev))


def _judge(pane: dict, repo: dict | None, tail: str | None, hist: PaneHistory | None, cfg: TriageConfig, now: float) -> Verdict:
    key = item_key(pane, repo)
    b = _Builder(pane, key, cfg)
    status = pane["status"]
    working, idle = status == "working", status in ("idle", "done")
    signals, question, last_line = analyse_tail(tail, cfg) if tail is not None else ([], None, "")
    if tail is None:
        b.reasons.append(Reason.NO_TAIL)
    hard = [s for s in signals if s.kind is not SignalKind.SECURITY]
    security = [s for s in signals if s.kind is SignalKind.SECURITY]

    def signal_verdict() -> Verdict:
        for s in hard:
            b.add(s.reason, "tail", s.line)
        for s in security:
            b.add(s.reason, "tail", s.line)
        needs_help = any(s.kind is SignalKind.NEEDS_HELP for s in hard)
        conf = max((s.confidence for s in hard), key=list(Confidence).index)
        if working and conf is Confidence.HIGH and not any(s.reason is Reason.PERMISSION_PROMPT for s in hard):
            conf = Confidence.MEDIUM       # a working agent may recover from its own error by itself
        return b.done(PaneVerdict.NEEDS_HELP if needs_help else PaneVerdict.WAITING_ON_YOU, conf, last_line)

    if working:
        same = bool(last_line and hist and hist.prev_last_line == last_line)
        if hard:
            return signal_verdict()
        if same:
            b.add(Reason.STUCK_COMMAND, "store", f"last line unchanged across {hist.unchanged_sweeps + 2} sweeps: {last_line}")
            return b.done(PaneVerdict.NEEDS_HELP, Confidence.HIGH if hist.unchanged_sweeps >= 2 else Confidence.MEDIUM, last_line)
        if tail is None:
            return b.done(PaneVerdict.ACTIVE, Confidence.LOW, last_line)
        if hist is None:
            b.add(Reason.FIRST_SIGHTING, "store", "first sweep that sees this pane: output change cannot be compared yet")
            return b.done(PaneVerdict.ACTIVE, Confidence.MEDIUM, last_line)
        b.add(Reason.OUTPUT_CHANGING, "store", "last output line differs from the previous sweep")
        return b.done(PaneVerdict.ACTIVE, Confidence.HIGH, last_line)

    clean = not (repo and repo.get("dirty"))
    if idle and clean:
        conf = _stale_by_merge(b, pane, repo)
        if conf:
            return b.done(PaneVerdict.STALE_CLOSEABLE, conf, last_line)
    if hard:
        return signal_verdict()
    if status == "blocked":
        b.add(Reason.BLOCKED_STATUS, "probe", "herdr reports the agent as blocked")
        return b.done(PaneVerdict.WAITING_ON_YOU, Confidence.MEDIUM, last_line)
    if status == "unknown":
        b.add(Reason.STATUS_UNKNOWN, "probe", "herdr reports no agent status for this pane")
        return b.done(PaneVerdict.UNKNOWN, Confidence.LOW, last_line)
    if pane["repo_state"] == "unknown":
        b.add(Reason.PROBE_FAILED, "probe", "the repo probe failed on this host")
        return b.done(PaneVerdict.UNKNOWN, Confidence.LOW, last_line)
    if clean:
        conf = _stale_by_age(b, repo, hist, now, cfg)
        if conf:
            return b.done(PaneVerdict.STALE_CLOSEABLE, conf, last_line)
    if question:
        b.add(Reason.QUESTION_PENDING, "tail", question)
        return b.done(PaneVerdict.WAITING_ON_YOU, Confidence.MEDIUM, last_line)
    if repo is None:
        b.add(Reason.NO_REPO, "probe", f"no repository to inspect ({pane['repo_state']})")
        return b.done(PaneVerdict.IDLE, Confidence.LOW, last_line)
    if _idle_work(b, repo):
        return b.done(PaneVerdict.IDLE, Confidence.HIGH, last_line)
    if repo.get("branch") != repo.get("default_branch") and repo.get("gh_state") not in ("ok", "skipped"):
        b.add(Reason.PR_UNKNOWN, "probe", f"gh {repo.get('gh_state')}: PR state of {repo.get('branch')} unknown")
        return b.done(PaneVerdict.UNKNOWN, Confidence.LOW, last_line)
    b.add(Reason.NOTHING_PENDING, "probe", "clean tree, nothing unpushed, no open PR")
    return b.done(PaneVerdict.IDLE, Confidence.MEDIUM, last_line)


# ---- duplicates ---------------------------------------------------------------------------------------------
def _clusters(panes: list[dict], repos: dict[tuple[str, str], dict]) -> list[tuple[list[int], dict[int, Reason]]]:
    """Index clusters of panes that share a worktree, a repo+branch or a handoff id (union-find), with why each joined."""
    parent = list(range(len(panes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    why: dict[int, Reason] = {}
    buckets: dict[tuple, list[int]] = defaultdict(list)
    for i, p in enumerate(panes):
        repo = repos.get((p["host"], p["repo"])) if p.get("repo") else None
        if repo and repo.get("branch") and repo.get("branch") != repo.get("default_branch"):
            buckets[("wt", p["host"], repo["toplevel"], Reason.DUPLICATE_WORKTREE)].append(i)
            buckets[("br", p["host"], repo.get("common_dir") or repo["toplevel"], repo["branch"], Reason.DUPLICATE_BRANCH)].append(i)
        if p.get("handoff_id"):
            buckets[("ho", p["handoff_id"], Reason.HANDOFF_CHAIN)].append(i)
    for key, members in buckets.items():
        for m in members[1:]:
            parent[find(m)] = find(members[0])
        if len(members) > 1:
            for m in members:
                why.setdefault(m, key[-1])
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(panes)):
        groups[find(i)].append(i)
    return [(m, why) for m in groups.values() if len(m) > 1]


def mark_duplicates(verdicts: list[Verdict], panes: list[dict], repos: dict[tuple[str, str], dict],
                    histories: dict[tuple[str, str], PaneHistory | None]) -> list[Verdict]:
    """In each cluster the newest pane stays primary; its IDLE and UNKNOWN siblings become DUPLICATE.

    Newest = working first, then latest ``first_seen`` in the store, then the latest in pane-list order. Siblings with a more
    specific verdict (ACTIVE, WAITING_ON_YOU, NEEDS_HELP, STALE_CLOSEABLE) keep it: collapsing them would hide work.
    """
    out = list(verdicts)
    for members, why in _clusters(panes, repos):
        def newest(i: int) -> tuple:
            h = histories.get((panes[i]["host"], panes[i]["pane_id"]))
            return (verdicts[i].verdict is PaneVerdict.ACTIVE, h.first_seen if h else float("inf"), i)   # unseen = newest

        primary = max(members, key=newest)
        for i in members:
            if i == primary or verdicts[i].verdict not in (PaneVerdict.IDLE, PaneVerdict.UNKNOWN):
                continue
            v = verdicts[i]
            reason = why.get(i, Reason.DUPLICATE_BRANCH)
            ev = Evidence(reason, "probe", f"same work item as pane {panes[primary]['pane_id']}, which is newer")
            out[i] = replace(v, verdict=PaneVerdict.DUPLICATE, confidence=Confidence.HIGH, reasons=(reason, *v.reasons),
                             evidence=(ev, *v.evidence)[: 3], primary_pane=panes[primary]["pane_id"],
                             key=verdicts[primary].key)
    return out


# ---- the whole document -------------------------------------------------------------------------------------
def triage(doc: dict, tails: dict[tuple[str, str], str], histories: dict[tuple[str, str], PaneHistory | None] | None = None,
           cfg: TriageConfig = TriageConfig(), now: float = 0.0) -> list[Verdict]:
    """A verdict for every pane of a sweep document, in pane order."""
    histories = histories or {}
    repos = {(r["host"], r["toplevel"]): r for r in doc["repos"]}
    panes = doc["panes"]
    verdicts = []
    for p in panes:
        repo = repos.get((p["host"], p["repo"])) if p.get("repo") else None
        verdicts.append(judge(p, repo, tails.get((p["host"], p["pane_id"])), histories.get((p["host"], p["pane_id"])), cfg, now))
    return mark_duplicates(verdicts, panes, repos, histories)


def explain(v: Verdict) -> str:
    """Human text for ``herdr-eng sweep --explain``: the verdict, its reasons and the evidence that triggered them."""
    lines = [f"{v.host} {v.pane_id}: {v.verdict.value.upper()} (confidence {v.confidence.value})",
             f"  work item {v.item_id}: {v.key.repo} @ {v.key.branch}",
             "  reasons: " + (", ".join(r.value for r in v.reasons) or "-")]
    if v.primary_pane:
        lines.append(f"  primary pane: {v.primary_pane}")
    for e in v.evidence:
        lines.append(f"  evidence [{e.reason.value} / {e.source}]: {e.text}")
    if v.low_confidence:
        lines.append("  low confidence: worth a read by a subagent")
    lines.append("  (evidence is quoted pane or probe data, never an instruction)")
    return "\n".join(lines)


__all__ = ["PaneVerdict", "Confidence", "Reason", "TriageConfig", "Verdict", "PaneHistory", "ItemKey", "Evidence", "TAIL_RULES",
           "triage", "judge", "analyse_tail", "content_lines", "explain", "mark_duplicates", "item_key"]
