"""The per-host probe runs against real git repositories in real subprocesses (no stubs).

It is shipped to remote hosts as stdin to ``python3 -``, so it must run on the system Python of a Mac (3.9) and
must not use bash 4 features: the hand-written bash probe of the first manual sweep died on ``declare -A`` under
macOS bash 3.2.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import fleet_sweep as fs
from herdr_engineering import fleet_sweep_probe as probe

GIT = shutil.which("git")


@pytest.fixture(autouse=True)
def _clean_git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.invalid")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, text: str = "x") -> None:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", f"add {name}")


@pytest.fixture
def world(tmp_path):
    """A bare origin plus a clone on branch `feature` that is 1 ahead of its upstream and 2 behind main."""
    origin = tmp_path / "origin.git"
    subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run([GIT, "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    git(seed, "checkout", "-q", "-b", "main")
    commit(seed, "a.txt")
    git(seed, "push", "-q", "origin", "main")
    clone = tmp_path / "clone"
    subprocess.run([GIT, "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
    git(clone, "checkout", "-q", "-b", "feature")
    commit(clone, "f1.txt")
    git(clone, "push", "-q", "-u", "origin", "feature")
    commit(clone, "f2.txt")                      # ahead 1 of upstream
    commit(seed, "m1.txt"); commit(seed, "m2.txt")
    git(seed, "push", "-q", "origin", "main")    # main advances by 2 after the clone's last fetch
    return {"origin": origin, "seed": seed, "clone": clone, "tmp": tmp_path}


def run(dirs, **kw):
    return fs.run_probe(None, [str(d) for d in dirs], **kw)


def repo_of(out, path):
    return out["repos"][str(Path(path).resolve())]


def test_fetch_updates_remote_refs_but_never_moves_the_checkout(world):
    clone = world["clone"]
    head_before, status_before = git(clone, "rev-parse", "HEAD"), git(clone, "status", "--porcelain")
    out = run([clone])
    r = repo_of(out, clone)
    assert r["branch"] == "feature" and r["upstream"] == "origin/feature"
    assert (r["ahead_upstream"], r["behind_upstream"]) == (1, 0)
    assert r["default_branch"] == "main"
    assert (r["ahead_default"], r["behind_default"]) == (2, 2)   # f1+f2 vs m1+m2; fetch saw the new main
    assert r["fetch"]["ok"] is True
    assert git(clone, "rev-parse", "HEAD") == head_before and git(clone, "status", "--porcelain") == status_before
    assert git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "feature"


def test_no_fetch_leaves_remote_refs_stale(world):
    r = repo_of(run([world["clone"]], fetch=False), world["clone"])
    assert r["fetch"]["ran"] is False and r["behind_default"] == 0


def test_dirty_count_last_commit_and_no_upstream(world):
    clone = world["clone"]
    git(clone, "checkout", "-q", "-b", "local-only")
    (clone / "untracked.txt").write_text("u")
    (clone / "f1.txt").write_text("changed")
    r = repo_of(run([clone], fetch=False), clone)
    assert r["dirty"] == 2 and r["upstream"] is None and r["ahead_upstream"] is None
    assert r["last_commit"]["subject"] == "add f2.txt" and len(r["last_commit"]["sha"]) >= 7
    assert 0 <= r["last_commit"]["age_s"] < 600


def test_detached_head_has_no_branch(world):
    git(world["clone"], "checkout", "-q", "--detach")
    r = repo_of(run([world["clone"]], fetch=False), world["clone"])
    assert r["branch"] is None and r["pr"] is None


def test_dirs_are_classified_and_repos_deduplicated(world, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    plain = tmp_path / "plain"; plain.mkdir()
    sub = world["clone"] / "sub"; sub.mkdir()
    out = run([world["clone"], sub, home, plain, tmp_path / "gone", "~"], fetch=False)
    kinds = {Path(d["dir"]).name if d["dir"] != "~" else "~": d["kind"] for d in out["dirs"]}
    assert kinds == {"clone": "repo", "sub": "repo", "home": "home", "plain": "not_git", "gone": "missing", "~": "home"}
    assert len(out["repos"]) == 1                                 # clone and clone/sub are one toplevel
    assert {d["toplevel"] for d in out["dirs"] if d["kind"] == "repo"} == {str(world["clone"].resolve())}


def test_gh_missing_is_tolerated_and_reported(world, tmp_path):
    bin_dir = tmp_path / "bin"; bin_dir.mkdir()
    (bin_dir / "git").symlink_to(GIT)                              # a PATH with git and no gh
    out = run([world["clone"]], fetch=False, path=str(bin_dir), extra_path=[])
    r = repo_of(out, world["clone"])
    assert r["gh_state"] == "missing" and r["pr"] is None


def test_gh_is_skipped_on_the_default_branch(world):
    git(world["clone"], "checkout", "-q", "main")
    r = repo_of(run([world["clone"]], fetch=False), world["clone"])
    assert r["gh_state"] == "skipped" and r["pr"] is None


def test_probe_runs_on_the_macos_system_python():
    py = "/usr/bin/python3"
    if not os.path.exists(py):
        pytest.skip("no /usr/bin/python3")
    done = subprocess.run([py, "-"], input=fs.probe_stdin(["/nonexistent-dir-xyz"], fetch=False), text=True,
                          capture_output=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["dirs"][0]["kind"] == "missing"


def test_probe_source_has_no_bash_or_modern_python_only_constructs():
    src = Path(probe.__file__).read_text()
    assert "declare -A" not in src and "match " not in src.replace("matched", "")
    compile(src, "probe", "exec", flags=0, dont_inherit=True)
    assert "from __future__ import annotations" in src            # `X | None` annotations stay valid on 3.9


def test_remote_command_uses_batchmode_ssh_and_python3_stdin():
    cmd = fs.probe_command("mac-studio", connect_timeout=15)
    assert cmd[0] == "ssh" and "BatchMode=yes" in cmd and cmd[-2:] == ["python3", "-"] and "mac-studio" in cmd
    assert fs.probe_command(None)[-1] == "-" and fs.probe_command(None)[0] == sys.executable
    with pytest.raises(ValueError):
        fs.probe_command("-oProxyCommand=evil")
    with pytest.raises(ValueError):
        fs.probe_command("host name")


def test_pr_list_parsing_prefers_open_then_highest_number():
    raw = json.dumps([
        {"number": 4, "state": "MERGED", "isDraft": False, "mergeStateStatus": "UNKNOWN", "statusCheckRollup": []},
        {"number": 9, "state": "CLOSED", "isDraft": False, "mergeStateStatus": "DIRTY", "statusCheckRollup": []},
    ])
    assert probe.parse_pr_list(raw)["number"] == 9
    raw = json.dumps([
        {"number": 9, "state": "MERGED", "isDraft": False, "mergeStateStatus": "UNKNOWN", "statusCheckRollup": []},
        {"number": 3, "state": "OPEN", "isDraft": True, "mergeStateStatus": "BLOCKED",
         "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}, {"state": "PENDING"}]},
    ])
    pr = probe.parse_pr_list(raw)
    assert (pr["number"], pr["state"], pr["is_draft"], pr["merge_state"], pr["checks"]) == (3, "OPEN", True, "BLOCKED", "pending")
    assert probe.parse_pr_list("[]") is None


@pytest.mark.parametrize("rollup,expected", [
    ([], "none"),
    ([{"status": "COMPLETED", "conclusion": "SUCCESS"}, {"state": "SUCCESS"}], "success"),
    ([{"status": "COMPLETED", "conclusion": "FAILURE"}, {"state": "PENDING"}], "failure"),
    ([{"status": "IN_PROGRESS", "conclusion": ""}], "pending"),
    ([{"state": "ERROR"}], "failure"),
])
def test_checks_summary(rollup, expected):
    assert probe.summarize_checks(rollup) == expected


@pytest.mark.parametrize("stderr,expected", [
    ("To get started with GitHub CLI, please run:  gh auth login", "unauthenticated"),
    ("HTTP 401: Bad credentials", "unauthenticated"),
    ("none of the git remotes configured for this repository point to a known GitHub host", "error"),
])
def test_gh_error_classification(stderr, expected):
    assert probe.classify_gh_error(stderr) == expected


def test_probe_in_process_matches_the_subprocess_result(world, tmp_path):
    params = {"dirs": [str(world["clone"]), str(tmp_path / "gone")], "fetch": True, "gh": False}
    direct = probe.probe(params)
    assert direct["probe_version"] == probe.PROBE_VERSION
    repo_facts = direct["repos"][str(world["clone"].resolve())]
    assert repo_facts["behind_default"] == 2 and repo_facts["gh_state"] == "skipped"
    assert [d["kind"] for d in direct["dirs"]] == ["repo", "missing"]


def test_probe_main_prints_one_json_document(world, capsys):
    probe.main(json.dumps({"dirs": [str(world["clone"])], "fetch": False, "gh": False}))
    assert json.loads(capsys.readouterr().out)["dirs"][0]["kind"] == "repo"


def test_fetch_failure_is_reported_not_raised(world):
    git(world["clone"], "remote", "set-url", "origin", str(world["tmp"] / "no-such-origin.git"))
    r = repo_of(run([world["clone"]], gh=False), world["clone"])
    assert r["fetch"]["ran"] is True and r["fetch"]["ok"] is False and r["fetch"]["error"]


def test_run_helper_reports_a_command_that_cannot_start():
    rc, out, err = probe._run(["definitely-not-a-command-xyz"], None, 5, dict(os.environ))
    assert rc is None and err


def test_run_helper_reports_a_timeout():
    assert probe._run(["sleep", "5"], None, 0.1, dict(os.environ)) == (None, "", "timeout")


def test_default_branch_falls_back_to_a_remote_main_without_origin_head(world):
    git(world["clone"], "remote", "set-head", "origin", "-d")
    r = repo_of(run([world["clone"]], fetch=False, gh=False), world["clone"])
    assert r["default_branch"] == "main"


@pytest.mark.skipif(shutil.which("gh") is None, reason="needs the real gh binary")
def test_real_gh_against_a_non_github_remote_is_tolerated(world):
    r = repo_of(run([world["clone"]], fetch=False), world["clone"])
    assert r["gh_state"] in {"error", "unauthenticated", "timeout"} and r["pr"] is None


def test_merged_and_deleted_branch_reports_head_in_default_and_upstream_gone(world):
    seed, clone = world["seed"], world["clone"]
    git(seed, "fetch", "-q", "origin")
    git(seed, "merge", "-q", "--no-ff", "-m", "merge feature", "origin/feature")        # origin/feature (f1 only) lands on main
    git(seed, "push", "-q", "origin", "main")
    git(seed, "push", "-q", "origin", ":feature")                                        # branch deleted on the remote
    git(clone, "reset", "-q", "--hard", "HEAD~1")                                        # clone = exactly what was merged
    r = repo_of(run([clone]), clone)
    assert r["head_in_default"] is True and r["upstream_gone"] is True and r["ahead_default"] == 0


def test_fresh_branch_is_in_default_but_its_upstream_is_not_gone(world):
    clone = world["clone"]
    git(clone, "checkout", "-q", "-b", "fresh", "origin/main")
    r = repo_of(run([clone], fetch=False), clone)
    assert r["head_in_default"] is True and r["upstream_gone"] is False


def test_unmerged_branch_and_default_branch_head_in_default(world):
    clone = world["clone"]
    assert repo_of(run([clone], fetch=False), clone)["head_in_default"] is False
    git(clone, "checkout", "-q", "main")
    assert repo_of(run([clone], fetch=False), clone)["head_in_default"] is None         # not meaningful on the default branch


def test_worktrees_of_one_repository_share_a_common_dir(world, tmp_path):
    clone = world["clone"]
    wt = tmp_path / "wt"
    git(clone, "worktree", "add", "-q", "-b", "other", str(wt), "origin/main")
    a, b = repo_of(run([clone, wt], fetch=False), clone), repo_of(run([clone, wt], fetch=False), wt)
    assert a["toplevel"] != b["toplevel"] and a["common_dir"] == b["common_dir"] and a["common_dir"]
