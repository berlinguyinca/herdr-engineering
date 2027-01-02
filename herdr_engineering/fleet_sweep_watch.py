"""``herdr-eng sweep watch``: a one-shot check for cron or a timer that says when something needs a person.

Each run looks at the fleet, compares it with what the work-item store saw last time and emits alerts from a closed
``AlertKind`` set:

- ``new_needs_help``     a pane became NEEDS_HELP (it was not at the previous observation)
- ``waiting_too_long``   a pane has been WAITING_ON_YOU for longer than ``--waiting-minutes`` (default 30)
- ``idle_with_work``     an idle pane with a dirty tree or unpushed commits has been quiet for longer than ``--idle-hours`` (default 4)
- ``security_signal``    a security signal or an exposed secret appeared in a pane
- ``host_unreachable``   a host did not answer on this and the previous run
- ``pane_count_over``    more agent panes than ``--max-panes`` (default 40)

Light mode (default) reads the pane list and the pane tails and probes repositories locally without ``git fetch``. ``--full``
does the full sweep (fetch included) and also records scan findings and conflicts. Both feed the same store, so the
history the triage needs (stuck output, idle age) keeps growing from either.

Alerts are deduplicated in the store (``watch_alerts``): an alert is sent again only when its signature changed, when its
condition had cleared in between, or after the cool-down (default 6h). Output is text or ``--json``; ``--notify`` hands a
short summary to a local notifier that already exists (``herdr notification show``, else ``osascript`` on macOS) and fails
quietly. Messages hold reason codes and short redacted previews, never a secret. Nothing here acts on a pane or a repository.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import fleet_conflicts as conflicts_mod
from . import fleet_scan as scan_mod
from . import fleet_sweep as fsw
from . import fleet_sweep_store as store_mod
from . import fleet_triage as triage_mod
from .fleet_triage import PaneVerdict, Reason

FLEET = "*"
NOTIFY_TIMEOUT_S = 10.0
_SECURITY_REASONS = frozenset({Reason.SECURITY_SIGNAL, Reason.SECRET_EXPOSED})
_WORK_REASONS = frozenset({Reason.DIRTY_TREE, Reason.UNPUSHED_COMMITS})
_HISTORY_ROWS = 300


class AlertKind(StrEnum):
    NEW_NEEDS_HELP = "new_needs_help"
    WAITING_TOO_LONG = "waiting_too_long"
    IDLE_WITH_WORK = "idle_with_work"
    SECURITY_SIGNAL = "security_signal"
    HOST_UNREACHABLE = "host_unreachable"
    PANE_COUNT_OVER = "pane_count_over"


class Notifier(StrEnum):
    HERDR = "herdr"
    OSASCRIPT = "osascript"
    NONE = "none"


@dataclass(frozen=True)
class WatchConfig:
    waiting_s: float = 30 * 60.0
    idle_s: float = 4 * 3600.0
    max_panes: int = 40
    cooldown_s: float = 6 * 3600.0
    unreachable_runs: int = 2
    triage: triage_mod.TriageConfig = field(default_factory=triage_mod.TriageConfig)


@dataclass(frozen=True)
class Alert:
    kind: AlertKind
    host: str
    subject: str                   # pane id, or "fleet" for fleet-wide alerts, or the host for an unreachable host
    signature: str                 # what the alert is about; a change of signature re-alerts
    message: str
    detail: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.kind.value}|{self.host}|{self.subject}"

    def to_dict(self) -> dict:
        return {"kind": str(self.kind), "host": self.host, "subject": self.subject, "message": self.message, "detail": self.detail}

    def render(self) -> str:
        return f"ALERT {self.kind.value:<17} {self.message}"


@dataclass(frozen=True)
class PrevObservation:
    verdict: PaneVerdict
    reasons: frozenset[str]
    since: float                   # start of the run of consecutive observations with this verdict


# ---- state in the store ------------------------------------------------------------------------------------------
def previous_observation(db: sqlite3.Connection, host: str, pane_id: str) -> PrevObservation | None:
    rows = db.execute("SELECT verdict, reasons, ts FROM observations WHERE host=? AND pane_id=? ORDER BY id DESC LIMIT ?",
                      (host, pane_id, _HISTORY_ROWS)).fetchall()
    if not rows:
        return None
    since = rows[0]["ts"]
    for r in rows:
        if r["verdict"] != rows[0]["verdict"]:
            break
        since = r["ts"]
    return PrevObservation(PaneVerdict(rows[0]["verdict"]), frozenset(json.loads(rows[0]["reasons"])), since)


def update_host_failures(db: sqlite3.Connection, results: list[fsw.HostResult], now: float) -> dict[str, int]:
    """Consecutive runs in which each host did not answer (0 once it answers again)."""
    out: dict[str, int] = {}
    with db:
        for r in results:
            row = db.execute("SELECT failures FROM watch_hosts WHERE host=?", (r.host.label,)).fetchone()
            failures = 0 if r.status is fsw.HostStatus.OK else (row["failures"] if row else 0) + 1
            db.execute("INSERT INTO watch_hosts (host, failures, status, ts) VALUES (?,?,?,?) ON CONFLICT(host) DO UPDATE SET "
                       "failures=excluded.failures, status=excluded.status, ts=excluded.ts", (r.host.label, failures, str(r.status), now))
            out[r.host.label] = failures
    return out


def dedupe(db: sqlite3.Connection, alerts: list[Alert], ok_hosts: set[str], now: float, cooldown_s: float
           ) -> tuple[list[Alert], list[Alert]]:
    """Split ``alerts`` into (to send, suppressed) and update ``watch_alerts``.

    Sent: never seen, condition had cleared since, signature changed, or the cool-down passed. Alerts whose condition is not
    present this run are marked cleared, except those of a host that did not answer (we do not know that they cleared)."""
    fresh: list[Alert] = []
    quiet: list[Alert] = []
    seen = {a.key for a in alerts}
    with db:
        for a in alerts:
            row = db.execute("SELECT * FROM watch_alerts WHERE key=?", (a.key,)).fetchone()
            send = row is None or not row["active"] or row["signature"] != a.signature or now - row["last_alerted"] >= cooldown_s
            if row is None:
                db.execute("INSERT INTO watch_alerts (key, kind, host, subject, signature, first_seen, last_alerted, last_seen) "
                           "VALUES (?,?,?,?,?,?,?,?)", (a.key, str(a.kind), a.host, a.subject, a.signature, now, now, now))
            elif send:
                db.execute("UPDATE watch_alerts SET signature=?, last_alerted=?, last_seen=?, times=times+1, active=1, "
                           "first_seen=CASE WHEN active=1 THEN first_seen ELSE ? END WHERE key=?", (a.signature, now, now, now, a.key))
            else:
                db.execute("UPDATE watch_alerts SET last_seen=? WHERE key=?", (now, a.key))
            (fresh if send else quiet).append(a)
        for r in db.execute("SELECT key, host FROM watch_alerts WHERE active=1").fetchall():
            if r["key"] not in seen and (r["host"] == FLEET or r["host"] in ok_hosts):
                db.execute("UPDATE watch_alerts SET active=0 WHERE key=?", (r["key"],))
    return fresh, quiet


# ---- detection (pure given the observations) ---------------------------------------------------------------------
def _where(v: triage_mod.Verdict) -> str:
    return f"{v.host} {v.pane_id} {Path(v.key.repo).name}@{v.key.branch}"


def _preview(v: triage_mod.Verdict) -> str:
    return scan_mod.redact_line(v.evidence[0].text)[:80] if v.evidence else ""


def _fmt(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h" if seconds >= 3600 else f"{seconds / 60:.0f}m"


def detect(verdicts: list[triage_mod.Verdict], results: list[fsw.HostResult], prev: dict[tuple[str, str], PrevObservation | None],
           histories: dict[tuple[str, str], triage_mod.PaneHistory], host_failures: dict[str, int], cfg: WatchConfig, now: float
           ) -> list[Alert]:
    alerts: list[Alert] = []
    for v in verdicts:
        p = prev.get((v.host, v.pane_id))
        reasons = ",".join(sorted(str(r) for r in v.reasons))
        detail = {"item_id": v.item_id, "verdict": str(v.verdict), "reasons": [str(r) for r in v.reasons], "preview": _preview(v)}
        if v.verdict is PaneVerdict.NEEDS_HELP and (p is None or p.verdict is not PaneVerdict.NEEDS_HELP):
            alerts.append(Alert(AlertKind.NEW_NEEDS_HELP, v.host, v.pane_id, reasons,
                                f"{_where(v)} needs help ({reasons or 'no reason'})", detail))
        if v.verdict is PaneVerdict.WAITING_ON_YOU:
            since = p.since if p and p.verdict is PaneVerdict.WAITING_ON_YOU else now
            if now - since >= cfg.waiting_s:
                alerts.append(Alert(AlertKind.WAITING_TOO_LONG, v.host, v.pane_id, reasons,
                                    f"{_where(v)} has waited on you for {_fmt(now - since)} ({reasons})", detail | {"waiting_s": int(now - since)}))
        work = _WORK_REASONS & set(v.reasons)
        hist = histories.get((v.host, v.pane_id))
        if v.verdict is PaneVerdict.IDLE and work and hist is not None and now - hist.quiet_since >= cfg.idle_s:
            names = ",".join(sorted(str(r) for r in work))
            alerts.append(Alert(AlertKind.IDLE_WITH_WORK, v.host, v.pane_id, names,
                                f"{_where(v)} idle for {_fmt(now - hist.quiet_since)} with {names}", detail | {"idle_s": int(now - hist.quiet_since)}))
        sec = sorted(str(r) for r in _SECURITY_REASONS & set(v.reasons))
        if sec and (p is None or not (set(sec) & p.reasons)):
            alerts.append(Alert(AlertKind.SECURITY_SIGNAL, v.host, v.pane_id, ",".join(sec), f"{_where(v)} security signal ({','.join(sec)})", detail))
    for r in results:
        if host_failures.get(r.host.label, 0) >= cfg.unreachable_runs:
            n = host_failures[r.host.label]
            alerts.append(Alert(AlertKind.HOST_UNREACHABLE, r.host.label, r.host.label, "down",
                                f"{r.host.label} unreachable for {n} runs in a row ({(r.error or r.status.value)[:80]})", {"failures": n}))
    count = sum(len(r.panes) for r in results if r.status is fsw.HostStatus.OK)
    if count > cfg.max_panes:
        alerts.append(Alert(AlertKind.PANE_COUNT_OVER, FLEET, "fleet", "over", f"{count} agent panes, limit {cfg.max_panes}",
                            {"count": count, "limit": cfg.max_panes}))
    return alerts


# ---- one check ---------------------------------------------------------------------------------------------------
@dataclass
class WatchResult:
    mode: str
    alerts: list[Alert]
    suppressed: list[Alert]
    hosts: list[dict]
    pane_count: int
    notifier: Notifier | None = None

    def to_dict(self, generated_at: str) -> dict:
        return {"mode": self.mode, "generated_at": generated_at, "alerts": [a.to_dict() for a in self.alerts],
                "suppressed": len(self.suppressed), "pane_count": self.pane_count, "hosts": self.hosts,
                "notifier": str(self.notifier) if self.notifier else None}

    def render(self) -> str:
        lines = [a.render() for a in self.alerts]
        lines.append(f"watch ({self.mode}): {len(self.alerts)} alert(s), {len(self.suppressed)} already sent, "
                     f"{self.pane_count} agent pane(s) on {len(self.hosts)} host(s)"
                     + (f", notified via {self.notifier.value}" if self.notifier else ""))
        lines += [f"{h['host']}: {h['status'].upper()} - {h['error']}" for h in self.hosts if h["status"] != "ok"]
        return "\n".join(lines)


def check(results: list[fsw.HostResult], tails: dict[tuple[str, str], str], store: store_mod.Store, cfg: WatchConfig, now: float,
          *, full: bool) -> WatchResult:
    """Evaluate one observation against the store, dedupe, then record it. Real sqlite; the I/O is done by the caller."""
    doc = fsw.build_document(results, generated_at=store_mod.iso(now))
    findings = scan_mod.scan_document(doc, tails)
    tails = {k: scan_mod.redact_text(v) for k, v in tails.items()}
    verdicts = scan_mod.annotate(triage_mod.triage(doc, tails, store.histories(), cfg.triage, now), findings)
    prev = {(v.host, v.pane_id): previous_observation(store.db, v.host, v.pane_id) for v in verdicts}
    failures = update_host_failures(store.db, results, now)
    ok = {r.host.label for r in results if r.status is fsw.HostStatus.OK and not r.probe_error}
    alerts = detect([v for v in verdicts if v.host in ok], results, prev, store.histories(), failures, cfg, now)
    fresh, quiet = dedupe(store.db, alerts, {r.host.label for r in results if r.status is fsw.HostStatus.OK}, now, cfg.cooldown_s)
    conflicts = conflicts_mod.find_conflicts(doc) if full else []
    store.record(now, [v for v in verdicts if v.host in ok], doc, ok)
    if full:
        store.record_findings(now, [f for f in findings if f.host in ok], ok)
        store.record_conflicts(now, [c for c in conflicts if c.hosts <= ok], ok)
    mode = "full" if full else "light"
    with store.db:
        store.db.execute("INSERT INTO watch_runs (ts, mode, alerts, suppressed) VALUES (?,?,?,?)", (now, mode, len(fresh), len(quiet)))
    hosts = [{"host": r.host.label, "status": str(r.status), "error": r.error or r.probe_error, "pane_count": len(r.panes)} for r in results]
    return WatchResult(mode, fresh, quiet, hosts, sum(len(r.panes) for r in results))


# ---- notification (an existing local notifier only; never an error) ---------------------------------------------
def notifier_commands(title: str, body: str, platform: str = sys.platform) -> list[tuple[Notifier, list[str]]]:
    """The notifiers that exist on this machine, in preference order, with the command that would deliver ``title``/``body``."""
    out: list[tuple[Notifier, list[str]]] = []
    herdr = fsw.herdr_bin()
    if shutil.which(herdr) or (os.path.isfile(herdr) and os.access(herdr, os.X_OK)):
        out.append((Notifier.HERDR, [herdr, "notification", "show", title, "--body", body]))
    if platform == "darwin" and (osa := shutil.which("osascript")):
        script = ["-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run"]
        out.append((Notifier.OSASCRIPT, [osa, *script, body, title]))      # text goes in as argv: it is never parsed as AppleScript
    return out


def summary_for_notification(alerts: list[Alert], limit: int = 3) -> tuple[str, str]:
    title = f"herdr sweep: {len(alerts)} alert(s)"
    body = "; ".join(a.message for a in alerts[:limit]) + (f"; +{len(alerts) - limit} more" if len(alerts) > limit else "")
    return title, scan_mod.redact_line(body)[:300]


def notify(alerts: list[Alert], platform: str = sys.platform) -> Notifier:
    """Deliver a short summary through the first local notifier that works; ``Notifier.NONE`` when none does. Never raises."""
    if not alerts:
        return Notifier.NONE
    title, body = summary_for_notification(alerts)
    for which, cmd in notifier_commands(title, body, platform):
        try:
            done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=NOTIFY_TIMEOUT_S, check=False, start_new_session=True)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return which
    return Notifier.NONE


# ---- entry point -------------------------------------------------------------------------------------------------
def run(hosts_only: list[str] | None, cfg: WatchConfig, *, full: bool, store_path: Path | None, as_json: bool, do_notify: bool,
        now: float | None = None) -> int:
    now = time.time() if now is None else now
    try:
        hosts = fsw.build_hosts(fsw.list_machines(), hosts_only)
    except fsw.SweepError as exc:
        print(f"sweep watch: {exc}", file=sys.stderr)
        return 2
    try:
        store = store_mod.Store(store_path or store_mod.default_path())
    except (OSError, sqlite3.Error, store_mod.StoreError) as exc:
        print(f"sweep watch: work-item store unavailable ({exc.__class__.__name__}: {exc})", file=sys.stderr)
        return 2
    results, tails = fsw.sweep(hosts, fsw.Options(fetch=full, tails=40))
    try:
        result = check(results, tails, store, cfg, now, full=full)
    except sqlite3.Error as exc:
        print(f"sweep watch: could not record the check ({exc.__class__.__name__}: {exc})", file=sys.stderr)
        return 2
    finally:
        store.close()
    if do_notify and result.alerts:
        result.notifier = notify(result.alerts)
    print(json.dumps(result.to_dict(store_mod.iso(now)), indent=2, sort_keys=True) if as_json else result.render())
    return 0


__all__ = ["AlertKind", "Notifier", "WatchConfig", "Alert", "WatchResult", "check", "detect", "dedupe", "notify", "run"]
