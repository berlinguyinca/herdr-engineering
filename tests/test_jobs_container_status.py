"""inspect_jobs_container against an executable `docker` on PATH (the repo's stub-docker style), one case per state."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from herdr_engineering import jobs_container as jc


def _docker(tmp_path: Path, out: str = "", err: str = "", rc: int = 0) -> str:
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    exe = d / "docker"
    exe.write_text(f"#!/bin/sh\nprintf '%s' '{out}'\nprintf '%s' '{err}' >&2\nexit {rc}\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return str(d)


@pytest.fixture
def path(monkeypatch):
    def use(d: str) -> None:
        monkeypatch.setenv("PATH", d + os.pathsep + "/usr/bin:/bin")

    return use


ALL = "gateway-monitor,hindsight-backup,controlplane-backup"


def test_running_and_healthy_schedules_exactly_the_labelled_jobs(tmp_path, path):
    path(_docker(tmp_path, f"running false healthy {ALL}\n"))
    c = jc.inspect_jobs_container()
    assert c.state == "running"
    assert c.schedules(jc.HINDSIGHT_BACKUP) and c.schedules(jc.CONTROLPLANE_BACKUP) and c.schedules(jc.GATEWAY_MONITOR)
    assert not c.schedules("something-else")


@pytest.mark.parametrize(
    ("out", "detail"),
    [
        ("exited false none a", "exited"),
        ("running true none a", "restarting"),
        ("running false unhealthy a", "unhealthy"),
    ],
)
def test_a_container_that_is_not_up_is_down_and_schedules_nothing(tmp_path, path, out, detail):
    path(_docker(tmp_path, out + "\n"))
    c = jc.inspect_jobs_container()
    assert c.state == "down" and c.detail == detail and not c.schedules("a")


def test_no_such_container_is_absent_but_other_failures_are_unknown(tmp_path, path):
    path(_docker(tmp_path, rc=1, err="Error: No such object: herdr-jobs"))
    assert jc.inspect_jobs_container().state == "absent"
    path(_docker(tmp_path, rc=1, err="permission denied while trying to connect"))
    assert jc.inspect_jobs_container().state == "unknown"


def test_garbage_output_and_a_missing_docker_cli_are_unknown_never_scheduled(tmp_path, path):
    path(_docker(tmp_path, "running\n"))
    c = jc.inspect_jobs_container()
    assert c.state == "unknown" and not c.schedules(jc.HINDSIGHT_BACKUP)
    empty = tmp_path / "empty"
    empty.mkdir()
    path(str(empty))
    assert jc.inspect_jobs_container(which=lambda _n: None).state == "unknown"
