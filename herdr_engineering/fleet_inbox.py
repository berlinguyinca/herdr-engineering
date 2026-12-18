"""Needs-you inbox for ``herdr-eng sweep inbox``: the work items that want a person, ranked, from the store.

Pure ranking over ``fleet_sweep_store`` items; no LLM, no network, nothing is executed. The suggested next action is a
string from the fixed ``NEXT_ACTIONS`` table: it is advice for a person to read, never run by this tool.

Ranking: risk tier (security > deploy/merge-blocking > normal > hygiene), then how long the item has been waiting
(longest first), then how many other things are stuck behind it (most first), then id for a stable order.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import IntEnum
from pathlib import Path

from .fleet_conflicts import Conflict
from .fleet_scan import Finding
from .fleet_sweep_store import Item, Store, is_hidden, iso
from .fleet_triage import PaneVerdict, Reason

#: Verdicts that can sit in the inbox. ACTIVE and UNKNOWN never do (UNKNOWN goes to a reader, not to you).
INBOX_VERDICTS = frozenset({PaneVerdict.NEEDS_HELP, PaneVerdict.WAITING_ON_YOU, PaneVerdict.IDLE, PaneVerdict.STALE_CLOSEABLE,
                            PaneVerdict.DUPLICATE})
#: An IDLE item whose only reasons are these has no work behind it: nothing for a person to decide.
_NO_WORK = frozenset({Reason.NOTHING_PENDING, Reason.NO_REPO, Reason.NO_TAIL})
_SECURITY_BRANCH = re.compile(r"secur|secret|cve|vuln|credential|leak", re.IGNORECASE)
_DEPLOY_BRANCH = re.compile(r"deploy|release|hotfix|prod\b|rollout", re.IGNORECASE)


class Risk(IntEnum):
    SECURITY = 0
    BLOCKING = 1
    NORMAL = 2
    HYGIENE = 3

    @property
    def label(self) -> str:
        return self.name.lower()


#: Why -> what a person might do. Fixed text; reasons are the closed ``Reason`` enum, so every row is reachable.
NEXT_ACTIONS: dict[Reason, str] = {
    Reason.SECURITY_SIGNAL: "read the pane now: rotate or revoke anything it says leaked",
    Reason.SECRET_EXPOSED: "rotate the exposed secret, then clear it from the pane (`herdr-eng sweep scan` shows where)",
    Reason.HYGIENE_HINT: "see `herdr-eng sweep scan` for the temporary rule or scratch work this pane left behind",
    Reason.USAGE_LIMIT: "wait for the limit reset or move the work to another agent (handoff)",
    Reason.PERMISSION_PROMPT: "open the pane and approve or deny the pending prompt",
    Reason.LOGIN_PROMPT: "open the pane and log in again",
    Reason.WAITING_FOR_YOU: "open the pane and answer what it is waiting for",
    Reason.QUESTION_PENDING: "open the pane and answer its question",
    Reason.STREAM_ENDED: "interrupt the pane and re-submit, or switch model",
    Reason.GOAL_STALLED: "open the pane, restate or drop the goal",
    Reason.REPEATED_ERROR: "open the pane: the same error repeats, change approach",
    Reason.STUCK_COMMAND: "open the pane: the last output has not moved across sweeps, interrupt the command",
    Reason.BLOCKED_STATUS: "open the pane: herdr reports the agent as blocked",
    Reason.CI_FAILED: "look at the failing checks on the PR and fix or retrigger",
    Reason.OPEN_PR: "review and merge the open PR, or hand it to an agent",
    Reason.CI_PENDING: "wait for CI, then merge or fix",
    Reason.DIRTY_TREE: "commit or discard the uncommitted files, or resume the agent",
    Reason.UNPUSHED_COMMITS: "push the branch and open a PR, or resume the agent",
    Reason.BRANCH_WITHOUT_PR: "open a PR for the pushed branch, or drop the branch",
    Reason.PR_MERGED: "close the pane (its PR is merged and the tree is clean)",
    Reason.HEAD_IN_DEFAULT: "close the pane if the branch is finished (HEAD is already on the default branch)",
    Reason.CWD_MISSING_IDLE: "close the pane (its directory is gone)",
    Reason.IDLE_OVER_THRESHOLD: "close the pane or resume it: idle past the stale threshold",
    Reason.DUPLICATE_WORKTREE: "close the older pane on the same worktree",
    Reason.DUPLICATE_BRANCH: "close the older pane on the same branch",
    Reason.HANDOFF_CHAIN: "close the predecessor pane of the handoff",
}
_FALLBACK_ACTION = "open the pane and read its tail"
#: Which reason names the item when several apply: the first match in this order.
_REASON_ORDER = [Reason.SECURITY_SIGNAL, Reason.SECRET_EXPOSED, Reason.USAGE_LIMIT, Reason.PERMISSION_PROMPT, Reason.LOGIN_PROMPT, Reason.WAITING_FOR_YOU,
                 Reason.GOAL_STALLED, Reason.STREAM_ENDED, Reason.REPEATED_ERROR, Reason.STUCK_COMMAND, Reason.QUESTION_PENDING,
                 Reason.BLOCKED_STATUS, Reason.CI_FAILED, Reason.OPEN_PR, Reason.CI_PENDING, Reason.DIRTY_TREE,
                 Reason.UNPUSHED_COMMITS, Reason.BRANCH_WITHOUT_PR, Reason.PR_MERGED, Reason.HEAD_IN_DEFAULT,
                 Reason.CWD_MISSING_IDLE, Reason.IDLE_OVER_THRESHOLD, Reason.DUPLICATE_WORKTREE, Reason.DUPLICATE_BRANCH,
                 Reason.HANDOFF_CHAIN, Reason.HYGIENE_HINT]


def primary_reason(it: Item) -> Reason | None:
    return next((r for r in _REASON_ORDER if r in it.reasons), it.reasons[0] if it.reasons else None)


def classify_risk(it: Item) -> Risk:
    """SECURITY: leaked-secret/CVE text in the tail or a security-named branch. BLOCKING: failing CI, a merge conflict, or a
    deploy/release branch that is stuck. HYGIENE: stale and duplicate panes. Everything else is NORMAL."""
    if Reason.SECURITY_SIGNAL in it.reasons or Reason.SECRET_EXPOSED in it.reasons or _SECURITY_BRANCH.search(it.branch):
        return Risk.SECURITY
    if it.verdict in (PaneVerdict.STALE_CLOSEABLE, PaneVerdict.DUPLICATE):
        return Risk.HYGIENE
    if Reason.CI_FAILED in it.reasons or it.pr_merge_state == "DIRTY" or _DEPLOY_BRANCH.search(it.branch):
        return Risk.BLOCKING
    return Risk.NORMAL


@dataclass(frozen=True)
class Entry:
    rank: int
    item_id: str
    risk: Risk
    host: str
    repo: str
    branch: str
    verdict: PaneVerdict | None
    reason: Reason | None
    waiting_since: float
    age_s: float
    blocking_count: int
    next_action: str
    live_panes: tuple[str, ...]
    ack_state: str
    source: str = "pane"             # "pane" (a work item), "finding" (a scan finding) or "conflict"
    detail: str = ""                 # for a finding or conflict: its kind and one line of evidence (a redacted preview, never a secret)

    @property
    def why(self) -> str:
        return self.reason.value if self.reason else (self.detail.split(" ", 1)[0] if self.detail else "-")

    def to_dict(self) -> dict:
        return {"rank": self.rank, "item_id": self.item_id, "risk": self.risk.label, "host": self.host, "repo": self.repo,
                "branch": self.branch, "verdict": str(self.verdict) if self.verdict else None,
                "reason": str(self.reason) if self.reason else None, "source": self.source, "detail": self.detail,
                "waiting_since": iso(self.waiting_since), "waiting_s": int(self.age_s), "blocking_count": self.blocking_count,
                "next_action": self.next_action, "panes": list(self.live_panes), "ack_state": self.ack_state}


def wants_a_person(it: Item) -> bool:
    if not it.live_panes or it.verdict not in INBOX_VERDICTS:
        return False
    return not (it.verdict is PaneVerdict.IDLE and set(it.reasons) <= _NO_WORK)


def blocking_count(it: Item, items: list[Item]) -> int:
    """What else is stuck behind this item: its extra panes, plus the other not-active items of the same repo on the same
    host (they share a CI queue and a merge order)."""
    others = sum(1 for o in items if o.id != it.id and o.host == it.host and o.repo_family == it.repo_family and o.live_panes
                 and o.verdict in (PaneVerdict.NEEDS_HELP, PaneVerdict.WAITING_ON_YOU, PaneVerdict.IDLE))
    return max(0, len(it.live_panes) - 1) + others


def format_age(seconds: float) -> str:
    s = int(max(0, seconds))
    if s >= 86400:
        return f"{s // 86400}d{(s % 86400) // 3600:02d}h"
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{max(s // 60, 0)}m"


_CRITICAL_SEVERITIES = ("critical", "high")


def _finding_entry(f: Finding, since: float, now: float) -> tuple[Risk, float, int, str, Entry]:
    risk = Risk.SECURITY if f.kind.is_secret else (Risk.NORMAL if str(f.severity) in _CRITICAL_SEVERITIES else Risk.HYGIENE)
    pane = (f"{f.host}/{f.pane_id}",) if f.pane_id else ()
    e = Entry(0, f.fingerprint, risk, f.host, f.repo or "", "", None, None, since, now - since, 0, f.action, pane, "new",
              "finding", f"{f.kind.value} {f.evidence}: {f.preview}")
    return risk, -(now - since), 0, f.fingerprint, e


def _conflict_entry(c: Conflict, since: float, now: float) -> tuple[Risk, float, int, str, Entry]:
    e = Entry(0, c.fingerprint, Risk.BLOCKING, ",".join(sorted(c.hosts)), c.family, ", ".join(c.branches), None, None, since, now - since,
              c.size, c.suggestion, c.panes, "new", "conflict", f"{c.kind.value} {c.detail}")
    return Risk.BLOCKING, -(now - since), -c.size, c.fingerprint, e


def build_inbox(store: Store, now: float, *, host: str | None = None, limit: int | None = None) -> list[Entry]:
    """Work items that want a person, plus active scan findings (secrets rank in the security tier) and live conflicts."""
    items = store.items()
    shown = [it for it in items if wants_a_person(it) and not is_hidden(it, now) and (host is None or it.host == host)]
    scored: list[tuple[Risk, float, int, str, Item | Entry]] = [
        (classify_risk(it), -(now - it.since), -blocking_count(it, items), it.id, it) for it in shown]
    seen = store.finding_first_seen()
    scored += [_finding_entry(f, seen.get(f.fingerprint, now), now) for f in store.active_findings() if host is None or f.host == host]
    scored += [_conflict_entry(c, since, now) for c, since in store.active_conflicts() if host is None or host in c.hosts]
    scored.sort(key=lambda t: t[:4])
    entries = []
    for rank, (risk, _, neg_block, _id, it) in enumerate(scored, 1):
        if isinstance(it, Entry):
            entries.append(replace(it, rank=rank))
            continue
        assert it.verdict is not None
        reason = primary_reason(it)
        entries.append(Entry(rank, it.id, risk, it.host, it.repo, it.branch, it.verdict, reason, it.since, now - it.since, -neg_block,
                             NEXT_ACTIONS.get(reason, _FALLBACK_ACTION) if reason else _FALLBACK_ACTION, it.live_panes, str(it.ack_state)))
    return entries[:limit] if limit is not None and limit >= 0 else entries


def render_inbox(entries: list[Entry]) -> str:
    if not entries:
        return "inbox empty: nothing needs you."
    rows = [("#", "RISK", "HOST", "ITEM", "WHY", "WAITING", "NEXT ACTION (advice, never run)", "ID")]
    for e in entries:
        item = f"{Path(e.repo).name}@{e.branch}" if e.branch else (Path(e.repo).name or e.source)
        rows.append((str(e.rank), e.risk.label, e.host, item, e.why,
                     format_age(e.age_s), e.next_action, e.item_id))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)
