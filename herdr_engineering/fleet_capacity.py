"""``herdr-eng sweep capacity``: how loaded is each host and each agent pane, and which panes should be handed off.

Per host: the number of agent panes, by harness. Per pane: the harness (herdr's ``agent`` field), the model and the
context usage when the pane's own footer says so. Nothing is guessed: a footer that does not match one of the few
patterns below leaves the model or the context percentage ``None`` ("unknown"), never zero.

Flags are a closed ``CapacityReason`` set, computed deterministically (no LLM). The tool only advises: a pane over the
handoff threshold is a *candidate* for the ``handoff`` skill; nothing here writes into a pane, hands anything off or closes
anything. Pane tails are data: only integers and a model name matched by the patterns below leave this module, plus a
bounded redacted excerpt for a usage-limit hint.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum

from . import fleet_scan as scan_mod
from . import fleet_sweep as fsw
from . import fleet_triage as triage_mod

HANDOFF_AT = 50          # context used (percent) above which a pane is a handoff candidate
IDLE_CONTEXT_AT = 30     # an idle pane holding at least this much context is worth a look
TAIL_LINES = 40
_FOOTER_LINES = 15       # the footer is at the bottom: older text in the tail is never read for context
_ANSI = fsw._ANSI
_PCT = r"(\d{1,3}(?:\.\d+)?)"
_LIMIT_WARNING = re.compile(r"limit.{0,60}\d+%\s*(?:left|remaining)|\d+%\s*(?:left|remaining).{0,60}limit|less than \d+% .{0,30}limit",
                            re.IGNORECASE)


class CapacityReason(StrEnum):
    HANDOFF_CANDIDATE = "handoff_candidate"          # context used above the handoff threshold
    IDLE_HOLDING_CONTEXT = "idle_holding_context"    # idle or done, still holding a large context
    USAGE_LIMIT_HINT = "usage_limit_hint"            # the tail says a usage limit was hit
    LIMIT_WARNING = "limit_warning"                  # the tail warns that a limit is close


class ContextSource(StrEnum):
    CTX_FRACTION = "ctx_fraction"                    # pi footer: "ctx 81k/131k 62%"
    CONTEXT_LEFT = "context_left"                    # codex/claude footer: "Context 76% left"
    CONTEXT_USED = "context_used"                    # "Context used: 62%" / "62% context used"


@dataclass(frozen=True)
class _Pattern:
    source: ContextSource
    rx: re.Pattern[str]
    left: bool                                       # the number is the share still free, not the share used


_CONTEXT_PATTERNS: tuple[_Pattern, ...] = (
    _Pattern(ContextSource.CTX_FRACTION, re.compile(rf"\bctx\s+\d+(?:\.\d+)?[km]?/\d+(?:\.\d+)?[km]?\s+{_PCT}%", re.IGNORECASE), False),
    _Pattern(ContextSource.CONTEXT_LEFT, re.compile(rf"\bcontext\s+{_PCT}%\s+left\b", re.IGNORECASE), True),
    _Pattern(ContextSource.CONTEXT_LEFT, re.compile(rf"\bcontext left until auto-compact:?\s*{_PCT}%", re.IGNORECASE), True),
    _Pattern(ContextSource.CONTEXT_USED, re.compile(rf"\bcontext (?:window )?(?:used|usage):?\s*{_PCT}%", re.IGNORECASE), False),
    _Pattern(ContextSource.CONTEXT_USED, re.compile(rf"\b{_PCT}%\s+(?:of\s+)?context\s+(?:used|full)\b", re.IGNORECASE), False),
)
_MODEL_PI = re.compile(r"│\s*([A-Za-z0-9][\w.\-/:]{1,80})\s*│\s*ctx\s", re.IGNORECASE)
_MODEL_CODEX = re.compile(r"^\W*([A-Za-z0-9][\w.\-]{1,60})(?:\s+(?:minimal|low|medium|high|xhigh))?\s+·\s+Context\s+\d", re.IGNORECASE)


@dataclass(frozen=True)
class FooterReading:
    context_used_pct: float | None
    source: ContextSource | None
    model: str | None


def parse_footer(text: str | None) -> FooterReading:
    """Context percentage used and model from the footer of a pane tail; anything not matched stays ``None``.

    Only the last ``_FOOTER_LINES`` non-empty lines are read, bottom first, and the first line that matches wins. A number
    outside 0..100 is not a percentage and is ignored."""
    lines = [ln for ln in _ANSI.sub("", text or "").replace("\r", "").splitlines() if ln.strip()][-_FOOTER_LINES:]
    used: float | None = None
    source: ContextSource | None = None
    model: str | None = None
    for line in reversed(lines):
        if used is None:
            for pat in _CONTEXT_PATTERNS:
                m = pat.rx.search(line)
                if m and 0 <= (value := float(m.group(1))) <= 100:
                    used, source = (100.0 - value if pat.left else value), pat.source
                    break
        if model is None and (m := _MODEL_PI.search(line) or _MODEL_CODEX.search(line)):
            model = m.group(1)
        if used is not None and model is not None:
            break
    return FooterReading(None if used is None else round(used, 1), source, model)


@dataclass(frozen=True)
class PaneCapacity:
    host: str
    pane_id: str
    harness: str
    status: str
    model: str | None
    context_used_pct: float | None
    context_source: ContextSource | None
    reasons: tuple[CapacityReason, ...]
    evidence: str = ""                # a bounded, redacted excerpt for a limit hint; empty otherwise

    @property
    def recommendation(self) -> str:
        if CapacityReason.HANDOFF_CANDIDATE in self.reasons:
            return "candidate for the `handoff` skill (advice only: nothing was handed off)"
        if CapacityReason.IDLE_HOLDING_CONTEXT in self.reasons:
            return "idle with a large context: reuse it, hand it off or close it"
        if CapacityReason.USAGE_LIMIT_HINT in self.reasons:
            return "usage limit hit: wait for the reset or move the work to another agent"
        if CapacityReason.LIMIT_WARNING in self.reasons:
            return "a usage limit is close"
        return ""

    def to_dict(self) -> dict:
        return {"host": self.host, "pane_id": self.pane_id, "harness": self.harness, "status": self.status, "model": self.model,
                "context_used_pct": self.context_used_pct, "context_source": str(self.context_source) if self.context_source else None,
                "reasons": [str(r) for r in self.reasons], "evidence": self.evidence, "recommendation": self.recommendation}


@dataclass(frozen=True)
class HostCapacity:
    host: str
    status: str
    error: str
    pane_count: int
    by_harness: dict[str, int]
    flagged: int

    def to_dict(self) -> dict:
        return {"host": self.host, "status": self.status, "error": self.error, "pane_count": self.pane_count,
                "by_harness": dict(sorted(self.by_harness.items())), "flagged": self.flagged}


@dataclass(frozen=True)
class CapacityConfig:
    handoff_at: float = HANDOFF_AT
    idle_context_at: float = IDLE_CONTEXT_AT


def assess(pane: fsw.PaneRow, tail: str | None, cfg: CapacityConfig = CapacityConfig()) -> PaneCapacity:
    """Capacity row for one pane from its row and (raw) tail. Pure."""
    footer = parse_footer(tail)
    reasons: list[CapacityReason] = []
    used = footer.context_used_pct
    idle = pane.status in (fsw.PaneStatus.IDLE, fsw.PaneStatus.DONE)
    if used is not None and used > cfg.handoff_at:
        reasons.append(CapacityReason.HANDOFF_CANDIDATE)
    if used is not None and idle and used >= cfg.idle_context_at:
        reasons.append(CapacityReason.IDLE_HOLDING_CONTEXT)
    evidence = ""
    if tail:
        signals = triage_mod.analyse_tail(tail, triage_mod.TriageConfig())[0]
        hit = next((s for s in signals if s.reason is triage_mod.Reason.USAGE_LIMIT), None)
        if hit:
            reasons.append(CapacityReason.USAGE_LIMIT_HINT)
            evidence = triage_mod.excerpt(scan_mod.redact_line(hit.line), 120)
        else:
            warn = next((ln for ln in reversed(triage_mod.content_lines(tail)[-14:]) if _LIMIT_WARNING.search(ln)), None)
            if warn:
                reasons.append(CapacityReason.LIMIT_WARNING)
                evidence = triage_mod.excerpt(scan_mod.redact_line(warn), 120)
    return PaneCapacity(pane.host, pane.pane_id, pane.agent, str(pane.status), footer.model, used, footer.source, tuple(reasons), evidence)


def build(results: list[fsw.HostResult], tails: dict[tuple[str, str], str], cfg: CapacityConfig = CapacityConfig()
          ) -> tuple[list[HostCapacity], list[PaneCapacity]]:
    panes = [assess(p, tails.get((p.host, p.pane_id)), cfg) for r in results for p in r.panes]
    hosts = [HostCapacity(r.host.label, str(r.status), r.error, len(r.panes), dict(Counter(p.agent for p in r.panes)),
                          sum(1 for c in panes if c.host == r.host.label and c.reasons)) for r in results]
    return hosts, panes


# ---- collection: pane list and tails only, no repo probe, no git -------------------------------------------------
def collect_host(host: fsw.Host, tail_lines: int = TAIL_LINES) -> tuple[fsw.HostResult, dict[str, str]]:
    try:
        raw, attempts = fsw.with_retry(lambda t: fsw._herdr(host, ["pane", "list"], t))
        panes = fsw.normalise_panes(host.label, raw)
    except fsw.SweepError as exc:
        timed_out = isinstance(exc, fsw.HostTimeout)
        status = fsw.HostStatus.UNREACHABLE if timed_out else fsw.HostStatus.ERROR
        return fsw.HostResult(host, status, error=str(exc), attempts=2 if timed_out else 1), {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        texts = list(pool.map(lambda p: fsw.read_tail(host, p.pane_id, tail_lines), panes))
    return fsw.HostResult(host, fsw.HostStatus.OK, panes=panes, attempts=attempts), {p.pane_id: t for p, t in zip(panes, texts) if t is not None}


def collect(hosts: list[fsw.Host], tail_lines: int = TAIL_LINES) -> tuple[list[fsw.HostResult], dict[tuple[str, str], str]]:
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        done = list(pool.map(lambda h: collect_host(h, tail_lines), hosts))
    return [r for r, _ in done], {(r.host.label, pid): t for r, ts in done for pid, t in ts.items()}


# ---- output ------------------------------------------------------------------------------------------------------
def to_document(hosts: list[HostCapacity], panes: list[PaneCapacity], cfg: CapacityConfig, generated_at: str) -> dict:
    return {"generated_at": generated_at, "thresholds": {"handoff_at": cfg.handoff_at, "idle_context_at": cfg.idle_context_at},
            "hosts": [h.to_dict() for h in hosts], "panes": [p.to_dict() for p in panes],
            "handoff_candidates": [f"{p.host}/{p.pane_id}" for p in panes if CapacityReason.HANDOFF_CANDIDATE in p.reasons]}


def render(hosts: list[HostCapacity], panes: list[PaneCapacity], cfg: CapacityConfig = CapacityConfig()) -> str:
    lines = ["HOSTS"]
    host_rows = [("HOST", "STATUS", "PANES", "HARNESSES", "FLAGGED")]
    for h in hosts:
        harnesses = ", ".join(f"{k} {n}" for k, n in sorted(h.by_harness.items())) or "-"
        host_rows.append((h.host, h.status, str(h.pane_count), harnesses, str(h.flagged)))
    lines += _table(host_rows)
    for h in hosts:
        if h.status != "ok":
            lines.append(f"{h.host}: {h.status.upper()} - {h.error}")
    rows = [("HOST", "PANE", "HARNESS", "STATUS", "MODEL", "CONTEXT", "REASONS")]
    for p in sorted(panes, key=lambda c: (-(c.context_used_pct if c.context_used_pct is not None else -1), c.host, c.pane_id)):
        ctx = "unknown" if p.context_used_pct is None else f"{p.context_used_pct:g}%"
        rows.append((p.host, p.pane_id, p.harness, p.status, p.model or "unknown", ctx, ",".join(map(str, p.reasons)) or "-"))
    lines += ["", "PANES"] + (_table(rows) if panes else ["no agent panes"])
    advice = [f"  {p.host}/{p.pane_id}: {p.recommendation}" + (f" [{p.evidence}]" if p.evidence else "")
              for p in panes if p.recommendation]
    if advice:
        lines += ["", f"ADVICE (handoff above {cfg.handoff_at:g}% context; nothing is done for you)"] + advice
    unknown = sum(1 for p in panes if p.context_used_pct is None)
    if unknown:
        lines.append(f"\ncontext unknown for {unknown} pane(s): their footer shows no recognisable context figure")
    return "\n".join(lines)


def _table(rows: list[tuple[str, ...]]) -> list[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]


def run(hosts_only: list[str] | None, cfg: CapacityConfig, as_json: bool, now: float | None = None) -> int:
    import sys
    import time
    now = time.time() if now is None else now
    try:
        hosts = fsw.build_hosts(fsw.list_machines(), hosts_only)
    except fsw.SweepError as exc:
        print(f"sweep capacity: {exc}", file=sys.stderr)
        return 2
    results, tails = collect(hosts)
    host_rows, pane_rows = build(results, tails, cfg)
    if as_json:
        print(json.dumps(to_document(host_rows, pane_rows, cfg, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))), indent=2, sort_keys=True))
    else:
        print(render(host_rows, pane_rows, cfg))
    return 0


__all__ = ["CapacityReason", "CapacityConfig", "PaneCapacity", "HostCapacity", "FooterReading", "parse_footer", "assess", "build",
           "collect", "render", "to_document", "run"]
