"""Worktree reaper and docker hygiene against real git repos (bare origin) and, when a daemon is
reachable, real docker. PR state comes from local git ancestry (``pr_source='git'``): the same
production code path an offline host uses, with no fake ``gh``."""
from __future__ import annotations

import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from herdr_engineering.disk_hygiene import Policy, find_repos, load_policy, reap_worktrees, run
from herdr_engineering.docker_hygiene import (
    RUN_ARGS,
    docker_available,
    parse_docker_time,
    remove_ephemeral_container,
    run_args,
    sweep,
)

from .test_cleanup_command import Env, git

DAY = 86400


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def policy(**kw: object) -> Policy:
    base = {"pr_source": "git", "min_idle_hours": 0, "ttl_days": 7}
    return Policy(**{**base, **kw})  # type: ignore[arg-type]


def reap(env: Env, *, dry_run: bool = False, ahead_days: float = 0, **kw: object) -> dict:
    out = reap_worktrees(policy(**kw), dry_run=dry_run, extra_repos=[env.repo],
                         extra_roots=[str(env.roots[0])], now=time.time() + ahead_days * DAY)
    return {Path(w["path"]).name: w for r in out["repos"] for w in r["worktrees"]}


def merge_into_main(env: Env, wt: Path) -> None:
    """Add a commit to the branch, merge it into origin/main via a clone, advance origin/main."""
    env.commit(wt, f"merged-{time.time_ns()}.txt")
    git(wt, "push", "-q", "origin", wt.name)
    other = env.base / f"merger-{time.time_ns()}"
    subprocess.run(["git", "clone", "-q", str(env.origin), str(other)], check=True, capture_output=True)
    git(other, "fetch", "-q", "origin", wt.name)
    git(other, "merge", "-q", "--no-ff", "-m", "merge", "FETCH_HEAD")
    git(other, "push", "-q", "origin", "HEAD:main")
    git(env.repo, "fetch", "-q", "origin")


def test_merged_clean_worktree_is_reaped_with_its_target(env: Env) -> None:
    wt = env.worktree("done")
    merge_into_main(env, wt)
    (wt / "target" / "debug").mkdir(parents=True)  # build output inside the tree
    (wt / "target" / "debug" / "big.o").write_text("o" * 1000)
    (wt / ".gitignore").write_text("target\n")
    git(wt, "add", ".gitignore")
    git(wt, "commit", "-qm", "ignore")
    git(wt, "push", "-q", "origin", "done")
    merge_into_main(env, wt)
    rows = reap(env)
    assert rows["done"]["action"] == "removed" and rows["done"]["reason"] == "pr_merged"
    assert not wt.exists()


def test_dry_run_reports_but_keeps(env: Env) -> None:
    wt = env.worktree("done")
    merge_into_main(env, wt)
    rows = reap(env, dry_run=True)
    assert rows["done"]["action"] == "would_remove"
    assert wt.is_dir()


def test_merged_but_dirty_kept(env: Env) -> None:
    wt = env.worktree("done")
    merge_into_main(env, wt)
    (wt / "wip.txt").write_text("not saved anywhere")
    rows = reap(env)
    assert rows["done"] == {**rows["done"], "action": "kept", "reason": "dirty"}
    assert (wt / "wip.txt").exists()


def test_merged_but_unpushed_follow_up_commit_kept(env: Env) -> None:
    wt = env.worktree("done")
    merge_into_main(env, wt)
    env.commit(wt, "later.txt")  # new local work after the merge
    rows = reap(env)
    assert rows["done"]["action"] == "kept"
    # ancestry says merged only while the tip is inside main; new work means not merged
    assert wt.is_dir()


def test_unmerged_young_orphan_kept_until_ttl(env: Env) -> None:
    wt = env.worktree("orphan")
    assert reap(env)["orphan"]["reason"] == "orphan_within_ttl"
    assert wt.is_dir()


