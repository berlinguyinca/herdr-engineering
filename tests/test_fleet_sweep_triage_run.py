"""Sweep + triage + store + inbox end to end over real git repos and real subprocesses."""
import json
import sys
import time

import pytest

from herdr_engineering import fleet_sweep as fs
from herdr_engineering import fleet_sweep_store as st
from tests import test_fleet_sweep as base
from tests.test_fleet_sweep import ROOT, fixture_for


@pytest.fixture
def repos(base_repos):
    return base_repos


@pytest.fixture
def base_repos(tmp_path, monkeypatch):
    """The real-git world from test_fleet_sweep (its fixture function, called directly)."""
    return base.repos.__wrapped__(tmp_path, monkeypatch)


NOW = 1_800_000_000.0
USAGE = "You've hit your usage limit. Try again later.\n"


def collect(repos, tails=None):
    host = fs.Host("local", None)
    result = fs.sweep_host(host, fixture_for(repos), tails=None, options=fs.Options(fetch=False))
    return [result], {("local", p.pane_id): t for p, t in zip(result.panes, [""] * len(result.panes))} | (tails or {})


def report(repos, tmp_path, store, now=NOW, tails=None, **mode):
    results, t = collect(repos, tails)
    return fs.report(results, t, tmp_path / "out" / "run", tmp_path, mode.pop("as_json", False),
                     fs.Mode(store_path=store, **mode), now, mode.get("since_ts"))


def test_report_prints_verdicts_writes_the_store_and_a_self_ignoring_out_dir(repos, tmp_path, capsys):
    store = tmp_path / "state" / "s.sqlite"
    tail = "SECRET_LEADING_LINE alpha\n" + USAGE + "SECRET_TRAILING_LINE omega\n"
    assert report(repos, tmp_path, store, tails={("local", "w14:p7"): tail}) == 0
    out = capsys.readouterr().out
    assert "VERDICT" in out and "needs_help" in out and "verdicts:" in out and "full result:" in out
    assert (tmp_path / "out" / ".gitignore").read_text() == "*\n"
    doc = json.loads((tmp_path / "out" / "run" / "sweep.json").read_text())
    assert doc["schema_version"] == 2 and {v["verdict"] for v in doc["verdicts"]} >= {"needs_help"}
    assert all(len(e["text"]) <= 160 for v in doc["verdicts"] for e in v["evidence"])
    dumped = json.dumps(doc["verdicts"])
    assert "tail_file" not in dumped
    # only the matched line is kept as (bounded) evidence; surrounding tail lines never leak
    assert "SECRET_LEADING_LINE" not in dumped and "SECRET_TRAILING_LINE" not in dumped
    assert any("Try again later" in e["text"] for v in doc["verdicts"] for e in v["evidence"])
    with st.Store(store) as s:
        assert s.items()


def test_json_changes_and_a_rerun_reports_nothing_new(repos, tmp_path, capsys):
    store = tmp_path / "s.sqlite"
    report(repos, tmp_path, store)
    capsys.readouterr()
    assert report(repos, tmp_path, store, now=NOW + 60, as_json=True, changes=True) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["changes"] == []
    assert report(repos, tmp_path, store, now=NOW + 120, changes=True) == 0
    assert capsys.readouterr().out.strip() == "no changes"


def test_a_new_blocker_shows_up_as_a_change_on_the_next_sweep(repos, tmp_path, capsys):
    store = tmp_path / "s.sqlite"
    report(repos, tmp_path, store)
    capsys.readouterr()
    report(repos, tmp_path, store, now=NOW + 60, tails={("local", "w14:p7"): USAGE}, changes=True)
    assert "NEW_BLOCKER" in capsys.readouterr().out


def test_no_store_means_no_file_and_changes_need_the_store(repos, tmp_path, capsys):
    results, tails = collect(repos)
    assert fs.report(results, tails, tmp_path / "o" / "r", tmp_path, False, fs.Mode(use_store=False, store_path=tmp_path / "never.sqlite"), NOW) == 0
    assert not (tmp_path / "never.sqlite").exists()
    capsys.readouterr()
    assert fs.run(["no-such-host"], fs.Options(), tmp_path / "o" / "r", tmp_path, False, fs.Mode(use_store=False, changes=True), NOW) == 2
    assert "store" in capsys.readouterr().err


