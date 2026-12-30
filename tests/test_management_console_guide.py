"""Keep voice command availability and failure recovery explicit."""

from pathlib import Path

import pytest

GUIDE = Path(__file__).resolve().parents[1] / "docs/operations/management-console.md"


@pytest.mark.parametrize(
    "flow",
    [
        "Inbox batch",
        "Fleet status",
        "Watcher report",
        "Emergency STOP",
        "Approve as class",
        "Move milestone",
    ],
)
def test_voice_table_describes_unavailable_actions_and_real_alternatives(flow):
    rows = [line for line in GUIDE.read_text().splitlines() if line.startswith(f"| {flow} |")]
    assert len(rows) == 1
    _, _, availability, alternative, _ = rows[0].split("|")
    assert "Unavailable" in availability
    assert alternative.strip()


def test_talk_loop_is_not_a_fleet_stop():
    guide = GUIDE.read_text()
    assert "Talk.swift" in guide and "71c1ade" in guide
    assert "does not halt the fleet" in guide
    assert "decision_id" in guide and "session_id" in guide


@pytest.mark.parametrize(
    "case", ["Cap exhausted", "Judge double failure", "Stop left engaged", "Digest anomaly"]
)
def test_failure_playbook_contains_a_signal_and_a_recovery_step(case):
    line = next(row for row in GUIDE.read_text().splitlines() if row.startswith(f"| {case} |"))
    assert len(line.split("|")) == 5
    assert all(cell.strip() for cell in line.split("|")[1:-1])


def test_voice_guide_distinguishes_local_status_from_confirmed_terminal_input():
    text = GUIDE.read_text()
    for phrase in (
        "Workbench agent status",
        "Workbench review decision",
        "confirm answer",
        "confirm message",
        "15 seconds",
        "two-second",
        "Add a word to each confirmation",
    ):
        assert phrase in text
    assert "VoiceDirectory.swift" in text and "VoiceSettings.swift" in text


def test_unaccepted_dispatch_guidance_links_to_receipt_contract():
    guide = GUIDE.read_text()
    assert "dispatch_unaccepted" in guide
    assert "(router-evidence.md)" in guide
    assert "never retries" in guide
