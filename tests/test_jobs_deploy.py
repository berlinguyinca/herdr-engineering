"""deploy.sh and the herdr-jobs container: the overlay, the build, the variables, the mounts, and no systemd timer beside it.

Nothing starts a container: deploy.sh runs with the stub docker of test_deploy_scripts.py (the same harness the artifact host and
share tests use); the real-Docker checks live in test_jobs_container.py."""

from __future__ import annotations

import importlib.util
import os
import re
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
    "herdr-ci-report-relay.timer",
)


def _systemctl(env, present: tuple[str, ...], fail_disable: bool = False, disabled: tuple[str, ...] = ()) -> None:
    """A systemctl shim (a stub executable, like the other deploy tests use): logs each call; `cat UNIT` succeeds for `present`."""
    log = env["log"]
    (env["home"] / ".ssh").mkdir(exist_ok=True)   # with a key the container can run the pipelines sync, so its host timer is retired
    (env["home"] / ".ssh/id_ed25519").write_text("k")
    key = env["home"] / ".config/herdr-engineering/ci-report-relay.env"   # with a key file the container can run the CI report relay
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("HERDR_ENGINEERING_API_KEY=placeholder-for-test\n")
    key.chmod(0o600)
    body = f"""echo "systemctl $*" >> {log}
case "$*" in
  "--user cat "*) case " {' '.join(present)} " in *" $3 "*) exit 0 ;; *) echo "No files found for $3." >&2; exit 1 ;; esac ;;
  "--user disable --now "*) {'exit 1' if fail_disable else 'exit 0'} ;;
  "--user is-enabled "*) case " {' '.join(disabled)} " in *" $3 "*) exit 1 ;; *) exit 0 ;; esac ;;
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
    assert (env["home"] / ".local/state/herdr-jobs/retired-timers/herdr-ci-report-relay.timer").exists(), "a rollback may restore it"
    stop = log.index("systemctl --user stop herdr-ci-report-relay.service")   # a host run in flight ends before the container's
    assert stop > log.index("systemctl --user disable --now herdr-ci-report-relay.timer")


def test_the_pipelines_timer_is_kept_when_the_container_has_no_ssh_key(env) -> None:
    _systemctl(env, UNITS)
    (env["home"] / ".ssh/id_ed25519").unlink()
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-pipelines-sync.timer" not in _disables(env)
    assert "keeping herdr-pipelines-sync.timer enabled" in r.stderr
    assert len(_disables(env)) == 6   # the relay needs the ssh key too, so it stays as well


def test_the_ci_report_relay_timer_is_kept_when_the_container_has_no_key_file(env) -> None:
    _systemctl(env, UNITS)
    (env["home"] / ".config/herdr-engineering/ci-report-relay.env").write_text("")
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-ci-report-relay.timer" not in _disables(env)
    assert "leaving herdr-ci-report-relay.timer as it is" in r.stderr
    assert len(_disables(env)) == 7


def test_the_ci_report_relay_timer_is_kept_when_the_container_has_no_ssh_key(env) -> None:
    _systemctl(env, UNITS)
    (env["home"] / ".ssh/id_ed25519").unlink()
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-ci-report-relay.timer" not in _disables(env)
    assert "leaving herdr-ci-report-relay.timer as it is" in r.stderr


def test_the_ci_report_relay_timer_is_kept_when_the_container_cannot_reach_the_control_plane(env) -> None:
    # the jobs container sits on its own bridge with Docker's DNS: if the relay's control-plane URL does not answer from INSIDE
    # it (curl's 000: no name, no route), the host timer is the only relay that works, so it stays
    _systemctl(env, UNITS)
    env["env"]["STUB_JOBS_CP_CODE"] = "000"
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-ci-report-relay.timer" not in _disables(env)
    assert "cannot reach http://dev.lan" in r.stderr
    assert "leaving herdr-ci-report-relay.timer as it is" in r.stderr
    assert len(_disables(env)) == 7
    assert any(ln.startswith("docker exec herdr-jobs curl") and "http://dev.lan/" in ln for ln in _log(env))


def test_the_ci_report_relay_timer_is_kept_when_the_container_cannot_read_hive_over_ssh(env) -> None:
    _systemctl(env, UNITS)
    env["env"]["STUB_JOBS_HIVE_RC"] = "255"   # ssh's own failure status: no alias, key, known_hosts entry or route
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-ci-report-relay.timer" not in _disables(env)
    assert "over ssh hive" in r.stderr and "leaving herdr-ci-report-relay.timer as it is" in r.stderr
    log = env["log"].read_text()   # the probe's script spans several lines of the docker log
    assert "docker exec herdr-jobs sh -c" in log
    assert 'hive "timeout 20 test -d $1"' in log, "read-only, and capped on Hive"


def test_the_ci_report_relay_timer_is_kept_when_the_key_file_holds_no_usable_key(env) -> None:
    _systemctl(env, UNITS)
    env["env"]["STUB_JOBS_KEY_RC"] = "1"   # e.g. the file sets only HERDR_ENGINEERING_CONTROL_PLANE
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-ci-report-relay.timer" not in _disables(env)
    assert "holds no usable key" in r.stderr
    assert "docker exec herdr-jobs python3 -c" in env["log"].read_text()


def _stamp(env):
    return env["home"] / ".local/state/herdr-jobs/retired-timers/herdr-ci-report-relay.timer"


def test_a_relay_timer_the_operator_left_off_gets_no_stamp_even_when_every_check_passes(env) -> None:
    _systemctl(env, UNITS, disabled=("herdr-ci-report-relay.timer",))
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _stamp(env).exists(), "a later failed check or rollback must not switch on what the operator left off"
    assert "herdr-ci-report-relay.timer" in _disables(env), "the already-disabled timer still gets `disable --now` (harmless, pinned)"
    assert not any(ln.startswith("systemctl --user enable") and "herdr-ci-report-relay" in ln for ln in _log(env))


def test_an_unwritable_stamp_keeps_the_relay_timer_and_the_deploy_succeeds(env) -> None:
    _systemctl(env, UNITS)
    _stamp(env).parent.parent.mkdir(parents=True, exist_ok=True)
    _stamp(env).parent.write_text("not a directory")
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "herdr-ci-report-relay.timer" not in _disables(env)
    assert "could not record" in r.stderr


def test_a_relay_timer_an_earlier_deploy_disabled_comes_back_when_the_container_cannot_relay(env) -> None:
    _systemctl(env, UNITS, disabled=("herdr-ci-report-relay.timer",))
    _stamp(env).parent.mkdir(parents=True)
    _stamp(env).write_text("")
    env["env"]["STUB_JOBS_HIVE_RC"] = "255"
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "systemctl --user enable --now herdr-ci-report-relay.timer" in _log(env)
    assert "re-enabled timer: herdr-ci-report-relay.timer" in r.stdout
    assert not _stamp(env).exists()


def test_a_relay_timer_the_operator_left_off_stays_off_when_the_container_cannot_relay(env) -> None:
    _systemctl(env, UNITS, disabled=("herdr-ci-report-relay.timer",))
    env["env"]["STUB_JOBS_HIVE_RC"] = "255"
    r = _ds.deploy(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any("herdr-ci-report-relay.timer" in ln and (" enable " in ln or " disable " in ln) for ln in _log(env))
    assert "leaving herdr-ci-report-relay.timer as it is" in r.stderr


def test_the_ci_report_relay_probe_uses_the_wrappers_control_plane_url() -> None:
    root = Path(__file__).resolve().parents[1]
    wrapper = (root / "deploy/control-plane/jobs/ci-report-relay.sh").read_text()
    deploy = (root / "deploy/control-plane/deploy.sh").read_text()
    assert "--control-plane http://dev.lan " in wrapper
    assert "CI_RELAY_CONTROL_PLANE=http://dev.lan" in deploy
    source = re.search(r"^CI_RELAY_SOURCE_DIR=(\S+)$", deploy, re.M).group(1)
    assert f"--source-dir {source} " in wrapper


def test_the_ci_report_relay_state_dir_is_private_and_an_absent_key_becomes_an_empty_placeholder(env) -> None:
    assert _ds.deploy(env).returncode == 0
    home = env["home"]
    state = home / ".local/state/herdr-jobs/ci-report-relay"
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    placeholder = home / ".local/share/herdr-engineering/jobs-placeholder/ci-relay-key"
    assert placeholder.is_file() and placeholder.stat().st_size == 0


def test_the_first_deploy_seeds_only_the_relays_checkpoint_file_keeping_its_mode(env) -> None:
    host = env["home"] / ".local/state/herdr-ci-report-relay"
    host.mkdir(parents=True, mode=0o700)
    (host / "checkpoint.json").write_text('{"version":1,"reports":{}}')
    (host / "checkpoint.json").chmod(0o600)
    (host / ".checkpoint.json.tmp123").write_text("partial")
    assert _ds.deploy(env).returncode == 0
    seeded = env["home"] / ".local/state/herdr-jobs/ci-report-relay"
    assert sorted(p.name for p in seeded.iterdir()) == ["checkpoint.json"]
    assert stat.S_IMODE((seeded / "checkpoint.json").stat().st_mode) == 0o600
    assert (seeded / "checkpoint.json").read_text() == '{"version":1,"reports":{}}'


def test_a_present_key_file_is_the_mount_source_and_no_placeholder_is_made(env) -> None:
    key = env["home"] / ".config/herdr-engineering/ci-report-relay.env"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("HERDR_ENGINEERING_API_KEY=placeholder-for-test\n")
    key.chmod(0o600)
    assert _ds.deploy(env).returncode == 0
    assert not (env["home"] / ".local/share/herdr-engineering/jobs-placeholder/ci-relay-key").exists()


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


def test_the_container_relay_gets_a_one_time_copy_of_the_host_relays_checkpoints(env) -> None:
    # its own directory, never the host timer's; seeded once so its first run does not re-post every report on Hive
    host = env["home"] / ".local/state/herdr-ci-report-relay"
    host.mkdir(parents=True, mode=0o700)
    (host / "checkpoint.json").write_text('{"seen": 1}')
    assert _ds.deploy(env).returncode == 0
    own = env["home"] / ".local/state/herdr-jobs/ci-report-relay"
    assert (own / "checkpoint.json").read_text() == '{"seen": 1}'
    (host / "checkpoint.json").write_text('{"seen": 2}')   # a later deploy never overwrites the container's own progress
    (own / "checkpoint.json").write_text('{"seen": 9}')
    assert _ds.deploy(env).returncode == 0
    assert (own / "checkpoint.json").read_text() == '{"seen": 9}'
    assert (host / "checkpoint.json").read_text() == '{"seen": 2}', "the host relay's directory is never touched"
