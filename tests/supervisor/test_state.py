"""`supervisor state` and `supervisor handoff-brief`: durable state in one tree, a journal, a secret-free brief."""

import json
import os

import pytest

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.control import Control
from herdr_engineering.supervisor.models import Finding, PromptKind, Verdict
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE, Limits
from herdr_engineering.supervisor.state import (
    Followups,
    build_state,
    redact,
    render_brief,
    render_journal,
)
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

NOW = 1_800_000_000.0
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def seed(state, clock=lambda: NOW):
    Control(state, clock).pause("human is reviewing the deploy")
    Control(state, clock).beat(pid=os.getpid(), cycle=7, interval_s=60)
    audit = AuditLog(state / "audit.jsonl", clock)
    pane = make_pane("w1:p2", machine="bender")
    audit.record_finding(Finding(pane, PromptKind.PERMISSION, "SECRET SCREEN TEXT " + TOKEN, (),
                                 Verdict.ESCALATE, "escalate-force-push", "force push"))
    audit.record_action(Finding(pane, PromptKind.PERMISSION, "x", ("enter",), Verdict.APPROVE, "r", "r"),
                        keys=("enter",), result="sent_verified")
    Followups(state / "followups.json", clock).add("bender/w1:p2", f"ask again about push, token {TOKEN}")
    return pane


def test_followups_persist_and_close(tmp_path):
    f = Followups(tmp_path / "followups.json", lambda: NOW)
    first = f.add("local/w1:p1", "check the PR")
    second = f.add("local/w1:p3", "re-run the tests")
    assert [x.id for x in Followups(tmp_path / "followups.json").open()] == [first.id, second.id]
    assert f.done(first.id) and not f.done(999)
    assert [x.note for x in Followups(tmp_path / "followups.json").open()] == ["re-run the tests"]


def test_a_damaged_followups_file_reads_as_empty(tmp_path):
    (tmp_path / "followups.json").write_text("{not json")
    assert Followups(tmp_path / "followups.json").open() == []


def test_build_state_collects_everything_from_real_files(tmp_path):
    seed(tmp_path)
    st = build_state(tmp_path, DEFAULT_POLICY_FILE, lambda: NOW)
    assert st.paused and "reviewing" in st.pause_reason
    assert st.loop_pid == os.getpid() and st.loop_alive and st.loop_cycle == 7
    assert [(e.pane, e.kind, e.rule_id) for e in st.escalations] == [("bender/w1:p2", "permission", "escalate-force-push")]
    assert st.audit_counts["sent_verified"] == 1
    assert any(r.rule_id == "escalate-force-push" for r in st.rules)
    assert {"audit.jsonl", "pause.json", "heartbeat.json", "followups.json"} <= {f.name for f in st.files if f.exists}
    assert st.limits == Limits()


def test_empty_state_dir_is_fine(tmp_path):
    st = build_state(tmp_path / "none", DEFAULT_POLICY_FILE, lambda: NOW)
    assert not st.paused and st.loop_pid is None and st.escalations == [] and st.followups == []


def test_journal_lists_escalations_followups_and_rules(tmp_path):
    seed(tmp_path)
    text = render_journal(build_state(tmp_path, DEFAULT_POLICY_FILE, lambda: NOW))
    assert "## Open escalations" in text and "bender/w1:p2" in text
    assert "## Pending follow-ups" in text and "ask again about push" in text
    assert "## Rules in force" in text and "escalate-force-push" in text


def test_the_brief_is_self_sufficient_and_has_no_secrets(tmp_path):
    seed(tmp_path)
    brief = render_brief(build_state(tmp_path, DEFAULT_POLICY_FILE, lambda: NOW))
    assert TOKEN not in brief and "SECRET SCREEN TEXT" not in brief
    for needed in ("paused", "human is reviewing the deploy", "bender/w1:p2", "ask again about push",
                   "escalate-force-push", "herdr-eng supervisor status", "herdr-eng supervisor run --once",
                   "never resume", "handoff context"):
        assert needed.lower() in brief.lower(), needed


@pytest.mark.parametrize("secret", [
    TOKEN, "sk-ant-api03-" + "x" * 40, "Bearer eyJhbGciOiJIUzI1NiJ9.abc.def", "password=hunter2hunter2",
    "AKIAIOSFODNN7EXAMPLE", "xoxb-1234567890-abcdefghij", "api_key: 0123456789abcdef0123456789abcdef",
])
def test_redact_removes_secret_shapes(secret):
    out = redact(f"note {secret} end")
    assert secret.split("=")[-1].split(": ")[-1].split(" ")[-1] not in out and "[redacted]" in out


def test_redact_keeps_ordinary_text():
    assert redact("ask about the push to feat/x") == "ask about the push to feat/x"


def run(argv, tmp_path, capsys):
    args = _build_parser().parse_args(["supervisor", *argv])
    code = execute(args, Services(fleet=MemoryFleet(), state=tmp_path, load_context=lambda p: None,
                                  clock=lambda: NOW))
    return code, capsys.readouterr().out


def test_cli_state_writes_the_journal_and_lists_the_tree(tmp_path, capsys):
    seed(tmp_path)
    code, out = run(["state", "--policy", str(DEFAULT_POLICY_FILE)], tmp_path, capsys)
    assert code == 0 and "journal.md" in out and "audit.jsonl" in out
    assert "bender/w1:p2" in (tmp_path / "journal.md").read_text()
    code, js = run(["state", "--json", "--policy", str(DEFAULT_POLICY_FILE)], tmp_path, capsys)
    data = json.loads(js)
    assert data["paused"] is True and data["escalations"][0]["pane"] == "bender/w1:p2"
    assert TOKEN not in js


def test_cli_handoff_brief_prints_the_brief(tmp_path, capsys):
    seed(tmp_path)
    code, out = run(["handoff-brief", "--policy", str(DEFAULT_POLICY_FILE)], tmp_path, capsys)
    assert code == 0 and "bender/w1:p2" in out and TOKEN not in out


def test_cli_followup_add_list_done(tmp_path, capsys):
    code, out = run(["followup", "add", "local/w1:p1", "check the PR"], tmp_path, capsys)
    assert code == 0 and "#1" in out
    _, out = run(["followup", "list"], tmp_path, capsys)
    assert "check the PR" in out
    assert run(["followup", "done", "1"], tmp_path, capsys)[0] == 0
    assert run(["followup", "done", "1"], tmp_path, capsys)[0] == 1
