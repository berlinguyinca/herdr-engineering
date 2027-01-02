"""``herdr-eng sweep``: a read-only, fleet-wide census of agent panes and the state of the work each one is in.

Per host (this machine plus every enabled saved herdr machine) it lists the panes (``herdr [--machine X] pane
list``), keeps those that run an agent, probes each distinct git toplevel once (fetch, branch, upstream,
ahead/behind, dirty files, last commit, PR and CI state; see ``fleet_sweep_probe``) and derives closed-enum flags.
Optionally it reads the tail of each pane so an agent can read intent.

Every pane then gets a deterministic verdict (``fleet_triage``) and the sweep is recorded in the work-item store
(``fleet_sweep_store``) so ``--changes`` / ``--since`` can print deltas and ``sweep inbox`` can rank what needs a person.

It never writes to a pane and never changes a repository (the probe's only write is ``git fetch`` of remote refs).
The pure functions (pane normalising, flags, rendering) are tested against a captured real pane-list shape; the
probe is tested against real git repositories; the I/O layer here is deliberately thin.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import fleet_conflicts as conflicts_mod
from . import fleet_scan as scan_mod
from . import fleet_sweep_probe as probe_mod
from . import fleet_sweep_store as store_mod
from . import fleet_triage as triage_mod
from .herdr_pane_client import _pane

SCHEMA_VERSION = 2
LOCAL = "local"
_LABEL = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
_TARGET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._@:-]{0,127}$")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_USAGE_LIMIT = re.compile(
    r"usage limit|weekly limit|hit your (?:\w+ )?limit|\d+-hour limit|limit (?:reached|will reset|resets)|out of (?:extra )?usage",
    re.IGNORECASE)
FIRST_TIMEOUT_S, RETRY_TIMEOUT_S = 8.0, 60.0


class SweepError(Exception):
    """A usage or data error that stops the sweep (exit 2) or one host's pane list (reported per host)."""


class HostTimeout(SweepError):
    """The host did not answer within the given time; worth one retry with a longer timeout."""


class HostStatus(StrEnum):
    OK = "ok"
    UNREACHABLE = "unreachable"
    ERROR = "error"


class PaneStatus(StrEnum):
    WORKING = "working"
    IDLE = "idle"
    BLOCKED = "blocked"
    DONE = "done"
    UNKNOWN = "unknown"


class RepoState(StrEnum):
    REPO = "repo"
    HOME = "home"
    NOT_GIT = "not_git"
    MISSING = "missing"
    UNKNOWN = "unknown"            # the repo probe itself failed: nothing is known about the directory


class Flag(StrEnum):
    PR_MERGED = "pr_merged"
    NEEDS_REBASE = "needs_rebase"
    DIRTY = "dirty"
    NO_UPSTREAM = "no_upstream"
    NO_PR = "no_pr"
    CWD_MISSING = "cwd_missing"
    USAGE_LIMIT_HINT = "usage_limit_hint"


@dataclass(frozen=True)
class Host:
    label: str
    target: str | None          # ssh target; None for this machine


@dataclass(frozen=True)
class Options:
    fetch: bool = True
    rebase_threshold: int = 10
    tails: int = 0
    probe_timeout_s: float = 300.0


@dataclass
class PaneRow:
    host: str
    agent: str
    status: PaneStatus
    cwd: str
    title: str
    label: str
    pane_id: str
    session_id: str | None
    handoff_id: str | None
    focused: bool | None = None          # None: herdr did not say
    repo_state: RepoState = RepoState.NOT_GIT
    repo: str | None = None
    flags: list[Flag] = field(default_factory=list)
    hint: str = ""
    tail_file: str | None = None
    tail_lines: int = 0

    def to_dict(self) -> dict:
        return {"host": self.host, "agent": self.agent, "status": str(self.status), "cwd": self.cwd, "title": self.title,
                "label": self.label, "pane_id": self.pane_id, "session_id": self.session_id, "handoff_id": self.handoff_id, "focused": self.focused,
                "repo_state": str(self.repo_state), "repo": self.repo, "flags": [str(f) for f in self.flags],
                "hint": self.hint, "tail_file": self.tail_file, "tail_lines": self.tail_lines}


@dataclass
class HostResult:
    host: Host
    status: HostStatus
    error: str = ""
    attempts: int = 1
    panes: list[PaneRow] = field(default_factory=list)
    repos: list[dict] = field(default_factory=list)
    probe_error: str = ""


