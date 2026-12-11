from pathlib import Path

from herdr_engineering.supervisor.models import ContextRecord, PromptKind, Verdict
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE, load_policy
from herdr_engineering.supervisor.scan import StallTracker, evaluate, scan_panes
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"


def fx(name: str) -> str:
    return (FIX / name).read_text()


def test_working_panes_are_not_read_until_stalled(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1", status="working", seq=5), fx("claude_idle.txt"))
    fleet.add(make_pane("p2", status="idle"), fx("claude_idle.txt"))
    now = [0.0]
    tracker = StallTracker(tmp_path / "stall.json", clock=lambda: now[0])
    result = scan_panes(fleet, fleet, ["local"], tracker, stall_minutes=10)
    assert [p.pane.pane_id for p in result.panes] == ["p2"]
    assert fleet.reads == ["local/p2"]
    now[0] = 11 * 60
    result = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "stall.json", clock=lambda: now[0]), 10)
    assert sorted(p.pane.pane_id for p in result.panes) == ["p1", "p2"]
    assert next(p for p in result.panes if p.pane.pane_id == "p1").stalled_minutes >= 10


def test_progress_resets_the_stall_clock(tmp_path):
    now = [0.0]
    tracker = StallTracker(tmp_path / "s.json", clock=lambda: now[0])
    pane = make_pane("p1", status="working", seq=1)
    assert tracker.minutes_unchanged(pane) == 0
    now[0] = 600
    assert tracker.minutes_unchanged(pane) == 10
    assert tracker.minutes_unchanged(make_pane("p1", status="working", seq=2)) == 0


def test_unreachable_machine_is_reported_not_fatal(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), fx("claude_idle.txt"))
    fleet.add(make_pane("p9", machine="bender"), fx("claude_idle.txt"))
    fleet.broken.add("bender")
    result = scan_panes(fleet, fleet, ["local", "bender"], StallTracker(tmp_path / "s.json"), 10)
    assert len(result.panes) == 1 and "bender" in result.errors


def test_evaluate_applies_policy_and_context(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), fx("synthetic_claude_bash_permission_pytest.txt"))
    fleet.add(make_pane("p2"), fx("synthetic_claude_bash_permission_force_push.txt"))
    fleet.add(make_pane("p3"), fx("claude_idle.txt"))
    fleet.add(make_pane("p4"), fx("codex_usage_limit.txt"))
    scanned = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "s.json"), 10)
    seen: list[str] = []

    def context_for(pane):
        seen.append(pane.pane_id)
        return None

    findings = evaluate(scanned.panes, load_policy(DEFAULT_POLICY_FILE), context_for)
    by_pane = {f.pane.pane_id: f for f in findings}
    assert by_pane["p1"].verdict is Verdict.APPROVE  # tests need no branch
    assert by_pane["p2"].rule_id == "escalate-force-push"
    assert by_pane["p3"].kind is PromptKind.DONE_IDLE and by_pane["p3"].verdict is Verdict.IGNORE
    assert by_pane["p4"].kind is PromptKind.USAGE_LIMIT
    assert "p3" not in seen  # idle panes never trigger a transcript read


def test_a_command_box_with_a_description_line_is_escalated_not_approved(tmp_path):
    # The description line cannot be told from a second shell command in the rendered box, so such a prompt goes to a human.
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), fx("synthetic_claude_bash_permission_with_description.txt"))
    scanned = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "s.json"), 10)
    (finding,) = evaluate(scanned.panes, load_policy(DEFAULT_POLICY_FILE), lambda pane: None)
    assert (finding.verdict, finding.rule_id) == (Verdict.ESCALATE, "default")


# ---- branch freshness in evaluate -------------------------------------------------------------------------------

COMMIT = fx("synthetic_claude_bash_permission_pytest.txt").replace(
    "python -m pytest tests/test_widget.py -q", "git commit -m 'fix parser'")
PUSH = fx("synthetic_claude_bash_permission_pytest.txt").replace("python -m pytest tests/test_widget.py -q", "git push")
PUSH_REF = fx("synthetic_claude_bash_permission_pytest.txt").replace(
    "python -m pytest tests/test_widget.py -q", "git push origin feat/x")


def _one(tmp_path, screen, record, now=1000.0, branch_for=None):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), screen)
    scanned = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "s.json"), 10)
    (finding,) = evaluate(scanned.panes, load_policy(DEFAULT_POLICY_FILE), lambda pane: record,
                          branch_for=branch_for, clock=lambda: now)
    return finding


def _record(branch, read_at):
    return ContextRecord("o", "r", branch, (), None, None, branch_read_at=read_at)


def test_a_branch_read_seconds_ago_still_approves_a_commit(tmp_path):
    finding = _one(tmp_path, COMMIT, _record("feat/x", 990.0))
    assert (finding.verdict, finding.gated_branch) == (Verdict.APPROVE, "feat/x")


def test_a_cached_branch_older_than_30_seconds_escalates_a_commit_and_a_push_with_a_ref(tmp_path):
    for screen in (COMMIT, PUSH_REF):
        assert _one(tmp_path, screen, _record("feat/x", 100.0)).verdict is Verdict.ESCALATE


def test_a_record_with_no_branch_timestamp_or_no_branch_escalates(tmp_path):
    assert _one(tmp_path, COMMIT, _record("feat/x", None)).verdict is Verdict.ESCALATE
    assert _one(tmp_path, COMMIT, _record(None, 999.0)).verdict is Verdict.ESCALATE
    assert _one(tmp_path, COMMIT, None).verdict is Verdict.ESCALATE


def test_a_bare_push_escalates_even_on_a_fresh_feature_branch(tmp_path):
    assert _one(tmp_path, PUSH, _record("feat/x", 999.0)).verdict is Verdict.ESCALATE


def test_the_live_branch_overrides_a_stale_cached_one(tmp_path):
    # the cache says feat/x from 15 minutes ago; the checkout is on main now
    assert _one(tmp_path, COMMIT, _record("feat/x", 100.0), branch_for=lambda p: "main").verdict is Verdict.ESCALATE
    assert _one(tmp_path, PUSH_REF, _record("feat/x", 100.0), branch_for=lambda p: "main").verdict is Verdict.ESCALATE
    live = _one(tmp_path, COMMIT, _record("main", 100.0), branch_for=lambda p: "feat/y")
    assert (live.verdict, live.gated_branch) == (Verdict.APPROVE, "feat/y")


def test_an_unreadable_live_branch_escalates(tmp_path):
    assert _one(tmp_path, COMMIT, _record("feat/x", 999.0), branch_for=lambda p: None).verdict is Verdict.ESCALATE