def test_explain_prints_reasons_and_evidence_and_unknown_pane_is_an_error(repos, tmp_path, capsys):
    store = tmp_path / "s.sqlite"
    report(repos, tmp_path, store, tails={("local", "w14:p7"): USAGE}, explain="w14:p7")
    out = capsys.readouterr().out
    assert "NEEDS_HELP" in out and "usage_limit" in out
    assert report(repos, tmp_path, store, explain="local/w14:p7") == 0
    assert report(repos, tmp_path, store, explain="w99:p99") == 1
    assert "no agent pane" in capsys.readouterr().err


def test_a_corrupt_store_is_reported_and_the_sweep_still_prints(repos, tmp_path, capsys):
    bad = tmp_path / "bad.sqlite"
    bad.write_text("this is not a database")
    assert report(repos, tmp_path, bad) == 0
    cap = capsys.readouterr()
    assert "store unavailable" in cap.err and "verdicts" in cap.out


def test_hostile_pane_id_cannot_write_outside_the_out_dir(tmp_path):
    out = tmp_path / "out"
    for evil in ("../../x", "..", "/etc/passwd", "a/../../b", "..\\..\\x", "\x00"):
        p = fs.tail_path(out, "host/../..", evil)
        assert p.resolve().is_relative_to((out / "tails").resolve()) and p.name.endswith(".txt")
    assert fs.slug("..") != fs.slug("_") and "/" not in fs.slug("a/b") and fs.slug("..").startswith("_")


# ---- the CLI ---------------------------------------------------------------------------------------------------
def cli(*args, env=None):
    import subprocess
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", *args], capture_output=True, text=True, cwd=ROOT, timeout=120,
                          check=False, env=env)


@pytest.fixture
def seeded(repos, tmp_path):
    """A store holding one blocked item, made with the real sweep code and aged so the inbox shows a waiting time."""
    store = tmp_path / "inbox.sqlite"
    report(repos, tmp_path, store, now=time.time() - 3 * 86400, tails={("local", "w14:p7"): USAGE})
    return store


def test_cli_help_lists_new_options_and_inbox():
    out = cli("sweep", "--help").stdout
    for flag in ("--changes", "--since", "--explain", "--no-store", "--store", "--stale-days", "inbox"):
        assert flag in out
    assert "--json" in cli("sweep", "inbox", "--help").stdout


def test_inbox_table_json_limit_host_and_state_transitions(seeded):
    table = cli("sweep", "inbox", "--store", str(seeded)).stdout
    assert "RISK" in table and "NEXT ACTION" in table and "usage_limit" in table
    data = json.loads(cli("sweep", "inbox", "--store", str(seeded), "--json").stdout)
    assert data["count"] >= 1
    top = data["items"][0]
    assert top["rank"] == 1 and top["reason"] and top["next_action"] and top["waiting_s"] >= 2 * 86400
    assert json.loads(cli("sweep", "inbox", "--store", str(seeded), "--json", "--limit", "0").stdout)["count"] == 0
    assert json.loads(cli("sweep", "inbox", "--store", str(seeded), "--json", "--host", "nowhere").stdout)["count"] == 0
    item = top["item_id"]
    done = cli("sweep", "inbox", "--store", str(seeded), "ack", item, "--snooze", "24h")
    assert done.returncode == 0 and "snoozed" in done.stdout
    assert all(i["item_id"] != item for i in json.loads(cli("sweep", "inbox", "--store", str(seeded), "--json").stdout)["items"])
    assert "reopened" in cli("sweep", "inbox", "--store", str(seeded), "reopen", item).stdout
    assert "acked" in cli("sweep", "inbox", "--store", str(seeded), "ack", item).stdout
    assert "done" in cli("sweep", "inbox", "--store", str(seeded), "done", item).stdout


def test_inbox_errors_are_exit_2_with_a_message(seeded):
    bad = cli("sweep", "inbox", "--store", str(seeded), "ack", "zzzzzz")
    assert bad.returncode == 2 and "no work item" in bad.stderr
    assert cli("sweep", "inbox", "--store", str(seeded), "ack", "abcd", "--snooze", "soon").returncode == 2


def test_an_empty_inbox_says_so(tmp_path):
    done = cli("sweep", "inbox", "--store", str(tmp_path / "new.sqlite"))
    assert done.returncode == 0 and "inbox empty" in done.stdout
