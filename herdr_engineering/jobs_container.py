"""The ``herdr-jobs`` container (deploy/control-plane/compose.jobs.yaml): is it alive, and which jobs does it schedule?

On the headnode every periodic herdr job runs in one long-lived container under supercronic instead of as systemd user
timers. ``herdr-eng doctor`` therefore accepts "the container is running and its ``herdr.jobs`` label names this job" as the
scheduler being present. Only ``docker inspect`` of that one container is used, with a format that prints just its state and
labels (never its environment); nothing is executed in it.

``classify_inspect`` is pure: it turns that JSON into a ``JobsContainer``. ``inspect_jobs_container`` runs docker and maps
its failures. ``state`` is one of: ``running`` (running, not restarting, not unhealthy), ``down`` (exists but is not running, is
restarting or reports unhealthy), ``absent`` (docker answered: no such container), ``nodocker`` (no docker CLI on this host),
``unknown`` (could not find out: daemon not reachable, unexpected output). Only ``running`` ever counts as scheduled.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field

CONTAINER = "herdr-jobs"
LABEL = "herdr.jobs"
GATEWAY_MONITOR = "gateway-monitor"
HINDSIGHT_BACKUP = "hindsight-backup"
CONTROLPLANE_BACKUP = "controlplane-backup"
FABRIC_CERTS = "fabric-certs"
COLLAB_CERT_RENEW = "collab-cert-renew"
COLLAB_SYNC = "collab-sync"
PIPELINES_SYNC = "pipelines-sync"
CI_REPORT_RELAY = "ci-report-relay"

# state and labels only: the container's environment never leaves docker
INSPECT_FORMAT = '{"State":{{json .State}},"Labels":{{json .Config.Labels}}}'


@dataclass(frozen=True)
class JobsContainer:
    state: str
    jobs: frozenset[str] = field(default_factory=frozenset)
    detail: str = ""

    def schedules(self, job: str) -> bool:
        """True only when the container is up and its crontab (label) names ``job``."""
        return self.state == "running" and job in self.jobs


def classify_inspect(raw: str) -> JobsContainer:
    """``docker inspect -f INSPECT_FORMAT herdr-jobs`` output -> what the container is."""
    try:
        doc = json.loads(raw)
        state, labels = doc["State"], doc.get("Labels") or {}
        status, restarting = str(state["Status"]), bool(state.get("Restarting"))
        health = str((state.get("Health") or {}).get("Status", "none"))
        jobs = frozenset(j for j in str(labels.get(LABEL, "")).split(",") if j)
    except (ValueError, KeyError, TypeError, AttributeError):
        return JobsContainer("unknown", detail="unexpected docker output")
    if status != "running" or restarting or health == "unhealthy":
        why = "restarting" if restarting else ("unhealthy" if status == "running" else status)
        return JobsContainer("down", jobs, why)
    return JobsContainer("running", jobs)


def inspect_jobs_container(run: Callable | None = None, which: Callable | None = None, container: str = CONTAINER) -> JobsContainer:
    run = run or subprocess.run
    which = which or shutil.which
    if not which("docker"):
        return JobsContainer("nodocker", detail="docker not available")
    try:
        proc = run(["docker", "inspect", "-f", INSPECT_FORMAT, container], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return JobsContainer("unknown", detail="docker did not answer")
    if proc.returncode != 0:
        if "no such" in (proc.stderr or "").lower():
            return JobsContainer("absent")
        return JobsContainer("unknown", detail="docker daemon not reachable (permissions or not running)")
    return classify_inspect(proc.stdout or "")