def test_orphan_older_than_ttl_removed_when_clean_and_pushed(env: Env) -> None:
    wt = env.worktree("orphan")
    env.commit(wt)
    git(wt, "push", "-q", "origin", "orphan")
    rows = reap(env, ahead_days=8)
    assert rows["orphan"] == {**rows["orphan"], "action": "removed", "reason": "orphan_ttl"}
    assert not wt.exists()


def test_orphan_older_than_ttl_with_unpushed_work_kept(env: Env) -> None:
    wt = env.worktree("orphan")
    env.commit(wt)  # never pushed
    rows = reap(env, ahead_days=30)
    assert rows["orphan"]["action"] == "kept" and rows["orphan"]["reason"] == "unpushed_commits"
    assert wt.is_dir()


def test_recent_activity_protects_even_merged(env: Env) -> None:
    wt = env.worktree("done")
    merge_into_main(env, wt)
    rows = reap(env, min_idle_hours=2)
    assert rows["done"]["reason"] == "recent_activity" and wt.is_dir()


def test_main_checkout_never_listed_or_removed(env: Env) -> None:
    env.worktree("done")
    reap(env, ahead_days=30)
    assert env.repo.is_dir()


def test_worktree_outside_roots_kept(env: Env, tmp_path: Path) -> None:
    far = env.base / "far-away"
    git(env.repo, "worktree", "add", "-q", "-b", "far", str(far), "origin/main")
    git(far, "push", "-q", "origin", "far")
    rows = reap(env, ahead_days=30)
    assert rows["far-away"]["reason"] == "outside_roots" and far.is_dir()


def test_unknown_pr_state_fails_closed(env: Env) -> None:
    """gh source in a repo with no GitHub remote cannot say: nothing is removed."""
    wt = env.worktree("done")
    merge_into_main(env, wt)
    rows = reap(env, ahead_days=30, pr_source="gh")
    assert rows["done"]["action"] == "kept" and wt.is_dir()


def test_stale_registration_is_reported_not_pruned(env: Env) -> None:
    wt = env.worktree("gone")
    import shutil
    shutil.rmtree(wt)
    rows = reap(env)
    assert rows["gone"]["action"] == "kept" and rows["gone"]["reason"] == "missing_directory"
    assert "gone" in git(env.repo, "worktree", "list")


def test_find_repos_discovers_main_checkouts_only(env: Env) -> None:
    env.worktree("wt1")
    assert find_repos(env.roots) == [env.repo]


def test_opt_out_by_config_and_env(monkeypatch: pytest.MonkeyPatch, env: Env) -> None:
    assert load_policy({}).enabled
    assert not load_policy({"enabled": False}).enabled
    monkeypatch.setenv("HERDR_DISK_HYGIENE", "0")
    assert not load_policy({}).enabled
    assert run(load_policy({}))["status"] == "disabled"


