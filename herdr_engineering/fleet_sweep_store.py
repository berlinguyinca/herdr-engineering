"""Persistent work-item store for ``herdr-eng sweep``: what each work item looked like at each sweep, and what changed.

One sqlite file (stdlib ``sqlite3``) at ``$XDG_STATE_HOME/herdr-engineering/fleet-sweep.sqlite`` (default
``~/.local/state/...``, the directory ``fleet_autoupdate`` keeps its state in). Never inside a repository.

Tables (schema version in ``PRAGMA user_version``, migrations in ``MIGRATIONS``):

- ``items``         one row per work item, keyed by (host, repo toplevel, branch); linked panes, handoff ids, first/last
                    seen, last verdict, last PR and CI state, and the inbox acknowledgement state.
- ``observations``  append-only: one row per pane per sweep (verdict, reasons, status, PR/CI state).
- ``events``        append-only: the deltas a sweep produced (new item, verdict change, PR merged, CI red, pane died, new
                    blocker, resolved). ``--changes`` and ``--since`` read this table.
- ``pane_state``    per live pane: when its status and last output line last changed, for stuck/idle-age detection.
- ``sweeps``        one row per sweep that reached at least one host: how old the stored data is.
- ``scan_findings`` the secrets/hygiene scan's deduplicated findings (redacted previews only, never a secret value);
                    ``scan_ignores`` the fingerprints a person silenced.
- ``conflicts``     cross-session conflicts the last sweeps found.
- ``close_audit``   append-only (sqlite triggers refuse UPDATE and DELETE): every pane ``close-stale`` closed or refused.
- ``watch_alerts``  ``sweep watch``: the alerts already sent (dedupe key, signature, last time sent, still active or cleared);
                    ``watch_hosts`` consecutive failed contacts per host; ``watch_runs`` one row per watch run.

Everything stored is derived from sweep facts and bounded evidence excerpts; no pane text beyond those is kept.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from .fleet_conflicts import Conflict
from .fleet_scan import Finding
from .fleet_triage import PaneHistory, PaneVerdict, Reason, Verdict

DB_NAME = "fleet-sweep.sqlite"
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}

BLOCKER_VERDICTS = frozenset({PaneVerdict.NEEDS_HELP, PaneVerdict.WAITING_ON_YOU})
ATTENTION_VERDICTS = BLOCKER_VERDICTS | {PaneVerdict.IDLE, PaneVerdict.STALE_CLOSEABLE}
#: Item verdict is that of its most pressing pane.
_PRIORITY = [PaneVerdict.NEEDS_HELP, PaneVerdict.WAITING_ON_YOU, PaneVerdict.ACTIVE, PaneVerdict.IDLE, PaneVerdict.UNKNOWN,
             PaneVerdict.STALE_CLOSEABLE, PaneVerdict.DUPLICATE]
_BLOCKER_REASONS = frozenset({Reason.USAGE_LIMIT, Reason.PERMISSION_PROMPT, Reason.WAITING_FOR_YOU, Reason.LOGIN_PROMPT,
                              Reason.STREAM_ENDED, Reason.GOAL_STALLED, Reason.REPEATED_ERROR, Reason.QUESTION_PENDING,
                              Reason.STUCK_COMMAND, Reason.BLOCKED_STATUS})


class StoreError(Exception):
    """A usage error: unknown or ambiguous item id, bad duration."""


class ChangeKind(StrEnum):
    NEW_ITEM = "new_item"
    VERDICT_CHANGED = "verdict_changed"
    PR_MERGED = "pr_merged"
    CI_RED = "ci_red"
    PANE_DIED = "pane_died"
    NEW_BLOCKER = "new_blocker"
    RESOLVED = "resolved"


class AckState(StrEnum):
    NONE = "none"
    ACKED = "acked"          # hidden while the verdict and reasons stay as they were
    SNOOZED = "snoozed"      # hidden until the snooze ends
    DONE = "done"            # hidden until a reason appears that was not there when it was marked done


@dataclass(frozen=True)
class Change:
    ts: float
    item_id: str
    kind: ChangeKind
    host: str
    repo: str
    branch: str
    detail: dict

    def to_dict(self) -> dict:
        return {"ts": iso(self.ts), "item_id": self.item_id, "kind": str(self.kind), "host": self.host, "repo": self.repo,
                "branch": self.branch, "detail": self.detail}

    def render(self) -> str:
        d = self.detail
        what = {
            ChangeKind.NEW_ITEM: lambda: f"new work item, {d.get('verdict')}",
            ChangeKind.VERDICT_CHANGED: lambda: f"verdict {d.get('from')} -> {d.get('to')}",
            ChangeKind.PR_MERGED: lambda: f"PR #{d.get('pr')} merged",
            ChangeKind.CI_RED: lambda: f"CI turned red on PR #{d.get('pr')}",
            ChangeKind.PANE_DIED: lambda: f"pane {d.get('pane_id')} is gone",
            ChangeKind.NEW_BLOCKER: lambda: "new blocker: " + ", ".join(d.get("reasons", [])),
            ChangeKind.RESOLVED: lambda: f"resolved ({d.get('why')})",
        }[self.kind]()
        return f"{self.kind.value.upper():<16} {self.host}  {Path(self.repo).name}@{self.branch}  [{self.item_id}]  {what}"


@dataclass(frozen=True)
class Item:
    id: str
    host: str
    repo: str
    repo_family: str
    branch: str
    first_seen: float
    last_seen: float
    pane_ids: tuple[str, ...]
    live_panes: tuple[str, ...]
    handoff_ids: tuple[str, ...]
    verdict: PaneVerdict | None
    confidence: str
    reasons: tuple[Reason, ...]
    evidence: tuple[dict, ...]
    since: float                  # when the current verdict+reasons began
    pr_number: int | None
    pr_state: str | None
    pr_merge_state: str | None
    ci_state: str | None
    ack_state: AckState
    ack_until: float | None
    ack_signature: str | None
    ack_reasons: tuple[str, ...]

    @property
    def signature(self) -> str:
        return signature(self.verdict, self.reasons)


def signature(verdict: PaneVerdict | None, reasons: tuple[Reason, ...] | list[Reason]) -> str:
    return f"{verdict.value if verdict else '-'}|{','.join(sorted(str(r) for r in reasons))}"


# ---- time helpers -------------------------------------------------------------------------------------------
def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_duration(text: str) -> float:
    """``30m``, ``2h``, ``24h``, ``7d``, ``1w`` as seconds."""
    m = _DURATION.match(text.strip().lower())
    if not m or float(m.group(1)) <= 0:
        raise StoreError(f"not a duration: {text!r} (use e.g. 30m, 24h, 7d)")
    return float(m.group(1)) * _UNITS[m.group(2)]


def parse_since(text: str, now: float) -> float:
    """A duration back from ``now`` or an ISO-8601 timestamp (a date alone is midnight UTC) as epoch seconds."""
    try:
        return now - parse_duration(text)
    except StoreError:
        pass
    try:
        when = datetime.fromisoformat(text.strip())
    except ValueError:
        raise StoreError(f"not a duration or ISO timestamp: {text!r}") from None
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


# ---- schema and migrations ----------------------------------------------------------------------------------
MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE items (
        id TEXT PRIMARY KEY, host TEXT NOT NULL, repo TEXT NOT NULL, repo_family TEXT NOT NULL, branch TEXT NOT NULL,
        first_seen REAL NOT NULL, last_seen REAL NOT NULL,
        pane_ids TEXT NOT NULL DEFAULT '[]', live_panes TEXT NOT NULL DEFAULT '[]', handoff_ids TEXT NOT NULL DEFAULT '[]',
        verdict TEXT, confidence TEXT NOT NULL DEFAULT 'low', reasons TEXT NOT NULL DEFAULT '[]',
        evidence TEXT NOT NULL DEFAULT '[]', since REAL NOT NULL,
        pr_number INTEGER, pr_state TEXT, pr_merge_state TEXT, ci_state TEXT,
        ack_state TEXT NOT NULL DEFAULT 'none', ack_until REAL, ack_signature TEXT, ack_reasons TEXT NOT NULL DEFAULT '[]',
        UNIQUE (host, repo, branch));
    CREATE TABLE observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, item_id TEXT NOT NULL, host TEXT NOT NULL,
        pane_id TEXT NOT NULL, pane_status TEXT NOT NULL, verdict TEXT NOT NULL, confidence TEXT NOT NULL,
        reasons TEXT NOT NULL, pr_state TEXT, ci_state TEXT);
    CREATE INDEX observations_item ON observations (item_id, ts);
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, item_id TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
    CREATE INDEX events_ts ON events (ts);
    CREATE TABLE pane_state (
        host TEXT NOT NULL, pane_id TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL, status TEXT NOT NULL,
        status_since REAL NOT NULL, last_line TEXT NOT NULL DEFAULT '', unchanged_sweeps INTEGER NOT NULL DEFAULT 0,
        tail_changed_at REAL NOT NULL, PRIMARY KEY (host, pane_id));
    """,
    """
    CREATE TABLE sweeps (ts REAL PRIMARY KEY);
    CREATE TABLE scan_findings (
        fingerprint TEXT PRIMARY KEY, host TEXT NOT NULL, kind TEXT NOT NULL, severity TEXT NOT NULL, evidence TEXT NOT NULL,
        preview TEXT NOT NULL, action TEXT NOT NULL, pane_id TEXT, repo TEXT, occurrences INTEGER NOT NULL DEFAULT 1,
        first_seen REAL NOT NULL, last_seen REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE scan_ignores (fingerprint TEXT PRIMARY KEY, ts REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
    CREATE TABLE conflicts (
        fingerprint TEXT PRIMARY KEY, kind TEXT NOT NULL, size INTEGER NOT NULL, hosts TEXT NOT NULL, payload TEXT NOT NULL,
        first_seen REAL NOT NULL, last_seen REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE close_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, host TEXT NOT NULL, pane_id TEXT NOT NULL,
        item_id TEXT, outcome TEXT NOT NULL, why TEXT NOT NULL, evidence TEXT NOT NULL);
    CREATE TRIGGER close_audit_no_update BEFORE UPDATE ON close_audit BEGIN SELECT RAISE(ABORT, 'close_audit is append-only'); END;
    CREATE TRIGGER close_audit_no_delete BEFORE DELETE ON close_audit BEGIN SELECT RAISE(ABORT, 'close_audit is append-only'); END;
    """,
    """
    CREATE INDEX observations_pane ON observations (host, pane_id, id);
    CREATE TABLE watch_alerts (
        key TEXT PRIMARY KEY, kind TEXT NOT NULL, host TEXT NOT NULL, subject TEXT NOT NULL, signature TEXT NOT NULL,
        first_seen REAL NOT NULL, last_alerted REAL NOT NULL, last_seen REAL NOT NULL, times INTEGER NOT NULL DEFAULT 1,
        active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE watch_hosts (host TEXT PRIMARY KEY, failures INTEGER NOT NULL, status TEXT NOT NULL, ts REAL NOT NULL);
    CREATE TABLE watch_runs (ts REAL NOT NULL, mode TEXT NOT NULL, alerts INTEGER NOT NULL, suppressed INTEGER NOT NULL);
    """,
)
SCHEMA_VERSION = len(MIGRATIONS)


