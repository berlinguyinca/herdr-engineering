"""``herdr-eng sweep close-stale``: close the panes whose work is demonstrably finished, and nothing else.

Dry run by default: it prints exactly which panes it would close and why, and every near-miss with the rule that stopped it.
``--apply`` closes, but only with an explicit ``--host`` / ``--all-hosts``, at most ``--limit`` panes (default 10), and only
panes that pass every rule *again* against a fresh sweep taken at apply time (a pane that changed since the plan is refused).

A pane is eligible only if ALL of these hold (``evaluate`` is the one pure function that decides; each failed rule is a
closed-enum ``Refusal`` with a detail line):

- verdict ``stale_closeable`` with high confidence, agent status ``idle`` (never working, blocked, done-unknown or unknown);
- no ``security_signal`` / secret finding, no needs-help or waiting-on-you text in its tail;
- merge evidence: its PR is MERGED, or HEAD is contained in origin's default branch, or its directory is gone;
- zero dirty or untracked files;
- no unpushed commits, unless a merged PR's head is this HEAD, or every patch is already on the default branch;
- not the last pane of a handoff chain: another live pane of the chain (status known) must remain;
- not the focused pane (an unknown focus state also refuses);
- its last output is older than ``--min-quiet`` (default 6h) *and* unchanged since the last recorded sweep; a pane the store
  has never seen has no recorded quiet time, so it is refused.

The close itself is ``herdr [--machine X] pane close <pane>``, the same call ``handoff-reap`` makes, and nothing else. Every
close and every refusal at apply time is appended to the store's append-only ``close_audit`` table (what, why, who, when,
evidence: derived facts only, never pane text). ``--also-worktrees`` only prints ``herdr-eng cleanup --scope worktree``
commands for the worktrees the closed panes leave unused; it never runs them.
"""
from __future__ import annotations

import getpass
import json
import shlex
import sys
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import fleet_scan as scan_mod
from . import fleet_sweep as fsw
from . import fleet_sweep_store as store_mod
from . import fleet_triage as tri
from .fleet_triage import Confidence, PaneHistory, PaneVerdict, Reason, SignalKind, Verdict

DEFAULT_MIN_QUIET_S = 6 * 3600.0
DEFAULT_LIMIT = 10
CLOSE_TIMEOUT_S = 20.0
CONFIRMED_STATUSES = frozenset({"working", "idle", "blocked", "done"})
_BLOCKING_REASONS = frozenset({Reason.SECURITY_SIGNAL, Reason.SECRET_EXPOSED})


class Refusal(StrEnum):
    NOT_STALE = "not_stale_closeable"
    LOW_CONFIDENCE = "low_confidence"
    NOT_IDLE = "not_idle"
    BLOCKING_SIGNAL = "blocking_signal"
    NO_MERGE_EVIDENCE = "no_merge_evidence"
    DIRTY_TREE = "dirty_tree"
    UNPUSHED_COMMITS = "unpushed_commits"
    SUCCESSOR_UNCONFIRMED = "successor_unconfirmed"
    FOCUSED = "focused"
    RECENT_OUTPUT = "recent_output"
    NO_HISTORY = "no_history"
    NOT_VERIFIABLE = "not_verifiable"


@dataclass(frozen=True)
class CloseConfig:
    min_quiet_s: float = DEFAULT_MIN_QUIET_S
    triage: tri.TriageConfig = tri.TriageConfig()


@dataclass(frozen=True)
class Decision:
    host: str
    pane_id: str
    item_id: str
    repo: str
    branch: str
    verdict: PaneVerdict
    refusals: tuple[tuple[Refusal, str], ...]
    why: tuple[str, ...]                 # the facts that make it closable (what a person reads)
    evidence: dict = field(default_factory=dict)
    quiet_s: float = 0.0
    identity: tuple[str, str | None] = ("", None)   # (cwd, agent session): a reused pane id must not be closed by mistake

    @property
    def eligible(self) -> bool:
        return not self.refusals

    @property
    def near_miss(self) -> bool:
        return self.verdict is PaneVerdict.STALE_CLOSEABLE and bool(self.refusals)

    def to_dict(self) -> dict:
        return {"host": self.host, "pane_id": self.pane_id, "item_id": self.item_id, "repo": self.repo, "branch": self.branch,
                "verdict": str(self.verdict), "eligible": self.eligible, "why": list(self.why), "quiet_s": int(self.quiet_s),
                "refusals": [{"rule": str(r), "detail": d} for r, d in self.refusals], "evidence": self.evidence}


