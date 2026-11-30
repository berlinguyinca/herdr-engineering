"""How the doctor reads the herdr-jobs container.

`classify_inspect` is pure: its cases are `docker inspect` output captured from REAL containers of the real jobs image
(tests/fixtures/jobs_container/*.json; regenerate with HERDR_CAPTURE_JOBS_FIXTURES=1 and docker). The docker-gated tests then run
`inspect_jobs_container` against real labelled containers (running, exited, unhealthy, absent) and an unreachable daemon, and check
the live output still classifies like the committed fixtures. They skip when no daemon is reachable and FAIL under CI or
HERDR_REQUIRE_DOCKER=1 (same gate as test_jobs_container.py)."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest

from herdr_engineering.jobs_container import (
    CONTROLPLANE_BACKUP,
    GATEWAY_MONITOR,
    HINDSIGHT_BACKUP,
    INSPECT_FORMAT,
    classify_inspect,
    inspect_jobs_container,
)
from tests.test_jobs_container import _docker, _service, docker_ok, jobs_image  # noqa: F401  (fixtures)

FIXTURES = Path(__file__).parent / "fixtures" / "jobs_container"
ALL = {GATEWAY_MONITOR, HINDSIGHT_BACKUP, CONTROLPLANE_BACKUP}


def _fixture(name: str) -> str:
    return (FIXTURES / f"{name}.json").read_text(encoding="utf-8")


# ----------------------------------------------------------------------------------------------------- pure, real captures


def test_a_running_healthy_container_schedules_exactly_the_labelled_jobs() -> None:
    c = classify_inspect(_fixture("running"))
    assert c.state == "running" and c.jobs == ALL
    assert all(c.schedules(j) for j in ALL) and not c.schedules("something-else")


def test_an_exited_container_is_down_and_schedules_nothing() -> None:
    c = classify_inspect(_fixture("exited"))
    assert (c.state, c.detail, c.jobs) == ("down", "exited", frozenset(ALL)) and not c.schedules(HINDSIGHT_BACKUP)


def test_an_unhealthy_container_is_down() -> None:
    c = classify_inspect(_fixture("unhealthy"))
    assert (c.state, c.detail) == ("down", "unhealthy") and not c.schedules(HINDSIGHT_BACKUP)


def test_a_restarting_container_is_down() -> None:
    doc = json.loads(_fixture("running"))  # the real capture with one field changed: a flapping container cannot be caught on demand
    doc["State"].update(Status="restarting", Restarting=True, Running=False)
    c = classify_inspect(json.dumps(doc))
    assert (c.state, c.detail) == ("down", "restarting")


def test_output_that_is_not_the_inspect_json_is_unknown_never_scheduled() -> None:
    for raw in ("", "running false healthy a,b", "[]", '{"State": 3}', '{"Labels": {}}'):
        c = classify_inspect(raw)
        assert c.state == "unknown" and not c.schedules(HINDSIGHT_BACKUP), raw


def test_the_format_selects_state_and_labels_only_never_the_environment() -> None:
    assert ".Config.Env" not in INSPECT_FORMAT and ".Config.Labels" in INSPECT_FORMAT
    assert set(json.loads(_fixture("running"))) == {"State", "Labels"}


# ------------------------------------------------------------------------------------------------ real containers (docker)


def _run_jobs_container(image: str, name: str, *extra: str, entrypoint: str | None = None, cmd: tuple[str, ...] = ()) -> None:
    labels = _service()["labels"]
    args = ["run", "-d", "--name", name, "--read-only", "--network", "none", "--tmpfs", "/tmp"]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    if entrypoint:
        args += ["--entrypoint", entrypoint]
    _docker(*args, *extra, image, *cmd)


def _wait(predicate, seconds: float = 60.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.5)
    return False


def _live(name: str) -> str:
    return _docker("inspect", "-f", INSPECT_FORMAT, name).stdout


@pytest.fixture
def container_name() -> str:
    name = f"herdr-jobs-status-{uuid.uuid4().hex[:8]}"
    yield name
    _docker("rm", "-f", name, check=False)


def _maybe_capture(name: str, raw: str) -> None:
    if os.environ.get("HERDR_CAPTURE_JOBS_FIXTURES") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        (FIXTURES / f"{name}.json").write_text(json.dumps(json.loads(raw), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_a_real_running_container_is_the_scheduler(jobs_image: str, container_name: str) -> None:  # noqa: F811
    hc = _service()["healthcheck"]["test"][1:]  # the overlay's own healthcheck command, on a fast interval
    _run_jobs_container(
        jobs_image, container_name, "--user", f"{os.getuid()}:{os.getgid()}",
        "--health-cmd", " ".join(hc), "--health-interval", "2s", "--health-start-period", "1s",
    )  # fmt: skip
    assert _wait(lambda: json.loads(_live(container_name))["State"].get("Health", {}).get("Status") == "healthy")
    raw = _live(container_name)
    _maybe_capture("running", raw)
    got = inspect_jobs_container(container=container_name)
    assert got.state == "running" and got.jobs == ALL and got.schedules(CONTROLPLANE_BACKUP)
    assert got == classify_inspect(_fixture("running"))


def test_a_real_exited_container_is_down(jobs_image: str, container_name: str) -> None:  # noqa: F811
    _run_jobs_container(jobs_image, container_name, entrypoint="true")
    assert _wait(lambda: json.loads(_live(container_name))["State"]["Status"] == "exited")
    _maybe_capture("exited", _live(container_name))
    got = inspect_jobs_container(container=container_name)
    assert (got.state, got.detail) == ("down", "exited") and not got.schedules(HINDSIGHT_BACKUP)
    assert got == classify_inspect(_fixture("exited"))


def test_a_real_unhealthy_container_is_down(jobs_image: str, container_name: str) -> None:  # noqa: F811
    _run_jobs_container(
        jobs_image, container_name, "--health-cmd", "false", "--health-interval", "1s", "--health-retries", "1",
        entrypoint="sleep", cmd=("300",),
    )  # fmt: skip
    assert _wait(lambda: json.loads(_live(container_name))["State"].get("Health", {}).get("Status") == "unhealthy")
    _maybe_capture("unhealthy", _live(container_name))
    got = inspect_jobs_container(container=container_name)
    assert (got.state, got.detail) == ("down", "unhealthy")
    assert got == classify_inspect(_fixture("unhealthy"))


def test_a_container_that_does_not_exist_is_absent(docker_ok: None) -> None:  # noqa: F811
    assert inspect_jobs_container(container=f"herdr-jobs-nonexistent-{uuid.uuid4().hex[:8]}").state == "absent"


def test_an_unreachable_daemon_is_unknown_never_absent(docker_ok: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
    got = inspect_jobs_container()
    assert got.state == "unknown" and not got.schedules(HINDSIGHT_BACKUP)


def test_a_host_without_the_docker_cli_is_nodocker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert shutil.which("docker") is None
    got = inspect_jobs_container()
    assert got.state == "nodocker" and not got.schedules(HINDSIGHT_BACKUP)
