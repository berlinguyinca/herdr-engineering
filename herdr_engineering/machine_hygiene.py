"""Disk-hygiene jobs for what agents leave on the machine itself (not in a worktree).

``tmp``      old ``pytest-of-<user>/pytest-N`` run directories, orphaned test PostgreSQL servers,
             abandoned stopped test PostgreSQL data dirs (``host-pg-*`` ...), and, only under the opt-in
             ``tmp.basetemp_roots``, idle ``pytest --basetemp`` directories recognised by their layout.
``xcode``    idle Xcode DerivedData (global and the repo-local ``.scratch/dd-*``, ``.dd``, ...). macOS only.
``lowdisk``  only when free space is below a threshold: shut down booted iOS simulators that no
             process references by UDID (swap fills the disk when agents leave many booted), then empty
             the lock-screen poster store of every shut-down simulator. macOS only.
``ai-sync``  old timestamped config snapshots in ``~/.ai-sync-backups`` (ai-sync writes one per pull and
             never prunes). The newest ``keep`` always stay.

Same rules as the worktree reaper: deletion goes through ``cleanup_command`` (``checked_path``: confined
to a root, owned by this uid, no symlink below; ``_not_in_use``: no process has the path as cwd, open file
or argument), every job supports dry run and returns a JSON-able report, and anything unverifiable keeps
the thing. Simulators are only shut down, never erased or deleted; only the contents of a shut-down simulator's
poster store are removed. Decisions are pure functions over
plain data (``is_basetemp``, ``plan_orphan_postgres``, ``plan_lowdisk``); the ``ps`` / ``pg_ctl`` / ``simctl`` shell-outs
are thin.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cleanup_command import (
    Refusal,
    _git,
    _not_in_use,
    _rmtree,
    checked_path,
    in_use_snapshot,
    relative_parts,
)

_MACOS = "darwin"


def _skipped(job: str, reason: str) -> dict[str, Any]:
    return {"job": job, "status": "skipped", "reason": reason}


# --- processes --------------------------------------------------------------------------------

@dataclass(frozen=True)
class ProcInfo:
    pid: int
    ppid: int
    age_seconds: float
    args: str
    uid: int


_ETIME = re.compile(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)")


def parse_etime(text: str) -> float | None:
    """``ps`` elapsed time: ``[[dd-]hh:]mm:ss``."""
    match = _ETIME.fullmatch(text.strip())
    if match is None:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return float(((days * 24 + hours) * 60 + minutes) * 60 + seconds)


def list_processes() -> list[ProcInfo]:
    listing = subprocess.run(["ps", "-ww", "-axo", "pid=,ppid=,uid=,etime=,args="], capture_output=True,
                             text=True, timeout=15, check=False)
    if listing.returncode:
        raise OSError("process listing failed")
    rows: list[ProcInfo] = []
    for line in listing.stdout.splitlines():
        pieces = line.split(None, 4)
        if len(pieces) == 5 and all(p.isdigit() for p in pieces[:3]):
            age = parse_etime(pieces[3])
            if age is not None:
                rows.append(ProcInfo(int(pieces[0]), int(pieces[1]), age, pieces[4], int(pieces[2])))
    return rows


def _referenced(path: str, text: str) -> bool:
    return re.search(re.escape(path) + r"(?=$|[\s/\"'])", text) is not None


def _tree_newer_than(path: Path, cutoff: float) -> bool:
    """True when ``path`` or anything below it was modified after ``cutoff``. Never follows a symlink;
    stops at the first recent entry. An unreadable entry counts as recent (fail closed)."""
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            if current.lstat().st_mtime > cutoff:
                return True
            if stat.S_ISDIR(current.lstat().st_mode):
                with os.scandir(current) as entries:
                    pending += [Path(e.path) for e in entries]
        except OSError:
            return True
    return False


def _remove(path: Path, roots: list[Path], snapshot: Any, *, dry_run: bool,
            remove: Callable[[Path], None] = _rmtree) -> None:
    """The shared removal gate: confined to ``roots``, owned, no symlink, not in use. Raises ``Refusal``."""
    target = checked_path(path, roots)
    _not_in_use(target, snapshot)
    if not dry_run:
        remove(target)


def _snapshot() -> Any:
    try:
        return in_use_snapshot()
    except Refusal as exc:
        return exc  # every removal then refuses with in_use


# --- tmp: orphaned test postgres ------------------------------------------------------------------

_PG_AUX = ("checkpointer", "background writer", "walwriter", "autovacuum", "logical replication",
           "archiver", "stats collector", "startup", "walreceiver", "io worker", "walsummarizer",
           "slotsync", "logger")
_PG_DIR_PATTERNS = ("*-pg-*", "pytest-of-*")


def _data_dir_arg(args: str) -> Path | None:
    tokens = args.split()
    if not tokens or Path(tokens[0]).name != "postgres":
        return None
    for i, token in enumerate(tokens[1:], start=1):
        if token == "-D" and i + 1 < len(tokens):
            return Path(tokens[i + 1])
        if token.startswith("-D") and len(token) > 2:
            return Path(token[2:])
    return None


def _is_client_backend(args: str) -> bool:
    """A child titled ``postgres: <user> <db> ...`` serves a client; the named auxiliary processes
    do not. Anything unrecognised counts as a client (keeps the server)."""
    if not args.startswith("postgres: "):
        return False
    title = re.sub(r"^postgres: (?:\S+: )?", "", args)
    return not title.startswith(_PG_AUX)


def _test_data_dir(path: Path, temp_roots: list[Path]) -> str:
    """'' when ``path`` is a test server's data dir under a temp root, else the reason it is not."""
    for root in temp_roots:
        parts = relative_parts(path, root)
        if parts:
            return "" if any(fnmatch.fnmatch(parts[0], p) for p in _PG_DIR_PATTERNS) else "not_a_test_data_dir"
    return "outside_temp_roots"


