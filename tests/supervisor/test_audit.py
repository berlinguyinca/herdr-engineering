import json

from herdr_engineering.supervisor.audit import AuditLog, excerpt_hash
from herdr_engineering.supervisor.models import (
    Finding,
    Harness,
    PaneRef,
    PromptKind,
    Verdict,
)

PANE = PaneRef("bender", "w1:p2", "claude", Harness.CLAUDE, "/r", "t", "idle")
FINDING = Finding(PANE, PromptKind.PERMISSION, "Do you want to proceed?\n1. Yes", ("enter",),
                  Verdict.APPROVE, "approve-x", "because", "ls")


def test_excerpt_hash_is_whitespace_insensitive_and_stable():
    assert excerpt_hash("a  b\n c") == excerpt_hash("a b c")
    assert excerpt_hash("a") != excerpt_hash("b")
    assert len(excerpt_hash("a")) == 16


def test_append_and_read_back(tmp_path):
    log = AuditLog(tmp_path / "state" / "audit.jsonl", clock=lambda: 100.0)
    log.record_finding(FINDING)
    log.record_action(FINDING, keys=("enter",), result="sent", detail="verified")
    rows = log.read()
    assert [r["event"] for r in rows] == ["finding", "action"]
    assert rows[0]["pane"] == "bender/w1:p2" and rows[0]["rule_id"] == "approve-x"
    assert rows[0]["excerpt_hash"] == excerpt_hash(FINDING.excerpt)
    assert rows[1]["keys"] == ["enter"] and rows[1]["result"] == "sent" and rows[1]["ts"] == 100.0
    assert "excerpt" not in rows[0] or len(rows[0]["excerpt"]) <= 400


def test_file_is_append_only_jsonl(tmp_path):
    path = tmp_path / "audit.jsonl"
    AuditLog(path).record_finding(FINDING)
    AuditLog(path).record_finding(FINDING)
    lines = path.read_text().splitlines()
    assert len(lines) == 2 and all(json.loads(line)["event"] == "finding" for line in lines)


def test_read_skips_corrupt_lines_and_limits(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for _ in range(3):
        log.record_finding(FINDING)
    with path.open("a") as fh:
        fh.write("not json\n")
    assert len(log.read()) == 3
    assert len(log.read(limit=2)) == 2
    assert AuditLog(tmp_path / "missing.jsonl").read() == []