# ---- pane normalising ---------------------------------------------------------------------------------------
def normalise_panes(host: str, raw: str | dict) -> list[PaneRow]:
    """Rows for the panes that run an agent. ``raw`` is the JSON ``herdr pane list`` prints."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise SweepError(f"{host}: pane list is not JSON ({exc.__class__.__name__})") from None
    result = raw.get("result") if isinstance(raw, dict) else None
    if isinstance(raw, dict) and isinstance(raw.get("error"), dict):
        raise SweepError(f"{host}: herdr error: {str(raw['error'].get('message', ''))[:200]}")
    panes = result.get("panes") if isinstance(result, dict) else None
    if not isinstance(panes, list):
        raise SweepError(f"{host}: pane list has no result.panes")
    rows = []
    for p in panes:
        agent = p.get("agent") if isinstance(p, dict) else None
        if not agent or agent == "shell" or not isinstance(p.get("pane_id"), str):
            continue
        try:
            status = PaneStatus(p.get("agent_status"))
        except ValueError:
            status = PaneStatus.UNKNOWN
        session = p.get("agent_session") if isinstance(p.get("agent_session"), dict) else {}
        tokens = p.get("tokens") if isinstance(p.get("tokens"), dict) else {}
        rows.append(PaneRow(
            host=host, agent=str(agent), status=status, cwd=str(p.get("foreground_cwd") or p.get("cwd") or ""),
            title=str(p.get("title") or p.get("terminal_title_stripped") or ""), label=str(p.get("label") or ""),
            pane_id=p["pane_id"], session_id=session.get("value"), handoff_id=tokens.get("handoff_id"),
            focused=p["focused"] if isinstance(p.get("focused"), bool) else None))
    return rows


def build_hosts(machines: list[dict], only: list[str] | None = None) -> list[Host]:
    hosts = [Host(LOCAL, None)]
    for m in machines:
        label, target = str(m.get("label") or ""), str(m.get("target") or m.get("label") or "")
        if m.get("enabled") is False or not _LABEL.fullmatch(label) or not _TARGET.fullmatch(target) or label == LOCAL:
            continue
        hosts.append(Host(label, target))
    if only:
        unknown = sorted(set(only) - {h.label for h in hosts})
        if unknown:
            raise SweepError(f"unknown host: {', '.join(unknown)} (known: {', '.join(h.label for h in hosts)})")
        hosts = [h for h in hosts if h.label in only]
    return hosts


def with_retry[T](attempt: Callable[[float], T], timeouts: tuple[float, ...] = (FIRST_TIMEOUT_S, RETRY_TIMEOUT_S)) -> tuple[T, int]:
    """Call ``attempt(timeout)`` with each timeout in turn while it raises HostTimeout; returns (value, attempts used)."""
    last: HostTimeout | None = None
    for n, timeout in enumerate(timeouts, 1):
        try:
            return attempt(timeout), n
        except HostTimeout as exc:
            last = exc
    raise last or HostTimeout("no attempt made")


# ---- flags --------------------------------------------------------------------------------------------------
def detect_usage_limit(tail: str | None) -> bool:
    return bool(tail and _USAGE_LIMIT.search(tail))


def squash_artifact(repo: dict, threshold: int) -> bool:
    """A merged PR with a large behind count: the squash commit rewrote history, so it is not real drift."""
    pr = repo.get("pr") or {}
    return pr.get("state") == "MERGED" and (repo.get("behind_default") or 0) > threshold


def compute_flags(state: RepoState, repo: dict | None, tail: str | None, *, rebase_threshold: int) -> list[Flag]:
    flags: set[Flag] = set()
    if state is RepoState.MISSING:
        flags.add(Flag.CWD_MISSING)
    if repo:
        branch, default, pr = repo.get("branch"), repo.get("default_branch"), repo.get("pr")
        merged = bool(pr and pr.get("state") == "MERGED")
        on_feature = bool(branch) and branch != default
        if repo.get("dirty"):
            flags.add(Flag.DIRTY)
        if merged:
            flags.add(Flag.PR_MERGED)
        if on_feature and not merged and (repo.get("behind_default") or 0) > rebase_threshold:
            flags.add(Flag.NEEDS_REBASE)
        if branch and not repo.get("upstream"):
            flags.add(Flag.NO_UPSTREAM)
        if on_feature and repo.get("gh_state") == "ok" and pr is None:
            flags.add(Flag.NO_PR)
    if detect_usage_limit(tail):
        flags.add(Flag.USAGE_LIMIT_HINT)
    return [f for f in Flag if f in flags]


# ---- probe runner -------------------------------------------------------------------------------------------
def probe_stdin(dirs: list[str], **params: object) -> str:
    """The probe source plus its parameters, as the stdin of ``python3 -``."""
    body = Path(probe_mod.__file__).read_text()
    payload = json.dumps({"dirs": dirs, **params})
    return f"{body}\nPARAMS_JSON = {payload!r}\nmain(PARAMS_JSON)\n"


def probe_command(target: str | None, connect_timeout: int = 20) -> list[str]:
    if target is None:
        return [sys.executable, "-"]
    if not _TARGET.fullmatch(target):
        raise ValueError(f"invalid ssh target: {target!r}")
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}", target, "python3", "-"]


def run_probe(target: str | None, dirs: list[str], *, timeout: float = 300.0, **params: object) -> dict:
    """Run the probe on ``target`` (None = here). One retry with a longer ssh connect timeout when ssh itself failed."""
    last = ""
    for connect in (20, 60):
        try:
            done = subprocess.run(probe_command(target, connect), input=probe_stdin(dirs, **params), text=True, capture_output=True,
                                  timeout=timeout, check=False, start_new_session=True)
        except subprocess.TimeoutExpired:
            raise SweepError(f"probe timed out after {timeout:g}s") from None
        except OSError as exc:
            raise SweepError(f"cannot run probe: {exc.__class__.__name__}") from None
        if done.returncode == 0:
            try:
                return json.loads(done.stdout)
            except ValueError:
                raise SweepError("probe output is not JSON") from None
        last = (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1][:200]
        if target is None or done.returncode != 255:
            break
    raise SweepError(f"probe failed: {last}")


# ---- one host -----------------------------------------------------------------------------------------------
def _hint(state: RepoState, cwd: str) -> str:
    if state is RepoState.MISSING:
        return f"{cwd} is gone: look in the parent repo with `git worktree list`, or `gh pr list --state all` for its branch"
    if state is RepoState.UNKNOWN:
        return "the repo probe failed on this host: repository state is unknown, not 'not a repository'"
    if state is RepoState.HOME:
        return "pane sits in the home directory: no repository to inspect"
    if state is RepoState.NOT_GIT:
        return "not a git repository"
    return ""


def sweep_host(host: Host, raw_panes: str | None, *, error: str = "", tails: dict[str, str] | None = None,
               options: Options = Options(), attempts: int = 1) -> HostResult:
    """Collect one host. ``raw_panes`` is the pane-list JSON, or None with ``error`` set when the host did not answer."""
    if raw_panes is None:
        return HostResult(host, HostStatus.UNREACHABLE, error=error, attempts=attempts)
    try:
        panes = normalise_panes(host.label, raw_panes)
    except SweepError as exc:
        return HostResult(host, HostStatus.ERROR, error=str(exc), attempts=attempts)
    result = HostResult(host, HostStatus.OK, panes=panes, attempts=attempts)
    dirs = sorted({p.cwd for p in panes if p.cwd})
    facts: dict = {"dirs": [], "repos": {}}
    if dirs:
        try:
            facts = run_probe(host.target, dirs, timeout=options.probe_timeout_s, fetch=options.fetch)
        except SweepError as exc:
            result.probe_error = str(exc)
    kinds = {d["dir"]: d for d in facts["dirs"]}
    for p in panes:
        d = kinds.get(p.cwd)
        if d:
            p.repo_state = RepoState(d["kind"])
        else:
            p.repo_state = RepoState.UNKNOWN if (result.probe_error and p.cwd) else RepoState.NOT_GIT
        p.repo = d["toplevel"] if d else None
        rp = facts["repos"].get(p.repo) if p.repo else None
        p.flags = compute_flags(p.repo_state, rp, (tails or {}).get(p.pane_id), rebase_threshold=options.rebase_threshold)
        p.hint = _hint(p.repo_state, p.cwd) if (d or p.repo_state is RepoState.UNKNOWN) else ""
    for top, rp in sorted(facts["repos"].items()):
        rp = dict(rp, host=host.label, squash_merge_artifact=squash_artifact(rp, options.rebase_threshold))
        result.repos.append(rp)
    return result


# ---- thin I/O -----------------------------------------------------------------------------------------------
def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"


def _herdr(host: Host, args: list[str], timeout: float) -> str:
    cmd = [herdr_bin(), *([] if host.target is None else ["--machine", host.label]), *args]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, start_new_session=True, check=False)
    except subprocess.TimeoutExpired:
        raise HostTimeout(f"{host.label} did not answer in {timeout:g}s") from None
    except OSError as exc:
        raise SweepError(f"herdr not runnable ({exc.__class__.__name__})") from None
    if done.returncode != 0:
        msg = (done.stderr or done.stdout).decode("utf-8", "replace").strip().splitlines()
        raise SweepError(msg[-1][:200] if msg else f"exit {done.returncode}")
    return done.stdout.decode("utf-8", "replace")


def list_machines() -> list[dict]:
    try:
        return json.loads(_herdr(Host(LOCAL, None), ["machine", "list", "--json"], 15.0))
    except (SweepError, ValueError):
        return []


def read_tail(host: Host, pane_id: str, lines: int) -> str | None:
    """The last ``lines`` lines of a pane (read-only), ANSI stripped; ``None`` when it cannot be read."""
    try:
        text = _herdr(host, ["pane", "read", _pane(pane_id), "--lines", str(lines)], RETRY_TIMEOUT_S)
    except (SweepError, ValueError):
        return None
    return _ANSI.sub("", text).replace("\r", "")


def collect_host(host: Host, options: Options) -> tuple[HostResult, dict[str, str]]:
    try:
        raw, attempts = with_retry(lambda t: _herdr(host, ["pane", "list"], t))
    except SweepError as exc:
        status_error = str(exc)
        timed_out = isinstance(exc, HostTimeout)
        res = sweep_host(host, None, error=status_error, options=options, attempts=2 if timed_out else 1)
        if not timed_out:
            res.status = HostStatus.ERROR
        return res, {}
    tails: dict[str, str] = {}
    if options.tails > 0:
        try:
            rows = normalise_panes(host.label, raw)
        except SweepError:
            rows = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            for row, text in zip(rows, pool.map(lambda r: read_tail(host, r.pane_id, options.tails), rows)):
                if text is not None:
                    tails[row.pane_id] = text
    return sweep_host(host, raw, tails=tails, options=options, attempts=attempts), tails


def sweep(hosts: list[Host], options: Options) -> tuple[list[HostResult], dict[tuple[str, str], str]]:
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        done = list(pool.map(lambda h: collect_host(h, options), hosts))
    tails = {(r.host.label, pid): text for r, t in done for pid, text in t.items()}
    return [r for r, _ in done], tails


# ---- output -------------------------------------------------------------------------------------------------
def build_document(results: list[HostResult], *, generated_at: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": generated_at,
        "hosts": [{"host": r.host.label, "target": r.host.target, "status": str(r.status), "error": r.error,
                   "attempts": r.attempts, "pane_count": len(r.panes), "probe_error": r.probe_error} for r in results],
        "panes": [p.to_dict() for r in results for p in r.panes],
        "repos": [rp for r in results for rp in r.repos],
    }


def default_out_dir(cwd: Path, now: str | None = None) -> Path:
    return cwd / ".herdr-sweep" / (now or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))


_SLUG_BAD = re.compile(r"[^A-Za-z0-9_.:-]")


def slug(value: str) -> str:
    """A filename-safe form of a remote-supplied id: only ``[A-Za-z0-9_.:-]``, never empty, never ``.``/``..``."""
    cleaned = _SLUG_BAD.sub("_", value).lstrip(".") or "_"
    if cleaned == value and len(cleaned) <= 96:
        return cleaned
    # truncated or rewritten: two different ids must not share a file, so a short stable hash of the original is appended
    return f"{cleaned[:87]}-{hashlib.sha256(value.encode()).hexdigest()[:8]}"


def _fold_safe(name: str, original: str) -> str:
    """Names that differ only in case must not share a file on a case-insensitive filesystem (macOS): hash any with capitals."""
    if name == name.lower():
        return name
    return f"{name[:87]}-{hashlib.sha256(original.encode()).hexdigest()[:8]}"


def tail_path(out: Path, host: str, pane_id: str) -> Path:
    """``<out>/tails/<host>/<pane>.txt`` built from sanitised parts and proven to stay inside ``out``."""
    base = (out / "tails").resolve()
    path = (base / _fold_safe(slug(host), host) / (_fold_safe(slug(pane_id), pane_id) + ".txt")).resolve()
    if not path.is_relative_to(base):
        raise SweepError(f"refusing tail path outside the run directory: {pane_id!r}")
    return path


def write_outputs(doc: dict, results: list[HostResult], out: Path, *, tails: dict[tuple[str, str], str]) -> Path:
    """Write tails to ``tails/<host>/<pane>.txt`` and the document to ``sweep.json``; tail text never enters the JSON."""
    out.mkdir(parents=True, exist_ok=True)
    (out.parent / ".gitignore").write_text("*\n")                      # the run directory ignores itself in any project
    by_key = {(p["host"], p["pane_id"]): p for p in doc["panes"]}
    for (host, pane_id), text in tails.items():
        if (host, pane_id) not in by_key:
            continue
        path = tail_path(out, host, pane_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        by_key[(host, pane_id)].update(tail_file=str(path.resolve()), tail_lines=len(text.splitlines()))
    (out / "sweep.json").write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    return out


def render_table(doc: dict) -> str:
    repos = {(r["host"], r["toplevel"]): r for r in doc["repos"]}
    verdicts = {(v["host"], v["pane_id"]): v for v in doc.get("verdicts", [])}
    rows = [("HOST", "AGENT", "STATUS", "VERDICT", "REPO / BRANCH", "PR", "FLAGS", "TITLE")]
    for p in doc["panes"]:
        v = verdicts.get((p["host"], p["pane_id"]))
        verdict = (v["verdict"] + ("?" if v["low_confidence"] else "")) if v else "-"
        rp = repos.get((p["host"], p["repo"])) if p["repo"] else None
        if rp:
            pr = rp.get("pr")
            where = f"{Path(rp['toplevel']).name}@{rp.get('branch') or 'detached'}"
            prs = f"#{pr['number']} {pr['state'].lower()}" if pr else "-"
        else:
            where, prs = f"({p['repo_state']}) {p['cwd']}", "-"
        rows.append((p["host"], p["agent"], p["status"], verdict, where, prs, ",".join(p["flags"]) or "-", (p["label"] or p["title"])[:50]))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    for h in doc["hosts"]:
        if h["status"] != "ok":
            lines.append(f"{h['host']}: {h['status'].upper()} - {h['error']}")
        elif h["probe_error"]:
            lines.append(f"{h['host']}: repo probe failed - {h['probe_error']}")
    return "\n".join(lines)


@dataclass(frozen=True)
class Mode:
    """What to do with the sweep besides collecting it: store, deltas, explanation."""
    use_store: bool = True
    store_path: Path | None = None       # None: the XDG state default
    changes: bool = False                # print only what changed since the previous sweep
    since: str | None = None             # print changes since a duration or ISO time (implies changes)
    explain: str | None = None           # print why one pane got its verdict
    config: triage_mod.TriageConfig = triage_mod.TriageConfig()
    unpushed_days: float = scan_mod.DEFAULT_UNPUSHED_DAYS   # unpushed commits older than this are a scan finding


def _open_store(mode: Mode) -> store_mod.Store | None:
    if not mode.use_store:
        return None
    try:
        return store_mod.Store(mode.store_path or store_mod.default_path())
    except (OSError, sqlite3.Error, store_mod.StoreError) as exc:
        print(f"sweep: work-item store unavailable ({exc.__class__.__name__}: {exc}); verdicts have no history", file=sys.stderr)
        return None


def _match_panes(verdicts: list[triage_mod.Verdict], ref: str) -> list[triage_mod.Verdict]:
    """Panes named by ``PANE`` or ``HOST/PANE``."""
    host, _, pane = ref.partition("/") if "/" in ref else ("", "", ref)
    return [v for v in verdicts if v.pane_id == pane and (not host or v.host == host)]


def run(hosts_only: list[str] | None, options: Options, out: Path | None, cwd: Path, as_json: bool, mode: Mode = Mode(),
        now: float | None = None) -> int:
    now = time.time() if now is None else now
    try:
        if (mode.since or mode.changes) and not mode.use_store:
            raise SweepError("--changes and --since need the work-item store (drop --no-store)")
        since = store_mod.parse_since(mode.since, now) if mode.since else None
        hosts = build_hosts(list_machines(), hosts_only)
    except (SweepError, store_mod.StoreError) as exc:
        print(f"sweep: {exc}", file=sys.stderr)
        return 2
    results, tails = sweep(hosts, options)
    return report(results, tails, out, cwd, as_json, mode, now, since)


def failures_of(results: list[HostResult]) -> list[str]:
    """One line per host that did not answer or whose repo probe failed."""
    return [f"{r.host.label}: {r.error or r.probe_error or r.status.value}" for r in results
            if r.status is not HostStatus.OK or r.probe_error]


def refresh(store_path: Path | None, now: float | None = None, hosts_only: list[str] | None = None) -> list[str]:
    """A quiet sweep that updates the store. Returns what failed (empty list: the store is fresh), never raises on a host."""
    now = time.time() if now is None else now
    out = (store_path.parent if store_path else store_mod.default_path().parent) / "refresh"    # never the caller's cwd
    try:
        hosts = build_hosts(list_machines(), hosts_only)
    except SweepError as exc:
        return [str(exc)]
    results, tails = sweep(hosts, Options(tails=40))
    failures = failures_of(results)
    with contextlib.redirect_stdout(io.StringIO()):
        code = report(results, tails, out, Path.cwd(), False, Mode(store_path=store_path), now)
    if code:
        failures.append(f"the sweep report exited {code}")
    return failures


def report(results: list[HostResult], tails: dict[tuple[str, str], str], out: Path | None, cwd: Path, as_json: bool, mode: Mode,
           now: float, since: float | None = None) -> int:
    """Everything after collection: triage, outputs, store, deltas, printing. Real git/sqlite, no herdr needed."""
    doc = build_document(results, generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))
    store = _open_store(mode)
    # scan the raw tails, then redact: nothing after this point (triage, tail files, store, JSON) can hold a secret
    findings = scan_mod.scan_document(doc, tails, unpushed_days=mode.unpushed_days)
    tails = {k: scan_mod.redact_text(v) for k, v in tails.items()}
    for p in doc["panes"]:
        p["title"], p["label"] = scan_mod.redact_line(p["title"]), scan_mod.redact_line(p["label"])
    verdicts = scan_mod.annotate(triage_mod.triage(doc, tails, store.histories() if store else {}, mode.config, now), findings)
    conflicts = conflicts_mod.find_conflicts(doc)
    doc["verdicts"] = [v.to_dict() for v in verdicts]
    doc["findings"] = [f.to_dict() for f in findings]
    doc["conflicts"] = [c.to_dict() for c in conflicts]
    out_dir = write_outputs(doc, results, out or default_out_dir(cwd), tails=tails)
    doc["out_dir"] = str(out_dir.resolve())
    changes: list[store_mod.Change] = []
    if store is not None:
        # a host whose repo probe failed would turn every pane of it into a new item: leave it out of the store this time
        ok = {r.host.label for r in results if r.status is HostStatus.OK and not r.probe_error}
        try:
            changes = store.record(now, [v for v in verdicts if v.host in ok], doc, ok)
            store.record_findings(now, [f for f in findings if f.host in ok], ok)
            store.record_conflicts(now, [c for c in conflicts if c.hosts <= ok], ok)
            if since is not None:
                changes = store.changes_since(since)
        except sqlite3.Error as exc:
            print(f"sweep: could not record the sweep ({exc.__class__.__name__}: {exc})", file=sys.stderr)
        finally:
            store.close()
        doc["changes"] = [c.to_dict() for c in changes]
    if mode.explain:
        found = _match_panes(verdicts, mode.explain)
        if not found:
            print(f"sweep: no agent pane {mode.explain!r} in this sweep", file=sys.stderr)
            return 1
        print("\n\n".join(triage_mod.explain(v) for v in found))
        return 0
    if as_json:
        print(json.dumps(doc, indent=2, sort_keys=True))
    elif mode.changes or mode.since:
        print("\n".join(c.render() for c in changes) or "no changes")
    else:
        print(render_table(doc))
        counts = {k: n for k in triage_mod.PaneVerdict if (n := sum(1 for v in verdicts if v.verdict is k))}
        print("\nverdicts: " + (", ".join(f"{n} {k.value}" for k, n in counts.items()) or "no agent panes"))
        print(f"full result: {out_dir.resolve()}/sweep.json")
    return 0
