"""Age of the newest control-plane database backup, for ``herdr-eng doctor``.

The backup is ``deploy/control-plane/memory-backup.sh backup --target control-plane`` (daily, scheduled by the
``herdr-jobs`` container on the headnode; ``herdr-controlplane-backup.timer`` on a host without it): ``controlplane-<stamp>.dump`` plus ``controlplane-objects-<stamp>.tar`` for the
object store, in ``~/.local/share/herdr-engineering/backups/control-plane``. Only file names and mtimes are read; no
database or container is contacted and no secret is read.

When the ``herdr-jobs`` container exists, one more result (``control_plane_backup_scheduler``) says whether it is running
with this job in its crontab (``docker inspect`` only). With the container absent or no docker CLI there is no extra result; an unreachable docker daemon on a control-plane host is ``unknown``, never ok.

A host that does not run the control plane (no deploy state, no installed timer, no backup directory) gets one
``not applicable`` result. Status vocabulary as in ``memory_hindsight_status``: ``ok | warn | fail | unknown``.
"""
from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .jobs_container import CONTAINER, CONTROLPLANE_BACKUP, JobsContainer, inspect_jobs_container

BACKUP_DIR_REL = Path(".local/share/herdr-engineering/backups/control-plane")
DEPLOY_STATE_REL = Path(".local/state/herdr-engineering/deploys")        # written by deploy.sh on the control-plane host
TIMER_UNIT_REL = Path(".config/systemd/user/herdr-controlplane-backup.timer")
BACKUP_WARN_SECONDS = 36 * 3600        # the timer is daily (+15 min jitter): one missed run is a warning
BACKUP_FAIL_SECONDS = 7 * 24 * 3600
NAME = "control_plane_backup"


def _check(status: str, detail: str, **data: Any) -> dict[str, Any]:
    return {"name": NAME, "status": status, "detail": detail, "data": data}


def _newest_age(directory: Path, pattern: str, now: float) -> int | None:
    files = sorted((p for p in directory.iterdir() if p.match(pattern)), key=lambda p: p.stat().st_mtime)   # iterdir raises on an unreadable directory, glob would hide it
    return max(0, int(now - files[-1].stat().st_mtime)) if files else None


def _scheduler_row(status: str, detail: str) -> dict[str, Any]:
    return {"name": f"{NAME}_scheduler", "status": status, "detail": detail, "data": {}}


def scheduler_verdict(jobs: JobsContainer, applicable: bool, timer_active: bool) -> dict[str, Any] | None:
    """The scheduler row, or ``None`` when there is nothing to say. A running herdr-jobs container whose crontab has the job is
    the scheduler; an active ``herdr-controlplane-backup.timer`` is one too (a rollback that stops the container and
    re-enables the timer). Otherwise: a container that exists but does not schedule it warns; an unreachable docker on a host
    that runs the control plane is ``unknown`` (never ok); no container and no docker CLI say nothing."""
    if jobs.state == "running" and CONTROLPLANE_BACKUP in jobs.jobs:
        return _scheduler_row("ok", f"daily backup scheduled by the {CONTAINER} container")
    if jobs.state in ("running", "down", "unknown") and (applicable or jobs.state != "unknown"):
        if timer_active:
            return _scheduler_row("ok", "daily backup scheduled by herdr-controlplane-backup.timer")
        if jobs.state == "unknown":
            return _scheduler_row("unknown", f"cannot tell whether the {CONTAINER} container schedules the backup ({jobs.detail})")
        why = f"is {jobs.detail}" if jobs.state == "down" else f"does not schedule {CONTROLPLANE_BACKUP}"
        return _scheduler_row("warn", f"the {CONTAINER} container {why}")
    return None


def _timer_active(run: Callable, which: Callable) -> bool:
    if not which("systemctl"):
        return False
    try:
        proc = run(["systemctl", "--user", "is-active", TIMER_UNIT_REL.name], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return (proc.stdout or "").strip() == "active"


def _applicable(home: Path) -> bool:
    return any((home / rel).exists() for rel in (DEPLOY_STATE_REL, TIMER_UNIT_REL, BACKUP_DIR_REL))


def check_control_plane_backup(home: Path | None = None, *, now: Callable[[], float] = time.time,
                               run: Callable | None = None, which: Callable | None = None) -> list[dict[str, Any]]:
    """The age check, plus the scheduler check when the herdr-jobs container exists (or docker is unreachable on a control-plane host)."""
    run, which = run or subprocess.run, which or shutil.which
    root = Path(home) if home else Path.home()
    rows = _check_age(home, now)
    jobs = inspect_jobs_container(run, which)
    if jobs.state in ("absent", "nodocker"):
        return rows
    row = scheduler_verdict(jobs, _applicable(root), _timer_active(run, which))
    return rows + [row] if row else rows


def _check_age(home: Path | None, now: Callable[[], float]) -> list[dict[str, Any]]:
    home = Path(home) if home else Path.home()
    directory = home / BACKUP_DIR_REL
    if not _applicable(home):
        return [_check("ok", "not applicable: this host does not run the control plane", applicable=False)]
    try:
        # `controlplane-2*` is the daily series: pre-deploy dumps (`predeploy-...`) and `-objects-` archives do not count
        age = _newest_age(directory, "controlplane-2*.dump", now()) if directory.is_dir() else None
        objects_age = _newest_age(directory, "controlplane-objects-*.tar", now()) if directory.is_dir() else None
    except OSError:
        return [_check("unknown", "backup directory not readable")]
    if age is None:
        return [_check("warn", "no control-plane backup exists yet (run memory-backup.sh backup --target control-plane)")]
    hours = age // 3600
    if age > BACKUP_FAIL_SECONDS:
        return [_check("fail", f"newest control-plane backup is {hours} h old", age_seconds=age)]
    if age > BACKUP_WARN_SECONDS:
        return [_check("warn", f"newest control-plane backup is {hours} h old (daily expected)", age_seconds=age)]
    if objects_age is None or objects_age > BACKUP_WARN_SECONDS:
        # a database dump without its objects is a partial backup
        why = "no object store archive" if objects_age is None else f"newest object store archive is {objects_age // 3600} h old"
        return [_check("warn", f"newest database dump is {hours} h old but {why}", age_seconds=age,
                       objects_age_seconds=objects_age)]
    return [_check("ok", f"newest control-plane backup is {hours} h old", age_seconds=age, objects_age_seconds=objects_age)]
