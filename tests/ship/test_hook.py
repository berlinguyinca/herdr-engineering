"""The managed pre-push hook: real repos, a real bare origin and real `git push`, so git itself runs the hook.
`herdr-eng` on PATH is a tiny launcher that runs this checkout's real CLI."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering.ship import approval
from herdr_engineering.ship.hook import HOOK_MARKER, REFUSED_EXIT, check_push, install_pre_push
from tests.ship.shiphelp import ROOT, commit, git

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


def enrol(repo: Path, mode: str = "on") -> None:
    (repo / ".herdr").mkdir(exist_ok=True)
    (repo / ".herdr" / "pipeline.yaml").write_text(f"mode: {mode}\n")
    git(repo, "add", ".herdr")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "-m", f"mode {mode}")


def fake_cli(bin_dir: Path, code: int) -> None:
    """A `herdr-eng` that crashes with `code` and junk output, ahead of the real one on PATH."""
    path = bin_dir / "herdr-eng"
    path.write_text(f"#!/bin/sh\ncat >/dev/null\necho junk >&2\nexit {code}\n")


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
    enrol(repo)
    assert install_pre_push(repo) == "installed"
    done = push(repo)
    assert done.returncode != 0
    assert head(repo) in done.stderr
    assert "herdr-eng ship" in done.stderr


def test_push_of_approved_sha_passes(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    install_pre_push(repo)
    approve(repo)
    assert push(repo).returncode == 0


def test_wip_push_passes(repo: Path, cli_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enrol(repo)
    install_pre_push(repo)
    monkeypatch.setenv("HERDR_SHIP_WIP", "1")
    assert push(repo).returncode == 0


def test_no_verify_skips_it(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    install_pre_push(repo)
    assert push(repo, "--no-verify").returncode == 0


def test_existing_pre_push_is_chained_not_replaced(repo: Path, cli_path: Path) -> None:
    enrol(repo)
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
    enrol(repo)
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
    enrol(repo)
    install_pre_push(repo)
    tools = ("git", "sh", "cat", "dirname", "printf", "touch")
    dirs = {str(Path(found).parent) for t in tools if (found := shutil.which(t)) is not None}
    monkeypatch.setenv("PATH", os.pathsep.join(sorted(dirs)))
    assert shutil.which("herdr-eng") is None
    assert shutil.which("git") is not None and shutil.which("sh") is not None
    assert push(repo).returncode == 0


def test_worktree_approval_passes_a_push_from_another_worktree(
    repo: Path, cli_path: Path, tmp_path: Path
) -> None:
    enrol(repo)
    install_pre_push(repo)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "feat/y", str(wt))
    commit(wt, "w.txt")
    approve(wt)  # recorded from the worktree...
    done = subprocess.run(
        ["git", "-C", str(repo), "push", "origin", f"{head(wt)}:refs/heads/feat/y"],
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr  # ...passes a push run from the main checkout


@pytest.mark.parametrize("code", [1, 2, 127])
def test_a_broken_herdr_eng_warns_and_lets_the_push_through(
    repo: Path, cli_path: Path, code: int
) -> None:
    enrol(repo)
    install_pre_push(repo)
    fake_cli(cli_path, code)
    done = push(repo)
    assert done.returncode == 0
    assert f"herdr-eng exited {code}" in done.stderr


def test_real_refusal_uses_the_dedicated_exit_code(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    done = subprocess.run(
        ["herdr-eng", "ship", "pre-push"], cwd=repo, input=f"r {head(repo)} r {ZERO}\n",
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == REFUSED_EXIT
    assert REFUSED_EXIT not in (0, 1, 2)


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_ship_installs_nothing_unless_mode_is_on(repo: Path, mode: str) -> None:
    import io

    from herdr_engineering.ship.command import _repair_hook

    enrol(repo, mode)
    _repair_hook(repo, io.StringIO())
    assert not hook_file(repo).exists()


def test_installed_hook_is_disarmed_when_mode_switches_off(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    install_pre_push(repo)
    enrol(repo, "off")
    assert push(repo).returncode == 0


def test_second_foreign_hook_never_destroys_the_chained_one(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    for n in (1, 2):
        hook.write_text(f"#!/bin/sh\ncat >/dev/null\ntouch '{repo.parent}/ran{n}'\n")
        hook.chmod(0o755)
        install_pre_push(repo)
    assert (hook.parent / "pre-push.herdr-chained").is_file()
    assert (hook.parent / "pre-push.herdr-chained.01").is_file()
    approve(repo)
    assert push(repo).returncode == 0
    assert (repo.parent / "ran1").exists() and (repo.parent / "ran2").exists()


def test_non_executable_foreign_hook_is_kept_but_not_run(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{repo.parent}/ran'\nexit 1\n")
    hook.chmod(0o644)
    assert install_pre_push(repo) == "chained"
    approve(repo)
    assert push(repo).returncode == 0  # git ignores a non-executable hook too
    assert not (repo.parent / "ran").exists()


def test_check_push_rules(repo: Path) -> None:
    enrol(repo)
    sha = head(repo)
    line = f"refs/heads/feat/x {sha} refs/heads/feat/x {ZERO}"
    assert check_push(repo, [line], {}) is not None
    assert check_push(repo, [line], {"HERDR_SHIP_WIP": "1"}) is None
    assert check_push(repo, [f"(delete) {ZERO} refs/heads/feat/x {sha}", ""], {}) is None
    approve(repo)
    assert check_push(repo, [line], {}) is None


def test_a_tag_push_is_not_refused(repo: Path) -> None:
    enrol(repo)
    sha = head(repo)
    assert check_push(repo, [f"refs/tags/v1 {sha} refs/tags/v1 {ZERO}"], {}) is None
    assert check_push(repo, [f"refs/heads/feat/x {sha} refs/heads/feat/x {ZERO}"], {}) is not None


def test_a_tag_pushed_onto_a_branch_is_checked(repo: Path) -> None:
    enrol(repo)
    sha = head(repo)
    assert check_push(repo, [f"refs/tags/v1 {sha} refs/heads/feat/x {ZERO}"], {}) is not None


def test_a_dangling_symlink_at_the_hook_path_is_chained_not_written_through(repo: Path) -> None:
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    elsewhere = repo.parent / "elsewhere-hook"
    hook.symlink_to(elsewhere)
    assert install_pre_push(repo) == "chained"
    assert not elsewhere.exists()  # nothing was written through the link
    assert (hook.parent / "pre-push.herdr-chained").is_symlink()
    assert HOOK_MARKER in hook.read_text()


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


def test_second_chained_hook_can_still_veto(repo: Path, cli_path: Path) -> None:
    enrol(repo)
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    for body in ("exit 0", "exit 1"):
        hook.write_text(f"#!/bin/sh\ncat >/dev/null\n{body}\n")
        hook.chmod(0o755)
        install_pre_push(repo)
    assert (hook.parent / "pre-push.herdr-chained.01").is_file()
    approve(repo)
    assert push(repo).returncode != 0


def test_chained_slots_are_capped_and_the_foreign_hook_is_left_in_place(repo: Path) -> None:
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    (hook.parent / "pre-push.herdr-chained").write_text("x")
    for n in range(1, 100):
        (hook.parent / f"pre-push.herdr-chained.{n:02d}").write_text("x")
    hook.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(RuntimeError, match="too many"):
        install_pre_push(repo)
    assert hook.read_text() == "#!/bin/sh\nexit 0\n"


def test_dangling_symlink_slot_counts_as_taken(repo: Path) -> None:
    hook = hook_file(repo)
    hook.parent.mkdir(exist_ok=True)
    slot = hook.parent / "pre-push.herdr-chained"
    slot.symlink_to(hook.parent / "nowhere")
    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    assert install_pre_push(repo) == "chained"
    assert slot.is_symlink() and not slot.exists()
    assert (hook.parent / "pre-push.herdr-chained.01").is_file()
