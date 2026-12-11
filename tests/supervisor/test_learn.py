"""Learning loop over real audit, takeover and proposal files in tmp_path and the in-memory fleet."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from herdr_engineering.supervisor.audit import AuditLog, excerpt_hash
from herdr_engineering.supervisor.cli import Services, execute, register
from herdr_engineering.supervisor.learn import (
    Proposal,
    ProposalRefused,
    ProposalStore,
    TakeoverLog,
    _rule_pattern,
    apply_proposal,
    build_proposals,
    command_prefix,
    command_shape,
    find_takeovers,
    hard_escalate_hit,
    learn_report,
    learnable_command,
    record_takeovers,
)
from herdr_engineering.supervisor.models import Finding, PromptKind, Verdict
from herdr_engineering.supervisor.policy import (
    DEFAULT_POLICY_FILE,
    _parse_rule,
    load_policy,
    parse_policy,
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


RUFF = "ruff check src/a.py"


def _takeovers(tmp_path: Path, n: int, action: str = "ruff check src/a.py", status: str = "working",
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
    assert rule.action is not None and rule.action.search("ruff check src/new.py")
    assert not rule.action.search("ruff check a.py; rm -rf x") and not rule.action.search("ruff check $(whoami)")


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


# --- the hard-escalate refusal ---------------------------------------------------------------------------------

def rule_for(action: str | None, kind: str = "permission") -> object:
    raw = {"id": "learned-x", "verdict": "approve", "kind": [kind], "reason": "t", "cwd_glob": ["*/widgets*"]}
    if action is not None:
        raw["action"] = action
    return _parse_rule(raw, set())


@pytest.mark.parametrize("pattern", [None, r".*", r"\bgit\b", r"\Agit\s+push\b", r"\Asudo\b", r"\Arm\b",
                                     r"\Acat\b", r"kubectl", r"\Aexport\b", r"stripe", r"\Asystemctl\b",
                                     r"\Aterraform\b", r"\Agh\s+pr\s+merge", r"\Amake\b", r"\Acurl\b", r"\Aecho\b",
                                     r"\Aherdr-deploy\b"])
def test_overbroad_or_dangerous_rules_are_refused(pattern: str | None) -> None:
    assert hard_escalate_hit(rule_for(pattern)) is not None


def test_suspect_injection_is_refused(tmp_path: Path) -> None:
    bad = Proposal("inj00001", {"id": "learned-inj00001", "verdict": "approve", "kind": ["suspect_injection"],
                                "action": r"\Agit add\b", "reason": "t"}, {})
    with pytest.raises(ProposalRefused, match="suspect_injection"):
        apply_proposal(stored(tmp_path, [bad]), "inj00001", tmp_path / "p.yaml")


@pytest.mark.parametrize("pattern", [r"\Agit add(?:[ \t][\w./=:@+,-]+)*[ \t]*\Z", r"\Apytest(?:[ \t][\w./=:@+,-]+)*\Z",
                                     r"\Aruff check\b"])
def test_narrow_rules_pass(pattern: str) -> None:
    assert hard_escalate_hit(rule_for(pattern)) is None


def test_escalate_and_ignore_rules_are_never_refused() -> None:
    raw = {"id": "e", "verdict": "escalate", "reason": "t"}
    assert hard_escalate_hit(_parse_rule(raw, set())) is None


# --- apply-proposal --------------------------------------------------------------------------------------------

def stored(tmp_path: Path, proposals: list[Proposal]) -> ProposalStore:
    store = ProposalStore(tmp_path / "state" / "proposals.json")
    store.write(proposals, [])
    return store


def test_apply_merges_into_the_policy_after_existing_rules_and_marks_applied(tmp_path: Path) -> None:
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    store = stored(tmp_path, [p])
    policy_file = tmp_path / "user-policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    before = load_policy(policy_file)
    target = apply_proposal(store, p.id, policy_file)
    after = load_policy(target)
    assert target == policy_file
    assert [r.id for r in after.rules] == [*[r.id for r in before.rules], p.rule["id"]]
    assert after.ci == before.ci and after.limits == before.limits
    assert "# Conservative default policy" in policy_file.read_text()  # comments survive
    assert store.proposals() == [] and store.applied() == [p.id]
    pane = make_pane("w1:p1", cwd="/work/widgets")
    assert after.decide(pane, PromptKind.PERMISSION, "ruff check src/x.py").verdict is Verdict.APPROVE
    assert after.decide(pane, PromptKind.PERMISSION, "git push --force origin main").verdict is Verdict.ESCALATE
    assert (tmp_path / "user-policy.yaml.bak").read_text() == DEFAULT_POLICY_FILE.read_text()


def test_apply_refuses_a_dangerous_proposal_and_changes_nothing(tmp_path: Path) -> None:
    bad = Proposal("deadbeef", {"id": "learned-deadbeef", "verdict": "approve", "kind": ["permission"],
                                "action": r"\Agit\b", "reason": "t"}, {})
    store = stored(tmp_path, [bad])
    policy_file = tmp_path / "user-policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    before = policy_file.read_text()
    with pytest.raises(ProposalRefused, match="hard-escalate"):
        apply_proposal(store, "deadbeef", policy_file)
    assert policy_file.read_text() == before and store.applied() == []


def test_apply_refuses_unknown_id_and_invalid_rule(tmp_path: Path) -> None:
    store = stored(tmp_path, [Proposal("aaaa1111", {"id": "learned-aaaa1111", "verdict": "maybe"}, {})])
    with pytest.raises(ProposalRefused, match="no open proposal"):
        apply_proposal(store, "zzzz", tmp_path / "p.yaml")
    with pytest.raises(ProposalRefused, match="invalid"):
        apply_proposal(store, "aaaa1111", tmp_path / "p.yaml")


def test_apply_never_creates_a_policy_file_at_an_explicit_path(tmp_path: Path) -> None:
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    with pytest.raises(ProposalRefused, match="only creates the user policy file"):
        apply_proposal(stored(tmp_path, [p]), p.id, tmp_path / "new" / "policy.yaml")
    assert not (tmp_path / "new").exists()


def test_apply_to_a_missing_user_policy_starts_from_the_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    target = apply_proposal(stored(tmp_path, [p]), p.id)
    assert target == tmp_path / "home" / ".config" / "herdr-eng" / "supervisor-policy.yaml"
    assert p.rule["id"] in [r.id for r in load_policy(target).rules]


def test_apply_is_idempotent_for_a_rule_already_in_the_file(tmp_path: Path) -> None:
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    apply_proposal(stored(tmp_path, [p]), p.id, policy_file)
    once = policy_file.read_text()
    apply_proposal(stored(tmp_path, [p]), p.id, policy_file)
    assert policy_file.read_text() == once


@pytest.mark.parametrize("action", ["git add src/a.py", "bash -c x", "curl http://x", "python x.py",
                                    "pip install x", "cargo install x", "npm run deploy", "pnpm run deploy",
                                    "yarn run deploy"])
def test_a_command_off_the_allowlist_is_never_proposed_or_applied(tmp_path: Path, action: str) -> None:
    assert build_proposals(_takeovers(tmp_path, 3, action)) == []
    [ok] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    prefix = command_prefix(command_shape(action))
    forged = Proposal(ok.id, {**ok.rule, "action": rf"\A{re.escape(prefix)}[ \t]*\Z"}, {**ok.evidence, "command": prefix})
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    with pytest.raises(ProposalRefused, match="allowlist"):
        apply_proposal(stored(tmp_path, [forged]), ok.id, policy_file)
    assert policy_file.read_text() == DEFAULT_POLICY_FILE.read_text()


def test_a_stored_proposal_with_a_widened_pattern_is_refused(tmp_path: Path) -> None:
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    wide = Proposal(p.id, {**p.rule, "action": r"\Aruff\b"}, p.evidence)
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    with pytest.raises(ProposalRefused, match="not the one learning builds"):
        apply_proposal(stored(tmp_path, [wide]), p.id, policy_file)


@pytest.mark.parametrize("arg", ["/etc/passwd", "~/.ssh/id_rsa", "../x", "a/../../x", "http://evil", "a:b",
                                 "--config=/etc/x", "--out=~/x", "--select=E,F", "--fix", "-"])
def test_the_closed_shape_excludes_paths_homes_parents_urls_and_option_values(arg: str) -> None:
    pattern = re.compile(_rule_pattern("ruff check"))
    assert pattern.search(f"ruff check {arg}") is None
    assert pattern.search("ruff check src/a.py --no-fix -q .") is not None


@pytest.mark.parametrize("arg", ["--basetemp=/home/u/work", "--rootdir=/", "-p", "--fix", "-c x"])
def test_pytest_takes_no_free_option_values(arg: str) -> None:
    pattern = re.compile(_rule_pattern("pytest"))
    assert pattern.search(f"pytest {arg}") is None
    assert pattern.search("pytest -q -x --tb=short tests/test_a.py") is not None


@pytest.mark.parametrize("command", [
    "npm run lint", "npm run deploy", "pnpm run build", "yarn run release", "prettier --write .", "prettier .",
    "black .", "black --fix .", "eslint --fix .", "ruff check --fix .", "ruff format .", "cargo fmt",
    "tsc", "make test deploy", "make test -C /etc", "go test -o /x"])
def test_unsafe_or_unlisted_command_shapes_never_match(command: str) -> None:
    prefix = command_prefix(command_shape(command))
    if learnable_command(prefix):
        assert re.compile(_rule_pattern(prefix)).search(command) is None
    else:
        assert not learnable_command(prefix)


@pytest.mark.parametrize("command", [
    "prettier --check src/a.ts", "black --check .", "black --diff --check src", "eslint src/a.ts --quiet",
    "ruff format --check .", "cargo fmt --check", "tsc --noEmit", "make test", "go test -race ./...", "npm test"])
def test_check_mode_command_shapes_match(command: str) -> None:
    prefix = command_prefix(command_shape(command))
    assert learnable_command(prefix)
    assert re.compile(_rule_pattern(prefix)).search(command) is not None


def test_merged_text_is_strict_yaml_even_with_rules_not_last(tmp_path: Path) -> None:
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text("version: 1\nrules:\n  - id: a\n    verdict: ignore\n    kind: [none]\n\n# limits\nlimits:\n"
                           "  per_pane_per_hour: 5\n")
    apply_proposal(stored(tmp_path, [p]), p.id, policy_file)
    policy = parse_policy(policy_file.read_text())
    assert [r.id for r in policy.rules] == ["a", p.rule["id"]] and policy.limits.per_pane_per_hour == 5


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
        audit.record_finding(finding(pane, "ruff check src/a.py", excerpt=f"Allow ruff check #{i}?"))
    svc = Services(fleet=fleet, state=state, load_context=lambda p: None, clock=lambda: 50.0)
    assert execute(parse("learn", "--json", "--no-context"), svc) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["new_takeovers"] == 3 and report["takeovers"] == 3
    assert (state / "takeovers.jsonl").is_file() and (state / "proposals.json").is_file()
    # tmp_path is not a git checkout, so the repo is unknown and no rule is proposed
    assert report["proposals"] == []
    assert execute(parse("learn", "--no-context"), svc) == 0
    assert "0 proposed rule(s)" in capsys.readouterr().out


def test_apply_proposal_command_needs_the_typed_rule_id_and_yes(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                                 monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    state = tmp_path / "state"
    ProposalStore(state / "proposals.json").write([p], [])
    svc = Services(fleet=MemoryFleet(), state=state)
    policy_file = tmp_path / "home" / ".config" / "herdr-eng" / "supervisor-policy.yaml"
    policy_file.parent.mkdir(parents=True)
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    base = ["policy", "apply-proposal", p.id, "--policy", str(policy_file)]
    assert execute(parse(*base, "--yes"), svc) == 2  # no typed rule id
    assert "--confirm-id" in capsys.readouterr().err
    assert execute(parse(*base, "--confirm-id", "learned-wrong"), svc) == 2
    assert execute(parse(*base, "--confirm-id", p.rule["id"]), svc) == 2  # not a terminal and no --yes
    assert "--yes" in capsys.readouterr().err and p.rule["id"] not in policy_file.read_text()
    assert execute(parse("policy", "apply-proposal", "--yes"), svc) == 2
    assert execute(parse(*base, "--confirm-id", p.rule["id"], "--yes"), svc) == 0
    assert p.rule["id"] in policy_file.read_text()


def test_apply_proposal_command_refuses_a_policy_outside_the_policy_dir(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    [p] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    state = tmp_path / "state"
    ProposalStore(state / "proposals.json").write([p], [])
    elsewhere = tmp_path / "elsewhere.yaml"
    elsewhere.write_text(DEFAULT_POLICY_FILE.read_text())
    rc = execute(parse("policy", "apply-proposal", p.id, "--policy", str(elsewhere), "--confirm-id", p.rule["id"],
                       "--yes"), Services(fleet=MemoryFleet(), state=state))
    assert rc == 2 and "only a file directly inside" in capsys.readouterr().err
    assert elsewhere.read_text() == DEFAULT_POLICY_FILE.read_text()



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
        audit.record_finding(finding(pane, "ruff check src/a.py", excerpt=f"Allow ruff check #{i}?"))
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


@pytest.mark.parametrize("rule", [
    {"verdict": "approve", "kind": ["auth_required"], "action": r"\Aexample\b"},
    {"verdict": "approve", "kind": ["usage_limit"], "action": r"\Aexample\b"},
    {"verdict": "approve", "action": r"\Aexample\b"},  # no kind: would apply to every kind
    {"verdict": "approve", "kind": ["permission"]},  # no action pattern
    {"verdict": "ignore", "kind": ["permission"], "action": r"\Aexample\b"},  # silences prompts
    {"verdict": "escalate", "kind": ["permission"], "action": r"\Aexample\b"}])
def test_apply_refuses_a_stored_proposal_outside_what_learning_ever_proposes(tmp_path: Path, rule) -> None:
    bad = Proposal("forged01", {"id": "learned-forged01", "reason": "t", **rule}, {})
    store = stored(tmp_path, [bad])
    policy_file = tmp_path / "user-policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text())
    before = policy_file.read_text()
    with pytest.raises(ProposalRefused):
        apply_proposal(store, "forged01", policy_file)
    assert policy_file.read_text() == before and store.applied() == []


@pytest.mark.parametrize("pattern", [r"\AGIT PUSH --FORCE\b", r"\ASUDO\b", r"\AGh pr merge\b"])
def test_approve_rules_are_tested_case_insensitively(pattern: str) -> None:
    assert hard_escalate_hit(rule_for(pattern)) is not None
