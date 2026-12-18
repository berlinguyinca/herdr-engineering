"""pi-rollout: decision logic on recorded live herdr JSON, real git repos, real stage-release.py, real herdr (read-only).

Fixtures in tests/fixtures/pi_rollout are verbatim `herdr 0.9.5` output (agent list/get, pane process-info,
integration status). process_info.json is macOS (`argv0` key); process_info_argv.json was captured on Linux
(bender, 2026-12-16), where the same herdr reports `argv` (a list) and `name` instead. pane_read_resume.txt is the tail of a real `herdr pane read` captured on bigmac on
2026-12-10, right after `/quit` in a pi pane during the manual rollout this command automates. The agent_session/tokens variants
are the recorded agents with the schema's `AgentInfo.agent_session` and `tokens.pi_eng_rev` fields added.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from herdr_engineering import pi_rollout as pr
from herdr_engineering.cli import main

FIX = Path(__file__).parent / "fixtures" / "pi_rollout"
T = "a" * 40
OLD = "b" * 40


def load(name):
    return json.loads((FIX / name).read_text())


def with_fields(rev=None, session=None, status=None):
    data = load("agent_list.json")
    for a in data["result"]["agents"]:
        if a["agent"] != "pi":
            continue
        if rev:
            a["tokens"] = {"pi_eng_rev": rev}
        if session:
            a["agent_session"] = {"source": "herdr:pi", "agent": "pi", "kind": "id", "value": session}
        if status:
            a["agent_status"] = status
    return data


# ---- parsing ------------------------------------------------------------------------------------
def test_parse_live_agent_list_only_pi_and_tolerates_missing_fields():
    panes = pr.parse_pi_panes(load("agent_list.json"))
    assert panes and all(p.session_source == "unknown" and p.pi_eng_rev is None for p in panes)
    assert {p.pane_id for p in panes} == {a["pane_id"] for a in load("agent_list.json")["result"]["agents"] if a["agent"] == "pi"}


def test_parse_agent_get_and_fields():
    one = pr.parse_pi_panes(load("agent_get_pi.json"))
    assert len(one) == 1 and one[0].pane_id == "w4:p1"
    p = pr.parse_pi_panes(with_fields(rev=T, session="sess-123456"))[0]
    assert (p.pi_eng_rev, p.session_id, p.session_source) == (T, "sess-123456", "agent_session")
    assert pr.parse_pi_panes(with_fields(rev="not-hex"))[0].pi_eng_rev is None


def test_resume_hint_parse_and_session_resolution():
    text = (FIX / "pane_read_resume.txt").read_text()
    assert pr.parse_resume_session(text) == "01a25c5f-3283-7213-a16b-c4e59a7edc75"
    assert pr.parse_resume_session("no hint here\n$ ") is None
    assert pr.parse_resume_session("To resume this session:\n  rm -rf x\n") is None
    bare = pr.parse_pi_panes(load("agent_list.json"))[0]
    assert pr.resolve_session(bare, text)[1] == "pane_read"
    assert pr.resolve_session(bare, None) == (None, "unknown")
    known = pr.parse_pi_panes(with_fields(session="sess-123456"))[0]
    assert pr.resolve_session(known, text) == ("sess-123456", "agent_session")
    evil = pr.parse_pi_panes(with_fields(session="x; rm -rf ~"))[0]
    assert pr.resolve_session(evil, text) == (None, "invalid")


# ---- decisions ----------------------------------------------------------------------------------
def test_never_interrupt_busy_and_canary_first():
    data = with_fields(rev=OLD)
    pi = [a for a in data["result"]["agents"] if a["agent"] == "pi"]
    pi[0]["agent_status"] = "working"
    pi[1]["agent_status"] = "idle"
    pi[2]["agent_status"] = "idle"
    pi[2]["tokens"] = {"pi_eng_rev": T}
    panes = pr.parse_pi_panes(data)
    acts = {p.pane_id: pr.pane_action(p, T) for p in panes}
    assert acts[pi[0]["pane_id"]] == "wait" and acts[pi[1]["pane_id"]] == "restart" and acts[pi[2]["pane_id"]] == "current"
    order = pr.order_for_restart(panes, T)
    assert [p.pane_id for p in order] == [pi[1]["pane_id"], pi[0]["pane_id"]]   # idle first, busy later, current dropped
    assert pr.order_for_restart(panes, T, canary=pi[0]["pane_id"])[0].pane_id == pi[0]["pane_id"]
    for status in ("blocked", "done", "unknown"):
        pi[0]["agent_status"] = status
        assert pr.pane_action(pr.parse_pi_panes(data)[0], T) == "wait"


def test_verify_and_canary_and_rollback_decisions():
    assert pr.verify_new_build(T, T, None, 100, 1, 2)[0]
    assert not pr.verify_new_build(T, OLD, 200, 100, 1, 2)[0]            # reports a different build: fail
    assert pr.verify_new_build(T, None, 200, 100, 1, 2)[0]               # no token: new pid after staging
    assert not pr.verify_new_build(T, None, 50, 100, 1, 2)[0]            # started before staging
    assert not pr.verify_new_build(T, None, 200, 100, 1, 1)[0]           # same pid
    assert pr.canary_decision({"result": "restarted"}) == "proceed"
    assert pr.canary_decision({"result": "failed"}) == "rollback"
    assert pr.canary_decision({"result": "current"}) == "proceed"      # became current after discovery
    assert not pr.verify_new_build(T, None, 200, 100, 1, 2, new_is_pi=False)[0]   # a shell is not pi
    S1, S2 = "01a25c5f-3283-7213-a16b-c4e59a7edc75", "01a25801-3701-7564-b76b-6f4344a60f26"
    ok, why = pr.verify_new_build(T, T, None, 100, 1, 2, reported_session=S2, expected_session=S1)
    assert not ok and S2 in why                                                    # resumed the wrong session: fail
    assert pr.verify_new_build(T, T, None, 100, 1, 2, reported_session=S1, expected_session=S1)[0]
    assert pr.verify_new_build(T, T, None, 100, 1, 2, reported_session=None, expected_session=S1)[0]  # not reported


def test_continue_message_never_approves():
    m = pr.continue_message(T)
    assert T in m and "Continue where you left off" in m and "ask the owner" in m and "not approval" in m


def test_plan_report_lists_target_and_actions():
    rep = pr.plan_report(OLD, "origin/deploy/x", T, pr.parse_pi_panes(with_fields(rev=OLD)))
    assert rep["target_revision"] == T and rep["restart_order"] and all(r["action"] == "restart" for r in rep["panes"])
    assert pr.deploy_branch_name("2026-12-10", "ctx") == "deploy/2026-12-10-ctx"
    with pytest.raises(pr.RolloutError):
        pr.deploy_branch_name("2026-12-10", "bad topic;")


def test_process_info_fixture_matches_accessor_shape():
    info = load("process_info.json")["result"]["process_info"]
    assert isinstance(info["foreground_processes"][0]["pid"], int)


@pytest.mark.parametrize("fixture", ["process_info.json", "process_info_argv.json"])
def test_foreground_finds_pi_in_both_herdr_process_shapes(fixture):
    # process_info.json: herdr 0.9.5 on macOS, `argv0` key (node process launched as pi).
    # process_info_argv.json: herdr 0.9.5 on Linux, captured live 2026-12-16: `argv` list + `name`, no `argv0`.
    # Reading only `argv0` skipped every live pi pane as "foreground process is not pi".
    info = load(fixture)["result"]["process_info"]
    fg = pr.foreground_process(info)
    assert fg is not None and fg["argv0"] == "pi" and isinstance(fg["pid"], int)


def test_foreground_falls_back_to_first_process_with_normalized_argv0():
    info = {"foreground_processes": [{"argv": ["-bash"], "name": "bash", "pid": 7}]}
    fg = pr.foreground_process(info)
    assert fg["pid"] == 7 and pr.at_shell(fg)
    assert pr.foreground_process({"foreground_processes": []}) is None
    by_path = pr.foreground_process({"foreground_processes": [{"argv": ["/usr/local/bin/pi"], "pid": 9}]})
    assert by_path["argv0"] == "pi"


# ---- records ------------------------------------------------------------------------------------
def test_record_written_privately(tmp_path):
    path = pr.write_record({"revision": T, "previous_revision": OLD, "panes": [{"pane": "w1:p1", "result": "restarted"}],
                            "rollback": None}, tmp_path / "state")
    data = json.loads(path.read_text())
    assert data["revision"] == T and data["panes"][0]["result"] == "restarted"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert pr.write_record({"revision": T}, tmp_path / "state") != path


def test_state_dir_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert pr.state_dir() == tmp_path / "herdr-engineering" / "pi-rollout"


# ---- real git repos: deploy branch build --------------------------------------------------------
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def g(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def commit(repo, name, text, msg):
    (Path(repo) / name).write_text(text)
    g(repo, "add", name)
    g(repo, "commit", "-qm", msg)


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    g(work, "checkout", "-q", "-b", "main")
    commit(work, "a.txt", "1\n", "init")
    g(work, "push", "-q", "origin", "main")
    g(work, "checkout", "-q", "-b", "deploy/2026-12-09-x")
    commit(work, "feature.txt", "f\n", "feature")
    g(work, "push", "-q", "origin", "deploy/2026-12-09-x")
    g(work, "checkout", "-q", "main")
    mine = tmp_path / "checkout"          # the user's checkout: must stay untouched
    subprocess.run(["git", "clone", "-q", str(origin), str(mine)], check=True, capture_output=True)
    return origin, work, mine


def test_find_deploy_branch_by_tip(repos):
    _, work, mine = repos
    tip = g(mine, "rev-parse", "origin/deploy/2026-12-09-x")
    assert pr.find_deploy_branch(mine, tip) == "origin/deploy/2026-12-09-x"
    assert pr.find_deploy_branch(mine, "0" * 40) is None


def test_build_merges_main_runs_checks_and_pushes(repos, tmp_path, monkeypatch):
    origin, work, mine = repos
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    commit(work, "b.txt", "main change\n", "main moves")
    g(work, "push", "-q", "origin", "main")
    g(mine, "fetch", "-q", "origin")
    head_before = g(mine, "rev-parse", "HEAD")
    res = pr.build_deploy_branch(mine, "origin/deploy/2026-12-09-x", "deploy/2026-12-10-t", tmp_path / "wt",
                                 checks=[["sh", "-c", "test -f b.txt && test -f feature.txt"]])
    assert res["status"] == "built" and res["pushed"] and res["merged_main"]
    assert g(origin, "rev-parse", "deploy/2026-12-10-t") == res["revision"]
    assert g(mine, "rev-parse", "HEAD") == head_before and g(mine, "status", "--porcelain") == ""
    with pytest.raises(pr.RolloutError):   # branch name already taken
        pr.build_deploy_branch(mine, "origin/deploy/2026-12-09-x", "deploy/2026-12-10-t", tmp_path / "wt2", checks=[])


def test_build_stops_on_conflict_and_does_not_push(repos, tmp_path, monkeypatch):
    origin, work, mine = repos
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    commit(work, "feature.txt", "main version\n", "main edits feature file")
    g(work, "push", "-q", "origin", "main")
    g(mine, "fetch", "-q", "origin")
    res = pr.build_deploy_branch(mine, "origin/deploy/2026-12-09-x", "deploy/2026-12-10-c", tmp_path / "wt", checks=[])
    assert res["status"] == "conflict" and res["conflicts"] == ["feature.txt"] and not res["pushed"]
    assert subprocess.run(["git", "-C", str(origin), "rev-parse", "-q", "--verify", "deploy/2026-12-10-c"],
                          capture_output=True).returncode != 0
    # cleaned up: no worktree, no local branch, so the same topic can be retried once main is fixed
    assert not (tmp_path / "wt" / "deploy-2026-12-10-c").exists() and "deploy/2026-12-10-c" not in g(mine, "branch")
    assert "deploy-2026-12-10-c" not in g(mine, "worktree", "list")
    g(work, "revert", "--no-edit", "HEAD")
    g(work, "push", "-q", "origin", "main")
    g(mine, "fetch", "-q", "origin")
    retry = pr.build_deploy_branch(mine, "origin/deploy/2026-12-09-x", "deploy/2026-12-10-c", tmp_path / "wt", checks=[])
    assert retry["status"] == "built" and retry["pushed"]


def test_build_reports_a_non_conflict_merge_failure_distinctly(repos, tmp_path, monkeypatch):
    _, _, mine = repos
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    res = pr.build_deploy_branch(mine, "origin/deploy/2026-12-09-x", "deploy/2026-12-10-m", tmp_path / "wt",
                                 checks=[], main_ref="origin/no-such-branch")
    assert res["status"] == "merge_failed" and "conflicts" not in res
    assert "deploy/2026-12-10-m" not in g(mine, "branch") and not (tmp_path / "wt" / "deploy-2026-12-10-m").exists()


def test_build_failed_check_does_not_push(repos, tmp_path, monkeypatch):
    origin, _, mine = repos
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    res = pr.build_deploy_branch(mine, "origin/deploy/2026-12-09-x", "deploy/2026-12-10-f", tmp_path / "wt",
                                 checks=[["sh", "-c", "exit 0"], ["sh", "-c", "echo lint broke; exit 3"]])
    assert res["status"] == "check_failed" and res["failed_check"][-1].startswith("echo lint") and not res["pushed"]
    assert "deploy/2026-12-10-f" not in g(mine, "branch") and not (tmp_path / "wt" / "deploy-2026-12-10-f").exists()
    assert subprocess.run(["git", "-C", str(origin), "rev-parse", "-q", "--verify", "deploy/2026-12-10-f"],
                          capture_output=True).returncode != 0


# ---- real stage-release.py with a temp home -----------------------------------------------------
def _github_reachable():
    try:
        return subprocess.run(["git", "ls-remote", "https://github.com/berlinguyinca/pi-engineering.git", "HEAD"],
                              capture_output=True, timeout=30).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def test_stage_rejects_short_revision(tmp_path):
    with pytest.raises(pr.RolloutError):
        pr.stage("abc", tmp_path)


def test_stage_with_temp_home_is_idempotent(tmp_path):
    if not shutil.which("git") or not _github_reachable():     # probed at run time, not at collection
        pytest.skip("needs github access")
    rev = "c101387f884414681388372e0ddf0890e8996860"
    first = pr.stage(rev, tmp_path)
    assert first["revision"] == rev and first["verification"]["settings_package_matches"]
    assert pr.installed_info(tmp_path)["revision"] == rev
    assert pr.stage(rev, tmp_path)["changed"] is False


# ---- CLI against the real herdr (read-only) -----------------------------------------------------
@pytest.fixture
def live_herdr():
    """Probe the running herdr at test time (never at collection) and skip when it is absent or unresponsive."""
    if not shutil.which("herdr"):
        pytest.skip("herdr is not installed")
    try:
        ok = subprocess.run(["herdr", "agent", "list"], capture_output=True, timeout=15).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        ok = False
    if not ok:
        pytest.skip("no running herdr")


def test_cli_plan_and_doctor_are_read_only(live_herdr, capsys, tmp_path):
    before = subprocess.run(["herdr", "agent", "list"], capture_output=True, text=True).stdout
    assert main(["pi-rollout", "plan", "--json", "--home", str(tmp_path), "--revision", T]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["target_revision"] == T and "restart_order" in rep
    ids = {a["pane_id"] for a in json.loads(before)["result"]["agents"] if a["agent"] == "pi"}
    assert {p["pane_id"] for p in rep["panes"]} == ids
    assert main(["pi-rollout", "doctor", "--json"]) in (0, 1)
    assert "pi_integration_installed" in json.loads(capsys.readouterr().out)
    assert main(["pi-rollout", "--json", "--home", str(tmp_path)]) == 0   # default subcommand is plan


def test_shell_detection_for_safe_typing():
    assert not pr.at_shell(None) and pr.at_shell({"argv0": "-zsh", "pid": 1}) and pr.at_shell({"argv0": "/bin/bash"})
    assert not pr.at_shell({"argv0": "pi", "pid": 1}) and not pr.at_shell({"argv0": "node"})


# ---- coordinator round 20: identity checks ------------------------------------------------------
def test_pre_quit_abort_on_changed_session_pid_or_status():
    panes = pr.parse_pi_panes(with_fields(session="sess-123456"))
    p = panes[0]
    fg = {"argv0": "pi", "pid": 10}
    assert pr.pre_quit_abort("sess-123456", 10, p, fg) is None
    assert "session id changed" in pr.pre_quit_abort("sess-OTHER1", 10, p, fg)
    assert "foreground" in pr.pre_quit_abort("sess-123456", 11, p, fg)
    assert "foreground" in pr.pre_quit_abort("sess-123456", 10, p, {"argv0": "zsh", "pid": 10})
    assert "idle" in pr.pre_quit_abort("sess-123456", 10, None, fg)
    busy = pr.parse_pi_panes(with_fields(session="sess-123456", status="working"))[0]
    assert "idle" in pr.pre_quit_abort("sess-123456", 10, busy, fg)


def test_rollback_needs_positive_identity():
    ok = pr.rollback_identity_ok
    assert ok("s1", "s1", 5, 5, None, None)                 # planned session id
    assert not ok("s2", "s1", 5, 5, 200.0, 100.0)           # a different session, even with the same pid
    assert ok(None, "s1", 5, 5, 200.0, 100.0)               # pid AND started after the restart was sent
    assert not ok(None, "s1", 5, 5, 50.0, 100.0)            # pid reused/older
    assert not ok(None, "s1", 5, 5, None, 100.0)            # unknown start time
    assert not ok(None, "s1", 6, 5, 200.0, 100.0)           # different pid


def test_stale_token_waits_for_the_grace_period():
    v = pr.verify_new_build
    assert not v(T, T, 200, 100, 1, 2, token_before=T, settled=False)[0]   # token predates the new pid
    assert v(T, T, 200, 100, 1, 2, token_before=T, settled=True)[0]
    assert v(T, T, 200, 100, 1, 2, token_before=OLD, settled=False)[0]     # token changed since: fresh evidence
    assert not v(T, None, 200, 100, 1, 2, settled=False)[0]                # fallback also waits


def test_refuse_current_canary_on_recorded_fixture():
    on_target = pr.parse_pi_panes(with_fields(rev=T))[0]
    behind = pr.parse_pi_panes(with_fields(rev=OLD))[0]
    assert "already runs" in pr.refuse_current_canary(on_target, T)
    assert pr.refuse_current_canary(behind, T) is None
    assert pr.refuse_current_canary(None, T) is None


def test_run_exits_before_staging_on_a_bad_canary(live_herdr, tmp_path, capsys):
    assert main(["pi-rollout", "run", "--canary", "nope:p99", "--revision", T, "--home", str(tmp_path)]) == 1
    assert not (tmp_path / ".local").exists()      # stage-release.py never ran: nothing under the temp home


# ---- review of b065ed16: parent-level options and the remote revision check ---------------------
def test_options_before_the_subcommand_are_kept():
    from herdr_engineering.cli import _build_parser
    parse = _build_parser().parse_args
    assert parse(["pi-rollout", "--json", "plan"]).json is True               # was silently reset by the subparser
    assert parse(["pi-rollout", "plan", "--json"]).json is True
    plain = parse(["pi-rollout", "plan"])
    assert plain.json is False and plain.idle_timeout == 600.0 and plain.topic == "rollout" and plain.machine is None
    assert parse(["pi-rollout", "--topic", "x", "build", "--no-push"]).topic == "x"
    assert parse(["pi-rollout", "--topic", "x", "build", "--topic", "y"]).topic == "y"   # after the subcommand wins


@pytest.mark.parametrize("bad", [["--revision", "../../etc/x" + "0" * 30], ["--revision", T, "--previous", "nothex"]])
def test_remote_restart_rejects_a_malformed_revision_before_touching_panes(bad, tmp_path, capsys):
    state = tmp_path / "records"
    rc = main(["pi-rollout", "restart", "--machine", "nowhere", "--remote-staged", "--home", str(tmp_path),
               "--state-dir", str(state), *bad])  # fmt: skip
    assert rc == 1
    assert "40 lowercase hex" in capsys.readouterr().err
    assert not state.exists()                     # nothing ran, so nothing was recorded


def test_session_id_from_a_path_agent_session():
    # herdr's installed pi integration reports the session as the JSONL file (kind "path"), captured live
    # 2026-12-16. The id pi prints in its resume hint is the uuid after the last `_` of the file name;
    # ignoring path sessions left every restarted pane at a shell when the resume hint had scrolled.
    (pane,) = pr.parse_pi_panes(load("agent_get_session_path.json"))
    assert (pane.session_id, pane.session_source) == ("01a1bdc0-4d5e-7086-a4c2-6ff7896da9fd", "agent_session")
    assert pr.resolve_session(pane, None) == ("01a1bdc0-4d5e-7086-a4c2-6ff7896da9fd", "agent_session")


@pytest.mark.parametrize("value", ["/x/sessions/notes.txt", "/x/sessions/2026_bad;rm.jsonl", "", "/x/s/_.jsonl"])
def test_unusable_session_paths_give_no_id(value):
    agents = {"result": {"agents": [{"agent": "pi", "pane_id": "w1:p1", "agent_status": "idle",
                                     "agent_session": {"kind": "path", "value": value}}]}}
    (pane,) = pr.parse_pi_panes(agents)
    assert pane.session_id is None


PLANNED = "01a1a796-bdf0-7080-a699-18503e9d4f21"      # uuid in the session file NAME
HEADER = "01a1ae51-6a05-719f-85e1-a59e62a8f99a"       # id in the file's header line: what `pi --session` resolves
HINT = f"\nTo resume this session:\n  pi --session {HEADER}\n$ "


def test_resume_hint_beats_planned_session_id_when_they_differ():
    # Production 2026-12-16: the file name carried PLANNED but pi only resumes by the header id it prints on /quit.
    pane = pr.PiPane("p", "idle", session_id=PLANNED, session_source="agent_session")
    assert pr.resolve_post_quit_session(pane, HINT) == (HEADER, "resume_hint", PLANNED)


FILLER = "".join(f"output line {i}\n" for i in range(60))
OLD_HINT = "To resume this session:\n  pi --session 01a00000-0000-7000-8000-00000000000a\n"


def test_planned_session_id_is_kept_when_hint_agrees_or_is_absent_or_invalid():
    pane = pr.PiPane("p", "idle", session_id=PLANNED, session_source="agent_session")
    same = f"To resume this session:\n  pi --session {PLANNED}\n"
    assert pr.resolve_post_quit_session(pane, same) == (PLANNED, "agent_session", None)
    assert pr.resolve_post_quit_session(pane, "$ ") == (PLANNED, "agent_session", None)
    assert pr.resolve_post_quit_session(pane, None) == (PLANNED, "agent_session", None)
    assert pr.resolve_post_quit_session(pane, "To resume this session:\n  pi --session $(x)\n") == (PLANNED, "agent_session", None)


def test_old_hint_far_up_the_screen_does_not_hide_the_new_hint_at_the_tail():
    # Counting markers broke when the older hint scrolled out of the pre-quit read while /quit printed the new one.
    pane = pr.PiPane("p", "idle", session_id=PLANNED, session_source="agent_session")
    screen = OLD_HINT + FILLER + HINT.rstrip("$ ") + "\n\n$ \n\n"
    assert pr.resolve_post_quit_session(pane, screen) == (HEADER, "resume_hint", PLANNED)


def test_old_hint_far_up_the_screen_is_not_a_hint_when_the_tail_has_none():
    pane = pr.PiPane("p", "idle", session_id=PLANNED, session_source="agent_session")
    screen = OLD_HINT + FILLER + "$ \n"
    assert pr.resolve_post_quit_session(pane, screen) == (PLANNED, "agent_session", None)
    bare = pr.PiPane("p", "idle")
    assert pr.resolve_post_quit_session(bare, screen) == (None, "unknown", None)


def test_verify_accepts_planned_id_reported_by_a_path_session_after_hint_resume():
    ok, _ = pr.verify_new_build(T, T, None, 0.0, 1, 2, reported_session=PLANNED, expected_session=HEADER,
                                alt_session=PLANNED)
    assert ok
    ok, why = pr.verify_new_build(T, T, None, 0.0, 1, 2, reported_session="other", expected_session=HEADER,
                                  alt_session=PLANNED)
    assert not ok and "other" in why


def test_post_quit_without_agent_session_reads_the_tail_hint():
    bare = pr.PiPane("p", "idle")
    assert pr.resolve_post_quit_session(bare, HINT) == (HEADER, "pane_read", None)
    evil = pr.PiPane("p", "idle", session_id="x; rm -rf ~", session_source="agent_session")
    assert pr.resolve_post_quit_session(evil, HINT) == (None, "invalid", None)


def test_rollback_identity_accepts_planned_file_name_id_after_hint_resume():
    # After a hint-based resume herdr's path agent_session still reports the file-name uuid (PLANNED).
    assert pr.rollback_identity_ok(PLANNED, HEADER, None, None, None, None, alt_session=PLANNED)
    assert pr.rollback_identity_ok(HEADER, HEADER, None, None, None, None, alt_session=PLANNED)
    assert not pr.rollback_identity_ok("01a00000-0000-7000-8000-000000000000", HEADER, None, None, None, None,
                                       alt_session=PLANNED)
    assert not pr.rollback_identity_ok(PLANNED, HEADER, None, None, None, None)   # no alt: only the planned id


def test_stale_hint_inside_the_tail_before_the_current_pi_launch_is_not_read():
    # pi exited without printing a new hint: the old hint sits just above the command that started this pi
    pane = pr.PiPane("p", "idle", session_id=PLANNED, session_source="agent_session")
    stale = f"To resume this session:\n  pi --session {HEADER}\nuser@host:~$ pi --session {HEADER}\nbye\nuser@host:~$ "
    assert pr.tail_hint(stale) is None
    assert pr.resolve_post_quit_session(pane, stale) == (PLANNED, "agent_session", None)
    plain = f"To resume this session:\n  pi --session {HEADER}\nuser@host:~$ pi\nuser@host:~$ "
    assert pr.tail_hint(plain) is None
    fresh = f"user@host:~$ pi --session {PLANNED}\n... work ...\nTo resume this session:\n  pi --session {HEADER}\nuser@host:~$ "
    assert pr.tail_hint(fresh) == HEADER


def test_stale_hint_before_a_hand_started_pi_with_other_arguments_is_not_read():
    for launch in ("pi -c", "pi --continue", f"pi --session {HEADER} --model y"):
        stale = f"To resume this session:\n  pi --session {HEADER}\nuser@host:~$ {launch}\nuser@host:~$ "
        assert pr.tail_hint(stale) is None, launch


# ---- real pi hint format (pi-coding-agent 1.5.0 interactive-mode.js): ONE line, `<marker> <resumeCommand>` -------
REAL = f"To resume this session: pi --session {HEADER}"


def test_parse_real_one_line_hint_and_the_bender_screen():
    assert pr.parse_resume_session(REAL + "\nwohlgemuth@bender:~/IdeaProjects$ ") == HEADER
    assert pr.tail_hint(REAL + "\nwohlgemuth@bender:~/IdeaProjects$ ") == HEADER


@pytest.mark.parametrize("cmd", [
    f"pi --session-dir /var/tmp/sessions --session {HEADER}",
    f"pi --session-dir '/var/tmp/my sessions' --session {HEADER}",
    f'pi --session-dir "/var/tmp/my sessions" --session {HEADER}',
])
def test_parse_one_line_hint_with_session_dir(cmd):
    assert pr.parse_resume_session(f"To resume this session: {cmd}\n$ ") == HEADER


@pytest.mark.parametrize("text", [
    f"To resume this session: pi --session\n{HEADER}\n$ ",                      # wrapped right after --session
    f"To resume this session: pi --session {HEADER[:20]}\n{HEADER[20:]}\n$ ",   # wrapped inside the uuid
    f"To resume this session: pi --session {HEADER[:8]}\n{HEADER[8:]}\n$ ",
    f"To resume this session: pi --session-dir '/var/tmp/my sessions' --session {HEADER[:30]}\n{HEADER[30:]}\n$ ",
])
def test_parse_soft_wrapped_hint(text):
    assert pr.parse_resume_session(text) == HEADER
    assert pr.tail_hint(text) == HEADER


def test_parse_ansi_dimmed_marker():
    text = f"\x1b[2mTo resume this session:\x1b[22m pi --session {HEADER}\n\x1b[0m$ "
    assert pr.parse_resume_session(text) == HEADER
    assert pr.tail_hint(text) == HEADER


def test_unsafe_one_line_hints_are_rejected():
    for bad in ("rm -rf x", "pi --session $(x)", "pi --session x; rm -rf ~", "pi --session `x`"):
        assert pr.parse_resume_session(f"To resume this session: {bad}\n$ ") is None, bad


@pytest.mark.parametrize("prompt", ["host pi> ", "(pi) $ "])
def test_prompts_mentioning_pi_after_a_fresh_hint_do_not_reject_it(prompt):
    assert pr.tail_hint(f"{REAL}\n{prompt}") == HEADER


def test_launch_guard_requires_a_prompt_terminator_before_pi():
    for launch in ("user@host:~$ pi -c", "$ pi", "root# pi --continue", "~ % pi x", "❯ pi", "> pi -c"):
        assert pr.PI_LAUNCH_RE.search(launch), launch
    for text in ("Goodbye from pi", "host pi> ", "(pi) $ ", "pi --session x", "echo pi"):
        assert not pr.PI_LAUNCH_RE.search(text), text
    stale = f"{REAL}\nuser@host:~$ pi -c\nuser@host:~$ "
    assert pr.tail_hint(stale) is None


def test_hint_must_be_the_last_output_before_the_prompt():
    assert pr.tail_hint(f"{REAL}\nuser@host:~$ ") == HEADER
    assert pr.tail_hint(f"{REAL}\n") == HEADER
    assert pr.tail_hint(f"{REAL}\nuser@host:~$ \n\n") == HEADER
    # an old prompt line, then the new prompt: the launching command was not seen but the hint is not the last output
    assert pr.tail_hint(f"{REAL}\nuser@host:~$ \nuser@host:~$ ") is None
    # command output after the hint
    assert pr.tail_hint(f"{REAL}\nsome command output\nuser@host:~$ ") is None
    assert pr.tail_hint(f"{REAL}\nuser@host:~$ ls\nuser@host:~$ ") is None
    # a last line with text after the prompt terminator is not an idle prompt
    assert pr.tail_hint(f"{REAL}\nuser@host:~$ make") is None
