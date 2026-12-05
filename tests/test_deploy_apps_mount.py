"""The rollback apps mount of deploy.sh (TRANSITION): the real `apps_dir_usable`, `apps_mount_dir` and `compose_run`
bodies are cut out of the script and run under bash, with `docker` replaced by a shell function that prints the mount
variables. Needs bash and GNU `stat` only (no docker), so unlike test_compose_render.py it is never skipped."""
import os
import subprocess
from pathlib import Path

import pytest

CP = Path(__file__).resolve().parents[1] / "deploy" / "control-plane"
GNUBIN = "/opt/homebrew/opt/coreutils/libexec/gnubin"
SCRIPT = (CP / "deploy.sh").read_text()


def _body(name):
    start = SCRIPT.index(name + "() {")
    return SCRIPT[start:SCRIPT.index("\n}\n", start) + 3]


def _bash(tmp_path, setup, call):
    apps = tmp_path / "home" / ".config" / "herdr-engineering" / "apps"
    apps.parent.mkdir(parents=True)
    setup(apps)
    pipelines = tmp_path / "pipelines"
    pipelines.mkdir()
    prog = ('set -euo pipefail\n' + f'APPS_DIR="{apps}"; PIPELINES_DIR="{pipelines}"; COLLAB=0; FABRIC=0; ARTIFACT_HOST=0; JOBS=0; '
            'WEB_EGRESS_COMPOSE_ENABLED=0; ROLLBACK_IMAGES=""; GITHUB_APP_DIR=/x; FLEET_DIR=/x; LLM_DIR=/x; '
            'MEMORY_PRIVATE_EGRESS_CIDR=; WEB_EGRESS_GENERATION=0; PROJECT=p; APPS_MOUNT_DIR=""; APPS_DIR_UNUSABLE=0\n'
            'docker() { printf "%s|%s;" "$HERDR_CP_APPS_DIR" "$HERDR_CP_GOOGLE_DIR"; }\n'
            + _body("apps_dir_usable") + "\n" + _body("apps_mount_dir") + "\n" + _body("compose_run")
            + "\n" + (_body("guard_apps_dir_for_old_release") if "guard_apps_dir" in call else "") + "\n" + call + "\n")
    path = (GNUBIN + os.pathsep if os.path.isdir(GNUBIN) else "") + os.environ["PATH"]
    r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, timeout=30, env=dict(os.environ, PATH=path))
    return r, str(apps), str(pipelines)


# A deploying user whose uid is not the owner of the files the test made.
_FOREIGN_ID = f'id() {{ if [ "${{1:-}}" = -u ]; then echo {os.getuid() + 1}; else command id "$@"; fi; }}\n'


def _compose(tmp_path, setup, calls=1, env=""):
    r, apps, pipelines = _bash(tmp_path, setup, env + "compose_run /t /e tag sha config\n" * calls)
    assert r.returncode == 0, r.stderr
    pairs = [x.split("|") for x in r.stdout.split(";") if x]
    return pairs, apps, pipelines, r.stderr


def _good(apps, key=b"k" * 32):
    apps.mkdir()
    apps.chmod(0o700)
    (apps / "apps.key").write_bytes(key)
    (apps / "apps.key").chmod(0o600)


def test_a_safe_apps_dir_is_mounted_so_a_rollback_finds_apps_key(tmp_path):
    pairs, apps, _, err = _compose(tmp_path, _good)
    assert pairs == [[apps, apps]] and err == ""


def test_an_absent_apps_dir_falls_back_to_the_pipelines_dir(tmp_path):
    pairs, apps, pipelines, err = _compose(tmp_path, lambda a: None)
    assert pairs == [[pipelines, pipelines]] and not os.path.exists(apps) and err == ""


def test_the_old_google_dir_variable_is_exported_for_a_rollback_compose(tmp_path):
    pairs, _, pipelines, _ = _compose(tmp_path, lambda a: None)
    assert pairs[0][1] == pipelines != ""


