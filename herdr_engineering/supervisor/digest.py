"""The periodic digest: what happened, what is blocked, what is still open. Built from the audit log, the context
cache, the breaker state and one fresh scan; rendered as markdown (for the supervisor agent) or JSON.

Deterministic and read-only. "Shipped" is what the sessions' own records mention (pull request links, branches);
the supervisor does not ask GitHub whether a PR merged."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from .ci_watch import render_ci
from .conflicts import render_conflicts
from .drift import render_drift
from .ledger import render_ledger
from .models import STALL_KINDS, Finding, Verdict
from .scan import ScanResult
from .state import open_escalations, redact

DEFAULT_SINCE_S = 24 * 3600.0
_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_SENT = frozenset({"sent_verified", "sent_unverified"})
_NOT_REFUSALS = _SENT | {"dry_run", "escalated", "already_escalated", "ignored"}


def parse_duration(text: str) -> float:
    """`90m`, `24h`, `2d`, `45s` or plain seconds."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", text)
    if not match:
        raise ValueError(f"not a duration: {text!r} (use e.g. 90m, 24h, 2d or seconds)")
    return float(match.group(1)) * _UNITS[match.group(2) or "s"]


def cached_contexts(directory: Path, since_ts: float) -> list[dict[str, Any]]:
    """Context records the cache fetched at or after `since_ts` (expired ones count: they were still seen)."""
    out: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            data = json.loads(path.read_text())
            if float(data["fetched_at"]) >= since_ts and isinstance(data["record"], dict):
                out.append(data["record"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def _shipped(contexts: list[dict[str, Any]]) -> dict[str, list[str]]:
    prs: list[str] = []
    branches: list[str] = []
    for rec in contexts:
        prs += [p for p in rec.get("pr_links") or [] if p not in prs]
        branch = rec.get("branch")
        if branch and branch not in branches:
            branches.append(branch)
    return {"prs": prs, "branches": branches}


def _counts(rows: list[dict[str, Any]], since_ts: float) -> dict[str, Any]:
    results = [str(r.get("result")) for r in rows
               if r.get("event") == "action" and float(r.get("ts", 0)) >= since_ts]
    tally = Counter(results)
    return {"approvals_sent": sum(tally[r] for r in _SENT), "approvals_dry_run": tally["dry_run"],
            "refusals": {k: v for k, v in sorted(tally.items()) if k not in _NOT_REFUSALS},
            "escalated": tally["escalated"]}


def _waiting(f: Finding) -> dict[str, Any]:
    return {"pane": f.pane.key, "agent": f.pane.agent, "kind": f.kind.value, "verdict": f.verdict.value,
            "rule_id": f.rule_id, "action": f.action,
            "recommended": f.recommended.value if f.recommended else None,
            "remediation": f.remediation.value if f.remediation else None,
            "objective": f.context.objective if f.context else None,
            "branch": f.context.branch if f.context else None}


def _machines(findings: list[Finding]) -> dict[str, dict[str, int]]:
    machines: dict[str, dict[str, int]] = {}
    for f in findings:
        m = machines.setdefault(f.pane.machine, {"panes": 0, "waiting": 0})
        m["panes"] += 1
        m["waiting"] += f.verdict is not Verdict.IGNORE
    return machines


def _load(result: ScanResult) -> dict[str, dict[str, Any]]:
    load: dict[str, dict[str, Any]] = {}
    for sp in result.panes:
        harness = load.setdefault(sp.pane.machine, {"panes_by_harness": {}})["panes_by_harness"]
        harness[sp.pane.harness.value] = harness.get(sp.pane.harness.value, 0) + 1
    return load


def build_digest(*, result: ScanResult, findings: list[Finding], rows: list[dict[str, Any]],
                 contexts: list[dict[str, Any]], breakers: list[dict[str, Any]], now: float, since_s: float,
                 capacity: dict[str, dict[str, Any]] | None = None, ledger: dict[str, Any] | None = None,
                 drift: list[dict[str, Any]] | None = None, ci: dict[str, Any] | None = None,
                 conflicts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    waiting = [_waiting(f) for f in findings if f.verdict is not Verdict.IGNORE]
    stalls = [_waiting(f) for f in findings if f.kind in STALL_KINDS and f.verdict is not Verdict.IGNORE]
    load = _load(result)
    for machine, extra in (capacity or {}).items():
        load.setdefault(machine, {}).update(extra)
    digest: dict[str, Any] = {
        "window": {"since_s": since_s, "from": now - since_s, "to": now},
        "machines": _machines(findings), "waiting": waiting, "unreachable": result.errors,
        "working_skipped": result.working_skipped,
        "approved": [w["pane"] for w in waiting if w["verdict"] == "approve"],
        "escalated": [w["pane"] for w in waiting if w["verdict"] == "escalate"],
        "shipped": _shipped(contexts),
        "blocked": [w for w in waiting if w["verdict"] == "escalate" and w["kind"] not in {k.value for k in STALL_KINDS}],
        "escalations_open": [{"pane": e.pane, "kind": e.kind, "rule_id": e.rule_id, "reason": e.reason,
                              "age_s": round(e.age_s)} for e in open_escalations(rows, now)],
        "counts": _counts(rows, now - since_s), "breakers": breakers, "stalls": stalls, "load": load}
    if ledger is not None:
        digest["ledger"] = ledger
    if drift is not None:
        digest["drift"] = drift
    if ci is not None:
        digest["ci"] = ci
    if conflicts is not None:
        digest["conflicts"] = conflicts
    return digest


def _bullets(items: list[str], empty: str) -> list[str]:
    return items or [f"- {empty}"]


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h" if seconds >= 3600 else f"{seconds / 60:.0f}m"


def render_markdown(d: dict[str, Any]) -> str:
    c = d["counts"]
    shipped = d["shipped"]
    lines = [f"# Supervisor digest (last {_hours(d['window']['since_s'])})", ""]
    lines += ["Fleet: " + (", ".join(f"{m} {v['panes']} idle/{v['waiting']} waiting" for m, v in d["machines"].items())
                            or "no panes") + f"; {d.get('working_skipped', 0)} working skipped"]
    lines += [f"UNREACHABLE {m}: {redact(str(e))}" for m, e in d["unreachable"].items()]
    approvable = sum(w["verdict"] == "approve" for w in d["waiting"])
    lines += [f"Waiting: {len(d['waiting'])} (approvable {approvable}, escalate {len(d['waiting']) - approvable})", ""]
    lines += ["## Shipped (seen in session records)",
              *_bullets([f"- PR {p}" for p in shipped["prs"]] + [f"- branch {b}" for b in shipped["branches"]],
                        "nothing seen"), ""]
    lines += ["## Blocked (waiting on a human)",
              *_bullets([f"- {b['pane']} {b['kind']} ({b['rule_id']})"
                         + (f" | goal: {b['objective'][:100]}" if b["objective"] else "") for b in d["blocked"]],
                        "nothing blocked"), ""]
    lines += ["## Open escalations (last 24h, verify with a fresh scan)",
              *_bullets([f"- {e['pane']} {e['kind']} ({_hours(e['age_s'])} ago): {e['reason']}"
                         for e in d["escalations_open"]], "none"), ""]
    refusals = ", ".join(f"{k} {v}" for k, v in c["refusals"].items()) or "none"
    lines += ["## Approvals and refusals",
              f"- approvals sent {c['approvals_sent']}, dry-run {c['approvals_dry_run']}, escalated {c['escalated']}",
              f"- refusals: {refusals}", ""]
    lines += ["## Breakers", *_bullets([f"- {b['pane']}: {b['reason']}" for b in d["breakers"]], "none open"), ""]
    lines += ["## Stalls (proposed remediation; nothing is executed)",
              *_bullets([f"- {s['pane']} {s['kind']} | fix: {s['recommended']} (policy: {s['remediation']})"
                         for s in d["stalls"]], "none"), ""]
    if d.get("conflicts") is not None:
        lines += ["## Conflicts (recommendations only; nothing is changed)",
                  *_bullets(render_conflicts(d["conflicts"]), "none"), ""]
    if d.get("ci") is not None:
        lines += ["## PR and CI watch (proposed actions; nothing is executed)", *_bullets(render_ci(d["ci"]), "none")]
        if d["ci"].get("partial"):
            lines.append("PARTIAL: time budget reached; not read: "
                         + ", ".join(d["ci"]["not_read"] + d["ci"]["no_evidence"]))
        lines.append("")
    if d.get("drift") is not None:
        lines += ["## Drift watch (consider a fresh session)", *_bullets(render_drift(d["drift"]), "none"), ""]
    if d.get("ledger") is not None:
        lines += [render_ledger(d["ledger"], heading="## Token usage").rstrip("\n"), ""]
    lines += ["## Machines", *_bullets([_machine_line(m, v) for m, v in d["load"].items()], "no machines read"), ""]
    return "\n".join(lines)


def _machine_line(machine: str, v: dict[str, Any]) -> str:
    panes = ", ".join(f"{h} {n}" for h, n in (v.get("panes_by_harness") or {}).items()) or "no panes read"
    extra = "".join(f", {k} {v[k]}" for k in ("free_disk_gb", "memory_pressure", "builds_running") if k in v)
    return f"- {machine}: {panes}{extra}"