def test_timer_opt_out_is_read_from_user_config_not_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A launchd/systemd job has no shell env and a different cwd: only the user file counts."""
    cfg = tmp_path / "home" / ".config" / "herdr-engineering" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("disk_hygiene:\n  enabled: false\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERDR_DISK_HYGIENE", raising=False)
    monkeypatch.delenv("HERDR_ENGINEERING_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    assert not load_policy().enabled
    assert run(load_policy())["status"] == "disabled"


def test_repo_local_config_cannot_choose_reaper_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "herdr-engineering.yaml").write_text(f"disk_hygiene:\n  roots: ['{tmp_path}']\n  worktrees: {{enabled: false}}\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert load_policy().roots == () and load_policy().worktrees


def test_users_own_worktrees_in_ideaprojects_are_never_reaped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    env = Env(tmp_path, root=home / "IdeaProjects")
    wt = env.worktree("mine")
    merge_into_main(env, wt)
    out = reap_worktrees(policy(), extra_repos=[env.repo], now=time.time() + 30 * DAY)
    row = out["repos"][0]["worktrees"][0]
    assert row["action"] == "kept" and row["reason"] == "outside_roots"
    assert wt.is_dir()


def test_agent_worktree_in_agent_root_is_discovered_and_reaped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The repo is in the user's ~/IdeaProjects (not a root); only its agent worktree is."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    env = Env(tmp_path, root=home / "IdeaProjects")
    agent_root = home / ".local" / "share" / "worktrees"
    agent_root.mkdir(parents=True)
    wt = agent_root / "done"
    git(env.repo, "worktree", "add", "-q", "-b", "done", str(wt), "origin/main")
    git(wt, "push", "-q", "origin", "done")
    merge_into_main(env, wt)
    # no extra_repos: discovery through the worktree. No temp parents: the host's real /tmp/wt-*
    # worktrees (agent worktrees are discovered there by design) must not join this test.
    out = reap_worktrees(policy(), now=time.time(), temp_worktree_parents=[], scratch_root=tmp_path / "scratch")
    rows = [w for r in out["repos"] for w in r["worktrees"]]
    assert [(w["action"], w["reason"]) for w in rows] == [("removed", "pr_merged")]
    assert env.repo.is_dir()


def test_defaults_are_on() -> None:
    p = load_policy({})
    assert p.enabled and p.worktrees and p.docker and p.ttl_days == 7 and p.builder_keep_storage == "5GB"


# --- docker -----------------------------------------------------------------------------------

def test_parse_docker_time() -> None:
    assert parse_docker_time("0001-01-01T00:00:00Z") is None
    assert parse_docker_time("") is None
    assert parse_docker_time("2026-11-18T10:00:00.123456789Z") == parse_docker_time("2026-11-18T10:00:00Z")
    assert parse_docker_time("2026-11-18T10:00:00Z") == parse_docker_time("2026-11-18T11:00:00+01:00")


def test_default_prune_steps_are_label_filtered_only() -> None:
    from herdr_engineering.docker_hygiene import prune_steps
    steps = prune_steps()
    assert [name for name, _ in steps] == ["volumes"]
    assert "label=herdr.ephemeral=1" in steps[0][1]
    assert [n for n, _ in prune_steps(builder_prune=True, image_prune=True)] == ["volumes", "builder", "images"]
    p = load_policy({})
    assert not p.builder_prune and not p.image_prune
    assert load_policy({"docker": {"builder_prune": True}}).builder_prune


def test_run_args_default_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERDR_DOCKER_RUN_LABELS", raising=False)
    assert run_args() == list(RUN_ARGS) == ["--rm", "--label", "herdr.ephemeral=1"]
    monkeypatch.setenv("HERDR_DOCKER_RUN_LABELS", "--rm --label herdr.ephemeral=1 --label x=y")
    assert run_args()[-1] == "x=y"


needs_docker = pytest.mark.skipif(not docker_available(), reason="no reachable docker daemon")


def _image() -> str:
    for image in ("busybox", "alpine"):
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
            return image
    pytest.skip("no local busybox/alpine image (tests never pull)")


def _create(label: bool) -> str:
    name = f"herdr-test-{uuid.uuid4().hex[:8]}"
    args = ["docker", "create", "--name", name, *(["--label", "herdr.ephemeral=1"] if label else []),
            _image(), "true"]
    subprocess.run(args, check=True, capture_output=True)
    return name


def _exists(name: str) -> bool:
    return subprocess.run(["docker", "inspect", name], capture_output=True).returncode == 0


@needs_docker
def test_sweep_dry_run_default_plans_no_unlabelled_prune() -> None:
    report = sweep(dry_run=True)
    assert [s["step"] for s in report["steps"]] == ["volumes"]


@needs_docker
def test_sweep_removes_old_labelled_only() -> None:
    mine, other = _create(True), _create(False)
    try:
        report = sweep(min_age_seconds=3600, now=time.time() + 2 * 3600,
                       volume_min_age_seconds=10**9)  # never touch the host's real volumes
        assert any(c["name"] == mine for c in report["containers"])
        assert not _exists(mine)
        assert _exists(other)  # unlabelled is never touched
    finally:
        for n in (mine, other):
            subprocess.run(["docker", "rm", "-f", n], capture_output=True)


@needs_docker
def test_sweep_keeps_young_labelled() -> None:
    mine = _create(True)
    try:
        sweep(min_age_seconds=3600, volume_min_age_seconds=10**9)  # never touch the host's real volumes
        assert _exists(mine)
    finally:
        subprocess.run(["docker", "rm", "-f", mine], capture_output=True)


@needs_docker
def test_cleanup_docker_scope_refuses_unlabelled_and_removes_labelled() -> None:
    from herdr_engineering.cleanup_command import Refusal
    labelled, plain = _create(True), _create(False)
    try:
        with pytest.raises(Refusal, match="label"):
            remove_ephemeral_container(plain, dry_run=False)
        remove_ephemeral_container(labelled, dry_run=False)
        assert not _exists(labelled) and _exists(plain)
    finally:
        for n in (labelled, plain):
            subprocess.run(["docker", "rm", "-f", n], capture_output=True)


def _volume(name: str | None = None, label: str | None = None) -> str:
    args = ["docker", "volume", "create", *(["--label", label] if label else []), *([name] if name else [])]
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def _volume_exists(name: str) -> bool:
    return subprocess.run(["docker", "volume", "inspect", name], capture_output=True).returncode == 0


def test_anonymous_volume_name_is_64_hex() -> None:
    from herdr_engineering.docker_hygiene import is_anonymous_volume_name
    assert is_anonymous_volume_name("a" * 64) and not is_anonymous_volume_name("a" * 63)
    assert not is_anonymous_volume_name("pgdata") and not is_anonymous_volume_name("A" * 64)


def test_volume_min_age_policy_default_and_override() -> None:
    assert load_policy({}).docker_volume_min_age_hours == 24
    assert load_policy({"docker": {"volume_min_age_hours": 48}}).docker_volume_min_age_hours == 48
    assert load_policy({"docker": {"volume_min_age_hours": -1}}).config_error


@needs_docker
def test_old_unused_anonymous_volume_is_removed_named_and_young_are_kept() -> None:
    from herdr_engineering.docker_hygiene import sweep_volume
    made: list[str] = []
    try:
        made.append(anon := _volume())
        made.append(named := _volume(f"herdr-test-{uuid.uuid4().hex[:8]}"))
        assert sweep_volume(anon, min_age_seconds=86400, now=time.time(), dry_run=False)["reason"] == "too_young"
        assert _volume_exists(anon)
        assert sweep_volume(named, min_age_seconds=0, now=time.time() + 9e4, dry_run=False)["reason"] == "not_anonymous"
        assert _volume_exists(named)
        row = sweep_volume(anon, min_age_seconds=86400, now=time.time() + 2 * 86400, dry_run=True)
        assert row["action"] == "would_remove" and _volume_exists(anon)
        row = sweep_volume(anon, min_age_seconds=86400, now=time.time() + 2 * 86400, dry_run=False)
        assert row["action"] == "removed" and not _volume_exists(anon)
    finally:
        for n in made:
            subprocess.run(["docker", "volume", "rm", "-f", n], capture_output=True)


@needs_docker
def test_anonymous_volume_with_a_project_label_or_a_container_is_kept() -> None:
    from herdr_engineering.docker_hygiene import sweep_volume
    images = subprocess.run(["docker", "images", "-q"], capture_output=True, text=True).stdout.split()
    if not images:
        pytest.skip("no local image (tests never pull)")
    box = f"herdr-test-{uuid.uuid4().hex[:8]}"
    made: list[str] = []
    try:
        made.append(labelled := _volume(label="com.docker.compose.project=x"))
        made.append(used := _volume())
        subprocess.run(["docker", "create", "--name", box, "-v", f"{used}:/data", images[0]],  # never started
                       check=True, capture_output=True)
        later = time.time() + 2 * 86400
        assert sweep_volume(labelled, min_age_seconds=3600, now=later, dry_run=False)["reason"] == "not_anonymous"
        assert sweep_volume(used, min_age_seconds=3600, now=later, dry_run=False)["reason"] == "in_use"
        assert _volume_exists(labelled) and _volume_exists(used)
    finally:
        subprocess.run(["docker", "rm", "-f", box], capture_output=True)
        for n in made:
            subprocess.run(["docker", "volume", "rm", "-f", n], capture_output=True)


@needs_docker
def test_sweep_reports_volumes_and_dry_run_removes_nothing() -> None:
    anon = _volume()
    try:
        report = sweep(dry_run=True, volume_min_age_seconds=86400, now=time.time() + 2 * 86400)
        assert any(v["name"] == anon and v["action"] == "would_remove" for v in report["volumes"])
        assert _volume_exists(anon)
    finally:
        subprocess.run(["docker", "volume", "rm", "-f", anon], capture_output=True)


def test_sweep_without_docker_reports_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")
    assert sweep()["status"] == "docker_unavailable"
    assert os.environ["PATH"] == "/nonexistent"


def test_installer_dry_run_renders_both_jobs_on_this_platform(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "install-disk-hygiene.sh"
    out = subprocess.run(["bash", str(script), "install", "--dry-run"], capture_output=True, text=True,
                         check=True, env={**os.environ, "HERDR_ENG": "/bin/echo", "HOME": str(tmp_path)}).stdout
    assert "disk-hygiene-worktrees" in out and "disk-hygiene-docker" in out and "disk-hygiene-tmp" in out
    assert "disk-hygiene-ai-sync" in out and "--only</string><string>ai-sync<" in out if os.uname().sysname == "Darwin" \
        else "run --only ai-sync" in out
    mac_only = ("disk-hygiene-xcode", "disk-hygiene-lowdisk")
    assert all((job in out) == (os.uname().sysname == "Darwin") for job in mac_only)
    assert "--only" in out and not any(tmp_path.iterdir())  # dry run writes nothing
    if os.uname().sysname == "Darwin":
        import plistlib
        plists, at = {}, {}
        for chunk in out.split("== ")[1:]:
            body = chunk.split("\n", 1)[1]
            plist = plistlib.loads(body.encode())
            job = plist["Label"].split("disk-hygiene-")[1]
            plists[job], at[job] = plist.get("StartInterval"), plist.get("StartCalendarInterval")
        assert plists == {"worktrees": 3600, "tmp": 3600, "xcode": 3600, "lowdisk": 900, "docker": None, "ai-sync": None}
        assert at["docker"] == {"Hour": 3, "Minute": 30} and at["ai-sync"] == {"Hour": 4, "Minute": 15}
    else:
        assert "OnCalendar=*-*-* 04:15:00" in out


# --- PR merge-check checkouts: detached HEAD + local merge of main, PR squash-merged on GitHub ---------------------
# Real git end to end (bare origin, a PR head ref, a squash commit on main, a detached worktree with a local merge
# commit). Only the GitHub PR *state* is supplied through the reaper's ``pr_lookup`` seam, because a temp repo has no
# GitHub; the decision itself is git reachability.

def _pr_checkout(env: Env, name: str = "wt-pr1-m") -> tuple[Path, str]:
    """PR #1 (two commits) squash-merged onto origin/main; its branch never pushed, only refs/pull/1/head."""
    other = env.base / f"pr-author-{time.time_ns()}"
    subprocess.run(["git", "clone", "-q", str(env.origin), str(other)], check=True, capture_output=True)
    git(other, "checkout", "-q", "-b", "feature")
    for n in ("one.txt", "two.txt"):
        env.commit(other, n)
    pr_oid = git(other, "rev-parse", "HEAD").strip()
    git(other, "push", "-q", "origin", "HEAD:refs/pull/1/head")
    git(other, "checkout", "-q", "-b", "squash", "origin/main")
    for n in ("one.txt", "two.txt"):
        (other / n).write_text("x\n")
    git(other, "add", ".")
    git(other, "commit", "-qm", "feature (#1)")
    git(other, "push", "-q", "origin", "HEAD:main")
    git(env.repo, "fetch", "-q", "origin")
    git(env.repo, "fetch", "-q", "origin", "refs/pull/1/head")
    wt = env.roots[0] / name
    git(env.repo, "worktree", "add", "-q", "--detach", str(wt), pr_oid)
    git(wt, "merge", "-q", "--no-edit", "origin/main")
    assert not git(wt, "rev-list", "HEAD", "--not", "--remotes").strip() == ""  # the starting point: "unpushed"
    return wt, pr_oid