def plan_orphan_postgres(procs: list[ProcInfo], temp_roots: list[Path], min_age_seconds: float,
                         uid: int | None = None) -> list[dict[str, Any]]:
    """One row per running postmaster: ``stop`` only for an orphan (parent is init) older than
    ``min_age_seconds``, with no client backend, nobody else naming its data dir, and a test-style
    data dir under a temp root. A postmaster owned by another uid is never ours to stop. Everything
    else is ``kept`` with the reason."""
    uid = os.getuid() if uid is None else uid
    rows: list[dict[str, Any]] = []
    for proc in procs:
        data_dir = _data_dir_arg(proc.args)
        if data_dir is None:
            continue
        family = {proc.pid} | {p.pid for p in procs if p.ppid == proc.pid}
        names = {str(data_dir), os.path.realpath(data_dir)}
        row: dict[str, Any] = {"pid": proc.pid, "data_dir": str(data_dir), "binary": proc.args.split()[0]}
        if proc.uid != uid:
            row.update(action="kept", reason="foreign_owner")
        elif reason := _test_data_dir(data_dir, temp_roots):
            row.update(action="kept", reason=reason)
        elif proc.ppid != 1:
            row.update(action="kept", reason="not_orphaned")
        elif proc.age_seconds < min_age_seconds:
            row.update(action="kept", reason="too_young")
        elif any(p.ppid == proc.pid and _is_client_backend(p.args) for p in procs):
            row.update(action="kept", reason="has_clients")
        elif any(p.pid not in family and any(_referenced(n, p.args) for n in names) for p in procs):
            row.update(action="kept", reason="referenced_by_process")
        else:
            row.update(action="stop", reason="orphaned_test_server")
        rows.append(row)
    return rows


def _unsafe_mode(mode: int) -> bool:
    return bool(mode & (stat.S_IWGRP | stat.S_IWOTH))


def untrusted_executable(path: Path, uid: int | None = None) -> str:
    """'' when ``path`` is an executable we may run: a regular file (after symlinks) owned by this
    uid or root, not group/world-writable, in a directory with the same properties. Else the reason."""
    uid = os.getuid() if uid is None else uid
    try:
        real = path.resolve(strict=True)
        file_st, dir_st = real.stat(), real.parent.stat()
    except OSError:
        return "unreadable"
    if not (stat.S_ISREG(file_st.st_mode) and os.access(real, os.X_OK)):
        return "not_executable"
    for st in (file_st, dir_st):
        if st.st_uid not in (uid, 0):
            return "foreign_owner"
        if _unsafe_mode(st.st_mode):
            return "writable_by_others"
    return ""


def untrusted_data_dir(path: Path, uid: int | None = None) -> str:
    """'' when ``path`` is a real directory of this uid holding PG_VERSION and postmaster.pid that are
    this uid's regular files (no symlink anywhere). Else the reason."""
    uid = os.getuid() if uid is None else uid
    try:
        dir_st = path.lstat()
        if not stat.S_ISDIR(dir_st.st_mode):
            return "not_a_data_dir"
        if dir_st.st_uid != uid:
            return "foreign_owner"
        for name in ("PG_VERSION", "postmaster.pid"):
            st = (path / name).lstat()
            if not stat.S_ISREG(st.st_mode):
                return "not_a_data_dir"
            if st.st_uid != uid:
                return "foreign_owner"
    except OSError:
        return "not_a_data_dir"
    return ""