def test_an_unusable_apps_dir_warns_once_per_deploy_not_once_per_compose_run(tmp_path):
    def loose(apps):
        _good(apps)
        apps.chmod(0o755)
    pairs, _, pipelines, err = _compose(tmp_path, loose, calls=3)
    assert [p[0] for p in pairs] == [pipelines] * 3
    assert err.count("not mounting") == 1 and err.count("0700") == 1 and "BEFORE rolling back" in err


def _refused(tmp_path, setup, fragment):
    pairs, _, pipelines, err = _compose(tmp_path, setup)
    assert pairs[0][0] == pipelines and fragment in err


def test_a_symlinked_apps_dir_is_refused(tmp_path):
    def link(apps):
        real = apps.parent / "real"
        real.mkdir(mode=0o700)
        apps.symlink_to(real)
    _refused(tmp_path, link, "real directory")


def test_an_apps_dir_with_the_wrong_mode_is_refused(tmp_path):
    def loose(apps):
        _good(apps)
        apps.chmod(0o755)
    _refused(tmp_path, loose, "0700")


@pytest.mark.parametrize("name", ["token.json", "appsXkey", "apps_key"])
def test_an_apps_dir_holding_other_files_is_refused(tmp_path, name):
    # "appsXkey" and "apps_key" match the pattern apps.key with "." as a wildcard; only the exact name may be there.
    def extra(apps):
        _good(apps)
        (apps / name).write_text("x")
    _refused(tmp_path, extra, name)


def test_an_apps_key_that_is_a_symlink_is_refused(tmp_path):
    def link(apps):
        apps.mkdir(mode=0o700)
        apps.chmod(0o700)
        target = apps.parent / "elsewhere"
        target.write_bytes(b"k" * 32)
        (apps / "apps.key").symlink_to(target)
    _refused(tmp_path, link, "regular file")


def test_an_apps_key_that_is_not_a_regular_file_is_refused(tmp_path):
    def directory(apps):
        apps.mkdir(mode=0o700)
        apps.chmod(0o700)
        (apps / "apps.key").mkdir()
    _refused(tmp_path, directory, "regular file")


def test_an_apps_key_with_the_wrong_mode_is_refused(tmp_path):
    def loose(apps):
        _good(apps)
        (apps / "apps.key").chmod(0o644)
    _refused(tmp_path, loose, "0600")


@pytest.mark.parametrize("size", [0, 31, 33])
def test_an_apps_key_of_the_wrong_size_is_refused(tmp_path, size):
    _refused(tmp_path, lambda apps: _good(apps, key=b"k" * size), "exactly 32 bytes")


def test_a_directory_owned_by_someone_else_is_refused(tmp_path):
    # chown needs root, so a shell function `id` stands in for a deploying user with another uid.
    r, apps, _ = _bash(tmp_path, _good, _FOREIGN_ID + 'apps_dir_usable')
    assert r.returncode == 1 and "must be owned by the deploying user" in r.stderr


def test_a_good_apps_dir_is_usable_for_its_owner(tmp_path):
    r, _, _ = _bash(tmp_path, _good, "apps_dir_usable")
    assert r.returncode == 0 and r.stderr == ""


def test_an_apps_dir_without_apps_key_is_refused(tmp_path):
    def empty(apps):
        apps.mkdir()
        apps.chmod(0o700)
    # apps_mount_dir treats an empty directory as absent (next test); the predicate itself still refuses it.
    r, _, _ = _bash(tmp_path, empty, "apps_dir_usable")
    assert r.returncode == 1 and "is missing" in r.stderr


def test_a_foreign_owned_apps_dir_falls_back_through_apps_mount_dir_and_compose_run(tmp_path):
    # chown needs root, so a shell function `id` stands in for a deploying user with another uid; deploy.sh has no test hook.
    pairs, _, pipelines, err = _compose(tmp_path, _good, calls=2, env=_FOREIGN_ID)
    assert [p[0] for p in pairs] == [pipelines] * 2
    assert err.count("must be owned by the deploying user") == 1 and err.count("not mounting") == 1