def _merge_evidence(pane: dict, repo: dict | None) -> tuple[str | None, dict]:
    """(why, facts) when the finished-ness is shown by the PR, by git ancestry or by the directory being gone."""
    if pane.get("repo_state") == "missing":
        return f"directory {pane.get('cwd')} no longer exists", {"cwd_missing": True}
    if not repo:
        return None, {}
    pr, branch, default = repo.get("pr") or {}, repo.get("branch"), repo.get("default_branch")
    if pr.get("state") == "MERGED":
        return f"PR #{pr.get('number')} is merged", {"pr": pr.get("number"), "pr_state": "MERGED"}
    if repo.get("head_in_default") and branch and branch != default and not (repo.get("ahead_default") or 0):
        return f"HEAD of {branch} is contained in origin/{default}", {"head_in_default": True}
    return None, {}


def _unpushed(repo: dict) -> tuple[int, str | None]:
    """(commits at risk, why none are) for a repo whose tree is otherwise clean."""
    count = max(repo.get("unpushed_count") or 0, repo.get("ahead_upstream") or 0)
    if not count:
        return 0, None
    pr, head = repo.get("pr") or {}, repo.get("head_sha")
    if pr.get("state") == "MERGED" and head and pr.get("head_sha") == head:
        return count, f"HEAD is the merged head of PR #{pr.get('number')}"
    if repo.get("head_in_default"):
        return count, "HEAD is contained in the default branch"
    if repo.get("patch_merged") is True:
        return count, "every patch is already on the default branch"
    return count, None


def evaluate(pane: dict, repo: dict | None, verdict: Verdict, hist: PaneHistory | None, hard_signals: bool, cfg: CloseConfig,
             now: float) -> Decision:
    """Every rule except the handoff-chain one (that needs the other panes: see ``apply_chain_rule``)."""
    refusals: list[tuple[Refusal, str]] = []
    why: list[str] = []
    ev: dict = {"status": pane.get("status"), "verdict": str(verdict.verdict), "confidence": str(verdict.confidence),
                "cwd": pane.get("cwd"), "branch": verdict.key.branch}

    def refuse(rule: Refusal, detail: str) -> None:
        refusals.append((rule, detail))

    if verdict.verdict is not PaneVerdict.STALE_CLOSEABLE:
        refuse(Refusal.NOT_STALE, f"verdict is {verdict.verdict.value}, not stale_closeable")
    elif verdict.confidence is not Confidence.HIGH:
        refuse(Refusal.LOW_CONFIDENCE, f"stale_closeable with {verdict.confidence.value} confidence (high required)")
    if pane.get("status") != "idle":
        refuse(Refusal.NOT_IDLE, f"agent status is {pane.get('status')}, not idle")
    blocking = sorted(str(r) for r in set(verdict.reasons) & _BLOCKING_REASONS)
    if blocking or hard_signals:
        refuse(Refusal.BLOCKING_SIGNAL, ", ".join(blocking) if blocking else "the tail shows a blocker or a question for a person")
    merge_why, merge_facts = _merge_evidence(pane, repo)
    if merge_why is None:
        refuse(Refusal.NO_MERGE_EVIDENCE, "PR is not merged, HEAD is not in the default branch and the directory exists")
    else:
        why.append(merge_why)
        ev.update(merge_facts)
    if repo and pane.get("repo_state") != "missing":
        dirty = repo.get("dirty") or 0
        ev["dirty"] = dirty
        if dirty:
            refuse(Refusal.DIRTY_TREE, f"{dirty} uncommitted or untracked file(s)")
        else:
            why.append("clean tree")
        count, excuse = _unpushed(repo)
        ev["unpushed"] = count
        if count and excuse is None:
            refuse(Refusal.UNPUSHED_COMMITS, f"{count} commit(s) on no remote and not in a merged PR")
        elif excuse:
            why.append(f"{count} local commit(s) already merged ({excuse})")
        ev["head_sha"] = repo.get("head_sha")
    elif pane.get("repo_state") != "missing":
        refuse(Refusal.NOT_VERIFIABLE, "no repository facts for this pane (the probe did not answer or it is not a repository)")
    focused = pane.get("focused")
    if focused is None:
        refuse(Refusal.FOCUSED, "herdr did not report whether this pane is focused")
    elif focused:
        refuse(Refusal.FOCUSED, "this pane is focused: someone is looking at it")
    quiet = 0.0
    if hist is None:
        refuse(Refusal.NO_HISTORY, "no recorded quiet time (run `herdr-eng sweep` first; panes the store has never seen are never closed)")
    elif Reason.NO_TAIL in verdict.reasons:
        refuse(Refusal.RECENT_OUTPUT, "the pane's output could not be read, so it cannot be shown to be quiet")
    elif verdict.last_line != hist.prev_last_line:
        refuse(Refusal.RECENT_OUTPUT, "its last output line changed since the last recorded sweep")
    else:
        quiet = now - hist.quiet_since
        ev["quiet_s"] = int(quiet)
        if quiet < cfg.min_quiet_s:
            refuse(Refusal.RECENT_OUTPUT, f"last output {tri._fmt_age(quiet)} ago (minimum {tri._fmt_age(cfg.min_quiet_s)})")
        else:
            why.append(f"idle and quiet for {tri._fmt_age(quiet)}")
    return Decision(pane["host"], pane["pane_id"], verdict.item_id, verdict.key.repo, verdict.key.branch, verdict.verdict,
                    tuple(refusals), tuple(why), ev, quiet, (pane.get("cwd") or "", pane.get("session_id")))


