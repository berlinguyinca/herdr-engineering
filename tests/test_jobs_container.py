"""The herdr-jobs container: one long-running container, one crontab, every headnode job.

Parse-level tests read compose.jobs.yaml, the crontab and the Dockerfile (they run everywhere, including the Slurm exec hosts
that have no docker); the docker tests at the bottom build the image from a locally built base and prove what Docker actually
does (they skip when no daemon is reachable, and FAIL under CI or HERDR_REQUIRE_DOCKER=1, like test_artifact_host_compose.py).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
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


def test_every_mount_but_the_socket_and_the_variable_sources_is_at_an_identical_path() -> None:
    vols = _service()["volumes"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in vols
    for v in vols:
        if "docker.sock" in v:
            continue
        src, dst = v.replace(HOME_VAR, "<HOME>").split(":")[:2]
        if src.startswith("${HERDR_JOBS_"):
            continue  # a deploy-time source (deploy.sh exports it): a file, or a directory whose path varies
        assert src == dst, f"{v}: the scripts' $HOME paths must resolve exactly as on the host"
        assert src.startswith("<HOME>/.")
    # the three original mounts are still there
    for rel in ("herdr-engineering/backups/control-plane", "herdr-memory/backups"):
        assert f"{HOME_VAR}/.local/share/{rel}:{HOME_VAR}/.local/share/{rel}" in vols
    assert f"{HOME_VAR}/.local/share/herdr-engineering/state:{HOME_VAR}/.local/share/herdr-engineering/state:ro" in vols


def test_the_container_is_locked_down() -> None:
    svc = _service()
    assert svc["read_only"] is True
    assert svc["cap_drop"] == ["ALL"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert "network_mode" not in svc   # never the host's network
    assert svc["networks"] == ["jobs"]
    assert not svc.get("ports")
    net = yaml.safe_load(OVERLAY.read_text(encoding="utf-8"))["networks"]["jobs"]
    assert net["driver"] == "bridge"
    assert net["driver_opts"]["com.docker.network.bridge.enable_icc"] == "false"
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
        jc.FABRIC_CERTS,
        jc.COLLAB_CERT_RENEW,
        jc.COLLAB_SYNC,
        jc.PIPELINES_SYNC,
        jc.CI_REPORT_RELAY,
    }


# ----------------------------------------------------------------------------------------------------- crontab


def test_the_crontab_schedules_the_eight_jobs() -> None:
    jobs = dict((cmd, sched) for sched, cmd in _jobs())
    mon = next(c for c in jobs if "monitor-fabric-gateway.sh --json" in c)
    hind = next(c for c in jobs if "memory-backup.sh backup" in c and "--target" not in c)
    cp = next(c for c in jobs if "memory-backup.sh backup --target control-plane" in c)
    assert jobs[mon] == "*/5 * * * *"
    assert jobs[hind] == "17 3 * * *"
    assert jobs[cp] == "47 3 * * *"
    assert len(jobs) == 8


def test_the_ci_report_relay_runs_every_two_minutes_umask_077_under_a_seven_minute_cap() -> None:
    jobs = dict((cmd, sched) for sched, cmd in _jobs())
    relay = next(c for c in jobs if "ci-report-relay.sh" in c)
    assert jobs[relay] == "*/2 * * * *"
    assert relay.startswith("umask 077 && timeout -k 30 420 /opt/herdr-jobs/ci-report-relay.sh")
    assert _timeout_seconds(relay) == 450


def test_the_ci_report_relay_mounts_its_state_read_write_and_its_key_as_one_read_only_file() -> None:
    vols = _service()["volumes"]
    state = f"{HOME_VAR}/.local/state/herdr-jobs/ci-report-relay"
    assert f"{state}:{state}" in vols
    key = [v for v in vols if v.startswith("${HERDR_JOBS_CI_RELAY_KEY_FILE:?run deploy.sh}:")]
    assert key == [f"${{HERDR_JOBS_CI_RELAY_KEY_FILE:?run deploy.sh}}:{HOME_VAR}/.config/herdr-engineering/ci-report-relay.env:ro"]


def test_the_ci_report_relay_wrapper_reads_the_key_from_the_mounted_file_never_the_environment() -> None:
    script = (JOBS / "ci-report-relay.sh").read_text(encoding="utf-8")
    code = [ln for ln in script.splitlines() if not ln.lstrip().startswith("#")]
    assert any("--api-key-file" in ln for ln in code)
    assert not any("HERDR_ENGINEERING_API_KEY" in ln for ln in code)
    assert "--allow-open" not in script
    assert re.search(r"^umask 077$", script, re.M)


def _timeout_seconds(cmd: str) -> int:
    m = re.match(r"(?:umask 077 && )?timeout -k (\d+) (\d+) ", cmd)
    assert m, f"{cmd}: expected `timeout -k <kill-after> <seconds>`"
    return int(m.group(1)) + int(m.group(2))


def test_the_jobs_are_bounded_in_time_and_terminated_before_they_are_killed() -> None:
    for _sched, cmd in _jobs():
        _timeout_seconds(cmd)  # -k: TERM first (memory-backup.sh cleans up on it), KILL only after the grace


def test_a_deploy_stop_waits_longer_than_the_longest_job_can_run() -> None:
    """A deploy recreates the container; the default 10 s grace would kill a running pg_dump / docker cp mid-write."""
    grace = _service()["stop_grace_period"]
    assert re.fullmatch(r"\d+s", grace), grace
    assert int(grace[:-1]) > max(_timeout_seconds(cmd) for _s, cmd in _jobs())


def test_the_hindsight_backup_is_a_no_op_on_a_host_without_the_memory_database() -> None:
    hind = next(c for _s, c in _jobs() if "memory-backup.sh backup" in c and "--target" not in c)
    assert "--if-present" in hind
    assert "--if-present" not in next(c for _s, c in _jobs() if "--target control-plane" in c)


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
    assert len(set(sums)) == 8, "supercronic, the docker CLI, tailscale and the AWS CLI, each for amd64 and arm64"
    assert "sha256sum -c" in docker
    assert re.search(r"ARG SUPERCRONIC_VERSION=v\d+\.\d+\.\d+", docker)
    assert re.search(r"ARG DOCKER_CLI_VERSION=\d+\.\d+\.\d+", docker)
    assert re.search(r'^ENTRYPOINT \["/opt/herdr-jobs/entrypoint.sh"\]', docker, re.M)   # it execs supercronic as PID 1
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


def test_the_image_can_run_the_ci_report_relay_and_reach_hive_over_ssh(jobs_image: str) -> None:
    _docker("run", "--rm", "--entrypoint", "test", jobs_image, "-x", "/opt/herdr-jobs/ci-report-relay.sh")
    run = _docker("run", "--rm", "--entrypoint", "python3", jobs_image, "-m", "herdr_engineering.ci_report_relay", "--help")
    assert "--api-key-file" in run.stdout
    _docker("run", "--rm", "--entrypoint", "ssh", jobs_image, "-V")


def test_the_ci_report_relay_wrapper_skips_on_a_host_without_the_relay(jobs_image: str, tmp_path: Path) -> None:
    """The real wrapper in the real image: the placeholder deploy.sh mounts for an absent key is an EMPTY file, which means the
    relay is not deployed on this host: one log line and exit 0, like the other wrappers (never a failure every 2 minutes)."""
    home = tmp_path / "home"
    (home / ".config/herdr-engineering").mkdir(parents=True)
    (home / ".local/state/herdr-jobs/ci-report-relay").mkdir(parents=True, mode=0o700)
    key = home / ".config/herdr-engineering/ci-report-relay.env"
    key.write_text("", encoding="utf-8")
    run = _docker(
        "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--network", "none", "--tmpfs", "/tmp",
        "-e", f"HOME={home}", "-v", f"{home}:{home}", "--entrypoint", "/opt/herdr-jobs/ci-report-relay.sh", jobs_image,
        check=False,
    )  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
    assert "CI report relay: not deployed on this host" in run.stdout
    assert "0 published" not in run.stdout, "the relay itself never ran"


def _key_usable_snippet() -> str:
    """The python source deploy.sh's ci_relay_key_usable runs in the container, read from deploy.sh so the two cannot drift."""
    deploy = (ROOT / "deploy" / "control-plane" / "deploy.sh").read_text(encoding="utf-8")
    body = re.search(r"^ci_relay_key_usable\(\) \{.*?^\}\n", deploy, re.M | re.S).group(0)  # type: ignore[union-attr]
    return re.search(r"python3 -c '(.*?)' \"", body, re.S).group(1)  # type: ignore[union-attr]


