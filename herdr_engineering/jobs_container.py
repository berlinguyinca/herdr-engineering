"""The ``herdr-jobs`` container (deploy/control-plane/compose.jobs.yaml): is it alive, and which jobs does it schedule?

On the headnode every periodic herdr job runs in one long-lived container under supercronic instead of as systemd user
timers. ``herdr-eng doctor`` therefore accepts "the container is running and its ``herdr.jobs`` label names this job" as the
scheduler being present. Only ``docker inspect`` of that one container is used; nothing is executed in it and no value of its
environment is read.

``state`` is one of: ``running`` (running, not restarting, not unhealthy), ``down`` (exists but is not running, is restarting
or reports unhealthy), ``absent`` (docker answered: no such container), ``unknown`` (could not find out: no docker CLI, daemon
not reachable, unexpected output). ``unknown`` is never treated as "scheduled".
"""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field

CONTAINER = "herdr-jobs"
LABEL = "herdr.jobs"
GATEWAY_MONITOR = "gateway-monitor"
HINDSIGHT_BACKUP = "hindsight-backup"
CONTROLPLANE_BACKUP = "controlplane-backup"

_FMT = '{{.State.Status}} {{.State.Restarting}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{index .Config.Labels "' + LABEL + '"}}'


@dataclass(frozen=True)
class JobsContainer:
    state: str
    jobs: frozenset[str] = field(default_factory=frozenset)
    detail: str = ""

    def schedules(self, job: str) -> bool:
        """True only when the container is up and its crontab (label) names ``job``."""
        return self.state == "running" and job in self.jobs


def inspect_jobs_container(run: Callable | None = None, which: Callable | None = None) -> JobsContainer:
    run = run or subprocess.run
    which = which or shutil.which
    if not which("docker"):
        return JobsContainer("unknown", detail="docker not available")
    try:
        proc = run(["docker", "inspect", "-f", _FMT, CONTAINER], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return JobsContainer("unknown", detail="docker did not answer")
    if proc.returncode != 0:
        if "no such" in (proc.stderr or "").lower():
            return JobsContainer("absent")
        return JobsContainer("unknown", detail="docker daemon not reachable (permissions or not running)")
    parts = (proc.stdout or "").split()
    if len(parts) < 3:
        return JobsContainer("unknown", detail="unexpected docker output")
    status, restarting, health = parts[0], parts[1] == "true", parts[2]
    jobs = frozenset(parts[3].split(",")) if len(parts) > 3 else frozenset()
    if status != "running" or restarting or health == "unhealthy":
        why = "restarting" if restarting else ("unhealthy" if status == "running" else status)
        return JobsContainer("down", jobs, why)
    return JobsContainer("running", jobs)
