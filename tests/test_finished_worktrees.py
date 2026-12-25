"""``disk_hygiene.finished_roots``: real git repos with a bare origin, real tar files, real processes.

Only the GitHub "is there an open PR" answer is supplied through the reaper's ``open_pr`` seam (a temp repo has
no GitHub), the same way the existing reaper tests supply PR state."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from pathlib import Path

import pytest

from herdr_engineering import cleanup_command, finished_worktrees
from herdr_engineering.cleanup_command import Refusal, cleanup, configured_roots
from herdr_engineering.disk_hygiene import load_policy, reap_worktrees
from herdr_engineering.finished_worktrees import gh_open_pr
from herdr_engineering.worktree_archive import snapshot, verify_archive, write_archive

from .test_cleanup_command import Env, git
from .test_disk_hygiene import DAY, policy


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERDR_ENGINEERING_STATE", str(tmp_path / "state"))


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = Env(tmp_path, root=tmp_path.resolve() / "projects")
    (env.repo / ".gitignore").write_text("*.local\n/data/\n*.env\ntarget\nbuild\nnode_modules\n.angular\n")
    git(env.repo, "add", ".gitignore")
    git(env.repo, "commit", "-qm", "ignore")
    git(env.repo, "push", "-q", "origin", "HEAD:main")
    git(env.repo, "fetch", "-q", "origin")
    return env


def archive_dir(env: Env) -> Path:
    return env.base / "state" / "worktree-archive"


def reap(env: Env, *, dry_run: bool = False, ahead_days: float = 8, open_pr=lambda *_: False,  # noqa: ANN001
         extra_repos: list[Path] | None = None, **kw: object) -> dict:
    kw.setdefault("finished_roots", (str(env.roots[0]),))
    out = reap_worktrees(policy(**kw), dry_run=dry_run, now=time.time() + ahead_days * DAY,
                         extra_repos=extra_repos, temp_worktree_parents=[],
                         scratch_root=env.base / "scratch", open_pr=open_pr)
    return {Path(w["path"]).name: w for r in out["repos"] for w in r["worktrees"]}


def manifest(env: Env) -> list[dict]:
    return [json.loads(line) for line in (archive_dir(env) / "manifest.jsonl").read_text().splitlines()]


def with_ignored(env: Env, name: str = "done") -> Path:
    wt = env.worktree(name)
    (wt / "notes.local").write_text("private notes\n")
    (wt / "data" / "deep").mkdir(parents=True)
    (wt / "data" / "deep" / "result.csv").write_text("1,2,3\n")
    (wt / "data" / "link").symlink_to("deep/result.csv")
    (wt / "build" / "out").mkdir(parents=True)
    (wt / "build" / "out" / "app.bin").write_text("rebuildable")
    (wt / "build" / "out" / "signing.pem").write_text("KEY\n")
    (wt / "node_modules" / "x").mkdir(parents=True)
    (wt / "node_modules" / "x" / "secret.pem").write_text("dependency fixture")
    (wt / ".angular").mkdir()
    (wt / ".angular" / "cache").write_text("cache")
    return wt


def kept(env: Env, wt: Path, reason: str, **kw: object) -> None:
    row = reap(env, **kw)[wt.name]  # type: ignore[arg-type]
    assert (row["action"], row["reason"]) == ("kept", reason), row
    assert wt.is_dir()
    assert not archive_dir(env).exists() or not list(archive_dir(env).rglob("*.tar.gz"))


# --- removal, archive, restore ------------------------------------------------------------------

def test_finished_worktree_is_archived_pinned_removed_and_restorable(env: Env) -> None:
    wt = with_ignored(env)
    head = git(wt, "rev-parse", "HEAD").strip()
    row = reap(env)["done"]
    assert row["action"] == "removed", row
    assert not wt.exists() and env.repo.is_dir()

    entry, = manifest(env)
    archive = Path(entry["archive"])
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert stat.S_IMODE(archive_dir(env).stat().st_mode) == 0o700
    with tarfile.open(archive) as tar:
        names = set(tar.getnames())
    assert {"notes.local", "data/deep/result.csv", "data/link", "build/out/signing.pem"} <= names
    assert not any(n.startswith(("node_modules", ".angular", "build/out/app")) for n in names)
    assert git(env.repo, "rev-parse", entry["ref"]).strip() == head
    assert entry["ref"] == "refs/worktree-archive/done" and entry["branch"] == "done"
    assert not list(archive_dir(env).glob("*.part"))

    subprocess.run(["sh", "-c", entry["restore"]], check=True, capture_output=True)
    assert git(wt, "rev-parse", "HEAD").strip() == head
    assert (wt / "notes.local").read_text() == "private notes\n"
    assert (wt / "data" / "deep" / "result.csv").read_text() == "1,2,3\n"
    assert os.readlink(wt / "data" / "link") == "deep/result.csv"
    assert (wt / "build" / "out" / "signing.pem").read_text() == "KEY\n"


def test_nothing_ignored_still_pins_and_records_a_restore_command(env: Env) -> None:
    wt = env.worktree("done")
    assert reap(env)["done"]["action"] == "removed"
    entry, = manifest(env)
    assert entry["archive"] == "" and not list(archive_dir(env).glob("*.tar.gz"))
    subprocess.run(["sh", "-c", entry["restore"]], check=True, capture_output=True)
    assert wt.is_dir()


def test_dry_run_writes_nothing(env: Env) -> None:
    wt = with_ignored(env)
    assert reap(env, dry_run=True)["done"]["action"] == "would_remove"
    assert wt.is_dir() and not (env.base / "state").exists()
    assert git(env.repo, "for-each-ref", "refs/worktree-archive") == ""


def test_existing_pin_of_another_head_is_not_moved(env: Env) -> None:
    env.worktree("done")
    old = git(env.repo, "rev-parse", "HEAD~1").strip()
    git(env.repo, "update-ref", "refs/worktree-archive/done", old)
    assert reap(env)["done"]["action"] == "removed"
    assert git(env.repo, "rev-parse", "refs/worktree-archive/done").strip() == old
    assert manifest(env)[0]["ref"].startswith("refs/worktree-archive/done-")


def test_head_behind_the_remote_branch_or_only_on_a_pr_head_is_finished(env: Env) -> None:
    behind = env.worktree("behind")
    env.commit(behind)
    git(behind, "push", "-q", "origin", "behind")
    git(behind, "reset", "-q", "--hard", "HEAD~1")
    pr = env.worktree("prhead", push=False)
    (pr / "notes.local").write_text("only on this disk\n")
    env.commit(pr, "pr.txt")
    git(pr, "push", "-q", "origin", "HEAD:refs/pull/7/head")
    rows = reap(env)
    assert rows["behind"]["action"] == "removed" and rows["prhead"]["action"] == "removed", rows


def test_detached_finished_worktree_is_removed(env: Env) -> None:
    wt = env.worktree("det")
    git(wt, "checkout", "-q", "--detach")
    assert reap(env)["det"]["action"] == "removed"


# --- refusals ------------------------------------------------------------------------------------

def test_dirty_kept(env: Env) -> None:
    wt = env.worktree("done")
    (wt / "wip.txt").write_text("unsaved")
    kept(env, wt, "dirty")


def test_hidden_edits_kept(env: Env) -> None:
    wt = env.worktree("done")
    git(wt, "update-index", "--skip-worktree", "a.txt")
    kept(env, wt, "hidden_index_state")


def test_locked_kept(env: Env) -> None:
    wt = env.worktree("done")
    git(env.repo, "worktree", "lock", str(wt))
    kept(env, wt, "locked")


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD",
                                    "REVERT_HEAD", "BISECT_LOG"])
def test_operation_in_progress_kept(env: Env, marker: str) -> None:
    wt = env.worktree("done")
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir").strip())
    if marker.startswith("rebase"):
        (gitdir / marker).mkdir()
    else:
        (gitdir / marker).write_text(git(wt, "rev-parse", "HEAD"))
    kept(env, wt, "operation_in_progress")


def test_real_bisect_kept(env: Env) -> None:
    wt = env.worktree("done")
    git(wt, "bisect", "start")
    kept(env, wt, "operation_in_progress")


def test_process_using_it_kept(env: Env) -> None:
    wt = env.worktree("done")
    proc = subprocess.Popen(["sleep", "60"], cwd=wt)
    try:
        kept(env, wt, "in_use")
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize(("ttl", "ahead"), [(0, 2.5), (10, 8)])
def test_idle_at_least_the_ttl_and_never_less_than_three_days(env: Env, ttl: float, ahead: float) -> None:
    wt = env.worktree("done")
    kept(env, wt, "recent_activity", ttl_days=ttl, ahead_days=ahead)


def test_ttl_zero_reaps_after_three_days(env: Env) -> None:
    env.worktree("done")
    assert reap(env, ttl_days=0, ahead_days=3.1)["done"]["action"] == "removed"


def test_open_pr_kept(env: Env) -> None:
    wt = env.worktree("done")
    seen: list[tuple[str, str]] = []

    def is_open(path: Path, branch: str, head: str) -> bool:
        seen.append((branch, head))
        return True
    kept(env, wt, "pr_open", open_pr=is_open)
    assert seen == [("done", git(wt, "rev-parse", "HEAD").strip())]


def test_unknown_pr_state_kept(env: Env) -> None:
    wt = env.worktree("done")
    kept(env, wt, "pr_unknown", open_pr=lambda *_: None)


def test_real_gh_lookup_is_unknown_for_a_repo_that_is_not_on_github(env: Env) -> None:
    wt = env.worktree("done")
    assert gh_open_pr(wt, "done", git(wt, "rev-parse", "HEAD").strip()) is None


def test_unpushed_commit_kept(env: Env) -> None:
    wt = env.worktree("done")
    env.commit(wt)
    kept(env, wt, "not_on_remote")


def test_branch_deleted_on_the_remote_is_kept_despite_stale_tracking_refs(env: Env) -> None:
    wt = env.worktree("done", push=False)
    env.commit(wt)
    git(wt, "push", "-q", "origin", "done")
    git(env.origin, "branch", "-q", "-D", "done")
    assert git(env.repo, "rev-parse", "refs/remotes/origin/done").strip()
    kept(env, wt, "not_on_remote")


def test_unreachable_remote_kept(env: Env) -> None:
    wt = env.worktree("done")
    env.origin.rename(env.base / "gone.git")
    kept(env, wt, "remote_unreachable")


def test_a_hanging_remote_is_asked_once_and_keeps_every_worktree(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = env.base / "asked"
    hang = env.base / "hang"
    hang.write_text(f"#!/bin/sh\necho x >> '{asked}'\nexec sleep 20\n")
    hang.chmod(0o755)
    env.worktree("one")
    env.worktree("two")
    git(env.repo, "config", "protocol.ext.allow", "always")
    git(env.repo, "remote", "set-url", "origin", f"ext::{hang}")
    monkeypatch.setattr(finished_worktrees, "LS_REMOTE_TIMEOUT", 3)
    rows = reap(env)
    assert {n: r["reason"] for n, r in rows.items()} == dict.fromkeys(("one", "two"), "remote_unreachable")
    assert asked.read_text().split() == ["x"]


def test_main_checkout_grandchildren_and_symlinks_are_never_touched(env: Env) -> None:
    nested = env.roots[0] / "group" / "deep"
    git(env.repo, "worktree", "add", "-q", "-b", "deep", str(nested), "origin/main")
    git(nested, "push", "-q", "origin", "deep")
    outside = env.base / "elsewhere"
    git(env.repo, "worktree", "add", "-q", "-b", "elsewhere", str(outside), "origin/main")
    git(outside, "push", "-q", "origin", "elsewhere")
    (env.roots[0] / "alias").symlink_to(outside)
    rows = reap(env)
    assert not rows, rows
    assert env.repo.is_dir() and nested.is_dir() and outside.is_dir()


@pytest.mark.parametrize("parent", ["data", "build"])
def test_nested_repository_in_ignored_files_kept(env: Env, parent: str) -> None:
    wt = env.worktree("done")
    inner = wt / parent / "vendored"
    inner.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(inner)], check=True)
    row = reap(env)["done"]
    assert row["action"] == "kept" and row["reason"] in ("nested_repository", "ignored_files"), row
    assert inner.is_dir() and not list(archive_dir(env).rglob("*.tar.gz"))


def test_unreadable_ignored_file_keeps_the_worktree(env: Env) -> None:
    wt = env.worktree("done")
    secret = wt / "notes.local"
    secret.write_text("x")
    secret.chmod(0)
    try:
        if os.access(secret, os.R_OK):
            pytest.skip("running as a user that reads mode 000 files")
        row = reap(env)["done"]
        assert row["action"] == "kept" and wt.is_dir(), row
        assert not list(archive_dir(env).rglob("*.tar.gz*"))
    finally:
        secret.chmod(0o600)


def test_an_existing_archive_is_never_overwritten(env: Env) -> None:
    wt = env.worktree("done")
    (wt / "notes.local").write_text("new")
    head = git(wt, "rev-parse", "HEAD").strip()
    now = time.time() + 8 * DAY
    archive_dir(env).mkdir(parents=True)
    existing = archive_dir(env) / f"done-{head[:12]}-{time.strftime('%Y%m%d%H%M%S', time.localtime(now))}.tar.gz"
    existing.write_text("precious")
    out = reap_worktrees(policy(finished_roots=(str(env.roots[0]),)), now=now, temp_worktree_parents=[],
                         scratch_root=env.base / "scratch", open_pr=lambda *_: False)
    row = out["repos"][0]["worktrees"][0]
    assert (row["action"], row["reason"]) == ("kept", "archive_exists"), row
    assert existing.read_text() == "precious" and wt.is_dir()


def test_a_change_after_the_archive_was_written_keeps_the_worktree(env: Env) -> None:
    """A concurrent writer edits an archived file in the last window: archive recorded, final checks running."""
    wt = env.worktree("done")
    (wt / "notes.local").write_text("archived")
    recorded = archive_dir(env) / "manifest.jsonl"
    done = threading.Event()

    def write_late() -> None:
        while not done.is_set():
            if recorded.exists() and recorded.stat().st_size:
                (wt / "notes.local").write_text("late")
                return
            time.sleep(0.001)
    writer = threading.Thread(target=write_late)
    writer.start()
    try:
        row = reap(env)["done"]
    finally:
        done.set()
        writer.join()
    assert (row["action"], row["reason"]) == ("kept", "changed"), row
    assert (wt / "notes.local").read_text() == "late"
    assert not list(archive_dir(env).glob("*.tar.gz")) and manifest(env) == []


def test_a_removal_git_refuses_leaves_no_archive_or_manifest_line(env: Env) -> None:
    """git no longer finds the worktree by its path (stale registration), so it refuses on every run."""
    wt = env.worktree("done")
    (wt / "notes.local").write_text("private")
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir").strip())
    (gitdir / "gitdir").write_text(str(env.base / "elsewhere" / ".git") + "\n")
    for ahead in (8, 9):
        row = reap(env, ahead_days=ahead)["done"]
        assert (row["action"], row["reason"]) == ("kept", "git_refused"), row
    assert (wt / "notes.local").read_text() == "private"
    assert not list(archive_dir(env).glob("*.tar.gz")) and manifest(env) == []


@pytest.mark.parametrize("ignored", [True, False])
def test_a_removal_that_stops_halfway_keeps_archive_and_manifest(env: Env, ignored: bool) -> None:
    wt = env.worktree("done")
    if ignored:
        (wt / "notes.local").write_text("private")
    env.roots[0].chmod(0o555)  # git empties the worktree, then cannot remove the directory itself
    try:
        if os.access(env.roots[0], os.W_OK):
            pytest.skip("running as a user that ignores directory modes")
        row = reap(env)["done"]
    finally:
        env.roots[0].chmod(0o755)
    assert row["action"] == "kept" and not (wt / "a.txt").exists(), row
    entry, = manifest(env)
    if not ignored:
        assert entry["archive"] == ""
        return
    assert not (wt / "notes.local").exists()
    with tarfile.open(entry["archive"]) as tar:
        assert "notes.local" in tar.getnames()


@pytest.mark.parametrize("name", [".wt-foo", "a..b", "x.lock", "dot."])
def test_directory_names_git_forbids_in_refs_are_reaped_too(env: Env, name: str) -> None:
    wt = env.roots[0] / name
    git(env.repo, "worktree", "add", "-q", "-b", "plain", str(wt), "origin/main")
    git(wt, "push", "-q", "origin", "plain")
    head = git(wt, "rev-parse", "HEAD").strip()
    row = reap(env)[name]
    assert row["action"] == "removed", row
    entry, = manifest(env)
    assert git(env.repo, "rev-parse", entry["ref"]).strip() == head
    subprocess.run(["sh", "-c", entry["restore"]], check=True, capture_output=True)
    assert wt.is_dir()


@pytest.mark.parametrize(("arrival", "reason"), [("process", "in_use"), ("commit", "changed")])
def test_a_process_or_commit_that_arrives_during_the_last_comparison_keeps_the_worktree(
        env: Env, monkeypatch: pytest.MonkeyPatch, arrival: str, reason: str) -> None:
    """Comparing a large archive takes minutes, so use and HEAD are checked again after it.

    Without ignored files the real comparison runs exactly once, last; the arrival is timed to its end."""
    wt = env.worktree("done")
    compare = finished_worktrees._refuse_changed
    started: list[subprocess.Popen[bytes]] = []

    def compare_then_arrive(*args: object) -> None:
        compare(*args)  # type: ignore[arg-type]
        if arrival == "process":
            started.append(subprocess.Popen(["sleep", "60"], cwd=wt))
        else:
            env.commit(wt)
    monkeypatch.setattr(finished_worktrees, "_refuse_changed", compare_then_arrive)
    try:
        row = reap(env)["done"]
    finally:
        for proc in started:
            proc.kill()
            proc.wait()
    assert (row["action"], row["reason"]) == ("kept", reason), row
    assert (wt / "a.txt").exists()


def test_unwritable_state_dir_keeps_the_worktree(env: Env) -> None:
    wt = env.worktree("done")
    (env.base / "state").write_text("a file, not a directory")
    row = reap(env)["done"]
    assert row["action"] == "kept" and wt.is_dir(), row


@pytest.mark.parametrize("change", ["content", "added", "link"])
def test_archive_verification_rejects_anything_that_changed(env: Env, tmp_path: Path, change: str) -> None:
    wt = with_ignored(env)
    items = ["data", "notes.local"]
    before = snapshot(wt, items)
    part = tmp_path / "a.part"
    with part.open("wb") as handle:
        write_archive(wt, before, handle)
    verify_archive(part, before)
    if change == "content":
        (wt / "notes.local").write_text("rewritten")
    elif change == "added":
        (wt / "data" / "new.txt").write_text("late")
    else:
        (wt / "data" / "link").unlink()
        (wt / "data" / "link").symlink_to("elsewhere")
    with pytest.raises(Refusal, match="archive_mismatch"):
        verify_archive(part, snapshot(wt, items))


# --- scope ---------------------------------------------------------------------------------------

def test_off_by_default_and_never_widens_cleanup(env: Env) -> None:
    wt = env.worktree("done")
    assert load_policy({}).finished_roots == ()
    assert not reap(env, finished_roots=())
    listed = load_policy({"finished_roots": [str(env.roots[0])]})
    assert listed.roots == () and str(env.roots[0]) not in map(str, configured_roots(listed.roots))
    with pytest.raises(Refusal, match="outside_roots"):
        cleanup("worktree", wt, roots=configured_roots(listed.roots, scratch=env.base / "scratch"),
                temp_worktree_parents=[])
    assert wt.is_dir()


def test_an_agent_repo_listing_does_not_duplicate_rows(env: Env) -> None:
    env.worktree("done")
    out = reap_worktrees(policy(finished_roots=(str(env.roots[0]),), repos=(env.repo,)),
                         now=time.time() + 8 * DAY, temp_worktree_parents=[],
                         scratch_root=env.base / "scratch", open_pr=lambda *_: False)
    assert [w["action"] for r in out["repos"] for w in r["worktrees"]] == ["removed"]
    assert out["removed"] == 1 and out["kept"] == 0


@pytest.mark.parametrize("configured", [True, False])
def test_the_job_reports_an_error_when_git_cannot_run_for_any_repository(
        env: Env, monkeypatch: pytest.MonkeyPatch, configured: bool) -> None:
    wt = env.worktree("done")
    (env.base / "empty").mkdir()

    def status() -> str:
        return reap_worktrees(policy(finished_roots=(str(env.roots[0]),), repos=(env.repo,) if configured else ()),
                              now=time.time(), temp_worktree_parents=[], scratch_root=env.base / "scratch",
                              open_pr=lambda *_: False)["status"]
    assert status() == "ok"
    monkeypatch.setenv("PATH", str(env.base / "empty"))
    assert status() == "error"
    assert wt.is_dir()


def test_one_failing_repository_among_working_ones_is_not_a_job_error(
        env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.worktree("done")
    hanging = env.base / "hanging"
    shim = env.base / "shim" / "git"  # the real git, except that it hangs for one repository
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\ncase " $* " in *" {hanging} "*) exec sleep 60;; esac\n'
                    f'exec "{shutil.which("git")}" "$@"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cleanup_command, "GIT_TIMEOUT", 3)
    out = reap_worktrees(policy(finished_roots=(str(env.roots[0]),), repos=(hanging,)), now=time.time(),
                         temp_worktree_parents=[], scratch_root=env.base / "scratch", open_pr=lambda *_: False)
    assert ["error" in r for r in out["repos"]] == [True, False], out
    assert out["status"] == "ok"


def test_repo_argument_restricts_the_finished_sweep(env: Env, tmp_path: Path) -> None:
    wt = env.worktree("done")
    other = tmp_path / "unrelated"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    assert not reap(env, extra_repos=[other])
    assert wt.is_dir()


@pytest.mark.parametrize("value", [["relative"], [""], "/a/scalar", [1]])
def test_invalid_finished_roots_fail_closed(value: object) -> None:
    loaded = load_policy({"finished_roots": value})
    assert loaded.config_error and not loaded.enabled and not loaded.worktrees


def test_cli_dry_run_with_a_config_in_a_temp_home(env: Env, tmp_path: Path) -> None:
    """The real command line: the config key is read and a dry run writes nothing."""
    import sys
    wt = env.worktree("done")
    cfg = tmp_path / "home" / ".config" / "herdr-engineering" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(f"disk_hygiene:\n  finished_roots: ['{env.roots[0]}']\n")
    proc = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "disk-hygiene", "run",
                           "--only", "worktrees", "--dry-run", "--json", "--repo", str(env.repo)],
                          capture_output=True, text=True, check=True, cwd=Path(__file__).parents[1])
    job, = json.loads(proc.stdout)["jobs"]
    rows = [w for r in job["repos"] for w in r["worktrees"] if w["path"] == str(wt)]
    assert [(w["action"], w["reason"]) for w in rows] == [("kept", "recent_activity")]
    assert not (tmp_path / "state" / "worktree-archive").exists() and shutil.which("git")