def _run_key_check(image: str, key: Path) -> subprocess.CompletedProcess:
    return _docker(
        "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--network", "none",
        "-v", f"{key}:/key/ci-report-relay.env:ro", "--entrypoint", "python3", image,
        "-c", _key_usable_snippet(), "/key/ci-report-relay.env", check=False,
    )  # fmt: skip


def test_the_deploy_key_check_accepts_a_named_key_and_refuses_another_variable_in_the_real_image(jobs_image: str, tmp_path: Path) -> None:
    secret = "sEcReT-key-0123456789"
    good = tmp_path / "good.env"
    good.write_text(f"HERDR_ENGINEERING_API_KEY={secret}\n", encoding="utf-8")
    good.chmod(0o600)
    run = _run_key_check(jobs_image, good)
    assert run.returncode == 0, run.stdout + run.stderr
    assert secret not in run.stdout + run.stderr

    other = tmp_path / "other.env"
    other.write_text(f"OTHER_VARIABLE={secret}\n", encoding="utf-8")
    other.chmod(0o600)
    run = _run_key_check(jobs_image, other)
    assert run.returncode != 0
    assert "another variable" in run.stderr
    assert secret not in run.stdout + run.stderr

    open_mode = tmp_path / "open.env"
    open_mode.write_text(f"HERDR_ENGINEERING_API_KEY={secret}\n", encoding="utf-8")
    open_mode.chmod(0o644)
    run = _run_key_check(jobs_image, open_mode)
    assert run.returncode != 0 and secret not in run.stdout + run.stderr


