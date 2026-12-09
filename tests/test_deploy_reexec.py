"""deploy.sh runs the TARGET commit's own deploy.sh when the local copy differs.

Real git repositories and real script execution; the lock is the kernel's flock. The deploys stop
at the deploy lock (exit 75, held by the test) or at a marker script, so nothing touches Docker.
"""
import fcntl
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.io_timeouts import PROCESS_TIMEOUT

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "deploy" / "control-plane"
REL = "deploy/control-plane/deploy.sh"

MARKER = """#!/usr/bin/env bash
# the target commit's deploy.sh, as a marker
echo "MARKER-TARGET-SCRIPT script=$0"
echo "MARKER-ARGS $*"
echo "MARKER-REEXEC ${HERDR_DEPLOY_REEXEC:-unset}"
echo "MARKER-WORKTREE ${HERDR_DEPLOY_REEXEC_WORKTREE:-unset}"
state="$HOME/.local/state/herdr-engineering/deploys"
mkdir -p "$state"
exec 9>>"$state/rollout.lock"
if flock -n 9; then echo "MARKER-LOCK free"; else echo "MARKER-LOCK held"; fi
exit 0
"""


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


class Repo:
    def __init__(self, tmp_path):
        self.root = tmp_path / "checkout"
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.central = tmp_path / "central" / "fleet-config.yaml"
        self.central.parent.mkdir()
        self.central.write_text("not: validated before the lock\n")
        shutil.copytree(SRC, self.root / "deploy" / "control-plane")
        for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.test"),
                     ("config", "user.name", "t"), ("add", "-A")):
            git(self.root, *args)
        git(self.root, "commit", "-q", "-m", "local")
        self.local = git(self.root, "rev-parse", "HEAD")
        self.script = self.root / REL
        self.state = self.home / ".local/state/herdr-engineering/deploys"

    def target(self, body=None, comment="# a newer deploy.sh\n"):
        """Commit a different deploy.sh on a side branch; the checkout stays on `local`."""
        git(self.root, "checkout", "-q", "-b", "target")
        self.script.write_text(body if body is not None else self.script.read_text() + comment)
        git(self.root, "commit", "-q", "-am", "target")
        sha = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "main")
        return sha

    def run(self, *args, env=None):
        e = dict(os.environ, HOME=str(self.home))
        e.pop("HERDR_DEPLOY_REEXEC", None)
        e.pop("HERDR_DEPLOY_REEXEC_WORKTREE", None)
        e.update(env or {})
        return subprocess.run(["bash", str(self.script), *args, "--fleet-config", str(self.central)],
                              cwd=self.root, env=e, capture_output=True, text=True,
                              timeout=PROCESS_TIMEOUT)

    def reexec_dirs(self):
        return sorted(self.state.glob("reexec.*")) if self.state.exists() else []

    def worktrees(self):
        return git(self.root, "worktree", "list", "--porcelain")


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def hold_lock(repo):
    repo.state.mkdir(parents=True, exist_ok=True)
    handle = open(repo.state / "rollout.lock", "a")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


def test_identical_script_does_not_reexec(repo):
    handle = hold_lock(repo)
    try:
        r = repo.run("--no-fetch", "--ref", repo.local)
    finally:
        handle.close()
    assert r.returncode == 75, r.stdout + r.stderr
    assert "re-exec" not in r.stdout + r.stderr
    assert repo.reexec_dirs() == []


def test_differing_script_runs_the_targets_own_script(repo):
    target = repo.target(MARKER)
    r = repo.run("--no-fetch", "--ref", target, "--allow-divergent")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "MARKER-TARGET-SCRIPT" in r.stdout
    assert f"{repo.state}/reexec." in r.stdout.split("script=")[1].splitlines()[0]
    # original arguments survive; --ref and --no-fetch are forced to the full target sha
    args = next(l for l in r.stdout.splitlines() if l.startswith("MARKER-ARGS"))
    assert "--allow-divergent" in args and f"--ref {target}" in args and "--no-fetch" in args
    assert f"MARKER-REEXEC {target}" in r.stdout
    # one log line names both short blob ids and the target sha
    line = next(l for l in (r.stdout + r.stderr).splitlines() if "re-exec" in l)
    local_blob = git(repo.root, "hash-object", REL)[:12]
    target_blob = git(repo.root, "rev-parse", f"{target}:{REL}")[:12]
    assert local_blob in line and target_blob in line and target[:12] in line


def test_differing_script_reexec_forces_ref_even_when_given_a_branch_name(repo):
    target = repo.target(MARKER)
    r = repo.run("--no-fetch", "--ref", "target")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"--ref {target}" in r.stdout


def test_the_deploy_lock_is_not_held_across_the_exec(repo):
    target = repo.target(MARKER)
    r = repo.run("--no-fetch", "--ref", target)
    assert "MARKER-LOCK free" in r.stdout, r.stdout + r.stderr


def test_child_takes_the_lock_itself_and_removes_its_worktree(repo):
    target = repo.target()  # the real deploy.sh plus a comment: the child is a real deploy
    handle = hold_lock(repo)
    try:
        r = repo.run("--no-fetch", "--ref", target)
    finally:
        handle.close()
    assert r.returncode == 75, r.stdout + r.stderr  # the CHILD reached the lock and found it busy
    assert "re-exec" in r.stdout + r.stderr
    assert repo.reexec_dirs() == []
    assert "reexec." not in repo.worktrees()


def test_child_never_reexecs_again(repo):
    target = repo.target()
    r = repo.run("--no-fetch", "--ref", target, env={"HERDR_DEPLOY_REEXEC": target})
    # the env var marks a child, but the local script differs: an internal error, never a second exec
    assert r.returncode != 0
    assert "internal error" in r.stderr and "re-exec" in r.stderr
    assert repo.reexec_dirs() == []


def test_no_reexec_refuses_with_the_documented_message(repo):
    target = repo.target(MARKER)
    r = repo.run("--no-fetch", "--ref", target, "--no-reexec")
    assert r.returncode != 0
    assert f"local deploy.sh differs from {target[:12]}'s; git pull or drop --no-reexec" in r.stderr
    assert "MARKER" not in r.stdout
    assert repo.reexec_dirs() == []


def test_no_reexec_with_an_identical_script_proceeds(repo):
    handle = hold_lock(repo)
    try:
        r = repo.run("--no-fetch", "--ref", repo.local, "--no-reexec")
    finally:
        handle.close()
    assert r.returncode == 75, r.stdout + r.stderr


def test_dry_run_warns_and_does_not_reexec(repo):
    target = repo.target(MARKER)
    r = repo.run("--dry-run", "--ref", target)
    out = r.stdout + r.stderr
    assert "MARKER" not in out
    warning = [l for l in out.splitlines() if "differs from" in l]
    assert len(warning) == 1 and "would run the target's" in warning[0] and target[:12] in warning[0]
    assert repo.reexec_dirs() == []
    assert not repo.state.exists()


def test_a_ref_that_does_not_resolve_still_fails_cleanly(repo):
    r = repo.run("--no-fetch", "--ref", "no-such-ref")
    assert r.returncode != 0
    assert "MARKER" not in r.stdout