def apply_chain_rule(decisions: list[Decision], panes: list[dict], hists: dict[tuple[str, str], PaneHistory | None]) -> list[Decision]:
    """A handoff chain (panes sharing a ``handoff_id``) keeps a live pane: a pane is refused unless another pane of the chain
    with a known status stays open. Where every pane of a chain is closable, the newest stays as the surviving successor."""
    by_key = {(d.host, d.pane_id): d for d in decisions}
    chains: dict[str, list[dict]] = {}
    for p in panes:
        if p.get("handoff_id"):
            chains.setdefault(p["handoff_id"], []).append(p)
    out = dict(by_key)
    for hid, members in chains.items():
        keys = [(p["host"], p["pane_id"]) for p in members]
        closing = [k for k in keys if k in by_key and by_key[k].eligible]
        if not closing:
            continue
        staying = [p for p in members if (p["host"], p["pane_id"]) not in closing and p.get("status") in CONFIRMED_STATUSES]
        survivors: list[tuple[str, str]] = []
        if not staying:
            def newest(k: tuple[str, str]) -> tuple:
                h = hists.get(k)
                return (h.first_seen if h else float("inf"), keys.index(k))

            survivors = [max(closing, key=newest)] if len(members) > 1 else closing
        for k in survivors:
            d = out[k]
            detail = ("it is the only pane of its handoff chain, so no successor is confirmed" if len(members) == 1
                      else "every pane of its handoff chain is closable: the newest stays as the successor")
            out[k] = Decision(**{**d.__dict__, "refusals": (*d.refusals, (Refusal.SUCCESSOR_UNCONFIRMED, detail))})
    return [out[(d.host, d.pane_id)] for d in decisions]


def hard_signals(tail: str | None, cfg: tri.TriageConfig) -> bool:
    """True when the tail shows a blocker or a question for a person (anything but a security hint)."""
    return tail is not None and any(s.kind is not SignalKind.SECURITY for s in tri.analyse_tail(tail, cfg)[0])


def plan(doc: dict, tails: dict[tuple[str, str], str], hists: dict[tuple[str, str], PaneHistory], cfg: CloseConfig, now: float,
         findings: list[scan_mod.Finding] | None = None) -> list[Decision]:
    """A decision for every agent pane of a sweep document. Pure given its inputs."""
    verdicts = tri.triage(doc, tails, hists, cfg.triage, now)
    verdicts = scan_mod.annotate(verdicts, findings or [])
    repos = {(r["host"], r["toplevel"]): r for r in doc["repos"]}
    decisions = []
    for p, v in zip(doc["panes"], verdicts):
        tail = tails.get((p["host"], p["pane_id"]))
        hard = hard_signals(tail, cfg.triage)
        repo = repos.get((p["host"], p["repo"])) if p.get("repo") else None
        decisions.append(evaluate(p, repo, v, hists.get((p["host"], p["pane_id"])), hard, cfg, now))
    return apply_chain_rule(decisions, doc["panes"], hists)