def _lookup(env: Env, pr_oid: str, state: str):  # noqa: ANN202
    owner = str(Path(git(env.repo, "remote", "get-url", "origin").strip()).parent.name).lower()

    def lookup(wt: Path, key: str | int) -> list[dict] | None:
        if key in (1, pr_oid):
            return [{"number": 1, "state": state, "headRefOid": pr_oid, "headRepositoryOwner": {"login": owner}}]
        return []
    return lookup


def _reap_gh(env: Env, lookup, ahead_days: float = 0) -> dict:  # noqa: ANN001
    out = reap_worktrees(policy(pr_source="gh"), extra_repos=[env.repo], extra_roots=[str(env.roots[0])],
                         now=time.time() + ahead_days * DAY, pr_lookup=lookup)
    return {Path(w["path"]).name: w for r in out["repos"] for w in r["worktrees"]}


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_merge_check_checkout_of_a_finished_pr_is_reaped(env: Env, state: str) -> None:
    wt, pr_oid = _pr_checkout(env)
    rows = _reap_gh(env, _lookup(env, pr_oid, state))
    assert rows["wt-pr1-m"]["action"] == "removed"
    assert not wt.exists()


def test_merge_check_checkout_with_unique_commit_is_kept(env: Env) -> None:
    wt, pr_oid = _pr_checkout(env)
    env.commit(wt, "mine.txt")
    rows = _reap_gh(env, _lookup(env, pr_oid, "MERGED"), ahead_days=30)  # past the orphan TTL
    assert rows["wt-pr1-m"]["action"] == "kept" and rows["wt-pr1-m"]["reason"] == "unpushed_commits"
    assert wt.is_dir()


