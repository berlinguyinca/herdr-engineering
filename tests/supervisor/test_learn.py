"""Learning loop over real audit, takeover and proposal files in tmp_path and the in-memory fleet."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from herdr_engineering.supervisor.audit import AuditLog, excerpt_hash
from herdr_engineering.supervisor.cli import Services, execute, register
from herdr_engineering.supervisor.learn import (
    TakeoverLog,
    build_proposals,
    command_prefix,
    command_shape,
    find_takeovers,
    learn_report,
    record_takeovers,
)
from herdr_engineering.supervisor.models import Finding, PromptKind, Verdict
from herdr_engineering.supervisor.policy import (
    _parse_rule,
)
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

REPO = "acme/widgets"


def finding(pane, action: str, kind=PromptKind.PERMISSION, verdict=Verdict.ESCALATE, excerpt: str | None = None):
    return Finding(pane, kind, excerpt or f"Allow {action}?", ("1",), verdict, "default", "no rule matched", action)


def repo_of(_pane) -> str | None:
    return REPO


def test_command_shape_masks_volatile_parts() -> None:
    assert command_shape("git add src/app/a.py") == command_shape("git add docs/b.md") == "git add <path>"
    assert command_shape("pytest -q tests/test_x.py -k 'a and b'") == "pytest -q <path> -k <str>"
    assert command_shape("curl -H 'Authorization: Bearer abcdefgh12345678' https://x") == "curl -h <str> https://x" \
        or "abcdefgh12345678" not in command_shape("curl -H 'Authorization: Bearer abcdefgh12345678' https://x")
    assert command_shape(None) == ""


def test_command_prefix_is_program_and_plain_subcommand() -> None:
    assert command_prefix("git add <path>") == "git add"
    assert command_prefix("pytest -q <path>") == "pytest"
    assert command_prefix("/usr/bin/env x") == ""
    assert command_prefix("<path> x") == ""


def test_takeover_is_an_escalated_prompt_gone_without_a_send(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    pane = make_pane("w1:p1", status="working")
    f = finding(pane, "git add src/a.py")
    audit.record_finding(f)
    found = find_takeovers(audit.read(), {pane.key: pane}, set(), set(), 100.0, repo_of)
    assert len(found) == 1
    t = found[0]
    assert (t.pane, t.kind, t.shape, t.repo, t.next_status) == ("local/w1:p1", "permission", "git add <path>", REPO,
                                                              "working")
    assert t.harness == "claude" and t.excerpt_hash == excerpt_hash(f.excerpt)


def test_a_supervisor_send_is_not_a_takeover(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    pane = make_pane("w1:p1")
    f = finding(pane, "git add a.py")
    audit.record_finding(f)
    audit.record_action(f, keys=["1"], result="sent_verified")
    assert find_takeovers(audit.read(), {pane.key: pane}, set(), set(), 1.0, repo_of) == []


def test_escalation_without_keys_is_still_a_takeover(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    pane = make_pane("w1:p1")
    f = finding(pane, "git add a.py")
    audit.record_finding(f)
    audit.record_action(f, keys=[], result="escalated")
    audit.record_action(f, keys=["1"], result="dry_run")
    assert len(find_takeovers(audit.read(), {pane.key: pane}, set(), set(), 1.0, repo_of)) == 1


def test_still_live_closed_pane_recorded_and_unlearnable_kinds_are_not_takeovers(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    live_pane, gone, seen_pane, inj, lim = (make_pane(f"w1:p{i}") for i in range(1, 6))
    findings = [finding(live_pane, "git add a.py"), finding(gone, "git add b.py"), finding(seen_pane, "git add c.py"),
                finding(inj, "git add d.py", PromptKind.SUSPECT_INJECTION),
                finding(lim, "git add e.py", PromptKind.USAGE_LIMIT)]
    for f in findings:
        audit.record_finding(f)
    live = {(live_pane.key, excerpt_hash(findings[0].excerpt))}
    recorded = {(seen_pane.key, excerpt_hash(findings[2].excerpt))}
    panes = {p.key: p for p in (live_pane, seen_pane, inj, lim)}  # `gone` is not in the fleet any more
    assert find_takeovers(audit.read(), panes, live, recorded, 1.0, repo_of) == []


def test_record_takeovers_appends_once(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "state" / "audit.jsonl")
    fleet = MemoryFleet()
    pane = fleet.add(make_pane("w1:p1", status="working"), "x")
    audit.record_finding(finding(pane, "git add a.py"))
    rows = audit.read()
    first = record_takeovers(fleet, ["local"], tmp_path / "state", rows, set(), 5.0, repo_of)
    second = record_takeovers(fleet, ["local", "ghost"], tmp_path / "state", rows, set(), 6.0, repo_of)
    assert len(first) == 1 and second == []
    assert len(TakeoverLog(tmp_path / "state" / "takeovers.jsonl").read()) == 1


def _takeovers(tmp_path: Path, n: int, action: str = "git add src/a.py", status: str = "working",
               kind: PromptKind = PromptKind.PERMISSION) -> list:
    audit = AuditLog(tmp_path / "audit.jsonl")
    panes = {}
    for i in range(n):
        pane = make_pane(f"w{i}:p1", status=status)
        panes[pane.key] = pane
        audit.record_finding(finding(pane, action, kind, excerpt=f"Allow {action} #{i}?"))
    return find_takeovers(audit.read(), panes, set(), set(), 10.0, repo_of)


def test_repeated_takeovers_become_one_proposal_with_evidence(tmp_path: Path) -> None:
    proposals = build_proposals(_takeovers(tmp_path, 3))
    assert len(proposals) == 1
    p = proposals[0]
    assert p.evidence["takeovers"] == 3 and p.evidence["resumed_working"] == 3 and p.evidence["repo"] == REPO
    assert p.rule["verdict"] == "approve" and p.rule["kind"] == ["permission"] and p.rule["harness"] == ["claude"]
    assert p.rule["cwd_glob"] == ["*/widgets*"] and p.rule["id"] == "learned-" + p.id
    rule = _parse_rule(p.rule, set())
    assert rule.action is not None and rule.action.search("git add src/new.py")
    assert not rule.action.search("git add a.py; rm -rf x") and not rule.action.search("git add $(whoami)")


def test_too_few_or_idle_takeovers_propose_nothing(tmp_path: Path) -> None:
    assert build_proposals(_takeovers(tmp_path, 2)) == []
    assert build_proposals(_takeovers(tmp_path / "idle" if (tmp_path / "idle").mkdir() is None else tmp_path, 4,
                                      status="idle")) == []


def test_applied_ids_are_not_proposed_again(tmp_path: Path) -> None:
    takeovers = _takeovers(tmp_path, 3)
    [p] = build_proposals(takeovers)
    assert build_proposals(takeovers, [p.id]) == []


def test_unknown_repo_is_not_proposed(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    panes = {}
    for i in range(3):
        pane = make_pane(f"w{i}:p1", status="working")
        panes[pane.key] = pane
        audit.record_finding(finding(pane, "git add a.py", excerpt=f"e{i}"))
    found = find_takeovers(audit.read(), panes, set(), set(), 1.0, lambda _p: None)
    assert build_proposals(found) == []


# --- commands --------------------------------------------------------------------------------------------------

def parse(*argv: str):
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(["supervisor", *argv])


def test_learn_command_records_clusters_and_writes_proposals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    audit = AuditLog(state / "audit.jsonl")
    fleet = MemoryFleet()
    for i in range(3):
        pane = fleet.add(make_pane(f"w{i}:p1", status="working", cwd=str(tmp_path)), "")
        audit.record_finding(finding(pane, "git add src/a.py", excerpt=f"Allow git add #{i}?"))
    svc = Services(fleet=fleet, state=state, load_context=lambda p: None, clock=lambda: 50.0)
    assert execute(parse("learn", "--json", "--no-context"), svc) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["new_takeovers"] == 3 and report["takeovers"] == 3
    assert (state / "takeovers.jsonl").is_file() and (state / "proposals.json").is_file()
    # tmp_path is not a git checkout, so the repo is unknown and no rule is proposed
    assert report["proposals"] == []
    assert execute(parse("learn", "--no-context"), svc) == 0
    assert "0 proposed rule(s)" in capsys.readouterr().out


def test_learn_report_reads_the_takeover_file(tmp_path: Path) -> None:
    state = tmp_path / "state"
    TakeoverLog(state / "takeovers.jsonl").append(_takeovers(tmp_path, 3))
    report = learn_report(state)
    assert report["takeovers"] == 3 and len(report["proposals"]) == 1
    assert json.loads((state / "proposals.json").read_text())["proposals"][0]["id"] == report["proposals"][0]["id"]


def test_learn_command_proposes_for_a_real_checkout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import subprocess
    checkout = tmp_path / "widgets"
    checkout.mkdir()
    for args in (["init", "-q", "-b", "main"], ["remote", "add", "origin", "git@github.com:acme/widgets.git"]):
        subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)
    state = tmp_path / "state"
    audit = AuditLog(state / "audit.jsonl")
    fleet = MemoryFleet()
    for i in range(3):
        pane = fleet.add(make_pane(f"w{i}:p1", status="working", cwd=str(checkout)), "")
        audit.record_finding(finding(pane, "git add src/a.py", excerpt=f"Allow git add #{i}?"))
    svc = Services(fleet=fleet, state=state, load_context=lambda p: None, clock=lambda: 50.0)
    assert execute(parse("learn", "--json", "--no-context"), svc) == 0
    report = json.loads(capsys.readouterr().out)
    assert [p["evidence"]["takeovers"] for p in report["proposals"]] == [3]
    assert report["proposals"][0]["evidence"]["repo"] == "acme/widgets"


def _open_escalation(audit: AuditLog, pane) -> None:
    audit.record_finding(finding(pane, "git add src/a.py", excerpt="Allow git add?"))


@pytest.mark.parametrize("command", ["run", "learn"])
def test_unscanned_machine_panes_are_not_takeovers(tmp_path: Path, command: str) -> None:
    state = tmp_path / "state"
    audit = AuditLog(state / "audit.jsonl")
    fleet = MemoryFleet()
    local = fleet.add(make_pane("w1:p1", cwd=str(tmp_path)), "Allow git add?")
    fleet.add(make_pane("w2:p1", machine="bender", cwd=str(tmp_path)), "idle")
    _open_escalation(audit, local)
    svc = Services(fleet=fleet, state=state, load_context=lambda p: None, clock=lambda: 50.0)
    extra = ["--once"] if command == "run" else []
    assert execute(parse(command, "--machine", "bender", "--no-context", *extra), svc) == 0
    assert not (state / "takeovers.jsonl").exists() or TakeoverLog(state / "takeovers.jsonl").read() == []


@pytest.mark.parametrize("command", ["run", "learn"])
def test_screen_read_errors_are_not_takeovers(tmp_path: Path, command: str) -> None:
    state = tmp_path / "state"
    audit = AuditLog(state / "audit.jsonl")
    fleet = MemoryFleet()
    pane = fleet.add(make_pane("w1:p1", cwd=str(tmp_path)), "x")
    del fleet.screens[pane.key]  # reading this pane's screen fails
    _open_escalation(audit, pane)
    svc = Services(fleet=fleet, state=state, load_context=lambda p: None, clock=lambda: 50.0)
    extra = ["--once"] if command == "run" else []
    assert execute(parse(command, "--no-context", *extra), svc) == 0
    assert not (state / "takeovers.jsonl").exists() or TakeoverLog(state / "takeovers.jsonl").read() == []