# ---- the one close call ---------------------------------------------------------------------------------------
def close_pane(host: fsw.Host, pane_id: str) -> None:
    """``herdr [--machine X] pane close <pane>``: what handoff-reap does. Raises SweepError when herdr refuses."""
    fsw._herdr(host, ["pane", "close", fsw._pane(pane_id)], CLOSE_TIMEOUT_S)


def worktree_commands(decisions: list[Decision], doc: dict) -> list[str]:
    """``herdr-eng cleanup`` command lines for linked worktrees that no remaining pane uses. Printed, never run."""
    closing = {(d.host, d.pane_id) for d in decisions}
    repos = {(r["host"], r["toplevel"]): r for r in doc["repos"]}
    still_used = {(p["host"], p["repo"]) for p in doc["panes"] if p.get("repo") and (p["host"], p["pane_id"]) not in closing}
    out = []
    for key in sorted({(p["host"], p["repo"]) for p in doc["panes"] if (p["host"], p["pane_id"]) in closing and p.get("repo")}):
        r = repos.get(key)
        if not r or key in still_used or not r.get("common_dir"):
            continue
        if Path(r["common_dir"]).parent == Path(r["toplevel"]):
            continue                                            # the main checkout, not a linked worktree
        cmd = f"herdr-eng cleanup --scope worktree --path {shlex.quote(r['toplevel'])}"
        out.append(cmd if key[0] == fsw.LOCAL else f"{cmd}    # run on {key[0]}")
    return out


# ---- the command ----------------------------------------------------------------------------------------------
def _collect(hosts: list[fsw.Host], options: fsw.Options, now: float):
    """A fresh sweep: raw tails are scanned for secrets first, then redacted, so nothing downstream can hold one."""
    results, tails = fsw.sweep(hosts, options)
    doc = fsw.build_document(results, generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))
    findings = scan_mod.scan_document(doc, tails)
    return results, doc, {k: scan_mod.redact_text(v) for k, v in tails.items()}, findings


def _plan_hosts(hosts: list[fsw.Host], options: fsw.Options, hists, cfg: CloseConfig, now: float):
    results, doc, tails, findings = _collect(hosts, options, now)
    return results, doc, plan(doc, tails, hists, cfg, now, findings)


def render_plan(decisions: list[Decision], limit: int, *, apply: bool) -> str:
    eligible = [d for d in decisions if d.eligible]
    shown = sorted(eligible, key=lambda d: -d.quiet_s)[:limit]
    lines = [f"{'WOULD CLOSE' if not apply else 'PLAN'} ({len(shown)} of {len(eligible)} eligible, --limit {limit}):"]
    for d in shown:
        lines.append(f"  {d.host} {d.pane_id}  {Path(d.repo).name}@{d.branch}  [{d.item_id}]")
        lines.append(f"      why: {'; '.join(d.why)}")
    if not shown:
        lines.append("  nothing is eligible")
    if len(eligible) > len(shown):
        lines.append(f"  ({len(eligible) - len(shown)} more eligible, left for the next run)")
    near = [d for d in decisions if d.near_miss]
    if near:
        lines.append(f"\nREFUSED ({len(near)} stale-looking pane(s) the rules stop):")
        for d in near:
            lines.append(f"  {d.host} {d.pane_id}  {Path(d.repo).name}@{d.branch}")
            for rule, detail in d.refusals:
                lines.append(f"      {rule.value}: {detail}")
    return "\n".join(lines)


