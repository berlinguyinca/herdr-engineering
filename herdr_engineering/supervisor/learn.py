"""Learning loop: when a human answers a prompt the supervisor escalated, remember how, and propose a policy rule once
the same takeover keeps happening. Deterministic, no model; nothing here edits a policy file. The proposals are shown
to the human, who edits the policy file by hand.

A takeover is an escalated prompt that is gone from a pane that is still there, with no key sent by the supervisor
(the audit log shows no send for it). The takeover log keeps the harness, the prompt kind, the requested command
reduced to its shape, the repo and what the pane did next (its status), never the screen text. `learn` clusters the
log and writes PROPOSED approve rules, with evidence counts, to `proposals.json` in the state directory."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .conflicts import pane_git
from .models import PaneRef, PromptKind, Verdict
from .state import redact

LEARNABLE_KINDS = frozenset({PromptKind.PERMISSION, PromptKind.CONTINUE_CONFIRM, PromptKind.QUESTION_CHOICE,
                             PromptKind.QUESTION_FREEFORM})
SENT_RESULTS = frozenset({"sent_verified", "sent_unverified"})
MIN_TAKEOVERS = 3  # a cluster needs this many takeovers before a rule is proposed
MIN_RESUMED = 2  # ... and the pane must have gone back to work after at least this many of them
PROPOSAL_PREFIX = "learned-"

_SHAPE_PATH = re.compile(r"(?:~|\.{1,2})?/[^\s'\"]*|[\w.-]+(?:/[\w.-]+)+")
_SHAPE_HASH = re.compile(r"\b[0-9a-f]{7,40}\b")
_SHAPE_NUM = re.compile(r"\b\d+\b")
_SHAPE_STR = re.compile(r"'[^']*'|\"[^\"]*\"")
_PLAIN_WORD = re.compile(r"[A-Za-z][\w-]*")


def command_shape(action: str | None) -> str:
    """The requested command with its volatile parts masked: `git add src/a.py` and `git add docs/b.md` share a shape."""
    if not action:
        return ""
    text = " ".join(redact(action).splitlines()[0].split())
    text = _SHAPE_STR.sub("<str>", text)
    text = _SHAPE_PATH.sub("<path>", text)
    text = _SHAPE_HASH.sub("<hash>", text)
    return _SHAPE_NUM.sub("<n>", text).lower()


def command_prefix(shape: str) -> str:
    """The program and its plain subcommand (`git add`, `pytest`): the part a proposed rule may match on."""
    words = shape.split()
    keep = words[:1]
    if len(words) > 1 and _PLAIN_WORD.fullmatch(words[1]):
        keep.append(words[1])
    return " ".join(keep) if keep and _PLAIN_WORD.fullmatch(keep[0]) else ""


@dataclass(frozen=True)
class Takeover:
    ts: float
    pane: str
    harness: str
    kind: str
    excerpt_hash: str
    shape: str
    repo: str | None
    next_status: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class TakeoverLog:
    """Append-only JSONL of takeovers, in the state directory."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> list[Takeover]:
        if not self.path.is_file():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(Takeover(**json.loads(line)))
            except (ValueError, TypeError):
                continue
        return out

    def append(self, takeovers: Iterable[Takeover]) -> None:
        rows = list(takeovers)
        if not rows:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            for t in rows:
                fh.write(json.dumps(t.to_dict(), sort_keys=True) + "\n")


def repo_of(pane: PaneRef) -> str | None:
    git = pane_git(pane)
    return git.remote_slug if git else None


def find_takeovers(rows: Sequence[dict[str, Any]], panes: dict[str, PaneRef], live: set[tuple[str, str]],
                   recorded: set[tuple[str, str]], now: float,
                   repo: Callable[[PaneRef], str | None] = repo_of) -> list[Takeover]:
    """Escalated prompts of `panes` that are gone though the supervisor sent no keys for them. `live` holds the
    (pane, excerpt hash) pairs still on screen, `recorded` those already in the takeover log."""
    escalated: dict[tuple[str, str], dict[str, Any]] = {}
    sent: set[tuple[str, str]] = set()
    for row in rows:
        key = (str(row.get("pane")), str(row.get("excerpt_hash")))
        if row.get("event") == "finding" and row.get("verdict") == Verdict.ESCALATE.value:
            try:
                learnable = PromptKind(str(row.get("kind"))) in LEARNABLE_KINDS
            except ValueError:
                learnable = False
            if learnable:
                escalated[key] = row
        elif row.get("event") == "action" and (row.get("result") in SENT_RESULTS or row.get("keys")
                                               and row.get("result") not in {"dry_run", "no_keys"}):
            sent.add(key)
    out = []
    for key, row in escalated.items():
        pane = panes.get(key[0])
        if pane is None or key in sent or key in live or key in recorded:
            continue
        out.append(Takeover(now, key[0], pane.harness.value, str(row.get("kind")), key[1],
                            command_shape(row.get("action")), repo(pane), pane.status))
    return out