def test_merge_check_checkout_of_an_open_pr_is_kept(env: Env) -> None:
    wt, pr_oid = _pr_checkout(env)
    rows = _reap_gh(env, _lookup(env, pr_oid, "OPEN"))
    assert rows["wt-pr1-m"]["action"] == "kept" and wt.is_dir()


def test_merge_check_checkout_dirty_is_kept(env: Env) -> None:
    wt, pr_oid = _pr_checkout(env)
    (wt / "wip.txt").write_text("unsaved")
    rows = _reap_gh(env, _lookup(env, pr_oid, "MERGED"))
    assert rows["wt-pr1-m"]["action"] == "kept" and rows["wt-pr1-m"]["reason"] == "dirty"


def test_merge_check_checkout_with_unknown_pr_state_is_kept(env: Env) -> None:
    wt, _ = _pr_checkout(env)
    rows = _reap_gh(env, lambda _wt, _key: None)
    assert rows["wt-pr1-m"]["action"] == "kept" and wt.is_dir()


def test_pr_name_alone_never_decides(env: Env) -> None:
    """A PR number in the directory name nominates PR 1, but its head must really contain the commits."""
    wt, pr_oid = _pr_checkout(env, "wt-pr1-x")
    git(wt, "reset", "-q", "--hard", "origin/main")  # unrelated local history
    env.commit(wt, "unrelated.txt")
    rows = _reap_gh(env, _lookup(env, pr_oid, "MERGED"))
    assert rows["wt-pr1-x"]["action"] == "kept" and wt.is_dir()


def test_checkout_at_main_tip_of_a_merged_pr_keeps_the_orphan_ttl(env: Env) -> None:
    """A fresh worktree on the squash commit of merged PR #1 contains no PR head: it is no merge-check checkout."""
    wt, pr_oid = _pr_checkout(env)
    git(wt, "checkout", "-q", "--detach", "origin/main")
    rows = _reap_gh(env, _lookup(env, pr_oid, "MERGED"))
    assert rows["wt-pr1-m"]["action"] == "kept" and rows["wt-pr1-m"]["reason"] == "orphan_within_ttl"
    assert wt.is_dir()
