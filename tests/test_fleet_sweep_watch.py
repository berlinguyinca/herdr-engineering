"""`sweep watch`: alert detection, dedupe and re-alerting across runs on real sqlite and real git, notifier selection, the CLI."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import fleet_sweep as fsw
from herdr_engineering import fleet_sweep_store as st
from herdr_engineering import fleet_sweep_watch as w
from herdr_engineering.fleet_sweep_watch import AlertKind as K
from tests.fleet_world import git, probe, world  # noqa: F401  (world is a fixture)
from tests.test_fleet_sweep import ROOT
from tests.test_fleet_triage import NOW, sample

HOUR = 3600.0
MIN = 60.0
CFG = w.WatchConfig()


def host_result(path: Path, *, panes=(("w1:p1", "idle"),), label="local", agent="claude", status=fsw.HostStatus.OK) -> fsw.HostResult:
    rows = [fsw.PaneRow(host=label, agent=agent, status=fsw.PaneStatus(s), cwd=str(path), title="t", label="", pane_id=pid, session_id=None,
                        handoff_id=None, repo_state=fsw.RepoState.REPO, repo=os.path.realpath(path)) for pid, s in panes]
    repos = [probe(path, label)]
    return fsw.HostResult(fsw.Host(label, None if label == "local" else label), status, panes=rows, repos=repos)


def down(label="beast") -> fsw.HostResult:
    return fsw.HostResult(fsw.Host(label, label), fsw.HostStatus.UNREACHABLE, error="ssh: timed out")


@pytest.fixture
def store(tmp_path):
    with st.Store(tmp_path / "s" / "w.sqlite") as s:
        yield s


@pytest.fixture
def repo_path(world):  # noqa: F811
    path = world.clone("r", "feat/x")
    world.commit(path, "f.txt", "x")
    return path


def kinds(result):
    return [a.kind for a in result.alerts]


def tails(**by_pane):
    return {("local", pid): text for pid, text in by_pane.items()}


# ---- needs help ----------------------------------------------------------------------------------------------
def test_new_needs_help_alerts_once_then_is_suppressed_until_it_clears(store, repo_path):
    hit = tails(**{"w1:p1": sample("codex_usage_limit.txt")})
    r1 = w.check([host_result(repo_path)], hit, store, CFG, NOW, full=False)
    assert kinds(r1) == [K.NEW_NEEDS_HELP] and "needs help" in r1.alerts[0].message
    r2 = w.check([host_result(repo_path)], hit, store, CFG, NOW + 10 * MIN, full=False)
    assert r2.alerts == [] and r2.suppressed == []                                   # an edge alert: the same state is not new
    ok = tails(**{"w1:p1": sample("claude_idle.txt")})
    r3 = w.check([host_result(repo_path)], ok, store, CFG, NOW + 20 * MIN, full=False)
    assert kinds(r3) == [] and r3.suppressed == []
    r4 = w.check([host_result(repo_path)], hit, store, CFG, NOW + 30 * MIN, full=False)
    assert kinds(r4) == [K.NEW_NEEDS_HELP]                                           # cleared and came back: alert again


def test_an_unchanged_level_alert_repeats_after_the_cooldown(store, repo_path):
    res = [host_result(repo_path)]
    small = w.WatchConfig(max_panes=0)
    def count_alerts(items):
        return [a for a in items if a.kind is K.PANE_COUNT_OVER]
    assert count_alerts(w.check(res, {}, store, small, NOW, full=False).alerts)
    quiet = w.check(res, {}, store, small, NOW + 5 * HOUR, full=False)
    assert not count_alerts(quiet.alerts) and count_alerts(quiet.suppressed)
    assert count_alerts(w.check(res, {}, store, small, NOW + 7 * HOUR, full=False).alerts)
    assert store.db.execute("SELECT times FROM watch_alerts").fetchone()["times"] == 2


def test_a_changed_signature_alerts_again(store, repo_path):
    a = w.Alert(K.NEW_NEEDS_HELP, "local", "p", "usage_limit", "m")
    b = w.Alert(K.NEW_NEEDS_HELP, "local", "p", "stream_ended", "m")
    assert w.dedupe(store.db, [a], {"local"}, NOW, 6 * HOUR)[0] == [a]
    assert w.dedupe(store.db, [a], {"local"}, NOW + 60, 6 * HOUR) == ([], [a])
    assert w.dedupe(store.db, [b], {"local"}, NOW + 120, 6 * HOUR)[0] == [b]


def test_alerts_of_a_host_that_did_not_answer_are_not_marked_cleared(store):
    a = w.Alert(K.NEW_NEEDS_HELP, "beast", "p", "x", "m")
    w.dedupe(store.db, [a], {"beast"}, NOW, 6 * HOUR)
    w.dedupe(store.db, [], {"local"}, NOW + 60, 6 * HOUR)                            # beast silent: unknown
    assert w.dedupe(store.db, [a], {"beast"}, NOW + 120, 6 * HOUR) == ([], [a])
    w.dedupe(store.db, [], {"beast"}, NOW + 180, 6 * HOUR)                           # beast answered and the problem is gone
    assert w.dedupe(store.db, [a], {"beast"}, NOW + 240, 6 * HOUR)[0] == [a]


# ---- waiting on you ------------------------------------------------------------------------------------------
def test_waiting_on_you_only_after_the_threshold(store, repo_path):
    q = tails(**{"w1:p1": sample("synthetic_claude_question_choice.txt")})
    res = [host_result(repo_path, panes=(("w1:p1", "blocked"),))]
    first = w.check(res, q, store, CFG, NOW, full=False)
    assert K.WAITING_TOO_LONG not in kinds(first)
    soon = w.check(res, q, store, CFG, NOW + 20 * MIN, full=False)
    assert K.WAITING_TOO_LONG not in kinds(soon)
    late = w.check(res, q, store, CFG, NOW + 31 * MIN, full=False)
    got = [a for a in late.alerts if a.kind is K.WAITING_TOO_LONG]
    assert len(got) == 1 and got[0].detail["waiting_s"] >= 30 * 60 and "waited on you" in got[0].message
    tight = w.WatchConfig(waiting_s=5 * MIN, cooldown_s=0)
    assert any(a.kind is K.WAITING_TOO_LONG for a in w.check(res, q, store, tight, NOW + 41 * MIN, full=False).alerts)


def test_the_cooldown_survives_a_probe_error_of_the_host(store, repo_path):
    q = tails(**{"w1:p1": sample("synthetic_claude_question_choice.txt")})
    res = [host_result(repo_path, panes=(("w1:p1", "blocked"),))]
    w.check(res, q, store, CFG, NOW, full=False)
    late = w.check(res, q, store, CFG, NOW + 31 * MIN, full=False)
    assert K.WAITING_TOO_LONG in kinds(late)
    broken = host_result(repo_path, panes=(("w1:p1", "blocked"),))
    broken.probe_error = "git: timed out"
    assert K.WAITING_TOO_LONG not in kinds(w.check([broken], q, store, CFG, NOW + 32 * MIN, full=False))
    back = w.check(res, q, store, CFG, NOW + 33 * MIN, full=False)
    assert K.WAITING_TOO_LONG not in kinds(back)                                     # still inside the cool-down: no re-alert
    assert K.WAITING_TOO_LONG in [a.kind for a in back.suppressed]


# ---- idle with work ------------------------------------------------------------------------------------------
def test_idle_pane_with_unpushed_work_alerts_after_the_idle_window(store, repo_path):
    res = [host_result(repo_path)]
    idle = tails(**{"w1:p1": sample("claude_idle.txt")})
    w.check(res, idle, store, CFG, NOW, full=False)
    assert K.IDLE_WITH_WORK not in kinds(w.check(res, idle, store, CFG, NOW + 1 * HOUR, full=False))
    late = w.check(res, idle, store, CFG, NOW + 5 * HOUR, full=False)
    got = [a for a in late.alerts if a.kind is K.IDLE_WITH_WORK]
    assert len(got) == 1 and "unpushed_commits" in got[0].signature


def test_idle_pane_without_work_does_not_alert(store, world):  # noqa: F811
    clean = world.clone("c", None)
    res = [host_result(clean)]
    idle = tails(**{"w1:p1": sample("claude_idle.txt")})
    w.check(res, idle, store, CFG, NOW, full=False)
    assert K.IDLE_WITH_WORK not in kinds(w.check(res, idle, store, CFG, NOW + 9 * HOUR, full=False))


# ---- security ------------------------------------------------------------------------------------------------
def test_security_signal_appears_once_and_never_prints_the_secret(store, repo_path):
    secret = "ghp_" + "A1b2C3d4E5" * 4
    res = [host_result(repo_path)]
    clean = tails(**{"w1:p1": sample("claude_idle.txt")})
    w.check(res, clean, store, CFG, NOW, full=False)
    leaky = tails(**{"w1:p1": f"working\nexport GITHUB_TOKEN={secret}\n"})
    got = w.check(res, leaky, store, CFG, NOW + MIN, full=False)
    sec = [a for a in got.alerts if a.kind is K.SECURITY_SIGNAL]
    assert len(sec) == 1
    blob = got.render() + json.dumps(got.to_dict("t"))
    assert secret not in blob and "A1b2C3d4E5A1b2C3d4E5" not in blob
    assert not [a for a in w.check(res, leaky, store, CFG, NOW + 2 * MIN, full=False).alerts if a.kind is K.SECURITY_SIGNAL]


# ---- hosts and pane count ------------------------------------------------------------------------------------
def test_host_unreachable_needs_two_runs_in_a_row(store, repo_path):
    ok = host_result(repo_path)
    assert K.HOST_UNREACHABLE not in kinds(w.check([ok, down()], {}, store, CFG, NOW, full=False))
    second = w.check([ok, down()], {}, store, CFG, NOW + MIN, full=False)
    assert [a.subject for a in second.alerts if a.kind is K.HOST_UNREACHABLE] == ["beast"]
    third = w.check([ok, down()], {}, store, CFG, NOW + 2 * MIN, full=False)
    assert third.alerts == [] and len(third.suppressed) == 1
    assert "beast: UNREACHABLE - ssh: timed out" in third.render()


def test_a_host_that_answers_in_between_resets_the_count(store, repo_path):
    ok = host_result(repo_path)
    beast_ok = host_result(repo_path, label="beast")
    w.check([ok, down()], {}, store, CFG, NOW, full=False)
    w.check([ok, beast_ok], {}, store, CFG, NOW + MIN, full=False)
    assert K.HOST_UNREACHABLE not in kinds(w.check([ok, down()], {}, store, CFG, NOW + 2 * MIN, full=False))


def test_pane_count_over_the_limit(store, repo_path):
    many = [host_result(repo_path, panes=tuple((f"w1:p{i}", "idle") for i in range(4)))]
    small = w.WatchConfig(max_panes=3)
    got = w.check(many, {}, store, small, NOW, full=False)
    over = [a for a in got.alerts if a.kind is K.PANE_COUNT_OVER]
    assert len(over) == 1 and over[0].message == "4 agent panes, limit 3" and over[0].detail == {"count": 4, "limit": 3}
    assert K.PANE_COUNT_OVER not in kinds(w.check(many, {}, store, CFG, NOW + MIN, full=False))


# ---- modes, store, output --------------------------------------------------------------------------------------
def test_light_and_full_both_record_but_only_full_records_findings(store, repo_path):
    res = [host_result(repo_path)]
    leaky = tails(**{"w1:p1": "export GITHUB_TOKEN=ghp_" + "A1b2C3d4E5" * 4 + "\n"})
    assert w.check(res, leaky, store, CFG, NOW, full=False).mode == "light"
    assert store.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
    before = store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert w.check(res, leaky, store, CFG, NOW + MIN, full=True).mode == "full"
    assert store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] >= before
    modes = [r["mode"] for r in store.db.execute("SELECT mode FROM watch_runs ORDER BY ts")]
    assert modes == ["light", "full"]


def test_previous_observation_since_marks_the_start_of_the_current_verdict(store, repo_path):
    res = [host_result(repo_path)]
    w.check(res, {}, store, CFG, NOW, full=False)
    w.check(res, {}, store, CFG, NOW + HOUR, full=False)
    prev = w.previous_observation(store.db, "local", "w1:p1")
    assert prev is not None and prev.since == NOW
    assert w.previous_observation(store.db, "local", "nope") is None


def test_result_json_shape(store, repo_path):
    got = w.check([host_result(repo_path)], tails(**{"w1:p1": sample("codex_usage_limit.txt")}), store, CFG, NOW, full=False)
    doc = got.to_dict("2026-12-18T00:00:00Z")
    assert doc["alerts"][0]["kind"] == "new_needs_help" and doc["mode"] == "light" and doc["notifier"] is None
    assert doc["hosts"][0]["pane_count"] == 1 and "ALERT new_needs_help" in got.render()


# ---- notifier ------------------------------------------------------------------------------------------------
def test_notifier_commands_pass_text_as_argv(monkeypatch, tmp_path):
    fake = tmp_path / "herdr"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("HERDR_BIN_PATH", str(fake))
    cmds = dict(w.notifier_commands('t "x"', 'b"; do shell script "rm -rf ~"', "darwin"))
    assert cmds[w.Notifier.HERDR][:3] == [str(fake), "notification", "show"]
    if w.Notifier.OSASCRIPT in cmds:
        assert cmds[w.Notifier.OSASCRIPT][-2:] == ['b"; do shell script "rm -rf ~"', 't "x"']
    assert w.Notifier.OSASCRIPT not in dict(w.notifier_commands("t", "b", "linux"))


def test_notify_uses_the_first_working_notifier_and_fails_quietly(monkeypatch, tmp_path):
    marker = tmp_path / "got"
    ok = tmp_path / "herdr"
    ok.write_text(f"#!/bin/sh\necho \"$@\" > {marker}\nexit 0\n")
    ok.chmod(ok.stat().st_mode | stat.S_IEXEC)
    alert = [w.Alert(K.NEW_NEEDS_HELP, "local", "p", "s", "pane w1 needs help")]
    monkeypatch.setenv("HERDR_BIN_PATH", str(ok))
    assert w.notify(alert, "linux") is w.Notifier.HERDR and "needs help" in marker.read_text() and "1 alert" in marker.read_text()
    bad = tmp_path / "bad"
    bad.write_text("#!/bin/sh\nexit 3\n")
    bad.chmod(bad.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("HERDR_BIN_PATH", str(bad))
    assert w.notify(alert, "linux") is w.Notifier.NONE
    monkeypatch.setenv("HERDR_BIN_PATH", str(tmp_path / "missing"))
    assert w.notify(alert, "linux") is w.Notifier.NONE and w.notify([], "linux") is w.Notifier.NONE


def test_notification_text_is_redacted_and_bounded():
    secret = "ghp_" + "A1b2C3d4E5" * 4
    alerts = [w.Alert(K.NEW_NEEDS_HELP, "l", str(i), "s", f"pane {i} token {secret}") for i in range(5)]
    title, body = w.summary_for_notification(alerts)
    assert title == "herdr sweep: 5 alert(s)" and secret not in body and "+2 more" in body and len(body) <= 300


# ---- CLI -----------------------------------------------------------------------------------------------------
def fake_herdr(tmp_path: Path, cwd: Path, status="idle") -> Path:
    (tmp_path / "panes.json").write_text(json.dumps({"result": {"panes": [{"agent": "claude", "agent_status": status, "pane_id": "w1:p1", "cwd": str(cwd)}]}}))
    script = tmp_path / "herdr"
    script.write_text(f"#!/bin/sh\ncase \"$1 $2\" in\n  \"pane list\") cat {tmp_path}/panes.json ;;\n  \"pane read\") echo 'idle' ;;\n"
                      "  \"machine list\") echo '[]' ;;\n  \"notification show\") exit 0 ;;\n  *) exit 1 ;;\nesac\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def cli(*args, herdr):
    env = dict(os.environ, HERDR_BIN_PATH=str(herdr))
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "sweep", *args], capture_output=True, text=True, cwd=ROOT,
                          timeout=120, check=False, env=env)


def test_cli_watch_end_to_end_with_json_and_a_store_file(tmp_path, repo_path):
    herdr = fake_herdr(tmp_path, repo_path)
    db = tmp_path / "state.sqlite"
    first = cli("watch", "--store", str(db), "--json", "--max-panes", "0", herdr=herdr)
    assert first.returncode == 0, first.stderr
    doc = json.loads(first.stdout)
    assert doc["mode"] == "light" and [a["kind"] for a in doc["alerts"]] == ["pane_count_over"] and doc["notifier"] is None
    second = json.loads(cli("watch", "--store", str(db), "--json", "--max-panes", "0", herdr=herdr).stdout)
    assert second["alerts"] == [] and second["suppressed"] == 1
    text = cli("watch", "--store", str(db), "--max-panes", "0", "--cooldown", "1m", "--notify", herdr=herdr)
    assert text.returncode == 0 and "watch (light)" in text.stdout


def test_cli_watch_full_notify_and_bad_arguments(tmp_path, repo_path):
    herdr = fake_herdr(tmp_path, repo_path)
    db = str(tmp_path / "s.sqlite")
    done = cli("watch", "--full", "--notify", "--max-panes", "0", "--store", db, herdr=herdr)
    assert done.returncode == 0 and "watch (full)" in done.stdout and "notified via herdr" in done.stdout
    assert cli("watch", "--cooldown", "soon", "--store", db, herdr=herdr).returncode == 2
    assert cli("watch", "--host", "nope", "--store", db, herdr=herdr).returncode == 2
    assert cli("watch", "--store", str(tmp_path), herdr=herdr).returncode == 2         # a directory is not a store