def run_close_stale(hosts_only: list[str] | None, *, all_hosts: bool, apply: bool, limit: int, min_quiet_s: float, also_worktrees: bool,
                    store_path: Path | None, actor: str | None = None, as_json: bool = False, cfg: CloseConfig | None = None,
                    now: float | None = None, options: fsw.Options | None = None) -> int:
    clock_given = now is not None
    now = time.time() if now is None else now
    cfg = cfg or CloseConfig(min_quiet_s=min_quiet_s)
    options = options or fsw.Options(tails=40)
    if hosts_only and all_hosts:
        print("sweep close-stale: use --host or --all-hosts, not both", file=sys.stderr)
        return 2
    if apply and not (hosts_only or all_hosts):
        print("sweep close-stale: --apply needs an explicit --host LABEL (repeatable) or --all-hosts", file=sys.stderr)
        return 2
    if limit < 1:
        print("sweep close-stale: --limit must be at least 1", file=sys.stderr)
        return 2
    try:
        hosts = fsw.build_hosts(fsw.list_machines(), hosts_only or None)
        store = store_mod.Store(store_path or store_mod.default_path())
    except (fsw.SweepError, store_mod.StoreError, OSError) as exc:
        print(f"sweep close-stale: {exc}", file=sys.stderr)
        return 2
    with store:
        hists = store.histories()
        results, doc, decisions = _plan_hosts(hosts, options, hists, cfg, now)
        down = [f"{r.host.label}: {r.error or r.probe_error}" for r in results if r.status is not fsw.HostStatus.OK or r.probe_error]
        chosen = sorted((d for d in decisions if d.eligible), key=lambda d: -d.quiet_s)[:limit]
        closed: list[Decision] = []
        failed: list[str] = []
        refused_late: list[tuple[Decision, list[tuple[Refusal, str]]]] = []
        if apply and chosen:
            _results2, doc2, fresh = _plan_hosts(hosts, options, store.histories(), cfg, now if clock_given else time.time())
            fresh_by = {(d.host, d.pane_id): d for d in fresh}
            by_label = {h.label: h for h in hosts}
            who = actor or getpass.getuser()
            for d in chosen:
                again = fresh_by.get((d.host, d.pane_id))
                if again is None or not again.eligible or again.identity != d.identity:
                    refusals = list(again.refusals) if again else [(Refusal.NOT_VERIFIABLE, "the pane is gone or changed identity")]
                    refused_late.append((d, refusals))
                    store.audit_close(time.time(), who, d.host, d.pane_id, d.item_id, "refused_at_apply",
                                      "; ".join(f"{r}: {t}" for r, t in refusals), d.evidence)
                    continue
                try:
                    close_pane(by_label[d.host], d.pane_id)
                except (fsw.SweepError, ValueError) as exc:
                    failed.append(f"{d.host} {d.pane_id}: {exc}")
                    store.audit_close(time.time(), who, d.host, d.pane_id, d.item_id, "close_failed", str(exc)[:200], d.evidence)
                    continue
                closed.append(d)
                store.audit_close(time.time(), who, d.host, d.pane_id, d.item_id, "closed", "; ".join(again.why), again.evidence)
        targets = closed if apply else chosen
        commands = worktree_commands(targets, doc) if also_worktrees else []
    if as_json:
        print(json.dumps({"mode": "apply" if apply else "dry_run", "limit": limit, "min_quiet_s": int(cfg.min_quiet_s),
                          "hosts_not_answering": down, "decisions": [d.to_dict() for d in decisions],
                          "closed": [d.to_dict() for d in closed], "close_failed": failed,
                          "refused_at_apply": [{"pane": f"{d.host}/{d.pane_id}", "refusals": [f"{r}: {t}" for r, t in rs]}
                                               for d, rs in refused_late],
                          "worktree_commands": commands}, indent=2, sort_keys=True))
    else:
        print(render_plan(decisions, limit, apply=apply))
        for line in down:
            print(f"warning: {line}", file=sys.stderr)
        if apply:
            for d in closed:
                print(f"closed {d.host} {d.pane_id}  {Path(d.repo).name}@{d.branch}: {'; '.join(d.why)}")
            for d, rs in refused_late:
                print(f"not closed {d.host} {d.pane_id}: changed since the plan ({'; '.join(f'{r}: {t}' for r, t in rs)})")
            for line in failed:
                print(f"close failed {line}", file=sys.stderr)
            print(f"\n{len(closed)} pane(s) closed, audited in the work-item store")
        else:
            print("\ndry run: nothing was closed. To close the eligible panes: herdr-eng sweep close-stale --host LABEL --apply")
        if commands:
            print("\nworktrees these panes leave unused (printed, not run):")
            print("\n".join(f"  {c}" for c in commands))
    return 1 if failed else 0
