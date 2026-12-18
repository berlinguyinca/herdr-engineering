"""Pure parts of `herdr-eng sweep` (pane normalising, flags, output) plus one end-to-end pass over real git repos."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import fleet_sweep as fs

FIX = Path(__file__).parent / "fixtures" / "fleet_sweep"
ROOT = Path(fs.__file__).resolve().parents[1]
GIT = shutil.which("git")


def raw(name: str) -> str:
    return (FIX / f"panes_{name}.json").read_text()


# ---- pane normalising --------------------------------------------------------------------------------------
def test_agent_panes_only_and_foreground_cwd_preferred():
    rows = fs.normalise_panes("beast", raw("beast"))
    assert [r.agent for r in rows] == ["claude", "codex", "claude", "claude", "claude"]   # the agent-less pane is dropped
    first = rows[0]
    assert first.host == "beast" and first.status == fs.PaneStatus.WORKING
    assert first.pane_id == "w14:p7" and first.label and first.title
    assert first.session_id.startswith("00000000-") and first.handoff_id.startswith("handoff_")
    assert rows[1].handoff_id is None


def test_foreground_cwd_wins_over_cwd():
    doc = {"result": {"panes": [{"agent": "pi", "agent_status": "idle", "pane_id": "w1:p1", "cwd": "/a", "foreground_cwd": "/b"},
                                {"agent": "shell", "pane_id": "w1:p2", "cwd": "/a"},
                                {"agent": "pi", "agent_status": "surprising", "pane_id": "w1:p3", "cwd": "/c"}]}}
    rows = fs.normalise_panes("local", json.dumps(doc))
    assert [(r.cwd, r.status) for r in rows] == [("/b", fs.PaneStatus.IDLE), ("/c", fs.PaneStatus.UNKNOWN)]  # shell dropped, unknown status closed


def test_title_falls_back_to_stripped_terminal_title():
    doc = {"result": {"panes": [{"agent": "pi", "pane_id": "w1:p1", "cwd": "/a", "terminal_title_stripped": "T"}]}}
    assert fs.normalise_panes("x", doc)[0].title == "T"


@pytest.mark.parametrize("bad", ["", "not json", "[]", '{"error": {"code": "x", "message": "y"}}', '{"result": {}}'])
def test_unreadable_pane_list_raises(bad):
    with pytest.raises(fs.SweepError):
        fs.normalise_panes("x", bad)


def test_fixtures_carry_no_real_identifiers():
    for f in FIX.glob("*.json"):
        text = f.read_text()
        assert "wohlgemuth" not in text and not re.search(r"handoff_(?!0{30})[0-9a-f]{32}", text) and "9903ab54" not in text


# ---- hosts ------------------------------------------------------------------------------------------------
def test_machines_map_label_to_ssh_target_and_local_comes_first():
    machines = [{"enabled": True, "label": "bigmac", "target": "mac-studio"}, {"enabled": True, "label": "beast", "target": "beast"}]
    hosts = fs.build_hosts(machines)
    assert [(h.label, h.target) for h in hosts] == [("local", None), ("bigmac", "mac-studio"), ("beast", "beast")]
    assert [h.label for h in fs.build_hosts(machines, only=["beast"])] == ["beast"]
    with pytest.raises(fs.SweepError, match="unknown host"):
        fs.build_hosts(machines, only=["nope"])


def test_retry_uses_the_longer_timeout_after_a_slow_first_answer():
    seen = []

    def attempt(timeout):
        seen.append(timeout)
        if timeout < 30:
            raise fs.HostTimeout("slow")
        return "ok"

    assert fs.with_retry(attempt, (5.0, 60.0)) == ("ok", 2)
    assert seen == [5.0, 60.0]
    assert fs.with_retry(lambda t: "fast", (5.0, 60.0)) == ("fast", 1)
    with pytest.raises(fs.HostTimeout):
        fs.with_retry(lambda t: (_ for _ in ()).throw(fs.HostTimeout("always")), (1.0, 2.0))


# ---- flags -------------------------------------------------------------------------------------------------
def repo(**kw):
    base = dict(branch="feat/x", upstream="origin/feat/x", default_branch="main", ahead_upstream=0, behind_upstream=0,
                ahead_default=1, behind_default=0, dirty=0, gh_state="ok", pr={"number": 5, "state": "OPEN"})
    base.update(kw)
    return base


F = fs.Flag


@pytest.mark.parametrize("state,rp,tail,expected", [
    (fs.RepoState.REPO, repo(), None, []),
    (fs.RepoState.REPO, repo(dirty=3), None, [F.DIRTY]),
    (fs.RepoState.REPO, repo(upstream=None), None, [F.NO_UPSTREAM]),
    (fs.RepoState.REPO, repo(pr=None), None, [F.NO_PR]),
    (fs.RepoState.REPO, repo(pr=None, gh_state="missing"), None, []),          # unknown is not "no PR"
    (fs.RepoState.REPO, repo(pr=None, branch="main"), None, []),               # default branch needs no PR
    (fs.RepoState.REPO, repo(behind_default=25), None, [F.NEEDS_REBASE]),
    (fs.RepoState.REPO, repo(behind_default=10), None, []),                    # threshold is exclusive
    (fs.RepoState.REPO, repo(behind_default=900, pr={"number": 5, "state": "MERGED"}), None, [F.PR_MERGED]),  # squash artifact
    (fs.RepoState.REPO, repo(branch="main", upstream="origin/main", behind_default=0, pr=None), None, []),
    (fs.RepoState.REPO, repo(branch=None, upstream=None, pr=None), None, []),  # detached
    (fs.RepoState.MISSING, None, None, [F.CWD_MISSING]),
    (fs.RepoState.HOME, None, None, []),
    (fs.RepoState.NOT_GIT, None, None, []),
    (fs.RepoState.REPO, repo(), "You've hit your weekly limit. Resets Mon", [F.USAGE_LIMIT_HINT]),
    (fs.RepoState.REPO, repo(dirty=1, upstream=None, pr=None), None, [F.DIRTY, F.NO_UPSTREAM, F.NO_PR]),
])
def test_flags(state, rp, tail, expected):
    assert fs.compute_flags(state, rp, tail, rebase_threshold=10) == expected


def test_squash_merge_artifact_is_named_not_mistaken_for_drift():
    assert fs.squash_artifact(repo(behind_default=900, pr={"number": 5, "state": "MERGED"}), 10) is True
    assert fs.squash_artifact(repo(behind_default=900), 10) is False


@pytest.mark.parametrize("text,hit", [
    ("Claude usage limit reached. Your limit will reset at 5pm", True),
    ("5-hour limit reached ∙ resets 3am", True),
    ("You've hit your weekly limit", True),
    ("ERROR: Usage limit exceeded, try again later", True),
    ("the build hit a rate of 5 per second; tail -n limit is documented", False),
    ("", False),
])
def test_usage_limit_hint(text, hit):
    assert fs.detect_usage_limit(text) is hit


def test_flag_and_status_enums_are_closed_and_stable():
    assert [f.value for f in fs.Flag] == ["pr_merged", "needs_rebase", "dirty", "no_upstream", "no_pr", "cwd_missing", "usage_limit_hint"]
    assert {s.value for s in fs.PaneStatus} == {"working", "idle", "blocked", "done", "unknown"}
    assert {s.value for s in fs.HostStatus} == {"ok", "unreachable", "error"}


# ---- end to end over real git repos ------------------------------------------------------------------------
def git(cwd, *args):
    subprocess.run([GIT, "-C", str(cwd), "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for k, v in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x.invalid", "HOME": str(tmp_path / "home")}.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "home").mkdir()
    origin = tmp_path / "o.git"
    subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run([GIT, "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    (work / "a").write_text("1"); git(work, "add", "a"); git(work, "commit", "-q", "-m", "init"); git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "-b", "feat/demo"); (work / "dirty").write_text("d")
    return {"work": work, "home": tmp_path / "home", "gone": tmp_path / "gone"}


def fixture_for(repos) -> str:
    doc = json.loads(raw("beast"))
    paths = [str(repos["work"]), str(repos["home"]), str(repos["gone"]), str(repos["work"] / "."), str(repos["work"]), str(repos["home"])]
    agents = [p for p in doc["result"]["panes"] if p.get("agent")]
    for pane, path in zip(agents, paths):
        pane["cwd"] = pane["foreground_cwd"] = path
    doc["result"]["panes"] = agents
    return json.dumps(doc)


def test_sweep_host_end_to_end(repos):
    tails = {"w14:p7": "all good", "w17:p1": "5-hour limit reached ∙ resets 3am"}
    host = fs.Host("local", None)
    result = fs.sweep_host(host, fixture_for(repos), tails=tails, options=fs.Options(fetch=False))
    assert result.status is fs.HostStatus.OK
    by_pane = {p.pane_id: p for p in result.panes}
    work = by_pane["w14:p7"]
    assert work.repo_state is fs.RepoState.REPO and work.repo == str(repos["work"].resolve())
    assert F.DIRTY in work.flags and F.NO_UPSTREAM in work.flags
    assert by_pane["w17:p1"].repo_state is fs.RepoState.HOME and F.USAGE_LIMIT_HINT in by_pane["w17:p1"].flags
    missing = [p for p in result.panes if p.repo_state is fs.RepoState.MISSING]
    assert missing and F.CWD_MISSING in missing[0].flags and "git worktree list" in missing[0].hint
    assert len(result.repos) == 1                                   # five panes in one repo: probed once
    assert result.repos[0]["branch"] == "feat/demo" and result.repos[0]["dirty"] == 1


def test_unreachable_host_is_reported_not_raised():
    result = fs.sweep_host(fs.Host("bender", "bender"), None, error="bender did not answer in 60s", options=fs.Options())
    assert result.status is fs.HostStatus.UNREACHABLE and result.panes == [] and "did not answer" in result.error


# ---- output ------------------------------------------------------------------------------------------------
def test_outputs_are_written_to_a_self_ignoring_directory_with_tail_files(repos, tmp_path):
    result = fs.sweep_host(fs.Host("local", None), fixture_for(repos), tails={"w14:p7": "line1\nline2"}, options=fs.Options(fetch=False))
    doc = fs.build_document([result], generated_at="2026-12-17T00:00:00Z")
    out = fs.write_outputs(doc, [result], tmp_path / ".herdr-sweep" / "run1", tails={("local", "w14:p7"): "line1\nline2"})
    assert (out / ".." / ".gitignore").read_text().strip() == "*"
    saved = json.loads((out / "sweep.json").read_text())
    assert saved == doc and saved["schema_version"] == fs.SCHEMA_VERSION
    pane = next(p for p in saved["panes"] if p["pane_id"] == "w14:p7")
    assert Path(pane["tail_file"]).read_text() == "line1\nline2" and pane["tail_lines"] == 2
    assert "line1" not in json.dumps(saved)                          # tails stay in files, never in the JSON


def test_default_out_dir_is_under_the_project_not_tmp(tmp_path):
    d = fs.default_out_dir(tmp_path, now="20261217T010203Z")
    assert d == tmp_path / ".herdr-sweep" / "20261217T010203Z"


def test_table_lists_every_pane_and_unreachable_hosts(repos):
    ok = fs.sweep_host(fs.Host("local", None), fixture_for(repos), tails={}, options=fs.Options(fetch=False))
    down = fs.sweep_host(fs.Host("bender", "bender"), None, error="timeout", options=fs.Options())
    text = fs.render_table(fs.build_document([ok, down], generated_at="t"))
    assert "feat/demo" in text and "dirty" in text and "bender" in text and "UNREACHABLE" in text


# ---- CLI wiring ----------------------------------------------------------------------------------------------
def cli(*args):
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", *args], capture_output=True, text=True, cwd=ROOT,
                          timeout=120, check=False)


def test_cli_help_lists_the_options():
    done = cli("sweep", "--help")
    assert done.returncode == 0
    for flag in ("--host", "--no-fetch", "--tails", "--json", "--out"):
        assert flag in done.stdout


def test_cli_rejects_an_unknown_host_without_touching_anything():
    done = cli("sweep", "--host", "definitely-not-a-host", "--json")
    assert done.returncode == 2 and "unknown host" in done.stderr


def test_skill_is_registered_for_install():
    from herdr_engineering import session_summary as ss
    assert "herdr-sweep" in ss.SKILLS


# ---- thin I/O layer, exercised with real programs ------------------------------------------------------------
def test_herdr_wrapper_returns_stdout_and_maps_failures(monkeypatch):
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("echo"))
    assert fs._herdr(fs.Host("local", None), ["pane", "list"], 5).strip() == "pane list"
    assert fs._herdr(fs.Host("beast", "beast"), ["pane", "list"], 5).strip() == "--machine beast pane list"
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("false"))
    with pytest.raises(fs.SweepError, match="exit 1"):
        fs._herdr(fs.Host("local", None), [], 5)
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("sleep"))
    with pytest.raises(fs.HostTimeout, match="did not answer"):
        fs._herdr(fs.Host("local", None), ["5"], 0.2)
    monkeypatch.setenv("HERDR_BIN_PATH", "/nonexistent/herdr")
    with pytest.raises(fs.SweepError, match="not runnable"):
        fs._herdr(fs.Host("local", None), [], 5)


def test_list_machines_is_empty_when_herdr_is_unusable(monkeypatch):
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("echo"))      # prints non-JSON
    assert fs.list_machines() == []


def test_read_tail_passes_the_requested_lines_and_rejects_bad_pane_ids(monkeypatch):
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("echo"))
    assert fs.read_tail(fs.Host("local", None), "w1:p2", 7).strip() == "pane read w1:p2 --lines 7"
    assert fs.read_tail(fs.Host("local", None), "w1:p2; rm -rf /", 7) is None
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("false"))
    assert fs.read_tail(fs.Host("local", None), "w1:p2", 7) is None


def test_a_pane_whose_tail_cannot_be_read_is_left_out_of_the_tails(monkeypatch, tmp_path):
    panes = tmp_path / "panes.json"
    panes.write_text(raw("beast"))
    herdr = tmp_path / "herdr"
    herdr.write_text(f'#!/bin/sh\nif [ "$1 $2" = "pane read" ]; then echo boom >&2; exit 1; fi\ncat {panes}\n')
    herdr.chmod(0o755)
    monkeypatch.setenv("HERDR_BIN_PATH", str(herdr))
    res, tails = fs.collect_host(fs.Host("local", None), fs.Options(fetch=False, tails=5))
    assert res.panes and tails == {}


def test_collect_host_reports_garbage_from_herdr_as_a_host_error(monkeypatch):
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("echo"))
    res, tails = fs.collect_host(fs.Host("local", None), fs.Options(fetch=False, tails=5))
    assert res.status is fs.HostStatus.ERROR and "not JSON" in res.error and tails == {}


def test_collect_host_reports_a_dead_herdr_as_a_host_error(monkeypatch):
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("false"))
    res, _ = fs.collect_host(fs.Host("local", None), fs.Options(fetch=False))
    assert res.status is fs.HostStatus.ERROR and res.attempts == 1


@pytest.mark.skipif(shutil.which("herdr") is None, reason="needs the real herdr binary")
def test_real_herdr_local_sweep_runs_read_only():
    res, tails = fs.collect_host(fs.Host("local", None), fs.Options(fetch=False, tails=3))
    assert res.status is fs.HostStatus.OK
    assert all(p.agent != "shell" for p in res.panes) and set(tails) <= {p.pane_id for p in res.panes}


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs ssh")
def test_an_unreachable_ssh_target_is_a_probe_error_not_a_crash(repos):
    host = fs.Host("ghost", "nonexistent-host.invalid")
    res = fs.sweep_host(host, fixture_for(repos), options=fs.Options(fetch=False, probe_timeout_s=120))
    assert res.status is fs.HostStatus.OK and "probe failed" in res.probe_error
    assert all(p.repo_state is fs.RepoState.UNKNOWN for p in res.panes)   # a failed probe is unknown, never not_git


def test_probe_timeout_is_a_sweep_error(tmp_path):
    with pytest.raises(fs.SweepError, match="timed out"):
        fs.run_probe(None, [str(tmp_path)], timeout=0.0001)


def test_run_prints_json_and_writes_results(repos, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERDR_BIN_PATH", shutil.which("echo"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert fs.run(["local"], fs.Options(fetch=False), tmp_path / ".herdr-sweep" / "r", tmp_path, as_json=True) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["hosts"][0]["status"] == "error" and (tmp_path / ".herdr-sweep" / "r" / "sweep.json").is_file()
    assert fs.run(["local"], fs.Options(fetch=False), tmp_path / ".herdr-sweep" / "r2", tmp_path, as_json=False) == 0
    assert "full result:" in capsys.readouterr().out


def test_cli_sweep_command_runs_end_to_end_into_the_given_directory(tmp_path):
    done = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "sweep", "--host", "local", "--no-fetch", "--json", "--no-store",
                           "--out", str(tmp_path / ".herdr-sweep" / "x")], capture_output=True, text=True, cwd=tmp_path,
                          timeout=180, check=False,
                          env={**__import__("os").environ, "PYTHONPATH": str(ROOT), "XDG_STATE_HOME": str(tmp_path / "state")})
    assert not (tmp_path / "state").exists()   # nothing was recorded outside the run directory
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["schema_version"] == fs.SCHEMA_VERSION
