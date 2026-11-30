"""deploy.sh and the herdr-jobs container: the overlay, the build, the variables, the mounts, and no systemd timer beside it.

Nothing starts a container: deploy.sh runs with the stub docker of test_deploy_scripts.py (the same harness the artifact host and
share tests use); the real-Docker checks live in test_jobs_container.py."""

from __future__ import annotations

import grp
import importlib.util
import os
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("_jobs_deploy_harness", ROOT / "tests" / "test_deploy_scripts.py")
assert _spec and _spec.loader
_ds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ds)
env = _ds.env
candidate_ref = _ds.candidate_ref


def _log(e) -> list[str]:
    return e["log"].read_text().splitlines()


def test_dry_run_validates_the_overlay_and_says_what_it_would_do_without_touching_the_host(env) -> None:
    before = _ds._home_files(env)
    r = _ds.deploy(env, "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-jobs: would build herdr-jobs:" in r.stdout and "NO systemd backup timer" in r.stdout
    assert "herdr-jobs" in r.stdout.split("would build herdr-engineering:")[1]
    assert _ds._home_files(env) == before
    calls = [ln for ln in _log(env) if " config -q" in ln]
    assert calls and "compose.jobs.yaml" in calls[0]
    assert not any(ln.startswith("docker build") for ln in _log(env))


def test_a_real_deploy_builds_the_jobs_image_on_the_engineering_image_and_brings_it_up(env) -> None:
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    log = _log(env)
    builds = [i for i, ln in enumerate(log) if ln.startswith("docker build")]
    eng = next(i for i in builds if "-t herdr-engineering:" in log[i])
    jobs = next(i for i in builds if "-t herdr-jobs:" in log[i])
    assert eng < jobs, "the jobs image is built on the engineering image, so after it"
    tag = log[jobs].split("-t herdr-jobs:")[1].split()[0]
    assert f"--build-arg BASE_IMAGE=herdr-engineering:{tag}" in log[jobs]
    assert "-f " in log[jobs] and "deploy/control-plane/jobs/Dockerfile" in log[jobs]
    ups = [ln for ln in log if " up -d " in ln and "herdr-jobs" in ln.split(" up -d ")[1]]
    assert ups and all("compose.jobs.yaml" in ln for ln in ups)
    assert "herdr-jobs" in r.stdout.split("ok: ")[1]


def test_compose_gets_the_host_users_ids_home_and_the_socket_group(env) -> None:
    assert _ds.deploy(env).returncode == 0
    line = next(ln for ln in _log(env) if ln.startswith("jobsenv "))
    sock = Path("/var/run/docker.sock")
    gid = sock.stat().st_gid if sock.exists() else grp.getgrnam("docker").gr_gid
    assert line == f"jobsenv uid={os.getuid()} gid={os.getgid()} home={env['home']} dockergid={gid}"


def test_the_bind_mounted_directories_exist_and_the_backup_ones_are_private(env) -> None:
    assert _ds.deploy(env).returncode == 0
    home = env["home"]
    state = home / ".local/share/herdr-engineering/state"
    assert state.is_dir()
    for d in (
        home / ".local/share/herdr-engineering/backups/control-plane",
        home / ".local/share/herdr-memory/backups",
    ):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_no_systemd_backup_timer_is_installed_beside_the_jobs_container(env) -> None:
    assert _ds.deploy(env).returncode == 0
    assert not any("systemctl" in ln and "backup" in ln for ln in _log(env))
    assert not list((env["home"] / ".config/systemd/user").glob("herdr-*backup*")) if (
        env["home"] / ".config/systemd/user"
    ).exists() else True
