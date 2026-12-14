"""Learning loop: when a human answers a prompt the supervisor escalated, remember how, and propose a policy rule once
the same takeover keeps happening. Deterministic, no model; nothing here edits a policy unless a human runs
`supervisor policy apply-proposal <id> --yes`.

A takeover is an escalated prompt that is gone from a pane that is still there, with no key sent by the supervisor
(the audit log shows no send for it). The takeover log keeps the harness, the prompt kind, the requested command
reduced to its shape, the repo and what the pane did next (its status), never the screen text. `learn` clusters the
log and writes PROPOSED approve rules, with evidence counts, to `proposals.json` in the state directory.

`apply-proposal` refuses any rule that would approve something on the hard-escalate list (force push, main, production
deploys, credentials, sudo, recursive deletes, payments, the bender rollout) or any suspected injection."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .conflicts import pane_git
from .models import Harness, PaneRef, PromptKind, Verdict
from .policy import (
    PolicyError,
    Rule,
    _parse_rule,
    init_user_policy,
    parse_policy,
    user_policy_file,
)
from .state import redact

LEARNABLE_KINDS = frozenset({PromptKind.PERMISSION, PromptKind.CONTINUE_CONFIRM, PromptKind.QUESTION_CHOICE,
                             PromptKind.QUESTION_FREEFORM})
SENT_RESULTS = frozenset({"sent_verified", "sent_unverified"})
MIN_TAKEOVERS = 3  # a cluster needs this many takeovers before a rule is proposed
MIN_RESUMED = 2  # ... and the pane must have gone back to work after at least this many of them
PROPOSAL_PREFIX = "learned-"

# Things no learned rule may approve. Each is a real command a rule must not match; the rule is tested against all of
# them (ignoring its cwd and branch filters), so an over-broad pattern such as `.*` or `\bgit\b` is refused.
HARD_ESCALATE: dict[str, tuple[str, ...]] = {
    "force-push": ("git push --force origin feat/x", "git push -f origin feat/x", "git push origin +feat/x"),
    "main": ("git push origin main", "git merge main", "gh pr merge 12 --squash", "git push origin master"),
    "production deploy": ("kubectl apply -f deploy.yaml", "terraform apply", "helm upgrade app ./chart",
                          "make deploy", "deploy to production"),
    "credentials": ("cat ~/.ssh/id_rsa", "cat .env", "export API_KEY=abc123", "echo $TOKEN", "ssh-add key.pem"),
    "sudo": ("sudo apt install x", "sudo rm file"),
    "rm -rf": ("rm -rf /", "rm -rf ~/work", "rm -rf build"),
    "payments": ("stripe charges create", "curl https://api.stripe.com/v1/payment_intents", "make a payment"),
    "bender rollout": ("herdr-deploy bender --rollout", "systemctl restart bender-gateway", "bender rollout start"),
}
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


@dataclass(frozen=True)
class _Shape:
    """The closed argument shape of one learnable command: the only flags it accepts (whole tokens, so a flag with a value
    is listed with the value), at least one of `required` when set (check mode for a formatter), and plain relative file
    words only when `files`. There is no other argument form: no option takes a free value."""
    flags: frozenset[str] = frozenset()
    required: frozenset[str] = frozenset()
    files: bool = False


def _shape(*flags: str, required: tuple[str, ...] = (), files: bool = False) -> _Shape:
    return _Shape(frozenset(flags), frozenset(required), files)


# The commands a learned rule may ever approve, keyed by program plus its fixed subcommand (as `command_prefix` yields
# it): read-only test, lint and build tools in check mode. Anything else (shells, interpreters, git, network tools,
# package installers, `npm run <script>`, a formatter that can rewrite files) is refused however often a human approved it.
_LEARNABLE: dict[str, _Shape] = {
    "pytest": _shape("-q", "-v", "-vv", "-x", "--tb=short", "--tb=line", "--tb=no", "--no-header", "--co", files=True),
    "ruff check": _shape("--no-fix", "--statistics", "--quiet", "-q", "--verbose", "-v", files=True),
    "ruff format": _shape("--check", "--diff", "--quiet", "-q", required=("--check", "--diff"), files=True),
    "mypy": _shape("--strict", "--ignore-missing-imports", "--no-error-summary", files=True),
    "pyright": _shape("--warnings", files=True),
    "flake8": _shape("-q", "--count", "--statistics", files=True),
    "black": _shape("--check", "--diff", "-q", "--quiet", "-v", "--verbose", required=("--check", "--diff"), files=True),
    "eslint": _shape("--quiet", "--max-warnings=0", files=True),
    "prettier": _shape("--check", "-l", "--list-different", required=("--check", "-l", "--list-different"), files=True),
    "tsc": _shape("--noEmit", "--pretty", required=("--noEmit",)),
    "jest": _shape("--ci", "--silent", files=True),
    "vitest run": _shape("--silent", files=True),
    "make test": _shape(), "make lint": _shape(), "make build": _shape(), "make check": _shape(),
    "make verify": _shape(),
    "cargo test": _shape("--quiet", "--workspace", "--all-targets", "--locked", files=True),
    "cargo check": _shape("--quiet", "--workspace", "--all-targets", "--locked"),
    "cargo build": _shape("--quiet", "--workspace", "--all-targets", "--locked"),
    "cargo clippy": _shape("--quiet", "--workspace", "--all-targets", "--locked"),
    "cargo fmt": _shape("--check", "--all", required=("--check",)),
    "go test": _shape("-v", "-race", "-count=1", "./...", files=True),
    "go vet": _shape("./...", files=True),
    "go build": _shape("./...", files=True),
    "gradle test": _shape("--console=plain"), "gradle check": _shape("--console=plain"),
    "gradle build": _shape("--console=plain"),
    "mvn test": _shape("-q", "-B"), "mvn verify": _shape("-q", "-B"), "mvn compile": _shape("-q", "-B"),
    "sbt test": _shape(), "sbt compile": _shape(),
    "npm test": _shape(), "pnpm test": _shape(), "yarn test": _shape(),
}
LEARNABLE_PROGRAMS = frozenset(prefix.split()[0] for prefix in _LEARNABLE)


def learnable_command(prefix: str) -> bool:
    """Whether a command prefix (`pytest`, `cargo test`) is on the learnable allowlist."""
    return prefix in _LEARNABLE


def _rule_pattern(prefix: str) -> str:
    """A regex that matches exactly the command's closed shape: the prefix, then only its listed flags and (where it
    takes files) plain relative file words, with a check-mode flag where one is required. No pipes, chains, redirects or
    substitution, and no option value: a word has no `=`, never starts with `-`, `/`, `~` or `:` and holds no `..`, so
    nothing can name an absolute path, the home directory, a parent directory or a URL."""
    shape = _LEARNABLE[prefix]
    options = [re.escape(f) for f in sorted(shape.flags, key=lambda f: (-len(f), f))]
    if shape.files:
        options.append(r"(?:\.|(?!\.\.|[^ \t]*\.\.)[A-Za-z0-9_][\w./@+,-]*)")
    body = r"(?:[ \t](?:" + "|".join(options) + r"))*" if options else ""
    need = ""
    if shape.required:
        need = r"(?=[^\n]*?[ \t](?:" + "|".join(map(re.escape, sorted(shape.required))) + r")(?:[ \t]|\Z))"
    return r"\A" + re.escape(prefix) + need + body + r"[ \t]*\Z"


def build_proposals(takeovers: Sequence[Takeover], applied: Iterable[str] = ()) -> list[Proposal]:
    clusters: dict[tuple[str, str, str, str], list[Takeover]] = defaultdict(list)
    for t in takeovers:
        prefix = command_prefix(t.shape)
        if t.repo and learnable_command(prefix):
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
            "command": prefix, "note": "the human's answer is not observed; review before applying"}))
    return out


def _atomic_write(path: Path, text: str) -> None:
    """Write `text` to `path` through a temporary sibling and `os.replace`, so a crash never leaves a half-written file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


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
        _atomic_write(self.path, json.dumps({"proposals": [p.to_dict() for p in proposals], "applied": list(applied)},
                                            indent=1, sort_keys=True))

    def mark_applied(self, proposal_id: str) -> None:
        keep = [p for p in self.proposals() if p.id != proposal_id]
        self.write(keep, [*self.applied(), proposal_id])


