import json
from pathlib import Path

import pytest

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.cli import EXIT_NO_FLEET, EXIT_POLICY, Services, execute
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"


def fx(name):
    return (FIX / name).read_text()


@pytest.fixture
def fleet():
    f = MemoryFleet()
    f.add(make_pane("w1:p1"), fx("synthetic_claude_bash_permission_git_status.txt"),
          fx("synthetic_claude_bash_permission_git_status.txt"), after_keys=fx("claude_idle.txt"))
    f.add(make_pane("w1:p2"), fx("synthetic_claude_bash_permission_force_push.txt"))
    f.add(make_pane("w1:p3"), fx("claude_idle.txt"))
    f.add(make_pane("w1:p4", status="working", seq=9), fx("claude_idle.txt"))
    f.add(make_pane("w1:p5", machine="bender"), fx("codex_usage_limit.txt"))
    return f


def run(argv, fleet, tmp_path, capsys):
    args = _build_parser().parse_args(["supervisor", *argv])
    services = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None)
    code = execute(args, services)
    return code, capsys.readouterr().out


def test_parser_registers_the_group():
    args = _build_parser().parse_args(["supervisor", "scan", "--json", "--machine", "bender"])
    assert args.json and args.machine == ["bender"] and callable(args.func)


def test_scan_json_lists_findings_and_never_sends(fleet, tmp_path, capsys):
    code, out = run(["scan", "--json"], fleet, tmp_path, capsys)
    data = json.loads(out)
    assert code == 0 and fleet.sent == []
    kinds = {f["pane"].split("/")[-1]: (f["kind"], f["verdict"]) for f in data["findings"]}
    assert kinds["w1:p1"] == ("permission", "approve")
    assert kinds["w1:p2"] == ("permission", "escalate")
    assert kinds["w1:p3"] == ("done_idle", "ignore")
    assert "w1:p4" not in kinds and data["summary"]["working_skipped"] == 1
    assert data["summary"]["by_verdict"]["escalate"] == 2


def test_scan_table_hides_ignored_unless_all(fleet, tmp_path, capsys):
    _, table = run(["scan"], fleet, tmp_path, capsys)
    assert "w1:p3" not in table and "w1:p2" in table
    _, everything = run(["scan", "--all"], fleet, tmp_path, capsys)
    assert "w1:p3" in everything


def test_scan_machine_filter(fleet, tmp_path, capsys):
    _, out = run(["scan", "--json", "--machine", "bender"], fleet, tmp_path, capsys)
    assert [f["pane"] for f in json.loads(out)["findings"]] == ["bender/w1:p5"]


def test_all_machines_unreachable_exits_3(tmp_path, capsys):
    f = MemoryFleet()
    f.add(make_pane("w1:p1", machine="bender"), "x")
    f.broken.add("bender")
    code, _ = run(["scan", "--json", "--machine", "bender"], f, tmp_path, capsys)
    assert code == EXIT_NO_FLEET


def test_run_once_is_dry_run_by_default(fleet, tmp_path, capsys):
    code, out = run(["run", "--once", "--json"], fleet, tmp_path, capsys)
    assert code == 0 and fleet.sent == []
    results = {r["pane"]: r["result"] for r in json.loads(out)["actions"]}
    assert results["local/w1:p2"] == "escalated"
    audit = (tmp_path / "state" / "audit.jsonl").read_text()
    assert "escalated" in audit


def test_run_once_apply_sends_only_approved_after_context_gate(fleet, tmp_path, capsys):
    # p1 is `git status` (read-only, approve rule needs no branch)
    code, out = run(["run", "--once", "--apply", "--json"], fleet, tmp_path, capsys)
    assert code == 0
    assert fleet.sent == [("local/w1:p1", ("enter",))]
    results = {r["pane"]: r["result"] for r in json.loads(out)["actions"]}
    assert results["local/w1:p1"] == "sent_verified"


def test_policy_check_and_show(tmp_path, capsys):
    f = MemoryFleet()
    code, out = run(["policy", "check", "--policy", str(DEFAULT_POLICY_FILE)], f, tmp_path, capsys)
    assert code == 0 and "ok" in out
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nrules:\n  - {id: a, verdict: approve, bogus: 1}\n")
    code, _ = run(["policy", "check", "--policy", str(bad)], f, tmp_path, capsys)
    assert code == EXIT_POLICY
    _, shown = run(["policy", "show", "--policy", str(DEFAULT_POLICY_FILE)], f, tmp_path, capsys)
    assert "escalate-force-push" in shown and "default" in shown


def test_context_for_a_pane(fleet, tmp_path, capsys):
    code, out = run(["context", "bender/w1:p5", "--json"], fleet, tmp_path, capsys)
    assert code == 0 and json.loads(out)["pane"] == "bender/w1:p5"
    code, _ = run(["context", "nope"], fleet, tmp_path, capsys)
    assert code == 4


def test_digest(fleet, tmp_path, capsys):
    code, out = run(["digest"], fleet, tmp_path, capsys)
    assert code == 0
    assert "local" in out and "bender" in out and "waiting" in out.lower()
    code, js = run(["digest", "--json"], fleet, tmp_path, capsys)
    data = json.loads(js)
    assert data["machines"]["local"]["panes"] == 3 and data["waiting"]


def test_a_broken_policy_fails_the_ci_report_instead_of_falling_back_to_the_default(fleet, tmp_path, capsys):
    from herdr_engineering.supervisor.cli import _ci_report
    from herdr_engineering.supervisor.policy import PolicyError
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nrules: []\nci:\n  bogus: 1\n")
    args = _build_parser().parse_args(["supervisor", "digest", "--policy", str(bad)])
    services = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None)
    with pytest.raises(PolicyError, match="bogus"):
        _ci_report(args, services, None)


@pytest.mark.parametrize("argv", [["digest"], ["digest", "--json"], ["ci"], ["ci", "--json"]])
def test_digest_and_ci_exit_with_the_policy_error_for_an_unparsable_policy(fleet, tmp_path, capsys, argv):
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nrules: []\nci:\n  bogus: 1\n")
    args = _build_parser().parse_args(["supervisor", *argv, "--policy", str(bad)])
    code = execute(args, Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None))
    captured = capsys.readouterr()
    assert code == EXIT_POLICY and "policy error" in captured.err and "bogus" in captured.err and captured.out == ""
