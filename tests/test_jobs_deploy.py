"""deploy.sh and the herdr-jobs container: the overlay, the build, the variables, the mounts, and no systemd timer beside it.

Nothing starts a container: deploy.sh runs with the stub docker of test_deploy_scripts.py (the same harness the artifact host and
share tests use); the real-Docker checks live in test_jobs_container.py."""

from __future__ import annotations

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
    gid = Path(env["env"]["HERDR_JOBS_DOCKER_SOCK"]).stat().st_gid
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
    assert not any(ln.startswith("systemctl") and "backup" in ln and "enable" in ln for ln in _log(env))
    assert not list((env["home"] / ".config/systemd/user").glob("herdr-*backup*")) if (
        env["home"] / ".config/systemd/user"
    ).exists() else True


# ------------------------------------------------------------------------------------------------ the docker socket (finding 3)


def test_a_host_without_a_docker_socket_fails_the_deploy_instead_of_guessing_a_group(env) -> None:
    """With no socket, compose would create the bind-mount source /var/run/docker.sock as a root-owned DIRECTORY."""
    env["env"]["HERDR_JOBS_DOCKER_SOCK"] = str(env["tmp"] / "no-such.sock")
    r = _ds.deploy(env)
    assert r.returncode != 0
    assert "docker socket" in r.stderr and "no-such.sock" in r.stderr
    assert not any(" up " in ln for ln in _log(env)), "nothing may be started before the check"


def test_a_regular_file_or_directory_is_not_a_docker_socket(env) -> None:
    (env["tmp"] / "dir.sock").mkdir()
    env["env"]["HERDR_JOBS_DOCKER_SOCK"] = str(env["tmp"] / "dir.sock")
    r = _ds.deploy(env, "--dry-run")
    assert r.returncode != 0 and "docker socket" in r.stderr


# ------------------------------------------------------------------------------------------------ dry-run text (finding 7)


def test_dry_run_does_not_promise_a_backup_timer_beside_the_jobs_container(env) -> None:
    r = _ds.deploy(env, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "herdr-controlplane-backup timer" not in r.stdout
    assert "install NO systemd backup timer" in r.stdout
    assert "would dump the control-plane database before the migration" in r.stdout
    assert "superseded" in r.stdout and "herdr-gateway-monitor.timer" in r.stdout


def test_the_timer_text_is_printed_only_when_there_is_no_jobs_container() -> None:
    # JOBS=0 path is the old behaviour; exercised through the text only when the overlay is absent
    text = (ROOT / "deploy/control-plane/deploy.sh").read_text()
    assert """$([ "$JOBS" = 0 ] && echo ' and, after the deploy, install the herdr-controlplane-backup timer')""" in text


# ------------------------------------------------------------------------------------- retiring the superseded timers (finding 9)

UNITS = (
    "herdr-gateway-monitor.timer",
    "herdr-hindsight-backup.timer",
    "herdr-controlplane-backup.timer",
    "herdr-fabric-certs.timer",
    "herdr-collab-cert-renew.timer",
    "herdr-collab-sync.timer",
    "herdr-pipelines-sync.timer",
)


def _systemctl(env, present: tuple[str, ...], fail_disable: bool = False) -> None:
    """A systemctl shim (a stub executable, like the other deploy tests use): logs each call; `cat UNIT` succeeds for `present`."""
    log = env["log"]
    (env["home"] / ".ssh").mkdir(exist_ok=True)   # with a key the container can run the pipelines sync, so its host timer is retired
    (env["home"] / ".ssh/id_ed25519").write_text("k")
    body = f"""echo "systemctl $*" >> {log}
case "$*" in
  "--user cat "*) case " {' '.join(present)} " in *" $3 "*) exit 0 ;; *) echo "No files found for $3." >&2; exit 1 ;; esac ;;
  "--user disable --now "*) {'exit 1' if fail_disable else 'exit 0'} ;;
esac
exit 0"""
    _ds._shim(env, "systemctl", body)


def _disables(env) -> list[str]:
    return [ln.split()[-1] for ln in _log(env) if ln.startswith("systemctl --user disable --now ")]


def test_the_superseded_timers_are_disabled_after_the_container_is_up_and_healthy(env) -> None:
    _systemctl(env, UNITS)
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(_disables(env)) == sorted(UNITS)
    log = _log(env)
    last_up = max(i for i, ln in enumerate(log) if " up -d " in ln)
    assert all(i > last_up for i, ln in enumerate(log) if ln.startswith("systemctl --user disable")), "not before the container is up"
    for u in UNITS:
        assert f"disabled superseded timer: {u}" in r.stdout


def test_the_pipelines_timer_is_kept_when_the_container_has_no_ssh_key(env) -> None:
    _systemctl(env, UNITS)
    (env["home"] / ".ssh/id_ed25519").unlink()
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-pipelines-sync.timer" not in _disables(env)
    assert "keeping herdr-pipelines-sync.timer enabled" in r.stderr
    assert len(_disables(env)) == 6


def test_only_the_superseded_timers_that_exist_are_touched(env) -> None:
    _systemctl(env, ("herdr-hindsight-backup.timer",))
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _disables(env) == ["herdr-hindsight-backup.timer"]
    assert "disabled superseded timer: herdr-gateway-monitor.timer" not in r.stdout
    other = [ln for ln in _log(env) if ln.startswith("systemctl") and "disable" in ln]
    assert all(any(u in ln for u in UNITS) for ln in other), "never touch any other unit"


def test_a_failure_to_disable_a_timer_warns_and_does_not_fail_the_deploy(env) -> None:
    _systemctl(env, UNITS, fail_disable=True)
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: could not disable herdr-gateway-monitor.timer" in r.stderr


def test_a_deploy_whose_container_is_not_healthy_leaves_the_timers_alone(env) -> None:
    _systemctl(env, UNITS)
    env["env"]["STUB_CRASH"] = f"{_ds._head()}:herdr-jobs"
    r = _ds.deploy(env)
    assert r.returncode != 0 and "ok:" not in r.stdout
    assert _disables(env) == []


def test_a_dry_run_disables_nothing(env) -> None:
    _systemctl(env, UNITS)
    assert _ds.deploy(env, "--dry-run").returncode == 0
    assert _disables(env) == []


# ------------------------------------------------------------------------------------------------ rollback (finding 4)


def test_rolling_back_to_a_release_without_the_overlay_removes_the_jobs_container(env) -> None:
    _systemctl(env, UNITS)
    _full, prev_tag = _ds._seed_previous(env, _ds._layout_commit())
    env["env"]["STUB_CRASH"] = f"{_ds._head()}:herdr-cp-worker"
    r = _ds.deploy(env)
    assert r.returncode == 1, r.stdout + r.stderr
    log = _log(env)
    stop = next(i for i, ln in enumerate(log) if ln.startswith("docker stop") and "herdr-jobs" in ln)
    rm = next(i for i, ln in enumerate(log) if ln.startswith("docker rm") and "herdr-jobs" in ln)
    assert stop < rm, "stopped gracefully first, then removed"
    assert "removed the herdr-jobs container" in r.stdout
    assert _disables(env) == [], "a rolled-back deploy keeps the old release's timers"
