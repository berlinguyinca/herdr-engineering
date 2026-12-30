"""Real processes and kernel locks; Docker/health stay in disposable fixtures."""
import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager

import pytest

from tests.io_timeouts import PROCESS_TIMEOUT
from tests.test_deploy_scripts import (
    DEPLOY,
    ROOT,
    _layout_commit,
    _seed_previous,
    candidate_ref,
    config_snapshot,
    deploy,
    env,
)

# Re-export the existing disposable deployment fixtures for pytest.
__all__ = ["candidate_ref", "env"]

# Complete candidate CLI imports and Git worktree cleanup can exceed 30s on the
# shared integration host. Keep the real process checks bounded without changing
# the separate 10s contention checks or any state/ownership assertions.
DEPLOY_TIMEOUT = PROCESS_TIMEOUT


def state(e):
    return e["home"] / ".local/state/herdr-engineering/deploys"


def command(e, script=DEPLOY):
    return ["bash", str(script), "--no-fetch", "--ref", e["ref"],
            "--fleet-config", str(e["central"])]


def wait_for(path, proc):
    deadline = time.monotonic() + 60
    while not path.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"deploy exited {proc.returncode}: {out}\n{err}")
        assert time.monotonic() < deadline, f"never reached {path}"
        time.sleep(0.02)


def barrier(e, executable, condition, label=""):
    """Pause the real deploy at an external command, without production hooks."""
    path = e["tmp"] / "bin" / executable
    original = path.with_suffix(".original")
    path.rename(original)
    entered, release = e["tmp"] / f"{label}entered", e["tmp"] / f"{label}release"
    path.write_text(f'''#!/usr/bin/env bash
if [ "${{COORDINATED_FIRST:-}}" = 1 ] && {condition}; then
  touch '{entered}'
  while [ ! -e '{release}' ]; do sleep 0.02; done
fi
exec '{original}' "$@"
''')
    path.chmod(0o755)
    return entered, release


