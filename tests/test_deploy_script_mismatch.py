"""deploy.sh refuses to deploy a commit whose deploy/control-plane/ differs from the running checkout's (uncommitted and
untracked files included, gitignored ones not), unless it runs as the pinned tool or with --allow-script-mismatch.

Real git repositories and real script execution; the deploy lock is the kernel's flock. Every run stops at the guard or at the first step after it (the
fixture's fleet config is junk), so nothing touches Docker.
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


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


class Repo:
    def __init__(self, tmp_path):
        self.root = tmp_path / "checkout"
        self.home = tmp_path / "home"
        self.home.mkdir()
        from tests.deploy_visual_source import published_main
        published_main(self.home, ROOT, "HEAD")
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

    def target(self):
        """Commit a different deploy.sh on a side branch; the checkout stays on `local`."""
        git(self.root, "checkout", "-q", "-b", "target")
        self.script.write_text(self.script.read_text() + "# a newer deploy.sh\n")
        git(self.root, "commit", "-q", "-am", "target")
        sha = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "main")
        return sha

    def target_with(self, *names, text="# newer\n"):
        """Like target(), but commit changes to the named files (helpers included) instead of deploy.sh."""
        git(self.root, "checkout", "-q", "-b", "target")
        for name in names:
            path = self.root / "deploy/control-plane" / name
            path.write_text((path.read_text() if path.exists() else "") + text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "target")
        sha = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "main")
        return sha

    def run(self, *args, env=None):
        e = dict(os.environ, HOME=str(self.home))
        e.pop("HERDR_DEPLOY_TOOL", None)
        e.update(env or {})
        return subprocess.run(["bash", str(self.script), *args, "--fleet-config", str(self.central)],
                              cwd=self.root, env=e, capture_output=True, text=True,
                              timeout=PROCESS_TIMEOUT)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


PAST_THE_CHECK = "central fleet config is invalid"  # the first step after the check: the fixture's config is junk


def test_identical_script_is_silent(repo):
    r = repo.run("--no-fetch", "--ref", repo.local)
    assert r.returncode == 1 and PAST_THE_CHECK in r.stderr, r.stdout + r.stderr
    assert "differs" not in r.stdout + r.stderr


def test_a_mismatch_from_a_checkout_is_refused_before_any_deploy_step(repo):
    target = repo.target()
    r = repo.run("--no-fetch", "--ref", target)
    assert r.returncode == 1, r.stdout + r.stderr
    assert (f"differs from {target[:12]}'s in 1 path(s): deploy.sh: deploy with the pinned tool "
            f"{repo.home}/.local/bin/herdr-deploy, or git pull this checkout; "
            "--allow-script-mismatch overrides") in r.stderr
    # the refusal came before any deploy step: no receipt or attempt, no worktree of the target, nothing running
    assert not list(repo.state.glob("*.json")) and not list(repo.state.glob("attempt-*"))
    assert git(repo.root, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not (repo.state / "rollout-owner.json").exists()  # the lock was released on exit


def test_a_refusal_happens_under_the_lock_and_releases_it_on_exit(repo):
    target = repo.target()
    assert repo.run("--no-fetch", "--ref", target).returncode == 1
    assert (repo.state / "rollout.lock").exists()  # it did take the lock
    handle = open(repo.state / "rollout.lock", "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # would raise if the refused deploy leaked the lock
    finally:
        handle.close()


def test_allow_script_mismatch_continues_with_a_warning(repo):
    target = repo.target()
    r = repo.run("--no-fetch", "--ref", target, "--allow-script-mismatch")
    assert r.returncode == 1 and PAST_THE_CHECK in r.stderr, r.stdout + r.stderr
    warning = [entry for entry in r.stderr.splitlines() if "differs from" in entry]
    assert len(warning) == 1 and warning[0].startswith("WARNING") and "--allow-script-mismatch" in warning[0]


def test_the_pinned_tool_warns_and_proceeds(repo, tmp_path):
    target = repo.target()
    tool = tmp_path / "bin" / "herdr-deploy"
    tool.parent.mkdir()
    tool.symlink_to(repo.script)
    r = repo.run("--no-fetch", "--ref", target, env={"HERDR_DEPLOY_TOOL": str(tool)})
    assert r.returncode == 1 and PAST_THE_CHECK in r.stderr, r.stdout + r.stderr
    assert f"WARNING: this deploy/control-plane ({repo.root}/deploy/control-plane) differs from {target[:12]}'s in 1 path(s): deploy.sh" in r.stderr
    assert "pinned tool" in r.stderr


def test_a_tool_link_to_another_script_does_not_make_this_one_canonical(repo, tmp_path):
    target = repo.target()
    tool = tmp_path / "bin" / "herdr-deploy"
    tool.parent.mkdir()
    tool.symlink_to(SRC / "deploy.sh")
    r = repo.run("--no-fetch", "--ref", target, env={"HERDR_DEPLOY_TOOL": str(tool)})
    assert r.returncode == 1 and f"deploy with the pinned tool {tool}" in r.stderr


def test_dry_run_warns_and_never_refuses(repo):
    target = repo.target()
    r = repo.run("--dry-run", "--ref", target)
    warning = [entry for entry in (r.stdout + r.stderr).splitlines() if "differs from" in entry]
    assert len(warning) == 1 and warning[0].startswith("WARNING") and target[:12] in warning[0]
    assert "overrides" not in r.stdout + r.stderr
    assert not repo.state.exists()  # a dry run never takes the lock


def test_a_ref_that_does_not_resolve_still_fails_cleanly(repo):
    r = repo.run("--no-fetch", "--ref", "no-such-ref")
    assert r.returncode != 0
    assert "differs" not in r.stderr


def test_a_differing_helper_is_refused_even_when_deploy_sh_is_identical(repo):
    target = repo.target_with("deploy-state.py")
    r = repo.run("--no-fetch", "--ref", target)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "in 1 path(s): deploy-state.py: deploy with the pinned tool" in r.stderr


def test_an_uncommitted_edit_counts(repo):
    repo.script.write_text(repo.script.read_text() + "# uncommitted\n")
    r = repo.run("--no-fetch", "--ref", repo.local)
    assert r.returncode == 1 and "in 1 path(s): deploy.sh:" in r.stderr, r.stdout + r.stderr


def test_an_untracked_file_counts(repo):
    (repo.root / "deploy/control-plane/stray-helper.sh").write_text("echo hi\n")
    r = repo.run("--no-fetch", "--ref", repo.local)
    assert r.returncode == 1 and "in 1 path(s): stray-helper.sh:" in r.stderr, r.stdout + r.stderr


def test_more_than_five_paths_names_five_and_a_count(repo):
    names = [f"extra-{i}.sh" for i in range(8)]
    target = repo.target_with(*names)
    r = repo.run("--no-fetch", "--ref", target)
    assert r.returncode == 1, r.stdout + r.stderr
    line = next(entry for entry in r.stderr.splitlines() if "differs from" in entry)
    assert "in 8 path(s):" in line and "and 3 more" in line
    assert sum(n in line for n in names) == 5


def test_a_path_list_bigger_than_the_pipe_buffer_is_still_refused_with_the_message(repo):
    # a stray untracked tree (a venv, node_modules) lists thousands of paths: listing only the first 5 must not close the
    # pipe early (SIGPIPE under pipefail would end the deploy with status 141 and no message)
    stray = repo.root / "deploy/control-plane/stray-venv"
    stray.mkdir()
    for i in range(3000):
        (stray / f"module-with-a-long-enough-name-{i:05d}.py").write_text("")
    r = repo.run("--no-fetch", "--ref", repo.local)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "in 3000 path(s):" in r.stderr and "and 2995 more" in r.stderr