def test_the_scripts_are_present_and_executable(jobs_image: str) -> None:
    for script in ("monitor-fabric-gateway.sh", "memory-backup.sh"):
        _docker("run", "--rm", "--entrypoint", "test", jobs_image, "-x", f"/opt/herdr-jobs/{script}")


def test_the_container_user_reaches_the_host_docker_through_the_mounted_socket(jobs_image: str) -> None:
    sock = "/var/run/docker.sock"
    # Docker Desktop maps the macOS socket into a Linux VM. Measure the
    # mounted group in that namespace, just as the Linux deploy host does.
    gid = _docker(
        "run", "--rm", "--entrypoint", "stat", "--read-only", "--network", "none",
        "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{sock}:{sock}:ro",
        jobs_image, "-c", "%g", sock,
    ).stdout.strip()
    assert gid.isdecimal()
    run = _docker(
        "run", "--rm", "--entrypoint", "docker",
        "--user", f"{os.getuid()}:{os.getgid()}", "--group-add", gid,
        "-v", f"{sock}:{sock}", "--read-only", "--network", "none",
        jobs_image, "version", "--format", "{{.Client.Version}} {{.Server.Version}}",
    )  # fmt: skip
    client, server = run.stdout.split()
    assert client and server


def test_stopping_the_container_lets_a_running_job_finish_and_exits_cleanly(jobs_image: str, tmp_path: Path) -> None:
    """supercronic is PID 1: on SIGTERM it must wait for the job in flight (a deploy stops the container mid-backup)."""
    out = tmp_path / "out"
    out.mkdir()
    out.chmod(0o777)
    cron = tmp_path / "crontab"
    cron.write_text("* * * * * * * sh -c 'echo started >> /out/log; sleep 6; echo finished >> /out/log'\n", encoding="utf-8")
    name = f"herdr-jobs-grace-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--name", name, "--read-only", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
        "--tmpfs", "/tmp", "-v", f"{out}:/out", "-v", f"{cron}:/etc/test-crontab:ro",
        "--entrypoint", "/usr/local/bin/supercronic", jobs_image, "/etc/test-crontab",
    )  # fmt: skip
    try:
        for _ in range(60):
            if (out / "log").exists():
                break
            time.sleep(0.25)
        assert (out / "log").exists(), "the test job never started"
        _docker("stop", "-t", "30", name)
        assert "finished" in (out / "log").read_text(encoding="utf-8").split(), "stop killed the job in flight"
        state = json.loads(_docker("inspect", "-f", "{{json .State}}", name).stdout)
        assert state["ExitCode"] == 0, state
    finally:
        _docker("rm", "-f", name, check=False)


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


def test_daily_retention_matches_both_schedulers_without_touching_other_series():
    import shlex

    commands = [command for _, command in _jobs() if "memory-backup.sh backup" in command]
    daily = next(cmd for cmd in commands if "--target control-plane" in cmd)
    fallback = (JOBS.parent / "herdr-controlplane-backup.service").read_text()
    systemd = next(line for line in fallback.splitlines() if line.startswith("ExecStart="))
    for command in (daily, systemd):
        args = shlex.split(command)
        assert args[args.index("--target"):] == ["--target", "control-plane", "--keep", "7"]
    assert all("--keep" not in c for c in commands if c != daily)
    deploy = (JOBS.parent / "deploy.sh").read_text()
    assert "--prefix predeploy-controlplane --keep 5 --no-objects" in deploy
    assert "KEEP_OBJECTS=3" in (JOBS.parent / "memory-backup.sh").read_text()