def test_a_filename_made_of_newlines_and_apps_key_does_not_pass_as_apps_key(tmp_path):
    def sneaky(apps):
        _good(apps)
        (apps / "apps.key\napps.key").write_text("x")
    _refused(tmp_path, sneaky, "must hold only apps.key")


def test_an_empty_apps_dir_left_by_an_older_deploy_falls_back_silently(tmp_path):
    # Older deploys created the directory (0700) without ever adding apps.key: there is no key to lose, so no warning.
    def empty(apps):
        apps.mkdir()
        apps.chmod(0o700)
    pairs, _, pipelines, err = _compose(tmp_path, empty, calls=2)
    assert [p[0] for p in pairs] == [pipelines] * 2 and err == ""


def test_an_empty_apps_dir_with_a_loose_mode_also_falls_back_silently(tmp_path):
    # Emptiness is decided before the 0700 rule: with no apps.key there is nothing to protect or lose, whatever the mode.
    def loose(apps):
        apps.mkdir()
        apps.chmod(0o755)
    pairs, _, pipelines, err = _compose(tmp_path, loose, calls=2)
    assert [p[0] for p in pairs] == [pipelines] * 2 and err == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 0000 directory anyway")
def test_an_unreadable_apps_dir_is_not_mistaken_for_an_empty_one(tmp_path):
    # find prints nothing for a directory it cannot read; that must not count as "empty" and skip the warning.
    made = []

    def unreadable(apps):
        _good(apps)
        apps.chmod(0o000)
        made.append(apps)
    try:
        pairs, _, pipelines, err = _compose(tmp_path, unreadable, calls=1)
    finally:
        for apps in made:
            apps.chmod(0o700)   # let pytest clean tmp_path up
    assert [p[0] for p in pairs] == [pipelines]
    assert err.count("not mounting") == 1


def test_an_apps_dir_holding_only_a_stray_file_still_warns(tmp_path):
    def stray(apps):
        apps.mkdir()
        apps.chmod(0o700)
        (apps / "notes").write_text("x")
    pairs, _, pipelines, err = _compose(tmp_path, stray)
    assert pairs[0][0] == pipelines and "must hold only apps.key" in err and err.count("not mounting") == 1


# The guard the deploy runs up front, before any host or database change, when its automatic rollback target is a
# pre-removal release (its compose.yaml still mounts HERDR_CP_APPS_DIR) and the operator's apps directory is unusable.
def _guard(tmp_path, setup, prev_compose):
    r, _, pipelines = _bash(tmp_path, setup, f'PREV_COMPOSE={prev_compose!r}\nguard_apps_dir_for_old_release\necho passed')
    return r


_PRE_REMOVAL = "volumes: HERDR_CP_APPS_DIR mounted at /etc/herdr/apps"
_POST_REMOVAL = "x-herdr-deploy-layout: 2"


def _loose(apps):
    _good(apps)
    apps.chmod(0o755)


def test_a_pre_removal_rollback_target_is_refused_up_front_when_the_apps_dir_is_unusable(tmp_path):
    r = _guard(tmp_path, _loose, _PRE_REMOVAL)
    assert r.returncode == 1 and "passed" not in r.stdout
    assert "refusing" in r.stderr and "0700" in r.stderr


def test_a_pre_removal_rollback_target_is_allowed_with_a_usable_or_absent_or_empty_apps_dir(tmp_path):
    for n, setup in enumerate([_good, lambda a: None, lambda a: (a.mkdir(), a.chmod(0o700))]):
        r = _guard(tmp_path / str(n), setup, _PRE_REMOVAL)
        assert r.returncode == 0 and "passed" in r.stdout, r.stderr


def test_a_post_removal_rollback_target_does_not_need_the_apps_dir(tmp_path):
    r = _guard(tmp_path, _loose, _POST_REMOVAL)
    assert r.returncode == 0 and "passed" in r.stdout


def test_the_guard_runs_before_the_first_host_change_in_deploy_sh():
    call = SCRIPT.index("\n  guard_apps_dir_for_old_release\n")
    assert call < SCRIPT.index("\nmemory_client_snapshot || exit 1")