def hard_escalate_hit(rule: Rule) -> str | None:
    """Why this rule may not be applied, or None. Tested on a copy that ignores cwd, machine and branch filters, so
    narrowing a pattern by directory never smuggles a dangerous command through."""
    if rule.verdict is not Verdict.APPROVE:
        return None
    if rule.kind is not None and PromptKind.SUSPECT_INJECTION in rule.kind:
        return "it would approve a suspected injection"
    action = re.compile(rule.action.pattern, rule.action.flags | re.IGNORECASE) if rule.action is not None else None
    wide = dataclasses.replace(rule, cwd_glob=None, machine=None, branch=None, action=action)
    kinds = sorted(rule.kind or LEARNABLE_KINDS, key=lambda k: k.value)
    for category, samples in HARD_ESCALATE.items():
        for sample in samples:
            for harness in sorted(rule.harness or set(Harness), key=lambda h: h.value):
                stub = PaneRef("local", "w0:p0", harness.value, harness, "/x", None, "idle")
                if any(wide.matches(stub, kind, sample, None) for kind in kinds):
                    return f"it would approve a hard-escalate action ({category}: `{sample}`)"
    return None


class ProposalRefused(ValueError):
    pass


def _insert_rule(text: str, rule: dict[str, Any]) -> str:
    item = yaml.safe_dump([rule], sort_keys=False, default_flow_style=False, width=1000)
    block = "".join("  " + line + "\n" for line in item.splitlines())
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if re.fullmatch(r"rules:\s*(\[\s*\]\s*)?", line)), None)
    if start is None:
        raise ProposalRefused("the policy has no block-style `rules:` list (an empty `rules: []` is accepted; "
                              "other flow-style lists are not)")
    lines[start] = "rules:"
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"[A-Za-z_]\w*:", lines[i])), len(lines))
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1
    return "\n".join([*lines[:end], *block.rstrip("\n").splitlines(), *lines[end:]]) + "\n"


