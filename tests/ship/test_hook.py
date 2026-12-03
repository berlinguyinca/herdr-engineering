"""The managed pre-push hook: real repos, a real bare origin and real `git push`, so git itself runs the hook.
`herdr-eng` on PATH is a tiny launcher that runs this checkout's real CLI."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering.ship import approval
from herdr_engineering.ship.hook import HOOK_MARKER, check_push, install_pre_push
from tests.ship.shiphelp import ROOT
from tests.ship.test_review import commit, git

ZERO = "0" * 40


@pytest.fixture
def cli_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "herdr-eng"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m herdr_engineering.cli "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.delenv("HERDR_SHIP_WIP", raising=False)
    return bin_dir


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def push(repo: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), "push", *extra, "origin", "HEAD:refs/heads/feat/x"],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def approve(repo: Path) -> str:
    sha = head(repo)
    approval.write_approval(repo, approval.Approval(sha, "approve", "opus", 1, "r.md"))
    return sha


def hook_file(repo: Path) -> Path:
    return (
        Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        / "hooks"
        / "pre-push"
    )


def test_push_without_approval_is_refused(repo: Path, cli_path: Path) -> None:
    assert install_pre_push(repo) == "installed"
    done = push(repo)
    assert done.returncode != 0
    assert head(repo) in done.stderr
    assert "herdr-eng ship" in done.stderr


def test_push_of_approved_sha_passes(repo: Path, cli_path: Path) -> None:
    install_pre_push(repo)
    approve(repo)
    assert push(repo).returncode == 0


def test_wip_push_passes(repo: Path, cli_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_pre_push(repo)
    monkeypatch.setenv("HERDR_SHIP_WIP", "1")
    assert push(repo).returncode == 0


def test_no_verify_skips_it(repo: Path, cli_path: Path) -> None:
    install_pre_push(repo)
    assert push(repo, "--no-verify").returncode == 0


def test_existing_pre_push_is_chained_not_replaced(repo: Path, cli_path: Path) -> None:
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    marker = repo.parent / "foreign-ran"
    hook.write_text(
        f"#!/bin/sh\ncat >/dev/null\ntouch '{marker}'\n[ -e '{repo.parent}/veto' ] && exit 1\nexit 0\n"
    )
    hook.chmod(0o755)
    assert install_pre_push(repo) == "chained"
    assert HOOK_MARKER in hook.read_text()
    assert (hook.parent / "pre-push.herdr-chained").is_file()
    approve(repo)
    assert push(repo).returncode == 0
    assert marker.exists()
    (repo.parent / "veto").write_text("")
    commit(repo, "c.txt")
    approve(repo)
    assert push(repo).returncode != 0  # the foreign hook still vetoes


def test_install_is_idempotent_and_repairs_a_modified_hook(repo: Path) -> None:
    assert install_pre_push(repo) == "installed"
    assert install_pre_push(repo) == "current"
    hook = hook_file(repo)
    hook.write_text(hook.read_text() + "\necho tampered\n")
    assert install_pre_push(repo) == "installed"
    assert "tampered" not in hook.read_text()
    assert not (hook.parent / "pre-push.herdr-chained").exists()
    hook.chmod(0o644)
    assert install_pre_push(repo) == "installed"
    assert os.access(hook, os.X_OK)


def test_worktree_shares_the_hook(repo: Path, cli_path: Path, tmp_path: Path) -> None:
    install_pre_push(repo)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "feat/y", str(wt))
    commit(wt, "w.txt")
    assert hook_file(wt) == hook_file(repo)
    assert install_pre_push(wt) == "current"
    done = subprocess.run(
        ["git", "-C", str(wt), "push", "origin", "HEAD:refs/heads/feat/y"],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode != 0
    assert "herdr-eng ship" in done.stderr


def test_hook_fails_open_without_herdr_eng_on_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_pre_push(repo)
    git_dir = Path(
        subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
    ).parent
    monkeypatch.setenv("PATH", f"{git_dir}:/usr/bin:/bin")
    assert subprocess.run(["sh", "-c", "command -v herdr-eng"]).returncode != 0
    assert push(repo).returncode == 0


def test_check_push_rules(repo: Path) -> None:
    sha = head(repo)
    line = f"refs/heads/feat/x {sha} refs/heads/feat/x {ZERO}"
    assert check_push(repo, [line], {}) is not None
    assert check_push(repo, [line], {"HERDR_SHIP_WIP": "1"}) is None
    assert check_push(repo, [f"(delete) {ZERO} refs/heads/feat/x {sha}", ""], {}) is None
    approve(repo)
    assert check_push(repo, [line], {}) is None


def test_ship_repairs_the_hook_only_when_enrolled(repo: Path) -> None:
    import io

    from herdr_engineering.ship.command import _repair_hook

    _repair_hook(repo, io.StringIO())
    assert not hook_file(repo).exists()
    (repo / ".herdr").mkdir()
    (repo / ".herdr" / "pipeline.yaml").write_text("mode: on\n")
    git(repo, "add", ".herdr")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", "enrol")
    _repair_hook(repo, io.StringIO())
    assert HOOK_MARKER in hook_file(repo).read_text()