def default_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "herdr-engineering" / DB_NAME


def _statements(script: str) -> list[str]:
    """Split a migration script into complete statements (a trigger body contains semicolons)."""
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def _j(value: object) -> str:
    return json.dumps(value, sort_keys=True)


def _merge_list(old: str, new: list[str]) -> list[str]:
    return sorted(set(json.loads(old)) | set(new))


def _item_from_row(r: sqlite3.Row) -> Item:
    return Item(
        id=r["id"], host=r["host"], repo=r["repo"], repo_family=r["repo_family"], branch=r["branch"], first_seen=r["first_seen"],
        last_seen=r["last_seen"], pane_ids=tuple(json.loads(r["pane_ids"])), live_panes=tuple(json.loads(r["live_panes"])),
        handoff_ids=tuple(json.loads(r["handoff_ids"])), verdict=PaneVerdict(r["verdict"]) if r["verdict"] else None,
        confidence=r["confidence"], reasons=tuple(Reason(x) for x in json.loads(r["reasons"])),
        evidence=tuple(json.loads(r["evidence"])), since=r["since"], pr_number=r["pr_number"], pr_state=r["pr_state"],
        pr_merge_state=r["pr_merge_state"], ci_state=r["ci_state"], ack_state=AckState(r["ack_state"]), ack_until=r["ack_until"],
        ack_signature=r["ack_signature"], ack_reasons=tuple(json.loads(r["ack_reasons"])))


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.migrate()

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- schema
    def schema_version(self) -> int:
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    def migrate(self) -> None:
        """Bring the database to ``SCHEMA_VERSION``, one transaction per step; a newer database is refused."""
        have = self.schema_version()
        if have > SCHEMA_VERSION:
            raise StoreError(f"{self.path} has schema {have}, this herdr-eng knows {SCHEMA_VERSION}: upgrade herdr-eng")
        for target in range(have + 1, SCHEMA_VERSION + 1):
            with self.db:
                for stmt in _statements(MIGRATIONS[target - 1]):
                    self.db.execute(stmt)
                self.db.execute(f"PRAGMA user_version = {target}")

    # -- reads for triage
    def histories(self) -> dict[tuple[str, str], PaneHistory]:
        rows = self.db.execute("SELECT * FROM pane_state").fetchall()
        return {(r["host"], r["pane_id"]): PaneHistory(first_seen=r["first_seen"], quiet_since=max(r["status_since"], r["tail_changed_at"]),
                                                        prev_last_line=r["last_line"], unchanged_sweeps=r["unchanged_sweeps"])
                for r in rows}

    # -- recording a sweep
    def record(self, ts: float, verdicts: list[Verdict], doc: dict, hosts_ok: set[str]) -> list[Change]:
        """Store one sweep and return the changes against the previous one. Idempotent: the same sweep twice changes nothing."""
        repos = {(r["host"], r["toplevel"]): r for r in doc["repos"]}
        panes = {(p["host"], p["pane_id"]): p for p in doc["panes"]}
        by_item: dict[str, list[Verdict]] = defaultdict(list)
        for v in verdicts:
            by_item[v.item_id].append(v)
        changes: list[Change] = []
        with self.db:
            if hosts_ok:
                self.db.execute("INSERT OR IGNORE INTO sweeps (ts) VALUES (?)", (ts,))
            for item_id, group in by_item.items():
                changes += self._record_item(ts, item_id, group, repos, panes)
            changes += self._record_absent(ts, set(by_item), hosts_ok, {(v.host, v.pane_id) for v in verdicts})
            self._record_panes(ts, verdicts, panes, hosts_ok)
            for c in changes:
                self.db.execute("INSERT INTO events (ts, item_id, kind, detail) VALUES (?,?,?,?)", (ts, c.item_id, str(c.kind), _j(c.detail)))
        return changes

    def _record_item(self, ts: float, item_id: str, group: list[Verdict], repos: dict, panes: dict) -> list[Change]:
        rep = min(group, key=lambda v: (_PRIORITY.index(v.verdict), -list(type(v.confidence)).index(v.confidence)))
        key = rep.key
        repo = repos.get((key.host, key.repo)) or {}
        pr = repo.get("pr") or {}
        pr_state, ci_state = (pr.get("state") or None), (pr.get("checks") or None)
        live = sorted(v.pane_id for v in group)
        handoffs = sorted({h for v in group if (h := panes[(v.host, v.pane_id)].get("handoff_id"))})
        prev_row = self.db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        prev = _item_from_row(prev_row) if prev_row else None
        sig = signature(rep.verdict, rep.reasons)
        since = prev.since if prev and prev.signature == sig else ts
        evidence = _j([e.to_dict() for e in rep.evidence])
        values = dict(live_panes=_j(live), verdict=rep.verdict.value, confidence=rep.confidence.value,
                      reasons=_j([str(r) for r in rep.reasons]), evidence=evidence, since=since, last_seen=ts,
                      pr_number=pr.get("number"), pr_state=pr_state, pr_merge_state=pr.get("merge_state") or None, ci_state=ci_state)
        if prev is None:
            self.db.execute(
                "INSERT INTO items (id, host, repo, repo_family, branch, first_seen, pane_ids, handoff_ids, "
                + ", ".join(values) + ") VALUES (?,?,?,?,?,?,?,?," + ",".join("?" * len(values)) + ")",
                (item_id, key.host, key.repo, repo.get("common_dir") or key.repo, key.branch, ts, _j(live), _j(handoffs), *values.values()))
        else:
            values["repo_family"] = repo.get("common_dir") or key.repo
            values["pane_ids"] = _j(_merge_list(prev_row["pane_ids"], live))
            values["handoff_ids"] = _j(_merge_list(prev_row["handoff_ids"], handoffs))
            self.db.execute("UPDATE items SET " + ", ".join(f"{k}=?" for k in values) + " WHERE id=?", (*values.values(), item_id))
        for v in group:
            self.db.execute(
                "INSERT INTO observations (ts, item_id, host, pane_id, pane_status, verdict, confidence, reasons, pr_state, ci_state)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ts, item_id, v.host, v.pane_id, panes[(v.host, v.pane_id)]["status"], v.verdict.value, v.confidence.value,
                 _j([str(r) for r in v.reasons]), pr_state, ci_state))
        return self._diff(ts, prev, key.host, key.repo, key.branch, item_id, rep, pr, ci_state, live)

    def _diff(self, ts: float, prev: Item | None, host: str, repo: str, branch: str, item_id: str, rep: Verdict, pr: dict,
              ci_state: str | None, live: list[str]) -> list[Change]:
        def change(kind: ChangeKind, **detail: object) -> Change:
            return Change(ts, item_id, kind, host, repo, branch, detail)

        out: list[Change] = []
        if prev is None:
            out.append(change(ChangeKind.NEW_ITEM, verdict=rep.verdict.value, reasons=[str(r) for r in rep.reasons]))
        elif prev.verdict is not rep.verdict:
            out.append(change(ChangeKind.VERDICT_CHANGED, **{"from": prev.verdict.value if prev.verdict else None, "to": rep.verdict.value}))
        if prev is not None and pr.get("state") == "MERGED" and prev.pr_state != "MERGED":
            out.append(change(ChangeKind.PR_MERGED, pr=pr.get("number")))
        if ci_state == "failure" and prev is not None and prev.ci_state != "failure":
            out.append(change(ChangeKind.CI_RED, pr=pr.get("number")))
        new_blockers = sorted(str(r) for r in set(rep.reasons) & _BLOCKER_REASONS
                              if rep.verdict in BLOCKER_VERDICTS and (prev is None or r not in prev.reasons))
        if new_blockers:
            out.append(change(ChangeKind.NEW_BLOCKER, reasons=new_blockers))
        if prev is not None:
            for pane in sorted(set(prev.live_panes) - set(live)):
                out.append(change(ChangeKind.PANE_DIED, pane_id=pane))
            if prev.verdict in ATTENTION_VERDICTS and rep.verdict not in ATTENTION_VERDICTS:
                out.append(change(ChangeKind.RESOLVED, why=f"now {rep.verdict.value}"))
        return out

    def _record_absent(self, ts: float, seen: set[str], hosts_ok: set[str], live_keys: set[tuple[str, str]]) -> list[Change]:
        """Items with live panes last time that no pane of an answering host belongs to any more."""
        out: list[Change] = []
        for r in self.db.execute("SELECT * FROM items WHERE live_panes != '[]'").fetchall():
            if r["id"] in seen or r["host"] not in hosts_ok:
                continue
            it = _item_from_row(r)
            self.db.execute("UPDATE items SET live_panes='[]', last_seen=? WHERE id=?", (ts, it.id))
            out += [Change(ts, it.id, ChangeKind.PANE_DIED, it.host, it.repo, it.branch, {"pane_id": p}) for p in it.live_panes]
            if it.verdict in ATTENTION_VERDICTS:
                out.append(Change(ts, it.id, ChangeKind.RESOLVED, it.host, it.repo, it.branch, {"why": "no live panes left"}))
        return out

    def _record_panes(self, ts: float, verdicts: list[Verdict], panes: dict, hosts_ok: set[str]) -> None:
        live = {(v.host, v.pane_id) for v in verdicts}
        for host, pane_id in [(r["host"], r["pane_id"]) for r in self.db.execute("SELECT host, pane_id FROM pane_state")]:
            if host in hosts_ok and (host, pane_id) not in live:
                self.db.execute("DELETE FROM pane_state WHERE host=? AND pane_id=?", (host, pane_id))
        for v in verdicts:
            status = panes[(v.host, v.pane_id)]["status"]
            has_tail = Reason.NO_TAIL not in v.reasons
            old = self.db.execute("SELECT * FROM pane_state WHERE host=? AND pane_id=?", (v.host, v.pane_id)).fetchone()
            if old is None:
                self.db.execute("INSERT INTO pane_state VALUES (?,?,?,?,?,?,?,?,?)",
                                (v.host, v.pane_id, ts, ts, status, ts, v.last_line if has_tail else "", 0, ts))
                continue
            status_since = old["status_since"] if old["status"] == status else ts
            line, unchanged, changed_at = old["last_line"], old["unchanged_sweeps"], old["tail_changed_at"]
            if has_tail:
                if v.last_line == line:
                    unchanged += 1
                else:
                    line, unchanged, changed_at = v.last_line, 0, ts
            self.db.execute("UPDATE pane_state SET last_seen=?, status=?, status_since=?, last_line=?, unchanged_sweeps=?, "
                            "tail_changed_at=? WHERE host=? AND pane_id=?", (ts, status, status_since, line, unchanged, changed_at, v.host, v.pane_id))

    # -- reads
    def changes_since(self, since: float) -> list[Change]:
        rows = self.db.execute(
            "SELECT e.ts, e.item_id, e.kind, e.detail, i.host, i.repo, i.branch FROM events e JOIN items i ON i.id = e.item_id "
            "WHERE e.ts >= ? ORDER BY e.id", (since,)).fetchall()
        return [Change(r["ts"], r["item_id"], ChangeKind(r["kind"]), r["host"], r["repo"], r["branch"], json.loads(r["detail"])) for r in rows]

    def items(self) -> list[Item]:
        return [_item_from_row(r) for r in self.db.execute("SELECT * FROM items ORDER BY first_seen, id")]

    def get_item(self, ref: str) -> Item:
        """An item by id or by a unique prefix of at least 4 characters."""
        rows = self.db.execute("SELECT * FROM items WHERE id = ? OR (length(?) >= 4 AND id LIKE ? || '%')", (ref, ref, ref)).fetchall()
        exact = [r for r in rows if r["id"] == ref]
        rows = exact or rows
        if not rows:
            raise StoreError(f"no work item {ref!r}")
        if len(rows) > 1:
            raise StoreError(f"{ref!r} is ambiguous: " + ", ".join(r["id"] for r in rows))
        return _item_from_row(rows[0])

    def observations(self, item_id: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM observations WHERE item_id=? ORDER BY id", (item_id,)).fetchall()

    def last_sweep_ts(self) -> float | None:
        """When the stored data was last refreshed by a sweep that reached a host (None: nothing recorded yet)."""
        row = self.db.execute("SELECT MAX(ts) FROM sweeps").fetchone()
        if row[0] is not None:
            return row[0]
        return self.db.execute("SELECT MAX(last_seen) FROM items").fetchone()[0]

    # -- scan findings (redacted previews only: ``Finding`` has no field that could hold a secret)
    def record_findings(self, ts: float, findings: list[Finding], hosts_ok: set[str]) -> None:
        """Upsert this sweep's findings; findings of an answering host that are not seen any more become inactive."""
        seen = {f.fingerprint for f in findings}
        with self.db:
            for f in findings:
                self.db.execute(
                    "INSERT INTO scan_findings (fingerprint, host, kind, severity, evidence, preview, action, pane_id, repo, occurrences,"
                    " first_seen, last_seen, active) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1) ON CONFLICT(fingerprint) DO UPDATE SET "
                    "evidence=excluded.evidence, preview=excluded.preview, action=excluded.action, pane_id=excluded.pane_id, "
                    "repo=excluded.repo, occurrences=excluded.occurrences, last_seen=excluded.last_seen, active=1",
                    (f.fingerprint, f.host, str(f.kind), str(f.severity), f.evidence, f.preview, f.action, f.pane_id, f.repo,
                     f.occurrences, ts, ts))
            for r in self.db.execute("SELECT fingerprint, host FROM scan_findings WHERE active=1").fetchall():
                if r["fingerprint"] not in seen and r["host"] in hosts_ok:
                    self.db.execute("UPDATE scan_findings SET active=0 WHERE fingerprint=?", (r["fingerprint"],))

    def active_findings(self, *, include_ignored: bool = False) -> list[Finding]:
        rows = self.db.execute("SELECT * FROM scan_findings WHERE active=1 ORDER BY first_seen, fingerprint").fetchall()
        ignored = self.ignored_fingerprints()
        return [Finding.from_dict({k: r[k] for k in r.keys() if k not in ("first_seen", "last_seen", "active")})
                for r in rows if include_ignored or r["fingerprint"] not in ignored]

    def finding_first_seen(self) -> dict[str, float]:
        return {r[0]: r[1] for r in self.db.execute("SELECT fingerprint, first_seen FROM scan_findings WHERE active=1")}

    def ignore(self, fingerprint: str, now: float, note: str = "") -> None:
        if not re.fullmatch(r"[0-9a-f]{12}", fingerprint):
            raise StoreError(f"not a finding fingerprint: {fingerprint!r} (12 hex characters, shown by `sweep scan`)")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO scan_ignores (fingerprint, ts, note) VALUES (?,?,?)", (fingerprint, now, note[:200]))

    def ignored_fingerprints(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT fingerprint FROM scan_ignores")}

    # -- conflicts
    def record_conflicts(self, ts: float, conflicts: list[Conflict], hosts_ok: set[str]) -> None:
        seen = {c.fingerprint for c in conflicts}
        with self.db:
            for c in conflicts:
                self.db.execute(
                    "INSERT INTO conflicts (fingerprint, kind, size, hosts, payload, first_seen, last_seen, active) VALUES (?,?,?,?,?,?,?,1)"
                    " ON CONFLICT(fingerprint) DO UPDATE SET size=excluded.size, hosts=excluded.hosts, payload=excluded.payload, "
                    "last_seen=excluded.last_seen, active=1",
                    (c.fingerprint, str(c.kind), c.size, _j(sorted(c.hosts)), _j(c.to_dict()), ts, ts))
            for r in self.db.execute("SELECT fingerprint, hosts FROM conflicts WHERE active=1").fetchall():
                if r["fingerprint"] not in seen and set(json.loads(r["hosts"])) <= hosts_ok:
                    self.db.execute("UPDATE conflicts SET active=0 WHERE fingerprint=?", (r["fingerprint"],))

    def active_conflicts(self) -> list[tuple[Conflict, float]]:
        """Active conflicts with the time they were first seen."""
        rows = self.db.execute("SELECT payload, first_seen FROM conflicts WHERE active=1 ORDER BY size DESC, fingerprint").fetchall()
        return [(Conflict.from_dict(json.loads(r["payload"])), r["first_seen"]) for r in rows]

    # -- close audit (append-only)
    def audit_close(self, ts: float, actor: str, host: str, pane_id: str, item_id: str | None, outcome: str, why: str,
                    evidence: dict) -> None:
        with self.db:
            self.db.execute("INSERT INTO close_audit (ts, actor, host, pane_id, item_id, outcome, why, evidence) VALUES (?,?,?,?,?,?,?,?)",
                            (ts, actor, host, pane_id, item_id, outcome, why, _j(evidence)))

    def close_audit(self) -> list[dict]:
        return [dict(r) | {"evidence": json.loads(r["evidence"])} for r in self.db.execute("SELECT * FROM close_audit ORDER BY id")]

    # -- inbox state transitions
    def acknowledge(self, ref: str, now: float, *, snooze_s: float | None = None) -> Item:
        """Hide an item: until its verdict or reasons change, or (``snooze_s``) until the snooze ends. Allowed from any state."""
        it = self.get_item(ref)
        state, until = (AckState.SNOOZED, now + snooze_s) if snooze_s else (AckState.ACKED, None)
        with self.db:
            self.db.execute("UPDATE items SET ack_state=?, ack_until=?, ack_signature=?, ack_reasons=? WHERE id=?",
                            (state.value, until, it.signature, _j([str(r) for r in it.reasons]), it.id))
        return self.get_item(it.id)

    def mark_done(self, ref: str, now: float) -> Item:
        """Decided: hidden until a reason shows up that was not present now (a new blocker), whatever the verdict does."""
        it = self.get_item(ref)
        with self.db:
            self.db.execute("UPDATE items SET ack_state=?, ack_until=NULL, ack_signature=?, ack_reasons=? WHERE id=?",
                            (AckState.DONE.value, it.signature, _j([str(r) for r in it.reasons]), it.id))
            self.db.execute("INSERT INTO events (ts, item_id, kind, detail) VALUES (?,?,?,?)",
                            (now, it.id, str(ChangeKind.RESOLVED), _j({"why": "marked done by a person"})))
        return self.get_item(it.id)

    def reopen(self, ref: str) -> Item:
        it = self.get_item(ref)
        with self.db:
            self.db.execute("UPDATE items SET ack_state='none', ack_until=NULL, ack_signature=NULL, ack_reasons='[]' WHERE id=?", (it.id,))
        return self.get_item(it.id)


def is_hidden(it: Item, now: float) -> bool:
    """Whether the acknowledgement state still hides ``it`` from the inbox at ``now``."""
    match it.ack_state:
        case AckState.SNOOZED:
            return it.ack_until is not None and now < it.ack_until
        case AckState.ACKED:
            return it.signature == it.ack_signature
        case AckState.DONE:
            return {str(r) for r in it.reasons} <= set(it.ack_reasons)
    return False
