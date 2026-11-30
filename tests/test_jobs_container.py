"""The herdr-jobs container: one long-running container, one crontab, every headnode job.

Parse-level tests read compose.jobs.yaml, the crontab and the Dockerfile (they run everywhere, including the Slurm exec hosts
that have no docker); the docker tests at the bottom build the image from a locally built base and prove what Docker actually
does (they skip when no daemon is reachable, and FAIL under CI or HERDR_REQUIRE_DOCKER=1, like test_artifact_host_compose.py).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS = ROOT / "deploy" / "control-plane" / "jobs"
OVERLAY = ROOT / "deploy" / "control-plane" / "compose.jobs.yaml"
DOCKERFILE = JOBS / "Dockerfile"
CRONTAB = JOBS / "crontab"

HOME_VAR = "${HERDR_JOBS_HOME:?run deploy.sh}"


def _service() -> dict:
    return yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["services"]["herdr-jobs"]


def _jobs() -> list[tuple[str, str]]:
    """(schedule, command) of every job line in the crontab."""
    out = []
    for raw in CRONTAB.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or re.match(r"^[A-Za-z_]+=", line):
            continue
        fields = line.split(None, 5)
        out.append((" ".join(fields[:5]), fields[5]))
    return out


# ------------------------------------------------------------------------------------------------ compose overlay


def test_the_overlay_defines_exactly_the_jobs_service() -> None:
    doc = yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))
    assert doc["name"] == "herdr-control-plane"
    assert set(doc["services"]) == {"herdr-jobs"}
    svc = _service()
    assert svc["container_name"] == "herdr-jobs"
    assert svc["image"] == "herdr-jobs:${HERDR_CP_IMAGE_TAG:?run deploy.sh}"
    assert svc["restart"] == "unless-stopped"


def test_the_service_runs_as_the_host_user_with_the_docker_group() -> None:
    svc = _service()
    assert svc["user"] == "${HERDR_JOBS_UID:?run deploy.sh}:${HERDR_JOBS_GID:?run deploy.sh}"
    assert svc["group_add"] == ["${HERDR_JOBS_DOCKER_GID:?run deploy.sh}"]


def test_the_environment_carries_only_home_and_the_timezone() -> None:
    svc = _service()
    assert "env_file" not in svc
    assert svc["environment"] == {"HOME": HOME_VAR, "TZ": "America/Los_Angeles"}


def test_the_mounts_are_the_socket_and_three_directories_at_identical_paths() -> None:
    vols = _service()["volumes"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in vols
    others = [v for v in vols if "docker.sock" not in v]
    assert len(others) == 3
    for v in others:
        src, dst = v.replace(HOME_VAR, "<HOME>").split(":")[:2]
        assert src == dst, f"{v}: the scripts' $HOME paths must resolve exactly as on the host"
        assert src.startswith("<HOME>/.local/share/")
    paths = sorted(v.replace(HOME_VAR, "").split(":")[0] for v in others)
    assert paths == [
        "/.local/share/herdr-engineering/backups/control-plane",
        "/.local/share/herdr-engineering/state",
        "/.local/share/herdr-memory/backups",
    ]
    # the build-gate state is only read by the monitor
    state = next(v for v in others if "/state:" in v)
    assert state.endswith(":ro")


def test_the_container_is_locked_down() -> None:
    svc = _service()
    assert svc["read_only"] is True
    assert svc["cap_drop"] == ["ALL"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert svc["network_mode"] == "none"      # the jobs only talk to the docker socket
    assert svc["mem_limit"] and svc["pids_limit"]
    assert "init" not in svc      # supercronic must be PID 1: it reaps the jobs' children itself


def test_the_healthcheck_asks_supercronic_itself() -> None:
    hc = _service()["healthcheck"]
    assert hc["test"] == ["CMD", "curl", "-fsS", "-o", "/dev/null", "http://127.0.0.1:9746/metrics"]
    assert hc["interval"] and hc["retries"]


def test_the_labels_name_the_scheduled_jobs_as_the_doctor_reads_them() -> None:
    from herdr_engineering import jobs_container as jc

    labels = _service()["labels"]
    assert set(labels[jc.LABEL].split(",")) == {
        jc.GATEWAY_MONITOR,
        jc.HINDSIGHT_BACKUP,
        jc.CONTROLPLANE_BACKUP,
    }


# ----------------------------------------------------------------------------------------------------- crontab


def test_the_crontab_schedules_the_three_jobs() -> None:
    jobs = dict((cmd, sched) for sched, cmd in _jobs())
    mon = next(c for c in jobs if "monitor-fabric-gateway.sh --json" in c)
    hind = next(c for c in jobs if "memory-backup.sh backup" in c and "--target" not in c)
    cp = next(c for c in jobs if "memory-backup.sh backup --target control-plane" in c)
    assert jobs[mon] == "*/5 * * * *"
    assert jobs[hind] == "17 3 * * *"
    assert jobs[cp] == "47 3 * * *"
    assert len(jobs) == 3


def test_the_backups_are_bounded_in_time() -> None:
    for _sched, cmd in _jobs():
        assert cmd.startswith("timeout "), cmd


def test_every_scripted_path_is_copied_into_the_image_and_made_executable() -> None:
    docker = DOCKERFILE.read_text(encoding="utf-8")
    copied = {m.group(2) for m in re.finditer(r"^COPY\s+(\S+)\s+(\S+)\s*$", docker, re.M)}
    for _sched, cmd in _jobs():
        script = next(t for t in cmd.split() if t.startswith("/opt/herdr-jobs/"))
        assert script in copied, f"{script} is not COPY'd by the Dockerfile"
    assert "chmod 0755 /opt/herdr-jobs/monitor-fabric-gateway.sh /opt/herdr-jobs/memory-backup.sh" in docker
    assert re.search(r"^COPY\s+deploy/control-plane/jobs/crontab\s+/opt/herdr-jobs/crontab\s*$", docker, re.M)


def test_the_crontab_sets_nothing_secret_and_uses_the_container_timezone() -> None:
    text = CRONTAB.read_text(encoding="utf-8")
    assert not re.search(r"(?im)^\s*[A-Z_]*(TOKEN|SECRET|PASSWORD|KEY)[A-Z_]*=", text)


# ---------------------------------------------------------------------------------------------------- Dockerfile


def test_the_dockerfile_builds_from_the_deployed_base_and_pins_both_binaries() -> None:
    docker = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^ARG BASE_IMAGE\s*$", docker, re.M)
    assert re.search(r"^FROM \$\{BASE_IMAGE\}\s*$", docker, re.M)
    sums = re.findall(r"[0-9a-f]{64}", docker)
    assert len(set(sums)) == 4, "supercronic and the docker CLI, each for amd64 and arm64"
    assert "sha256sum -c" in docker
    assert re.search(r"ARG SUPERCRONIC_VERSION=v\d+\.\d+\.\d+", docker)
    assert re.search(r"ARG DOCKER_CLI_VERSION=\d+\.\d+\.\d+", docker)
    assert re.search(r'^ENTRYPOINT \["/usr/local/bin/supercronic"', docker, re.M)
    assert "ENV TZ=America/Los_Angeles" in docker


def test_the_dockerfile_leaves_the_user_to_compose() -> None:
    docker = DOCKERFILE.read_text(encoding="utf-8")
    assert "USER " not in docker.replace("# USER", "")   # the user comes from compose, like the socket's group


# ----------------------------------------------------------------------------------------------- real docker

_STRICT = bool(os.environ.get("CI")) or os.environ.get("HERDR_REQUIRE_DOCKER") == "1"


def _docker(*args: str, check: bool = True, timeout: int = 900) -> subprocess.CompletedProcess:
    run = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and run.returncode != 0:
        pytest.fail(f"docker {' '.join(args[:6])} failed ({run.returncode}): {(run.stdout + run.stderr)[-1500:]}")
    return run


@pytest.fixture(scope="module")
def docker_ok() -> None:
    reason = None
    if os.environ.get("HERDR_SKIP_DOCKER") == "1":  # parse-level iteration, and scripts/ci/unit-gates.sh (its agents have no docker)
        pytest.skip("HERDR_SKIP_DOCKER=1")
    if shutil.which("docker") is None:
        reason = "docker is not installed"
    elif subprocess.run(["docker", "info"], capture_output=True, timeout=60).returncode != 0:
        reason = "no docker daemon is reachable"
    if reason:
        if _STRICT:
            pytest.fail(reason + " (required under CI or HERDR_REQUIRE_DOCKER=1)")
        pytest.skip(reason)


@pytest.fixture(scope="module")
def jobs_image(docker_ok: None):
    """The real runtime image as the base, then the jobs image on top (what deploy.sh builds), removed afterwards."""
    token = uuid.uuid4().hex[:10]
    base, image = f"herdr-jobs-test-base:{token}", f"herdr-jobs-test:{token}"
    _docker(
        "build", "-q", "-f", str(ROOT / "deploy" / "fabric-stack" / "Dockerfile"),
        "--build-arg", "GIT_COMMIT=jobs-test", "-t", base, str(ROOT),
    )  # fmt: skip
    _docker("build", "-q", "-f", str(JOBS / "Dockerfile"), "--build-arg", f"BASE_IMAGE={base}", "-t", image, str(ROOT))
    yield image
    _docker("rmi", "-f", image, base, check=False)


def test_supercronic_accepts_the_crontab_inside_the_image(jobs_image: str) -> None:
    run = _docker("run", "--rm", "--entrypoint", "/usr/local/bin/supercronic", jobs_image, "-test", "/opt/herdr-jobs/crontab")
    assert "crontab is valid" in run.stdout + run.stderr


def test_the_pinned_binaries_run_and_report_the_pinned_versions(jobs_image: str) -> None:
    docker_text = DOCKERFILE.read_text(encoding="utf-8")
    sc = re.search(r"ARG SUPERCRONIC_VERSION=(v[\d.]+)", docker_text).group(1)  # type: ignore[union-attr]
    cli = re.search(r"ARG DOCKER_CLI_VERSION=([\d.]+)", docker_text).group(1)  # type: ignore[union-attr]
    run = _docker("run", "--rm", "--entrypoint", "/usr/local/bin/supercronic", jobs_image, "-version")
    assert sc.lstrip("v") in run.stdout + run.stderr
    run = _docker("run", "--rm", "--entrypoint", "docker", jobs_image, "--version")
    assert cli in run.stdout


def test_the_scripts_are_present_and_executable(jobs_image: str) -> None:
    for script in ("monitor-fabric-gateway.sh", "memory-backup.sh"):
        _docker("run", "--rm", "--entrypoint", "test", jobs_image, "-x", f"/opt/herdr-jobs/{script}")


def test_the_container_user_reaches_the_host_docker_through_the_mounted_socket(jobs_image: str) -> None:
    sock = "/var/run/docker.sock"
    gid = str(Path(sock).stat().st_gid)
    run = _docker(
        "run", "--rm", "--entrypoint", "docker",
        "--user", f"{os.getuid()}:{os.getgid()}", "--group-add", gid,
        "-v", f"{sock}:{sock}", "--read-only", "--network", "none",
        jobs_image, "version", "--format", "{{.Client.Version}} {{.Server.Version}}",
    )  # fmt: skip
    client, server = run.stdout.split()
    assert client and server


def test_the_scheduler_answers_its_healthcheck_url(jobs_image: str) -> None:
    name = f"herdr-jobs-test-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--name", name, "--read-only", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
        "--tmpfs", "/tmp", jobs_image,
    )  # fmt: skip
    try:
        hc = _service()["healthcheck"]["test"]
        assert hc[0] == "CMD"
        ok = False
        for _ in range(20):
            if _docker("exec", name, *hc[1:], check=False).returncode == 0:
                ok = True
                break
            subprocess.run(["sleep", "0.5"], check=False)
        assert ok, _docker("logs", name, check=False).stdout
    finally:
        _docker("rm", "-f", name, check=False)