def _stop_postgres(row: dict[str, Any], temp_roots: list[Path], *, dry_run: bool) -> None:
    """``pg_ctl`` comes from PATH and must pass ``untrusted_executable``: never from process text, which
    any local user can forge."""
    data_dir = Path(row["data_dir"])
    if reason := untrusted_data_dir(data_dir):
        row.update(action="kept", reason=reason)
        return
    pg_ctl = shutil.which("pg_ctl")
    if pg_ctl is None:
        row.update(action="kept", reason="pg_ctl_missing")
        return
    if reason := untrusted_executable(Path(pg_ctl)):
        row.update(action="kept", reason=f"pg_ctl_{reason}")
        return
    if dry_run:
        row["action"] = "would_stop"
        return
    try:
        stopped = subprocess.run([pg_ctl, "-D", str(data_dir), "stop", "-m", "fast", "-t", "60"],
                                 capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        row.update(action="kept", reason=f"stop_failed: {exc}")
        return
    deadline = time.time() + 10
    while time.time() < deadline and _alive(row["pid"]):
        time.sleep(0.2)
    if stopped.returncode != 0 or _alive(row["pid"]):
        row.update(action="kept", reason="stop_failed")
        return
    try:
        _rmtree(checked_path(data_dir, temp_roots))
    except (Refusal, OSError) as exc:
        row.update(action="stopped_dir_kept", reason=str(exc))
        return
    row["action"] = "stopped"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# --- tmp: abandoned, stopped test postgres data dirs ------------------------------------------------

_PG_MARKERS = ("base", "global", "PG_VERSION")
_STALE_PG_PATTERN = "*-pg-*"  # host-pg-*, registry-pg-*: what the test fixtures' TemporaryDirectory uses


def _has_pg_marker(directory: Path) -> bool:
    return any(os.path.lexists(directory / name) for name in _PG_MARKERS)


def _holds_pg_data(top: Path) -> bool:
    """``top`` is a data area itself, or has one directly below it (``<prefix>-xxxx/data``); never via a symlink."""
    if _has_pg_marker(top):
        return True
    try:
        return any(e.is_dir(follow_symlinks=False) and _has_pg_marker(Path(e.path)) for e in os.scandir(top))
    except OSError:
        return False


def _postmaster_keeps(top: Path, procs: list[ProcInfo] | None, uid: int) -> str:
    """'' when no postmaster can still own a data area in ``top``; else why it is kept. Fail closed: an
    unreadable pid file, or a live pid that is a postgres or cannot be identified, keeps the dir."""
    try:
        areas = [top, *(Path(e.path) for e in os.scandir(top) if e.is_dir(follow_symlinks=False))]
        for area in areas:
            pid_file = area / "postmaster.pid"
            if not os.path.lexists(pid_file):
                continue
            st = pid_file.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                return "postmaster_pid_unreadable"
            pid = int(pid_file.read_text().split("\n", 1)[0].strip())
            if pid <= 0:
                return "postmaster_pid_unreadable"
            if not _alive(pid):
                continue
            proc = next((p for p in procs or [] if p.pid == pid), None)
            if proc is None or proc.uid != uid or Path(proc.args.split(None, 1)[0]).name == "postgres":
                return "live_postmaster"  # alive and not provably something else
    except (OSError, ValueError):
        return "postmaster_pid_unreadable"
    return ""


def _sweep_stale_postgres(temp_roots: list[Path], *, min_age_seconds: float, dry_run: bool,
                          now: float) -> list[dict[str, Any]]:
    """Removes ``*-pg-*`` dirs directly under a temp root that hold a PostgreSQL data area (``base/``,
    ``global/`` or ``PG_VERSION``, in the dir or one level below) of an interrupted test cleanup: ours,
    no live postmaster, idle for ``min_age_seconds``, not in use. Anything doubtful stays."""
    uid = os.getuid()
    rows: list[dict[str, Any]] = []
    snapshot: Any = None
    procs: list[ProcInfo] | None = None
    procs_failed = False
    seen: set[Path] = set()
    for root in temp_roots:
        try:
            tops = [Path(e.path) for e in os.scandir(root)
                    if fnmatch.fnmatch(e.name, _STALE_PG_PATTERN) and e.is_dir(follow_symlinks=False)
                    and e.stat(follow_symlinks=False).st_uid == uid]
        except OSError:
            continue
        for top in tops:
            if (real := top.resolve()) in seen or not _holds_pg_data(top):
                continue
            seen.add(real)
            row: dict[str, Any] = {"path": str(top)}
            rows.append(row)
            if _tree_newer_than(top, now - min_age_seconds):
                row.update(action="kept", reason="recent_activity")
                continue
            if procs is None and not procs_failed:
                try:
                    procs = list_processes()
                except (OSError, subprocess.SubprocessError):
                    procs_failed = True
            if procs_failed:
                row.update(action="kept", reason="processes_unknown")
                continue
            if reason := _postmaster_keeps(top, procs, uid):
                row.update(action="kept", reason=reason)
                continue
            snapshot = snapshot if snapshot is not None else _snapshot()
            try:
                _remove(top, temp_roots, snapshot, dry_run=dry_run)
                row["action"] = "would_remove" if dry_run else "removed"
            except Refusal as exc:
                row.update(action="kept", reason=exc.code)
            except OSError as exc:
                row.update(action="kept", reason=f"error: {exc}")
    return rows


# --- tmp: pytest run directories ------------------------------------------------------------------

_PYTEST_RUN = re.compile(r"pytest-\d+")


def _pytest_run_dirs(temp_roots: list[Path]) -> list[list[Path]]:
    """Per ``pytest-of-<user>`` directory (ours, never a symlink): its ``pytest-N`` run dirs, newest first."""
    groups: list[list[Path]] = []
    seen: set[Path] = set()
    for root in temp_roots:
        try:
            users = [Path(e.path) for e in os.scandir(root)
                     if e.name.startswith("pytest-of-") and e.is_dir(follow_symlinks=False)
                     and e.stat(follow_symlinks=False).st_uid == os.getuid()]
        except OSError:
            continue
        for user_dir in users:
            if (real := user_dir.resolve()) in seen:
                continue
            seen.add(real)
            try:
                runs = [Path(e.path) for e in os.scandir(user_dir)
                        if _PYTEST_RUN.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
            except OSError:
                continue
            groups.append(sorted(runs, key=lambda p: p.lstat().st_mtime, reverse=True))
    return groups


def _sweep_pytest_runs(temp_roots: list[Path], *, min_age_seconds: float, keep: int, dry_run: bool,
                       now: float) -> list[dict[str, Any]]:
    """Removes run dirs beyond the ``keep`` newest of each user dir that were idle for ``min_age_seconds``.
    Unlike ``cleanup --scope tmp`` a repo inside is not a reason to refuse: test suites create them
    here, and a run dir is pytest's own scratch, never a checkout."""
    rows: list[dict[str, Any]] = []
    snapshot: Any = None
    for runs in _pytest_run_dirs(temp_roots):
        for path in runs[keep:]:
            row: dict[str, Any] = {"path": str(path)}
            rows.append(row)
            if _tree_newer_than(path, now - min_age_seconds):
                row.update(action="kept", reason="recent_activity")
                continue
            snapshot = snapshot if snapshot is not None else _snapshot()
            try:
                _remove(path, temp_roots, snapshot, dry_run=dry_run)
                row["action"] = "would_remove" if dry_run else "removed"
            except Refusal as exc:
                row.update(action="kept", reason=exc.code)
            except OSError as exc:
                row.update(action="kept", reason=f"error: {exc}")
    return rows


# --- tmp: pytest basetemps under configured roots ---------------------------------------------------

_XDIST_WORKER = re.compile(r"popen-gw[0-9]+")
_NUMBERED = re.compile(r".*[0-9]", re.DOTALL)
_CURRENT = "current"
_BASETEMP_DEPTH = 4  # levels below a configured root that are searched


@dataclass(frozen=True)
class DirEntry:
    name: str
    is_dir: bool  # a real directory, not a symlink to one
    link: str = ""  # the target text of a symlink


def _current_target(directory: str, entry: DirEntry) -> str | None:
    """The sibling ``<name><digits>`` that pytest's ``<name>current`` link points at (always by
    absolute path), or None when ``entry`` is not such a link."""
    prefix = entry.name.removesuffix(_CURRENT)
    parent, target = os.path.split(entry.link)
    if not prefix or prefix == entry.name or parent != directory:
        return None
    return target if re.fullmatch(re.escape(prefix) + "[0-9]+", target) else None


def is_basetemp(directory: str, entries: list[DirEntry]) -> bool:
    """Pure: is the listing of ``directory`` (a resolved path) a pytest basetemp and nothing else?
    xdist: only ``popen-gwN`` dirs. Plain: only numbered dirs and ``<name>current`` links, at least one
    of which points at an existing one. Anything else in it means no."""
    if not entries:
        return False
    if all(e.is_dir and _XDIST_WORKER.fullmatch(e.name) for e in entries):
        return True
    numbered = {e.name for e in entries if e.is_dir and _NUMBERED.fullmatch(e.name)}
    targets = [_current_target(directory, e) for e in entries if e.name not in numbered]
    return None not in targets and not numbered.isdisjoint(targets)


def _listing(directory: Path) -> list[DirEntry]:
    with os.scandir(directory) as entries:
        return [DirEntry(e.name, e.is_dir(follow_symlinks=False),
                         os.readlink(e.path) if e.is_symlink() else "") for e in entries]


def _find_basetemps(roots: list[Path]) -> list[Path]:
    """Basetemps below ``roots``, at most ``_BASETEMP_DEPTH`` levels down. Never follows a symlink,
    never looks into a git checkout or a basetemp, and never returns a configured root or a parent of one."""
    configured = [Path(os.path.realpath(r)) for r in roots]
    found: dict[str, Path] = {}
    pending = [(root, 0) for root in roots]
    while pending:
        directory, depth = pending.pop()
        try:
            entries = _listing(directory)
        except OSError:
            continue
        if any(e.name == ".git" for e in entries):
            continue
        real = os.path.realpath(directory)
        if depth and not any(c.is_relative_to(real) for c in configured) and is_basetemp(real, entries):
            found.setdefault(real, directory)
        elif depth < _BASETEMP_DEPTH:
            pending += [(directory / e.name, depth + 1) for e in entries if e.is_dir]
    return sorted(found.values())


def _remove_basetemp(target: Path) -> None:
    """Remove in an order that leaves a partly removed basetemp recognisable for a later run: first
    what no ``current`` link points at, then the link targets, the links themselves last."""
    children = list(target.iterdir())
    current = {Path(os.readlink(c)).name for c in children if c.is_symlink()}
    for child in sorted(children, key=lambda c: (c.is_symlink(), c.name in current)):
        _rmtree(child)
    target.rmdir()


def _sweep_basetemps(roots: list[Path], *, min_idle_seconds: float, dry_run: bool,
                     now: float) -> list[dict[str, Any]]:
    """Removes recognised basetemps in which nothing changed for ``min_idle_seconds``. The process
    snapshot is taken per removal: these trees are large, so an earlier one can be minutes old."""
    rows: list[dict[str, Any]] = []
    for path in _find_basetemps(roots):
        row: dict[str, Any] = {"path": str(path)}
        rows.append(row)
        if _tree_newer_than(path, now - min_idle_seconds):
            row.update(action="kept", reason="recent_activity")
            continue
        try:
            _remove(path, roots, _snapshot(), dry_run=dry_run, remove=_remove_basetemp)
            row["action"] = "would_remove" if dry_run else "removed"
        except Refusal as exc:
            row.update(action="kept", reason=exc.code)
        except OSError as exc:
            row.update(action="kept", reason=f"error: {exc}")
    return rows


def sweep_tmp(*, temp_roots: list[Path], min_age_seconds: float, pytest_keep: int, postgres: bool,
              dry_run: bool, now: float | None = None, basetemp_roots: list[Path] | None = None,
              basetemp_idle_seconds: float = 86400) -> dict[str, Any]:
    now = time.time() if now is None else now
    report: dict[str, Any] = {"job": "tmp", "dry_run": dry_run, "postgres": [], "stale_postgres": [], "pytest": []}
    if postgres:
        try:
            report["postgres"] = plan_orphan_postgres(list_processes(), temp_roots, min_age_seconds)
        except (OSError, subprocess.SubprocessError) as exc:
            report["postgres_error"] = str(exc)  # cannot see processes: stop nothing, still do pytest dirs
        for row in report["postgres"]:
            if row["action"] == "stop":
                _stop_postgres(row, temp_roots, dry_run=dry_run)
        report["stale_postgres"] = _sweep_stale_postgres(temp_roots, min_age_seconds=min_age_seconds,
                                                         dry_run=dry_run, now=now)
    report["pytest"] = _sweep_pytest_runs(temp_roots, min_age_seconds=min_age_seconds, keep=pytest_keep,
                                          dry_run=dry_run, now=now)
    report["basetemp"] = _sweep_basetemps(basetemp_roots or [], min_idle_seconds=basetemp_idle_seconds,
                                          dry_run=dry_run, now=now)
    removed = ("removed", "would_remove", "stopped", "would_stop")
    rows = [*report["postgres"], *report["stale_postgres"], *report["pytest"], *report["basetemp"]]
    report["removed"] = sum(r["action"] in removed for r in rows)
    report["kept"] = sum(r["action"] == "kept" for r in rows)
    report["status"] = "dry_run" if dry_run else "ok"
    return report


# --- ai-sync: config snapshots ----------------------------------------------------------------------

_SNAPSHOT_NAME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{3}Z")


def default_ai_sync_backups() -> Path:
    return Path.home() / ".ai-sync-backups"


def _snapshot_time(name: str) -> float | None:
    """Epoch seconds of a snapshot name (UTC), None when it is not one or not a real time."""
    if not _SNAPSHOT_NAME.fullmatch(name):
        return None
    try:
        return datetime.strptime(name, "%Y-%m-%dT%H-%M-%S-%fZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def sweep_ai_sync(root: Path, *, max_age_days: float, keep: int, dry_run: bool,
                  now: float | None = None) -> dict[str, Any]:
    """Removes snapshot directories of ``root`` older than ``max_age_days`` (by name, never mtime), except
    the ``keep`` newest. Routine keeps (newest, young, future) are only counted: there can be thousands."""
    now = time.time() if now is None else now
    try:
        with os.scandir(root) as entries:
            snapshots = sorted((e.name, when) for e in entries
                               if (when := _snapshot_time(e.name)) is not None
                               and e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return _skipped("ai-sync", "no_backups_dir")
    report: dict[str, Any] = {"job": "ai-sync", "dry_run": dry_run, "items": []}
    snapshot: Any = None
    for name, when in snapshots[:max(len(snapshots) - keep, 0)]:
        if now - when <= max_age_days * 86400:
            continue
        row: dict[str, Any] = {"path": str(root / name)}
        report["items"].append(row)
        snapshot = snapshot if snapshot is not None else _snapshot()
        try:
            _remove(root / name, [root], snapshot, dry_run=dry_run)
            row.update(action="would_remove" if dry_run else "removed", reason="expired")
        except Refusal as exc:
            row.update(action="kept", reason=exc.code)
        except OSError as exc:
            row.update(action="kept", reason=f"error: {exc}")
    report["removed"] = sum(r["action"] in ("removed", "would_remove") for r in report["items"])
    report["kept"] = len(snapshots) - report["removed"]
    report["status"] = "dry_run" if dry_run else "ok"
    return report


# --- xcode ------------------------------------------------------------------------------------------

_DERIVED_KEEP = frozenset({"ModuleCache.noindex", "SDKExplicitPrecompiledModules", "CompilationCache.noindex"})
_DERIVED_NAME = re.compile(r".+-[a-z]{20,}")  # <Project>-<hash>
_LOCAL_PATTERNS = (".dd", ".dd-device", ".scratch/dd-*", "*/AXDerivedData")


def default_derived_data() -> Path:
    return Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData"


def _real_dirs(parent: Path, pattern: str) -> list[Path]:
    """Directories and symlinks of ``parent`` matching a glob such as ``.scratch/dd-*``. A symlink is
    listed so it is reported; ``checked_path`` refuses it, it is never followed."""
    return [c for c in sorted(parent.glob(pattern)) if c.is_symlink() or c.is_dir()]


def sweep_xcode(*, derived_data_root: Path, bases: list[Path], min_idle_seconds: float, dry_run: bool,
                platform: str = sys.platform, now: float | None = None) -> dict[str, Any]:
    """``bases``: repository and worktree directories whose local derived-data dirs may go."""
    if platform != _MACOS:
        return _skipped("xcode", "not_macos")
    now = time.time() if now is None else now
    candidates: list[tuple[Path, Path]] = []  # (derived data dir, the root it must stay inside)
    try:
        candidates += [(Path(e.path), derived_data_root) for e in os.scandir(derived_data_root)
                       if e.name not in _DERIVED_KEEP and _DERIVED_NAME.fullmatch(e.name)
                       and e.is_dir(follow_symlinks=False)]
    except OSError:
        pass
    for base in dict.fromkeys(Path(os.path.abspath(b)) for b in bases):  # relative bases break relative_to
        candidates += [(path, base) for pattern in _LOCAL_PATTERNS for path in _real_dirs(base, pattern)]
    report: dict[str, Any] = {"job": "xcode", "dry_run": dry_run, "items": []}
    snapshot: Any = None
    for path, root in dict.fromkeys(candidates):
        row: dict[str, Any] = {"path": str(path)}
        report["items"].append(row)
        try:
            checked = checked_path(path, [root])
            if root != derived_data_root and _tracked(root, checked):
                row.update(action="kept", reason="tracked_files")
                continue
            if _tree_newer_than(checked, now - min_idle_seconds):
                row.update(action="kept", reason="recent_activity")
                continue
            snapshot = snapshot if snapshot is not None else _snapshot()
            _not_in_use(checked, snapshot)
            if not dry_run:
                _rmtree(checked)
            row["action"] = "would_remove" if dry_run else "removed"
        except Refusal as exc:
            row.update(action="kept", reason=exc.code)
        except OSError as exc:
            row.update(action="kept", reason=f"error: {exc}")
    report["removed"] = sum(r["action"] in ("removed", "would_remove") for r in report["items"])
    report["kept"] = sum(r["action"] == "kept" for r in report["items"])
    report["status"] = "dry_run" if dry_run else "ok"
    return report


def _tracked(repo: Path, path: Path) -> bool:
    """True when git tracks a file under ``path``, or cannot say (fail closed)."""
    out = _git(repo, "ls-files", "--", f":(literal){path.relative_to(repo)}")
    return out.returncode != 0 or bool(out.stdout.strip())


# --- lowdisk: simulators ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Sim:
    udid: str
    name: str
    data_path: str = field(default="", compare=False)
    state: str = field(default="Booted", compare=False)


_UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


def parse_devices(listing: str) -> list[Sim]:
    """Every device from ``xcrun simctl list devices -j``, with its state and ``dataPath``."""
    data = json.loads(listing)
    return [Sim(d["udid"], d.get("name", ""), d.get("dataPath") or "", d.get("state", ""))
            for devices in data.get("devices", {}).values() for d in devices if d.get("udid")]


def parse_booted(listing: str) -> list[Sim]:
    """Booted devices from ``xcrun simctl list devices [booted] -j``."""
    return [sim for sim in parse_devices(listing) if sim.state == "Booted"]


# A simulator's own executables: ``launchd_sim``, ``SimLaunchHost*`` or ``com.apple.CoreSimulator.*`` as the
# whole executable, bare or under a CoreSimulator / ``.simruntime`` path. Whitespace is allowed only inside
# an ``<OS> <version>.simruntime`` component (``iOS 18.0.simruntime``).
_OWN_PROCESS = re.compile(
    r"(?:/(?:[^/\s]+|(?:iOS|watchOS|tvOS|xrOS|visionOS) [\d.]+\.simruntime))*/(?=[^/\s]*(?:\s|$))"
    r"(?:launchd_sim|SimLaunchHost[^/\s]*|com\.apple\.CoreSimulator\.[^/\s]*)(?:\s|$)"
    r"|(?:launchd_sim)(?:\s|$)")


def _own_executable(line: str) -> str | None:
    """The matched executable text when ``line`` is a simulator's own process, else None."""
    match = _OWN_PROCESS.match(line)
    if match is None:
        return None
    text = match.group(0)
    return text if "/" not in text or "CoreSimulator" in text or ".simruntime" in text else None


def external_command_lines(procs: list[ProcInfo]) -> list[str]:
    """Command lines of the processes that are not part of a simulator: drops every ``launchd_sim`` and
    all its descendants (the apps running inside the simulator)."""
    parent = {p.pid: p.ppid for p in procs}
    inside = {p.pid for p in procs if _is_launchd_sim(p.args)}
    for p in procs:
        pid, hops = p.ppid, 0
        while pid in parent and hops < 64 and p.pid not in inside:
            if pid in inside:
                inside.add(p.pid)
            pid, hops = parent[pid], hops + 1
    return [p.args for p in procs if p.pid not in inside]


def _is_launchd_sim(args: str) -> bool:
    return "launchd_sim" in (_own_executable(args) or "")


def _foreign_lines(command_lines: list[str]) -> list[str]:
    """Command lines without a simulator's own paths: its launchd_sim, SpringBoard and apps all carry
    ``CoreSimulator/Devices/<udid>`` or ``CoreSimulator/LocalDevices/<udid>`` and would make every booted
    device look in use. CoreSimulator runtime processes (service, launch host) are the simulator's too."""
    return [re.sub(r"CoreSimulator/(?:Local)?Devices/" + _UUID.pattern, "", line) for line in command_lines
            if _own_executable(line) is None]


_DESTINATION = re.compile(
    r"""-destination(?![\w-])(?:=|\s+)(?:'([^']*)'|"([^"]*)"|((?:\\.|(?!\s-{1,2}[A-Za-z])[^\n])+))""")
_CLONE = re.compile(r"Clone \d+ of (.+)")


def _destination_names(line: str) -> list[str] | None:
    """What follows ``name=`` in each destination of an xcodebuild line, or None when any destination is
    not a plain ``name=`` one (unparsable, ``generic/platform=``, no name or id): then it could mean any
    simulator. ``id=`` destinations add nothing; their UDID is already in the line. ``ps`` drops the shell
    quotes, so an unquoted value may run on into a trailing action or build setting; the caller therefore
    matches simulator names as a prefix. ``OS=`` and other fields after the name are ignored that way too."""
    tails: list[str] = []
    found = False
    for m in _DESTINATION.finditer(line):
        found = True
        value = re.sub(r"\\(.)", r"\1", next(g for g in m.groups() if g is not None).strip())
        named = re.search(r"(?:^|,)\s*name=(.+)", value)
        if named:
            tails.append(named.group(1).strip())
        elif not any(_UUID.fullmatch(f.partition("=")[2].strip()) for f in value.split(",")):
            return None
    return tails if found else None


def _names_simulator(tail: str, sim_name: str) -> bool:
    """True when a destination's ``name=`` text starts with the simulator's name, or the name it was cloned from."""
    for name in (sim_name, (_CLONE.fullmatch(sim_name) or [None, sim_name])[1]):
        if name and tail.startswith(name) and (len(tail) == len(name) or tail[len(name)] in " ,"):
            return True
    return False


def keep_reasons(sims: list[Sim], command_lines: list[str]) -> dict[str, str]:
    """Pure: udid -> reason for every simulator in ``sims`` that some process references. An ``xcodebuild``
    aimed at a simulator by name (no UDID anywhere in its line) could be using any of them, so then all are
    kept. A destination by name references the simulators of exactly that name, and the ``Clone N of
    <name>`` copies parallel testing makes."""
    lines = _foreign_lines(command_lines)
    ambiguous = False
    tails: list[str] = []
    for line in lines:
        if "xcodebuild" in line and "Simulator" in line and not _UUID.search(line):
            found = _destination_names(line)
            if found is None:
                ambiguous = True
            else:
                tails += found
    # a name that matches no simulator cannot be told apart from a misparse: keep everything
    ambiguous = ambiguous or any(not any(_names_simulator(t, s.name) for s in sims) for t in tails)
    haystack = "\n".join(lines).lower()
    reasons: dict[str, str] = {}
    for sim in sims:
        if ambiguous:
            reasons[sim.udid] = "ambiguous_xcodebuild_destination"
        elif sim.udid.lower() in haystack or any(_names_simulator(t, sim.name) for t in tails):
            reasons[sim.udid] = "referenced_by_process"
    return reasons


def plan_lowdisk(free_bytes: int, threshold_bytes: int, booted: list[Sim],
                 command_lines: list[str]) -> dict[str, Any]:
    """Pure decision: below the threshold, every booted simulator that no process references goes
    (see ``keep_reasons``)."""
    plan: dict[str, Any] = {"low": free_bytes < threshold_bytes, "shutdown": [], "kept": []}
    if not plan["low"]:
        return plan
    reasons = keep_reasons(booted, command_lines)
    for sim in booted:
        if sim.udid in reasons:
            plan["kept"].append({"udid": sim.udid, "name": sim.name, "reason": reasons[sim.udid]})
        else:
            plan["shutdown"].append(sim)
    return plan


def _data_volume_free() -> int:
    return shutil.disk_usage(Path.home()).free


def _simctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["xcrun", "simctl", *args], capture_output=True, text=True, timeout=120, check=False)


_POSTER_STORE = ("Library", "Application Support", "PRBPosterExtensionDataStore")


def refresh_states(devices: list[Sim], listing: str | None) -> list[Sim]:
    """``devices`` with the state from a fresh ``simctl list devices -j`` text; ``unknown`` for any device
    the listing does not show or when it is missing or unreadable (then nothing is cleared)."""
    try:
        states = {d.udid: d.state for d in parse_devices(listing)} if listing else {}
    except (ValueError, AttributeError, TypeError):
        states = {}
    return [Sim(d.udid, d.name, d.data_path, states.get(d.udid, "unknown")) for d in devices]


def _tree_bytes(path: Path) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in (*dirnames, *filenames):
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def clear_poster_store(sim: Sim, *, dry_run: bool, snapshot: Any = None) -> dict[str, Any]:
    """Empty (not delete) a shut-down simulator's lock-screen poster store; it grows on every boot. The
    path comes from simctl's ``dataPath``; the store must be a real directory of ours with no symlink
    on the way and not in use by a process, and only its children are removed, each confined to it."""
    row: dict[str, Any] = {"udid": sim.udid, "name": sim.name}

    def kept(reason: str) -> dict[str, Any]:
        return {**row, "action": "kept", "reason": reason}

    if sim.state != "Shutdown":
        return kept("booted" if sim.state == "Booted" else "not_shutdown")
    if not sim.data_path:
        return kept("no_data_path")
    data = Path(sim.data_path)
    store = data.joinpath(*_POSTER_STORE)
    try:
        if not store.is_dir() and not store.is_symlink():
            return kept("no_store")
        checked = checked_path(store, [data])
        _not_in_use(checked, _snapshot() if snapshot is None else snapshot)
        children = [checked_path(child, [checked]) if not child.is_symlink() else child
                    for child in sorted(checked.iterdir())]
    except Refusal as exc:
        return kept(exc.code if exc.code == "in_use" else "unsafe_path")
    except OSError:
        return kept("unsafe_path")
    size = 0
    for child in children:
        try:
            child_size = _tree_bytes(child) + child.lstat().st_size
        except OSError:
            return {**row, "action": "partial", "bytes": size, "reason": "unsafe_path"} if size and not dry_run \
                else kept("unsafe_path")
        try:
            if not dry_run:
                _rmtree(child)
        except (Refusal, OSError):
            left = _tree_bytes(child) + (child.lstat().st_size if os.path.lexists(child) else 0)
            freed = size + max(0, child_size - left)
            if freed:
                return {**row, "action": "partial", "bytes": freed, "reason": "unsafe_path"}
            return kept("unsafe_path")
        size += child_size
    return {**row, "action": "would_clear" if dry_run else "cleared", "bytes": size}


def sweep_lowdisk(*, min_free_gb: float, dry_run: bool, platform: str = sys.platform,
                  free_bytes: int | None = None, booted: list[Sim] | None = None,
                  command_lines: list[str] | None = None,
                  devices: list[Sim] | None = None) -> dict[str, Any]:
    """The keyword data (``free_bytes``, ``booted``, ``command_lines``, ``devices``) is read from the
    machine when None. ``devices`` is every simulator (default: ``booted``)."""
    if platform != _MACOS:
        return _skipped("lowdisk", "not_macos")
    free = _data_volume_free() if free_bytes is None else free_bytes
    report: dict[str, Any] = {"job": "lowdisk", "dry_run": dry_run, "free_gb": round(free / 2**30, 1),
                              "threshold_gb": min_free_gb, "simulators": []}
    report["low"] = free < min_free_gb * 2**30
    if not report["low"]:
        report["status"] = "dry_run" if dry_run else "ok"
        return report
    from_machine = booted is None
    try:
        if booted is None:
            if shutil.which("xcrun") is None:
                return {**report, "status": "skipped", "reason": "xcrun_missing"}
            listed = _simctl("list", "devices", "-j")
            if listed.returncode != 0:
                return {**report, "status": "error", "reason": "simctl list failed"}
            devices = parse_devices(listed.stdout)
            booted = [d for d in devices if d.state == "Booted"]
        lines = external_command_lines(list_processes()) if command_lines is None else command_lines
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {**report, "status": "error", "reason": str(exc)}  # unknown references: shut nothing down
    plan = plan_lowdisk(free, int(min_free_gb * 2**30), booted, lines)
    report["simulators"] = [{**k, "action": "kept"} for k in plan["kept"]]
    for sim in plan["shutdown"]:
        row = {"udid": sim.udid, "name": sim.name, "action": "would_shutdown"}
        if not dry_run:
            try:
                row["action"] = "shutdown" if _simctl("shutdown", sim.udid).returncode == 0 else "failed"
            except (OSError, subprocess.SubprocessError):
                row["action"] = "failed"
        report["simulators"].append(row)
    gone = {r["udid"] for r in report["simulators"] if r["action"] in ("shutdown", "would_shutdown")}
    every = [Sim(d.udid, d.name, d.data_path, "Shutdown" if d.udid in gone else d.state)
             for d in (booted if devices is None else devices)]
    if not dry_run and from_machine:
        try:  # a simulator may have been booted since the first listing (e.g. by an xcodebuild)
            fresh = _simctl("list", "devices", "-j")
            every = refresh_states(every, fresh.stdout if fresh.returncode == 0 else None)
        except (OSError, subprocess.SubprocessError):
            every = refresh_states(every, None)
    held = keep_reasons(every, lines)
    snapshot = _snapshot() if any(d.data_path and d.udid not in held for d in every) else None
    report["poster_stores"] = [
        {"udid": d.udid, "name": d.name, "action": "kept", "reason": held[d.udid]} if d.udid in held
        else clear_poster_store(d, dry_run=dry_run, snapshot=snapshot) for d in every]
    report["status"] = "dry_run" if dry_run else "ok"
    return report