@contextmanager
def first(e, prefix=()):
    proc = subprocess.Popen([*prefix, *command(e)], cwd=ROOT,
                            env=dict(e["env"], COORDINATED_FIRST="1"),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        yield proc
    finally:
        (e["tmp"] / "release").touch()
        if proc.poll() is None:
            try:
                proc.communicate(timeout=DEPLOY_TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()


def second_entrypoint(e):
    # A genuinely separate checkout entry point, sharing only HOME and git storage.
    target = e["tmp"] / "other-checkout" / "deploy" / "control-plane"
    target.mkdir(parents=True)
    shutil.copy(DEPLOY, target / "deploy.sh")
    for name in ("deploy-state.py", "deploy-lock.sh"):
        source = DEPLOY.parent / name
        if source.exists():
            shutil.copy(source, target / name)
    gitdir = subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"],
                                    cwd=ROOT, text=True).strip()
    (target.parents[1] / ".git").write_text(f"gitdir: {gitdir}\n")
    return target / "deploy.sh"


@pytest.mark.parametrize("phase", ["build", "verify", "rollback"])
def test_two_entrypoints_contend_before_any_docker_or_host_mutation(env, phase):
    if phase == "build":
        entered, release = barrier(env, "docker", '[ "$1" = build ]')
    elif phase == "verify":
        entered, release = barrier(env, "curl", "true")
    else:
        _seed_previous(env, _layout_commit())
        env["env"]["STUB_UNHEALTHY_TAGS"] = env["ref"][:12]
        entered, release = barrier(env, "docker", '[[ "$*" == *rollback-images.json* ]]')
    other = second_entrypoint(env)
    with first(env) as proc:
        wait_for(entered, proc)
        before = env["log"].read_bytes()
        result = subprocess.run(command(env, other), env=env["env"], cwd=ROOT,
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 75, result.stdout + result.stderr
        assert env["log"].read_bytes() == before
        metadata = json.loads((state(env) / "rollout-owner.json").read_text())
        assert metadata["phase"] == phase
        assert metadata["owner"] in result.stderr and phase in result.stderr
        assert stat.S_IMODE((state(env) / "rollout-owner.json").stat().st_mode) == 0o600
        assert all(s not in result.stdout + result.stderr + json.dumps(metadata)
                   for s in env["secrets"])
        with (state(env) / "rollout.lock").open("a") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.touch()
        out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
        assert proc.returncode == (1 if phase == "rollback" else 0), out + err
    assert not (state(env) / "rollout-owner.json").exists()
    assert (state(env) / "rollout.lock").exists()


@pytest.mark.parametrize("lock_name", ["rollout.lock", "deploy.lock"])
def test_outer_flock_wrapper_is_adopted(env, lock_name):
    state(env).mkdir(parents=True)
    lock = state(env) / lock_name
    lock.touch()
    inode = lock.stat().st_ino
    entered, release = barrier(env, "docker", '[ "$1" = build ]')
    with first(env, ["flock", "-n", str(lock)]) as proc:
        wait_for(entered, proc)
        result = deploy(env)
        assert result.returncode == 75, result.stderr
        release.touch()
        out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
        assert proc.returncode == 0, out + err
    assert lock.stat().st_ino == inode


def test_dry_run_concurrent_does_not_touch_owner_or_host(env):
    entered, release = barrier(env, "docker", '[ "$1" = build ]')
    with first(env) as proc:
        wait_for(entered, proc)
        owner = state(env) / "rollout-owner.json"
        before = owner.read_bytes()
        result = deploy(env, "--dry-run")
        assert result.returncode == 0, result.stderr
        assert owner.read_bytes() == before
        assert config_snapshot(env["home"]) == env["initial_config"]
        release.touch()


def test_stale_owner_is_not_a_lock_and_failure_releases_inode(env):
    state(env).mkdir(parents=True)
    owner = state(env) / "rollout-owner.json"
    owner.write_text(json.dumps({"owner": "stale", "phase": "build"}))
    lock = state(env) / "rollout.lock"
    lock.touch()
    inode = lock.stat().st_ino
    env["env"]["FAIL_BUILD"] = "1"
    result = deploy(env)
    assert result.returncode == 1, result.stderr
    assert not owner.exists()
    assert lock.stat().st_ino == inode
    env["env"].pop("FAIL_BUILD")
    assert deploy(env).returncode == 0


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("process_group", [False, True])
def test_interrupt_rolls_back_under_lock_before_release(env, signum, process_group):
    _, previous = _seed_previous(env, _layout_commit())
    entered, release = barrier(env, "curl", "true")
    with first(env) as proc:
        wait_for(entered, proc)
        if process_group:
            os.killpg(proc.pid, signum)
        else:
            proc.send_signal(signum)
        assert deploy(env).returncode == 75
        release.touch()
        out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
        assert proc.returncode == 128 + signum, out + err
        assert "and healthy" in err
    metadata = json.loads(next(state(env).glob("attempt-*/metadata.json")).read_text())
    assert metadata["outcome"] == "rolled_back"
    assert (env["tmp"] / "running-tag").read_text().strip() == previous
    assert not (state(env) / "rollout-owner.json").exists()
    with (state(env) / "rollout.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("inherited", [False, True])
def test_metadata_and_unrelated_inherited_fd_cannot_bypass_busy_lock(env, inherited):
    state(env).mkdir(parents=True)
    owner = state(env) / "rollout-owner.json"
    owner.write_text(json.dumps({"owner": "SECRET\nforged", "phase": "SECRET\x1b[2J",
                                "pid": "SECRET"}))
    env["env"].update(DEPLOY_LOCK_OWNER="forged", DEPLOY_LOCK_FD="3",
                      HERDR_DEPLOY_LOCK_HELD="1")
    with (state(env) / "rollout.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (env["tmp"] / "unrelated.lock").open("a") as wrong:
            fcntl.flock(wrong, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = owner.read_bytes()
            result = subprocess.run(command(env), cwd=ROOT, env=env["env"],
                                    pass_fds=(wrong.fileno(),) if inherited else (),
                                    capture_output=True, text=True, timeout=10)
            assert result.returncode == 75
            assert "SECRET" not in result.stderr and "unknown" in result.stderr
            assert owner.read_bytes() == before
            assert not env["log"].exists()


def test_unlocked_matching_fd_is_acquired_not_blindly_trusted(env):
    state(env).mkdir(parents=True)
    lock = state(env) / "rollout.lock"
    entered, release = barrier(env, "docker", '[ "$1" = build ]')
    with lock.open("a") as handle:
        proc = subprocess.Popen(command(env), cwd=ROOT,
                                env=dict(env["env"], COORDINATED_FIRST="1"),
                                pass_fds=(handle.fileno(),), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            wait_for(entered, proc)
            assert deploy(env).returncode == 75
            release.touch()
            out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
            assert proc.returncode == 0, out + err
            # Closing our inherited copy must not unlock the outer owner's FD.
            assert deploy(env).returncode == 75
        finally:
            release.touch()
            proc.communicate(timeout=DEPLOY_TIMEOUT)
    assert deploy(env).returncode == 0


def test_wrong_owner_cannot_clear_or_change_metadata(env):
    helper = DEPLOY.parent / "deploy-state.py"
    state(env).mkdir(parents=True)
    owner = state(env) / "rollout-owner.json"
    for action, extra in (("lock-start", ["123"]), ("lock-phase", ["build"])):
        subprocess.run(["python3", str(helper), action, str(state(env)), "a" * 32, *extra],
                       check=True)
    before = owner.read_bytes()
    for action, extra in (("lock-phase", ["cleanup"]), ("lock-clear", [])):
        subprocess.run(["python3", str(helper), action, str(state(env)), "b" * 32, *extra],
                       check=True)
        assert owner.read_bytes() == before


def test_every_lock_phase_deploy_sh_enters_is_one_deploy_state_accepts(env):
    # deploy_lock_phase goes through deploy-state.py whenever the collab lock is held; a phase name the helper does not
    # know aborts the deploy with "invalid phase" (predeploy-backup did exactly that on the artifact-host tests)
    helper = DEPLOY.parent / "deploy-state.py"
    phases = sorted(set(re.findall(r"^\s*deploy_lock_phase\s+([a-z-]+)", DEPLOY.read_text(), re.M)))
    assert "predeploy-backup" in phases and "checkpoint-prewarm" in phases
    state(env).mkdir(parents=True)
    owner = state(env) / "rollout-owner.json"
    subprocess.run(["python3", str(helper), "lock-start", str(state(env)), "a" * 32, "123"], check=True)
    for phase in phases:
        result = subprocess.run(["python3", str(helper), "lock-phase", str(state(env)), "a" * 32, phase],
                                capture_output=True, text=True)
        assert result.returncode == 0, f"{phase}: {result.stderr}"
        assert json.loads(owner.read_text())["phase"] == phase


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_interrupt_before_host_mutation_does_not_roll_back(env, signum):
    entered, release = barrier(env, "docker", '[ "$1" = build ]')
    with first(env) as proc:
        wait_for(entered, proc)
        proc.send_signal(signum)
        release.touch()
        out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
        assert proc.returncode == 128 + signum, out + err
        assert "rolling back" not in err
        assert not list(state(env).glob("attempt-*"))
        assert config_snapshot(env["home"]) == env["initial_config"]
    assert not (state(env) / "rollout-owner.json").exists()


def test_interrupt_recovery_keeps_lock_and_ignores_repeated_termination(env):
    _seed_previous(env, _layout_commit())
    verifying, continue_verify = barrier(env, "curl", "true", "verify-")
    rolling_back, continue_rollback = barrier(
        env, "docker", '[[ "$*" == *rollback-images.json* ]]', "rollback-")
    with first(env) as proc:
        try:
            wait_for(verifying, proc)
            proc.send_signal(signal.SIGTERM)
            continue_verify.touch()
            wait_for(rolling_back, proc)
            proc.send_signal(signal.SIGTERM)
            before = env["log"].read_bytes()
            result = deploy(env)
            assert result.returncode == 75 and "phase=rollback" in result.stderr
            assert env["log"].read_bytes() == before
            continue_rollback.touch()
            out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
            assert proc.returncode == 143 and "and healthy" in err, out + err
        finally:
            continue_verify.touch()
            continue_rollback.touch()
    assert not (state(env) / "rollout-owner.json").exists()


def test_standard_input_fd_is_not_adopted(env):
    state(env).mkdir(parents=True)
    with (state(env) / "rollout.lock").open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(command(env), cwd=ROOT, env=env["env"], stdin=handle,
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 75
        assert not env["log"].exists()


def test_canonical_symlink_resolves_helpers_and_repository(env):
    launcher = env["home"] / ".local/bin/herdr-deploy"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(DEPLOY)
    result = subprocess.run([str(launcher), *command(env)[2:]], cwd=env["home"],
                            env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (state(env) / f'{env["ref"][:12]}.json').exists()


def test_dry_run_never_fetches_or_creates_git_worktree_or_state(env):
    real_git = shutil.which("git")
    wrapper = env["tmp"] / "bin/git"
    forbidden = env["tmp"] / "git-mutation"
    wrapper.write_text(f'''#!/usr/bin/env bash
case " $* " in
  *" fetch "*|*" worktree "*) touch '{forbidden}'; exit 97 ;;
esac
exec '{real_git}' "$@"
''')
    wrapper.chmod(0o755)
    args = command(env)
    args.remove("--no-fetch")
    result = subprocess.run([*args, "--dry-run"], cwd=ROOT, env=env["env"],
                            capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not forbidden.exists()
    assert not (env["home"] / ".local").exists()
    assert config_snapshot(env["home"]) == env["initial_config"]


@pytest.fixture
def tool_routes(env):
    """The tooling committed in a disposable clone and installed by install-deploy-tool.py (its launcher is the pinned
    tool, so HERDR_DEPLOY_TOOL points at it, as on a real host), plus a caller worktree at the candidate HEAD."""
    from tests.test_deploy_install import INSTALLER, git

    repo = env["tmp"] / "tool-source"
    subprocess.run(["git", "clone", "-q", "--shared", str(ROOT), str(repo)], check=True)
    for name in ("deploy.sh", "deploy-lock.sh", "deploy-state.py", "main_visual_gate.py"):
        shutil.copy(DEPLOY.parent / name, repo / "deploy/control-plane" / name)
    git(repo, "add", "deploy/control-plane")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-qm", "disposable deployment tool")
    tool_commit = git(repo, "rev-parse", "HEAD")
    caller = env["tmp"] / "caller"
    git(repo, "worktree", "add", "--detach", str(caller), env["ref"])
    legacy = caller / "deploy/control-plane/deploy.sh"
    subprocess.run(["python3", str(INSTALLER), "--repo", str(repo), "--ref", tool_commit,
                    "--home", str(env["home"]), "--legacy", str(legacy)], check=True,
                   capture_output=True)
    launcher = env["home"] / ".local/bin/herdr-deploy"
    env["env"]["HERDR_DEPLOY_TOOL"] = str(launcher)  # the real case: installed launcher == pinned tool
    return repo, caller, launcher, legacy, tool_commit


@pytest.mark.parametrize("route", ["canonical", "legacy"])
@pytest.mark.parametrize("ref", ["HEAD", "HEAD^{commit}", "HEAD~0", "HEAD@{0}", "@", "@^0", "@{0}"])
def test_installed_routes_resolve_head_in_proven_caller_worktree(env, tool_routes, route, ref):
    _, caller, launcher, legacy, tool_commit = tool_routes
    entry = launcher if route == "canonical" else legacy
    result = subprocess.run([str(entry), "--no-fetch", "--ref", ref,
                             "--fleet-config", str(env["central"])],
                            cwd=caller / "deploy/control-plane", env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = state(env) / f'{env["ref"][:12]}.json'
    assert receipt.exists(), "caller HEAD was silently replaced by canonical tool HEAD"
    assert json.loads(receipt.read_text())["commit"] == env["ref"]
    assert not (state(env) / f"{tool_commit[:12]}.json").exists()


def test_installed_launcher_against_a_different_target_warns_and_proceeds(env, tool_routes):
    from tests.test_deploy_install import git

    repo, caller, launcher, _, tool_commit = tool_routes
    git(repo, "checkout", "-q", "-b", "newer-target")
    helper = repo / "deploy/control-plane/deploy-state.py"
    helper.write_text(helper.read_text() + "# a newer helper\n")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qam", "newer target")
    target = git(repo, "rev-parse", "HEAD")
    result = subprocess.run([str(launcher), "--no-fetch", "--ref", target, "--fleet-config", str(env["central"])],
                            cwd=caller / "deploy/control-plane", env=env["env"], capture_output=True, text=True,
                            timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARNING: this deploy/control-plane" in result.stderr and "deploy-state.py" in result.stderr
    assert "deploying with the pinned tool's own scripts" in result.stderr
    assert (state(env) / f"{target[:12]}.json").exists()


@pytest.mark.parametrize("outside_repo", [False, True])
@pytest.mark.parametrize("ref", ["HEAD", "HEAD~0", "HEAD@{0}", "@", "@^0", "@{0}"])
def test_installed_head_refuses_unproven_caller_but_full_sha_is_unambiguous(env, tool_routes, outside_repo, ref):
    _, _, launcher, _, _ = tool_routes
    # ROOT has identical commit objects but a DIFFERENT common repository.
    cwd = env["home"] if outside_repo else ROOT
    result = subprocess.run([str(launcher), "--no-fetch", "--ref", ref,
                             "--fleet-config", str(env["central"])],
                            cwd=cwd, env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode != 0
    assert "full commit SHA" in result.stderr and "published ref" in result.stderr
    assert not env["log"].exists()
    result = subprocess.run([str(launcher), *command(env)[2:]], cwd=cwd, env=env["env"],
                            capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("relation", ["ancestor", "same", "stale", "divergent"])
@pytest.mark.parametrize("override", [False, True])
def test_forward_requires_verified_deployed_commit_ancestry(env, tool_routes, relation, override):
    from tests.test_deploy_install import git

    repo, _, launcher, _, tool_commit = tool_routes
    if relation == "ancestor":
        previous = git(repo, "rev-parse", env["ref"] + "^")
    elif relation == "same":
        previous = env["ref"]
    elif relation == "stale":
        previous = tool_commit  # candidate HEAD is an ancestor of the deployed tool commit
    else:
        # Synthetic sibling exists only in the disposable repository; no shared refs change.
        previous = subprocess.check_output(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c",
             "user.email=test@example.invalid", "commit-tree", env["ref"] + "^{tree}",
             "-p", env["ref"] + "^", "-m", "disposable divergent previous"], text=True).strip()
    tag = previous[:12]
    state(env).mkdir(parents=True, exist_ok=True)
    (state(env) / f"{tag}.json").write_text(json.dumps(
        {"commit": previous, "image": f"herdr-engineering:{tag}"}))
    env["env"].update(STUB_RUNNING_IMAGE=f"herdr-engineering:{tag}",
                      STUB_PREVIOUS_TAG=tag, STUB_PREVIOUS_COMMIT=previous)
    if relation == "same":
        # Re-deploying the identical image means both current and target use ID b.
        env["env"]["STUB_PREVIOUS_TAG_ID"] = "sha256:" + "b" * 64
        (env["tmp"] / "running-images.json").write_text(json.dumps({
            name: "sha256:" + "b" * 64
            for name in ("herdr-cp-web", "herdr-cp-worker", "herdr-llm-proxy")
        }))
    # Deliberate divergence is explicitly authorized by this CLI flag only.
    args = [str(launcher), *command(env)[2:], *(["--allow-divergent"] if override else [])]
    result = subprocess.run(args, cwd=ROOT, env=env["env"], capture_output=True,
                            text=True, timeout=DEPLOY_TIMEOUT)
    if relation in ("ancestor", "same") or override:
        assert result.returncode == 0, result.stdout + result.stderr
        receipt = json.loads((state(env) / f'{env["ref"][:12]}.json').read_text())
        assert receipt["previous_commit"] == previous
        assert receipt["commit"] == env["ref"]
    else:
        assert result.returncode != 0, "stale/divergent candidate reached a deployment"
        assert "--allow-divergent" in result.stderr and "does not descend" in result.stderr
        assert "docker build" not in env["log"].read_text()
        assert " up " not in env["log"].read_text()
        assert config_snapshot(env["home"]) == env["initial_config"]
        assert not list(state(env).glob("attempt-*"))
    assert not (state(env) / "rollout-owner.json").exists()


def test_explicit_divergent_forward_failure_uses_protected_automatic_rollback(env, tool_routes):
    _, _, launcher, _, previous = tool_routes
    tag = previous[:12]
    state(env).mkdir(parents=True, exist_ok=True)
    (state(env) / f"{tag}.json").write_text(json.dumps(
        {"commit": previous, "image": f"herdr-engineering:{tag}"}))
    env["env"].update(STUB_RUNNING_IMAGE=f"herdr-engineering:{tag}",
                      STUB_PREVIOUS_TAG=tag, STUB_PREVIOUS_COMMIT=previous,
                      STUB_UNHEALTHY_TAGS=env["ref"][:12])
    result = subprocess.run([str(launcher), *command(env)[2:], "--allow-divergent"],
                            cwd=ROOT, env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 1 and "and healthy" in result.stderr, result.stdout + result.stderr
    metadata = json.loads(next(state(env).glob("attempt-*/metadata.json")).read_text())
    assert metadata["outcome"] == "rolled_back"
    assert metadata["previous"]["commit"] == previous
    assert metadata["previous"]["images"]["control-plane-web"] == "sha256:" + "a" * 64
    assert (env["tmp"] / "running-tag").read_text().strip() == tag
    assert not (state(env) / f'{env["ref"][:12]}.json').exists()
    assert not (state(env) / "rollout-owner.json").exists()


def test_forward_refuses_unavailable_verified_history_before_build(env, tool_routes):
    _, _, launcher, _, _ = tool_routes
    previous = "f" * 40  # Verified image identity, but no ancestry object locally.
    tag = previous[:12]
    state(env).mkdir(parents=True, exist_ok=True)
    (state(env) / f"{tag}.json").write_text(json.dumps(
        {"commit": previous, "image": f"herdr-engineering:{tag}"}))
    env["env"].update(STUB_RUNNING_IMAGE=f"herdr-engineering:{tag}",
                      STUB_PREVIOUS_TAG=tag, STUB_PREVIOUS_COMMIT=previous)
    result = subprocess.run([str(launcher), *command(env)[2:]], cwd=ROOT,
                            env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode != 0
    assert "does not descend" in result.stderr
    assert "--allow-divergent" in result.stderr
    assert "docker build" not in env["log"].read_text()
    assert " up " not in env["log"].read_text()
    assert not list(state(env).glob("attempt-*"))
    assert not (state(env) / "rollout-owner.json").exists()


@pytest.mark.parametrize("fail", [False, True])
def test_target_image_checkpoint_precedes_host_and_service_changes(env, fail):
    _seed_previous(env, _layout_commit())
    docker = env["tmp"] / "bin/docker"
    original = docker.with_suffix(".prewarm-original")
    docker.rename(original)
    docker.write_text(f'''#!/usr/bin/env bash
if [ "$1" = run ]; then
  for path in "$HOME/.config/herdr-engineering/github-app" "$HOME/.config/herdr-engineering/apps" "$HOME/.local/share/herdr-engineering/pipelines"; do
    [ ! -e "$path" ] || exit 98
  done
  echo 'prewarm-before-host-changes' >> '{env["log"]}'
  if [ "${{STUB_PREWARM_FAIL:-}}" = 1 ]; then
    echo 'PREWARM-SECRET-MUST-NOT-LEAK' >&2
    echo 'PREWARM-SECRET-MUST-NOT-LEAK'
    exit 1
  fi
  echo '{{"ok": true, "rows_scanned": 7}}'
fi
exec '{original}' "$@"
''')
    docker.chmod(0o755)
    if fail:
        env["env"]["STUB_PREWARM_FAIL"] = "1"
    entered, release = barrier(env, "docker", '[ "$1" = run ]', "prewarm-")
    with first(env) as proc:
        try:
            wait_for(entered, proc)
            owner = json.loads((state(env) / "rollout-owner.json").read_text())
            assert owner["phase"] == "checkpoint-prewarm"
            assert proc.poll() is None
            assert " up " not in env["log"].read_text()
        finally:
            release.touch()
        out, err = proc.communicate(timeout=DEPLOY_TIMEOUT)
        result = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    log = env["log"].read_text()
    assert "prewarm-before-host-changes" in log
    # the database is dumped (and verified) BEFORE the migration the prewarm applies, into the private backup directory
    dump = next(env["home"].glob(".local/share/herdr-engineering/backups/control-plane/predeploy-controlplane-*.dump"))
    assert dump.read_bytes() == b"PGDMP-synthetic" and stat.S_IMODE(dump.stat().st_mode) == 0o600
    # the wrapper above logs this marker for every prewarm run, also the failing one (which exits before the stub's own
    # "docker run" line would be written)
    assert log.index("pg_dump -U cpadmin -d herdr") < log.index("prewarm-before-host-changes")
    assert "herdr-cp-rustfs" not in log           # a migration does not touch the object store
    assert "PREWARM-SECRET" not in result.stdout + result.stderr
    metadata_path = next(state(env).glob("attempt-*/metadata.json"))
    metadata = json.loads(metadata_path.read_text())
    prewarm_log = metadata_path.parent / "checkpoint-prewarm.log"
    assert stat.S_IMODE(prewarm_log.stat().st_mode) == 0o600
    assert str(prewarm_log) in result.stdout + result.stderr
    if fail:
        assert "PREWARM-SECRET-MUST-NOT-LEAK" in prewarm_log.read_text()
        assert result.returncode == 1, result.stdout + result.stderr
        # the migration may have moved the schema: the message says so and names the dump instead of claiming nothing changed
        assert "no host files or services changed" not in result.stderr
        assert "schema may have changed" in result.stderr and str(dump) in result.stderr
        assert metadata["outcome"] == "prewarm_failed"
        assert " up " not in log
        assert config_snapshot(env["home"]) == env["initial_config"]
        assert not (state(env) / f'{env["ref"][:12]}.json').exists()
    else:
        assert json.loads(prewarm_log.read_text())["rows_scanned"] == 7
        assert result.returncode == 0, result.stdout + result.stderr
        runs = [line for line in log.splitlines() if line.startswith("docker run ")]
        assert len(runs) == 1
        run = runs[0]
        assert "--network container:herdr-cp-web" in run
        assert "--entrypoint herdr-eng" in run
        assert "sha256:" + "b" * 64 in run
        assert "control-plane checkpoint --fleet-config /etc/herdr/fleet/fleet-config.yaml" in run
        assert "--migrations /app/control-plane/migrations" in run
        assert f"src={metadata_path.parent}/candidate,dst=/etc/herdr/fleet,readonly" in run
        assert log.index("docker run ") < log.index(" up ")
    assert not (state(env) / "rollout-owner.json").exists()


def test_a_failed_pre_migration_dump_stops_the_deploy_before_the_migration(env):
    _seed_previous(env, _layout_commit())
    env["env"]["STUB_FAIL_CP_DUMP"] = "1"
    result = deploy(env)
    log = env["log"].read_text()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "before the migration failed; nothing was migrated" in result.stderr
    assert "docker run " not in log and " up " not in log
    assert list(env["home"].glob(".local/share/herdr-engineering/backups/control-plane/.partial-*")) == []
    metadata = json.loads(next(state(env).glob("attempt-*/metadata.json")).read_text())
    assert metadata["outcome"] == "backup_failed"        # nothing ran in the prewarm: not recorded as a prewarm failure


def test_a_real_deploy_leaves_the_control_plane_backup_to_the_jobs_container_and_a_first_deploy_dumps_nothing(env):
    result = deploy(env)
    assert result.returncode == 0, result.stdout + result.stderr
    log = env["log"].read_text()
    assert "pg_dump" not in log                    # nothing to dump before the first database exists
    # herdr-jobs (supercronic) schedules the backup: no systemd timer may be installed beside it
    assert not any("enable" in ln and "herdr-controlplane-backup" in ln for ln in log.splitlines())
    assert not (env["home"] / ".config/systemd/user/herdr-controlplane-backup.timer").exists()
    assert "scheduled by the herdr-jobs container" in result.stdout


def test_initially_absent_web_skips_prewarm_network_and_is_recreated(env):
    _seed_previous(env, _layout_commit())
    missing = env["tmp"] / "missing"
    missing.write_text("herdr-cp-web")
    result = deploy(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "projection checkpoint prewarm skipped" in result.stdout
    assert "docker run " not in env["log"].read_text()
    assert missing.read_text().split() == []
    metadata = json.loads(next(state(env).glob("attempt-*/metadata.json")).read_text())
    assert metadata["outcome"] == "succeeded"
    assert not (state(env) / "rollout-owner.json").exists()


def test_a_runaway_prewarm_is_stopped_by_the_wall_clock_limit_without_touching_the_host(env):
    """2026-11-30: a prewarm ran 2.5 h to 139 GiB and only a hand kill stopped it. The container now runs with an init and
    a memory ceiling, and deploy.sh enforces the time limit itself, so a prewarm that never returns fails into
    prewarm_failed like any other, with no host file or service changed."""
    _seed_previous(env, _layout_commit())
    docker = env["tmp"] / "bin/docker"
    original = docker.with_suffix(".runaway-original")
    docker.rename(original)
    killed = env["tmp"] / "prewarm-killed"
    docker.write_text(f'''#!/usr/bin/env bash
case "$1" in
  run)
    for path in "$HOME/.config/herdr-engineering/github-app" "$HOME/.config/herdr-engineering/apps" "$HOME/.local/share/herdr-engineering/pipelines"; do
      [ ! -e "$path" ] || exit 98
    done
    echo "prewarm-run $*" >> '{env["log"]}'
    # never finishes by itself, and ignores SIGTERM like a process wedged in a foreground child
    trap '' TERM
    while [ ! -e '{killed}' ]; do sleep 0.1; done
    exit 137 ;;
  kill)
    echo "prewarm-kill $*" >> '{env["log"]}'
    touch '{killed}'; exit 0 ;;
esac
exec '{original}' "$@"
''')
    docker.chmod(0o755)
    result = subprocess.run(command(env) + ["--checkpoint-timeout", "2", "--checkpoint-memory", "3g"], cwd=ROOT,
                            env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert result.returncode == 1, result.stdout + result.stderr
    lines = env["log"].read_text().splitlines()
    run = next(line for line in lines if line.startswith("prewarm-run "))
    assert " --init " in run and "--memory 3g" in run and "--memory-swap 3g" in run
    name = run.split("--name ")[1].split()[0]
    assert name.startswith("herdr-cp-prewarm-") and f"prewarm-kill kill {name}" in lines
    assert "wall-clock limit" in result.stderr and "--checkpoint-timeout" in result.stderr
    metadata = json.loads(next(state(env).glob("attempt-*/metadata.json")).read_text())
    assert metadata["outcome"] == "prewarm_failed"
    assert not any(" up " in line for line in lines)
    for path in (".config/herdr-engineering/github-app", ".config/herdr-engineering/apps",
                 ".local/share/herdr-engineering/pipelines"):
        assert not (env["home"] / path).exists()


def test_an_interrupted_deploy_kills_the_prewarm_container(env):
    """The prewarm is a background job (SIGINT ignored, not the foreground), so an interrupt must stop it explicitly
    rather than leave it migrating the live database after the deploy lock is released."""
    import signal
    import time
    _seed_previous(env, _layout_commit())
    docker = env["tmp"] / "bin/docker"
    original = docker.with_suffix(".interrupt-original")
    docker.rename(original)
    killed = env["tmp"] / "prewarm-killed"
    docker.write_text(f'''#!/usr/bin/env bash
case "$1" in
  run)
    echo "prewarm-run $*" >> '{env["log"]}'
    while [ ! -e '{killed}' ]; do sleep 0.1; done
    exit 137 ;;
  kill)
    echo "prewarm-kill $*" >> '{env["log"]}'
    touch '{killed}'; exit 0 ;;
esac
exec '{original}' "$@"
''')
    docker.chmod(0o755)
    proc = subprocess.Popen(command(env), cwd=ROOT, env=env["env"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    try:
        deadline = time.monotonic() + DEPLOY_TIMEOUT
        while time.monotonic() < deadline:
            if env["log"].exists() and "prewarm-run" in env["log"].read_text():
                break
            time.sleep(0.2)
        else:
            raise AssertionError("the prewarm never started")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    lines = env["log"].read_text().splitlines()
    run = next(line for line in lines if line.startswith("prewarm-run "))
    name = run.split("--name ")[1].split()[0]
    assert proc.returncode == 143
    assert f"prewarm-kill kill {name}" in lines and killed.exists()


def test_prewarm_limits_are_validated_and_shown_in_the_dry_run(env):
    _seed_previous(env, _layout_commit())
    bad = subprocess.run(command(env) + ["--checkpoint-timeout", "soon"], cwd=ROOT, env=env["env"],
                         capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert bad.returncode == 2 and "--checkpoint-timeout needs a whole number" in bad.stderr
    bad = subprocess.run(command(env) + ["--checkpoint-memory", "lots"], cwd=ROOT, env=env["env"],
                         capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert bad.returncode == 2 and "--checkpoint-memory needs a docker memory limit" in bad.stderr
    dry = subprocess.run(command(env) + ["--dry-run", "--checkpoint-timeout", "90", "--checkpoint-memory", "8g"],
                         cwd=ROOT, env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "stopped after 90s or at 8g of memory" in dry.stdout


@pytest.mark.parametrize(("flags", "limit"), [
    ([], "8g"),
    (["--allow-full-replay"], "8g"),
    (["--checkpoint-only", "--allow-full-replay"], "48g"),
    (["--checkpoint-memory", "24g", "--checkpoint-only", "--allow-full-replay"], "24g"),
])
def test_checkpoint_memory_default_depends_on_rebuild_mode(env, flags, limit):
    dry = deploy(env, "--dry-run", *flags)
    assert dry.returncode == 0
    assert f"or at {limit} of memory" in dry.stdout


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("pause", [False, True])
def test_prewarm_waits_for_lock_and_optionally_pauses_worker(env, fail, pause):
    _seed_previous(env, _layout_commit())
    docker = env["tmp"] / "bin/docker"
    original = docker.with_suffix(".pause-original")
    docker.rename(original)
    docker.write_text(f'''#!/usr/bin/env bash
case "$*" in
  "inspect -f {{{{.State.Running}}}} herdr-cp-worker") echo true; exit 0 ;;
  "stop -t 60 herdr-cp-worker"|"start herdr-cp-worker") echo "worker-$1" >> '{env["log"]}'; exit 0 ;;
esac
if [ "$1" = run ]; then
  echo "prewarm-run $*" >> '{env["log"]}'
  [ "${{STUB_PREWARM_FAIL:-}}" != 1 ] || exit 1
  echo '{{"ok": true}}'
  exit 0
fi
exec '{original}' "$@"
''')
    docker.chmod(0o755)
    if fail:
        env["env"]["STUB_PREWARM_FAIL"] = "1"
    argv = command(env) + (["--pause-worker"] if pause else [])
    result = subprocess.run(argv, cwd=ROOT, env=env["env"], capture_output=True,
                            text=True, timeout=DEPLOY_TIMEOUT)
    lines = env["log"].read_text().splitlines()
    run = next(line for line in lines if line.startswith("prewarm-run "))
    assert "--lock-wait 420" in run
    assert result.returncode == (1 if fail else 0), result.stdout + result.stderr
    events = [line.split()[0] for line in lines if line.startswith(("worker-", "prewarm-run"))]
    if pause:
        # Stopped before the prewarm and started again right after it, failure included.
        assert events == ["worker-stop", "prewarm-run", "worker-start"]
        resumed = lines.index("worker-start")
        assert not any(" up " in line for line in lines[:resumed])
    else:
        assert events == ["prewarm-run"]


# The prewarm tests above fake the docker CLI, so they cannot show that a container is really stopped, that the
# memory ceiling really kills it, or that `docker inspect` reports OOMKilled. These run the prewarm container for
# real (a throwaway python image with the same --init/--memory flags) and skip where docker or the image is absent,
# e.g. on the Woodpecker exec agents, which have no docker.
REAL_IMAGE = "python:3.13-slim"


def _real_docker():
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker is not installed")
    if subprocess.run([docker, "info"], capture_output=True, timeout=60).returncode != 0:
        pytest.skip("the docker daemon is not reachable")
    if subprocess.run([docker, "image", "inspect", REAL_IMAGE], capture_output=True, timeout=60).returncode != 0:
        pytest.skip(f"{REAL_IMAGE} is not present locally")
    return docker


def _route_prewarm_to_real_docker(env, real, body):
    """The prewarm `run` and every call naming its container go to the real docker (same name, --init, --memory and
    --memory-swap as deploy.sh passes, the candidate image swapped for a python one running `body`); the rest of the
    deploy keeps using the stub. The container carries a label unique to this test, and the helpers below only ever
    look at containers with that label: these tests run on hosts whose real deploy names its prewarm the same way, and
    a `docker rm -f` by name prefix once removed a live production prewarm mid-replay."""
    env["prewarm_label"] = f"herdr.test-prewarm={uuid.uuid4().hex}"
    docker = env["tmp"] / "bin/docker"
    original = docker.with_suffix(".real-original")
    docker.rename(original)
    docker.write_text(f'''#!/usr/bin/env bash
case "$1" in
  run)
    while [ "$#" -gt 0 ]; do
      case "$1" in --name) name="$2" ;; --memory) memory="$2" ;; esac
      shift
    done
    echo "prewarm-run --name $name --memory $memory" >> '{env["log"]}'
    exec '{real}' run --init --name "$name" --label herdr.ephemeral=1 --label {env["prewarm_label"]} --memory "$memory" --memory-swap "$memory" \\
      {REAL_IMAGE} python -c '{body}' ;;
esac
for arg in "$@"; do
  case "$arg" in herdr-cp-prewarm-*) exec '{real}' "$@" ;; esac
done
exec '{original}' "$@"
''')
    docker.chmod(0o755)


def _prewarm_containers(real, env):
    """This test's prewarm containers only (by its unique label), never another deploy's."""
    out = subprocess.run([real, "ps", "-a", "--filter", "name=herdr-cp-prewarm-", "--filter",
                          f"label={env['prewarm_label']}", "--format", "{{.Names}}"],
                         capture_output=True, text=True, timeout=60)
    return out.stdout.split()


def _cleanup_prewarm_containers(real, env):
    for name in _prewarm_containers(real, env):
        subprocess.run([real, "rm", "-f", name], capture_output=True, timeout=60)


def test_real_docker_a_runaway_prewarm_is_killed_and_removed_at_the_time_limit(env):
    real = _real_docker()
    _seed_previous(env, _layout_commit())
    _route_prewarm_to_real_docker(env, real, "import time; time.sleep(600)")
    try:
        result = subprocess.run(command(env) + ["--checkpoint-timeout", "3", "--checkpoint-memory", "64m"], cwd=ROOT,
                                env=env["env"], capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "wall-clock limit" in result.stderr
        assert _prewarm_containers(real, env) == []
    finally:
        _cleanup_prewarm_containers(real, env)
    metadata = json.loads(next(state(env).glob("attempt-*/metadata.json")).read_text())
    assert metadata["outcome"] == "prewarm_failed"


def test_real_docker_a_prewarm_over_its_memory_limit_is_oom_killed_and_named_in_the_message(env):
    real = _real_docker()
    _seed_previous(env, _layout_commit())
    _route_prewarm_to_real_docker(env, real, "b = bytearray(512 * 1024 * 1024); b[::4096] = b'x' * len(b[::4096])")
    try:
        result = subprocess.run(command(env) + ["--checkpoint-memory", "64m"], cwd=ROOT, env=env["env"],
                                capture_output=True, text=True, timeout=DEPLOY_TIMEOUT)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "memory limit of 64m" in result.stderr and "--checkpoint-memory" in result.stderr
        assert "wall-clock limit" not in result.stderr
        assert _prewarm_containers(real, env) == []
    finally:
        _cleanup_prewarm_containers(real, env)


def test_real_docker_an_interrupted_deploy_leaves_no_prewarm_container(env):
    real = _real_docker()
    _seed_previous(env, _layout_commit())
    _route_prewarm_to_real_docker(env, real, "import time; time.sleep(600)")
    proc = subprocess.Popen(command(env), cwd=ROOT, env=env["env"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    try:
        deadline = time.monotonic() + DEPLOY_TIMEOUT
        while time.monotonic() < deadline:
            if _prewarm_containers(real, env) and "prewarm-run" in env["log"].read_text():
                break
            time.sleep(0.5)
        else:
            raise AssertionError("the prewarm container never started")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=120)
        assert proc.returncode == 143
        assert _prewarm_containers(real, env) == []
    finally:
        if proc.poll() is None:
            proc.kill()
        _cleanup_prewarm_containers(real, env)