@dataclass(frozen=True)
class Proposal:
    id: str
    rule: dict[str, Any]
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "rule": self.rule, "evidence": self.evidence}


def _rule_pattern(prefix: str) -> str:
    """A regex that matches the plain command and plain arguments only: no pipes, chains, redirects or substitution."""
    return r"\A" + re.escape(prefix) + r"(?:[ \t][\w./=:@+,-]+)*[ \t]*\Z"


def build_proposals(takeovers: Sequence[Takeover], applied: Iterable[str] = ()) -> list[Proposal]:
    clusters: dict[tuple[str, str, str, str], list[Takeover]] = defaultdict(list)
    for t in takeovers:
        prefix = command_prefix(t.shape)
        if t.repo and prefix:
            clusters[(t.harness, t.kind, prefix, t.repo)].append(t)
    done = set(applied)
    out = []
    for (harness, kind, prefix, repo), group in sorted(clusters.items()):
        resumed = sum(t.next_status == "working" for t in group)
        if len(group) < MIN_TAKEOVERS or resumed < MIN_RESUMED:
            continue
        digest = hashlib.sha256("|".join((harness, kind, prefix, repo)).encode()).hexdigest()[:8]
        if digest in done:
            continue
        name = repo.rsplit("/", 1)[-1]
        rule = {"id": PROPOSAL_PREFIX + digest, "verdict": "approve", "kind": [kind], "harness": [harness],
                "action": _rule_pattern(prefix), "cwd_glob": [f"*/{name}*"],
                "reason": f"learned: a human answered `{prefix}` in {repo} {len(group)} times"}
        out.append(Proposal(digest, rule, {
            "takeovers": len(group), "resumed_working": resumed, "panes": len({t.pane for t in group}),
            "first_ts": min(t.ts for t in group), "last_ts": max(t.ts for t in group), "repo": repo,
            "command": prefix, "note": "the human's answer is not observed; review before adding it to the policy by hand"}))
    return out


class ProposalStore:
    """`proposals.json`: the open proposals and the ids already applied (so a later run does not propose them again)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def proposals(self) -> list[Proposal]:
        return [Proposal(p["id"], p["rule"], p["evidence"]) for p in self._read().get("proposals", [])
                if isinstance(p, dict) and {"id", "rule", "evidence"} <= set(p)]

    def applied(self) -> list[str]:
        return [str(i) for i in self._read().get("applied", [])]

    def write(self, proposals: Sequence[Proposal], applied: Sequence[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"proposals": [p.to_dict() for p in proposals], "applied": list(applied)},
                                        indent=1, sort_keys=True), encoding="utf-8")

def record_takeovers(fleet: Any, machines: Sequence[str], state: Path, rows: Sequence[dict[str, Any]],
                     live: set[tuple[str, str]], now: float | None = None,
                     repo: Callable[[PaneRef], str | None] = repo_of,
                     unread: Collection[str] = ()) -> list[Takeover]:
    """Detect takeovers against the panes the fleet lists now and append the new ones to the takeover log.
    Panes in `unread` (their screen read failed this cycle) are left alone: their open escalations are unknown."""
    panes: dict[str, PaneRef] = {}
    for machine in machines:
        try:
            panes.update({p.key: p for p in fleet.list_panes(machine) if p.key not in unread})
        except Exception:  # an unreachable machine tells nothing about its panes
            continue
    log = TakeoverLog(state / "takeovers.jsonl")
    seen = {(t.pane, t.excerpt_hash) for t in log.read()}
    found = find_takeovers(rows, panes, live, seen, time.time() if now is None else now, repo)
    log.append(found)
    return found


def learn_report(state: Path) -> dict[str, Any]:
    """Cluster the takeover log, write the proposals file, and return what a human should review."""
    store = ProposalStore(state / "proposals.json")
    takeovers = TakeoverLog(state / "takeovers.jsonl").read()
    proposals = build_proposals(takeovers, store.applied())
    store.write(proposals, store.applied())
    return {"takeovers": len(takeovers), "proposals": [p.to_dict() for p in proposals],
            "proposals_file": str(store.path), "applied": store.applied(),
            "min_takeovers": MIN_TAKEOVERS, "min_resumed": MIN_RESUMED}


def render_learn(report: dict[str, Any]) -> list[str]:
    lines = [f"{report['takeovers']} takeover(s) logged; {len(report['proposals'])} proposed rule(s) "
             f"(a rule needs {report['min_takeovers']} takeovers, {report['min_resumed']} of them followed by work)"]
    for p in report["proposals"]:
        e = p["evidence"]
        lines.append(f"- {p['id']}: approve `{e['command']}` in {e['repo']} ({e['takeovers']} takeovers, "
                     f"{e['resumed_working']} resumed work, {e['panes']} pane(s)); a human reviews it "
                     f"and edits the policy file by hand")
    return lines