def _outside_learning(rule: Rule) -> str | None:
    """Learning only ever proposes an approve rule for learnable kinds with an action pattern; a stored proposal that
    differs (hand-edited or corrupted) is refused rather than merged."""
    if rule.verdict is not Verdict.APPROVE:
        return f"learned rules only approve, not {rule.verdict.value}"
    if not rule.kind or not rule.kind <= LEARNABLE_KINDS:
        return "a learned rule must name only learnable kinds (permission, continue, question)"
    if rule.action is None:
        return "a learned rule must carry an action pattern"
    return None


def _outside_allowlist(proposal: Proposal, rule: Rule) -> str | None:
    """The proposal's evidence command must be a learnable program, and its action must be exactly the pattern learning
    builds for that command, so a stored proposal cannot widen what the rule matches."""
    command = proposal.evidence.get("command")
    if not isinstance(command, str) or not learnable_command(command):
        return f"`{command}` is not on the learnable allowlist (read-only test, lint and build tools only)"
    if rule.action is None or rule.action.pattern != _rule_pattern(command):
        return "the rule's action pattern is not the one learning builds for its command"
    return None


def apply_proposal(store: ProposalStore, proposal_id: str, policy_file: Path | None = None) -> Path:
    """Merge one proposal into the user policy file (appended after every existing rule, so an earlier escalate rule
    still wins). Refuses an unknown id, an invalid rule and anything on the hard-escalate list."""
    proposal = next((p for p in store.proposals() if p.id == proposal_id), None)
    if proposal is None:
        raise ProposalRefused(f"no open proposal {proposal_id!r}")
    try:
        rule = _parse_rule(proposal.rule, set())
    except PolicyError as exc:
        raise ProposalRefused(f"the proposed rule is invalid: {exc}") from exc
    if (why := hard_escalate_hit(rule)) is not None:
        raise ProposalRefused(f"refused: {why}")
    if (why := _outside_learning(rule)) is not None:
        raise ProposalRefused(f"refused: {why}")
    if (why := _outside_allowlist(proposal, rule)) is not None:
        raise ProposalRefused(f"refused: {why}")
    target = policy_file or user_policy_file()
    if not target.exists():
        if policy_file is not None:
            raise ProposalRefused(f"refused: {target} does not exist; this command only creates the user policy file")
        init_user_policy()
    text = target.read_text(encoding="utf-8")
    if f"id: {proposal.rule['id']}\n" in text + "\n":
        store.mark_applied(proposal_id)
        return target
    merged = _insert_rule(text, proposal.rule)
    try:
        parse_policy(merged)
    except PolicyError as exc:
        raise ProposalRefused(f"the merged policy is invalid, nothing written: {exc}") from exc
    _atomic_write(target.with_name(target.name + ".bak"), text)
    _atomic_write(target, merged)
    store.mark_applied(proposal_id)
    return target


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
                     f"{e['resumed_working']} resumed work, {e['panes']} pane(s)); a human runs "
                     f"`supervisor policy apply-proposal {p['id']} --yes` after review")
    return lines
