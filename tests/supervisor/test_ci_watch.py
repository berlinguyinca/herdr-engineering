"""PR and CI watch: pure classification over the captured gh JSON (tests/supervisor/fixtures/ci), the policy section, the
target collection from real git repos, and the watch over a small real reader. A read-only live test skips without gh."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from herdr_engineering.supervisor.ci_watch import (
    Check,
    CheckState,
    CiClass,
    CiReader,
    CiSystem,
    LiveCiReader,
    LogEvidence,
    RedCause,
    Target,
    classify_cause,
    classify_pr,
    collect_targets,
    parse_pr,
    pipeline_mode_on,
    pipeline_ref,
    watch_ci,
)
from herdr_engineering.supervisor.models import CiAction
from herdr_engineering.supervisor.policy import (
    CiMode,
    CiPolicy,
    PolicyError,
    load_policy,
    parse_policy,
)
from tests.supervisor.memory_fleet import make_pane

FIXTURE = Path(__file__).parent / "fixtures" / "ci" / "gh_pr_list_raw.json"
NOW = 1_796_935_200.0  # 2026-12-10T20:40:00Z, after every started_at in the fixture
REPO = "berlinguyinca/herdr-engineering"
PROPOSE_ALL = CiPolicy(60.0, {a: CiMode.PROPOSE for a in (CiAction.RETRIGGER_EMPTY_COMMIT, CiAction.FIX_AND_PUSH,
                                                         CiAction.SHIP_VIA_HERDR_ENG, CiAction.MERGE_WHEN_GREEN)})


def rows() -> dict[int, dict[str, Any]]:
    return {r["number"]: r for r in json.loads(FIXTURE.read_text())}


def green_row() -> dict[str, Any]:
    row = copy.deepcopy(rows()[1087])
    row["state"], row["mergedAt"], row["mergeStateStatus"], row["mergeable"] = "OPEN", None, "CLEAN", "MERGEABLE"
    return row


def finding(row: dict[str, Any], policy: CiPolicy | None = None, *, mode_on: bool = False,
            evidence: dict[str, LogEvidence] | None = None):
    return classify_pr(parse_pr(row, REPO, pipeline_mode_on=mode_on), NOW, policy, evidence)


def test_parse_counts_woodpecker_reviews_and_ignores_other_checks() -> None:
    facts = parse_pr(rows()[1090], REPO)
    assert {c.name for c in facts.woodpecker} >= {"ci/woodpecker/pr/unit-gates", "ci/woodpecker/pr/ui-gates"}
    assert {c.name for c in facts.reviews} == {"Opus agent review", "Opus local review"}
    assert facts.other_checks == 1  # GitGuardian, a check run, not CI here
    assert facts.actions_ignored == 0


def test_github_actions_runs_are_ignored_never_a_gate() -> None:
    row = green_row()
    row["statusCheckRollup"] = [c for c in row["statusCheckRollup"] if c.get("context", "").startswith("ci/")]
    row["statusCheckRollup"].append({"__typename": "CheckRun", "name": "build", "workflowName": "CI", "status":
                                     "COMPLETED", "conclusion": "FAILURE"})
    facts = parse_pr(row, REPO)
    assert facts.actions_ignored == 1
    assert finding(row).klass is CiClass.GREEN


def test_merged_and_closed_prs_yield_no_finding() -> None:
    assert finding(rows()[1087]) is None
    assert finding(rows()[1084]) is None


def test_red_pr_with_failing_gates_is_red_and_escalates_without_evidence() -> None:
    f = finding(rows()[1085], PROPOSE_ALL)
    assert f is not None and f.klass is CiClass.RED
    assert f.ci_system is CiSystem.WOODPECKER
    assert "structural-gates" in f.failing
    assert f.recommended is CiAction.FIX_AND_PUSH  # a structural gate step is a lint-class failure
    assert f.cause is RedCause.LINT


def test_default_policy_escalates_every_pushing_action() -> None:
    f = finding(rows()[1085])
    assert f is not None
    assert f.recommended is CiAction.FIX_AND_PUSH
    assert f.effective is CiAction.ESCALATE


def test_unit_gates_hang_with_truncated_log_proposes_empty_commit_retrigger() -> None:
    hung = LogEvidence("unit-gates", ("collecting ...", "tests/test_a.py ....", "[log truncated]"), truncated=True)
    f = finding(rows()[1082], PROPOSE_ALL, evidence={"ci/woodpecker/pr/unit-gates-shard-1": hung})
    assert f is not None and f.cause is RedCause.FLAKY_HANG
    assert f.recommended is CiAction.RETRIGGER_EMPTY_COMMIT
    assert f.effective is CiAction.RETRIGGER_EMPTY_COMMIT


def test_unit_gates_real_test_failure_is_not_a_hang() -> None:
    real = LogEvidence("unit-gates", ("FAILED tests/test_a.py::test_x - AssertionError", "1 failed, 40 passed in 12.3s"))
    assert classify_cause("unit-gates", real) is RedCause.TEST
    f = finding(rows()[1082], PROPOSE_ALL, evidence={"ci/woodpecker/pr/unit-gates-shard-1": real})
    assert f is not None and f.recommended is CiAction.FIX_AND_PUSH


def test_infra_failures_escalate() -> None:
    infra = LogEvidence("ui-gates", ("docker: Error response: no space left on device",))
    assert classify_cause("ui-gates", infra) is RedCause.INFRA
    f = finding(rows()[1082], PROPOSE_ALL, evidence={"ci/woodpecker/pr/unit-gates-shard-1": infra})
    assert f is not None and f.recommended is CiAction.ESCALATE


def test_lint_log_classified_lint() -> None:
    assert classify_cause("build", LogEvidence("build", ("would reformat src/a.py",))) is RedCause.LINT


def test_mode_on_fix_goes_through_ship_and_green_is_left_to_github() -> None:
    red = finding(rows()[1085], PROPOSE_ALL, mode_on=True)
    assert red is not None and red.recommended is CiAction.SHIP_VIA_HERDR_ENG
    row = green_row()
    row["autoMergeRequest"] = {"mergeMethod": "SQUASH"}
    green = finding(row, PROPOSE_ALL, mode_on=True)
    assert green is not None and green.klass is CiClass.GREEN
    assert green.recommended is CiAction.NONE and "GitHub merges" in green.reason


def test_mode_on_green_without_auto_merge_is_sent_back_to_ship() -> None:
    f = finding(green_row(), PROPOSE_ALL, mode_on=True)
    assert f is not None and f.klass is CiClass.GREEN and "not armed" in f.reason
    assert f.recommended is CiAction.SHIP_VIA_HERDR_ENG and f.effective is CiAction.SHIP_VIA_HERDR_ENG
    f = finding(green_row(), mode_on=True)
    assert f is not None and f.effective is CiAction.ESCALATE  # the default policy proposes no push


def test_green_elsewhere_proposes_auto_merge_only_when_policy_allows() -> None:
    f = finding(green_row())
    assert f is not None and f.recommended is CiAction.MERGE_WHEN_GREEN and f.effective is CiAction.ESCALATE
    f = finding(green_row(), PROPOSE_ALL)
    assert f is not None and f.effective is CiAction.MERGE_WHEN_GREEN


def test_green_with_auto_merge_armed_has_nothing_to_do() -> None:
    row = green_row()
    row["autoMergeRequest"] = {"mergeMethod": "SQUASH"}
    f = finding(row, PROPOSE_ALL)
    assert f is not None and f.recommended is CiAction.NONE


def test_hold_label_draft_conflict_and_changes_requested_always_escalate() -> None:
    for mutate in (lambda r: r.update(labels=[{"name": "hold"}]), lambda r: r.update(isDraft=True),
                   lambda r: r.update(mergeable="CONFLICTING"), lambda r: r.update(reviewDecision="CHANGES_REQUESTED")):
        row = green_row()
        mutate(row)
        f = finding(row, PROPOSE_ALL)
        assert f is not None and f.klass is CiClass.BLOCKED_ON_HUMAN
        assert f.effective is CiAction.ESCALATE


def test_green_ci_but_github_blocked_needs_a_human_not_admin() -> None:
    row = green_row()
    row["mergeStateStatus"] = "BLOCKED"
    f = finding(row, PROPOSE_ALL)
    assert f is not None and f.klass is CiClass.BLOCKED_ON_HUMAN and f.effective is CiAction.ESCALATE
    assert "--admin" in f.reason


def test_failed_review_gate_with_green_ci_is_blocked_on_human() -> None:
    row = green_row()
    row["statusCheckRollup"].append({"__typename": "StatusContext", "context": "Opus agent review",
                                     "startedAt": "2026-12-10T19:47:08Z", "state": "FAILURE", "targetUrl": ""})
    f = finding(row, PROPOSE_ALL)
    assert f is not None and f.klass is CiClass.BLOCKED_ON_HUMAN


def test_no_woodpecker_checks_is_no_required_checks_and_never_assumes_actions() -> None:
    row = green_row()
    row["statusCheckRollup"] = []
    f = finding(row, PROPOSE_ALL)
    assert f is not None and f.klass is CiClass.NO_REQUIRED_CHECKS and f.ci_system is CiSystem.NONE
    assert f.effective is CiAction.ESCALATE
    assert "GitHub Actions" in f.reason and "assum" in f.reason


def test_pending_then_pending_too_long() -> None:
    row = rows()[1088]
    young = classify_pr(parse_pr(row, REPO), 1_796_926_748.0)  # 10 min after the first start
    assert young is not None and young.klass is CiClass.PENDING and young.recommended is CiAction.NONE
    old = finding(row, PROPOSE_ALL)
    assert old is not None and old.klass is CiClass.PENDING_TOO_LONG
    assert old.recommended is CiAction.RETRIGGER_EMPTY_COMMIT and old.cause is RedCause.FLAKY_HANG


def test_pending_threshold_comes_from_policy() -> None:
    row = rows()[1088]
    f = classify_pr(parse_pr(row, REPO), NOW, CiPolicy(100000.0))
    assert f is not None and f.klass is CiClass.PENDING


def test_pipeline_ref_parses_target_url() -> None:
    check = Check("ci/woodpecker/pr/unit-gates", CheckState.FAILURE, None, "https://ci.metabolomics.us/repos/120/pipeline/2630/4")
    assert pipeline_ref(check) == (120, 2630, 4)
    assert pipeline_ref(Check("x", CheckState.OTHER)) is None


def test_every_fixture_pr_classifies_without_error() -> None:
    results = [finding(r, PROPOSE_ALL) for r in rows().values()]
    assert sum(r is None for r in results) == 2  # merged + closed
    assert all(r.klass is not CiClass.GREEN for r in results if r)  # every open PR in the capture is red or pending


def test_finding_serialises_without_secrets() -> None:
    f = finding(rows()[1085], PROPOSE_ALL)
    assert f is not None
    text = json.dumps(f.to_dict())
    assert "Bearer" not in text and json.loads(text)["class"] == "red"


# --- policy ----------------------------------------------------------------------------------------------------

def test_policy_default_ci_section_escalates_everything() -> None:
    from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE
    policy = load_policy(DEFAULT_POLICY_FILE)
    assert policy.ci.pending_too_long_minutes == 60
    for action in (CiAction.RETRIGGER_EMPTY_COMMIT, CiAction.FIX_AND_PUSH, CiAction.SHIP_VIA_HERDR_ENG,
                   CiAction.MERGE_WHEN_GREEN):
        assert policy.ci.effective(action) is CiAction.ESCALATE
    assert CiPolicy().effective(CiAction.FIX_AND_PUSH) is CiAction.ESCALATE


@pytest.mark.parametrize("body", ["ci:\n  bogus: 1\n", "ci:\n  actions:\n    nuke: propose\n",
                                  "ci:\n  actions:\n    fix_and_push: yes-please\n",
                                  "ci:\n  actions:\n    escalate: propose\n", "ci:\n  pending_too_long_minutes: 0\n",
                                  "ci: [1]\n"])
def test_policy_ci_section_is_strict(body: str) -> None:
    with pytest.raises(PolicyError):
        parse_policy("version: 1\nrules: []\n" + body)


def test_policy_ci_propose_parses() -> None:
    policy = parse_policy("version: 1\nrules: []\nci:\n  pending_too_long_minutes: 30\n  actions:\n"
                          "    fix_and_push: propose\n")
    assert policy.ci.pending_too_long_minutes == 30
    assert policy.ci.effective(CiAction.FIX_AND_PUSH) is CiAction.FIX_AND_PUSH
    assert policy.ci.effective(CiAction.MERGE_WHEN_GREEN) is CiAction.ESCALATE


# --- targets from real git repos -----------------------------------------------------------------------------------

def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@e", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


def make_repo(path: Path, branch: str, remote: str = "git@github.com:berlinguyinca/herdr-engineering.git") -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "commit", "-q", "--allow-empty", "-m", "init")
    git(path, "remote", "add", "origin", remote)
    if branch != "main":
        git(path, "checkout", "-q", "-b", branch)
    return path


def test_collect_targets_reads_branch_and_slug_and_skips_main(tmp_path: Path) -> None:
    feature = make_repo(tmp_path / "a", "feat/x")
    on_main = make_repo(tmp_path / "b", "main")
    targets = collect_targets([make_pane("w1:p1", cwd=str(feature)), make_pane("w1:p2", cwd=str(on_main)),
                               make_pane("w1:p3", cwd=str(tmp_path / "missing"))])
    assert [(t.repo, t.branch) for t in targets] == [(REPO, "feat/x")]
    assert targets[0].panes == ("local/w1:p1",)


def test_collect_targets_merges_panes_and_adds_pr_links(tmp_path: Path) -> None:
    feature = make_repo(tmp_path / "a", "feat/x")
    panes = [make_pane("w1:p1", cwd=str(feature)), make_pane("w1:p2", cwd=str(feature)),
             make_pane("w1:p3", cwd=str(tmp_path))]
    links = {"local/w1:p3": [f"https://github.com/{REPO}/pull/77", "https://example.com/not-a-pr"]}
    targets = collect_targets(panes, links)
    by = {(t.branch, t.number): t for t in targets}
    assert by[("feat/x", None)].panes == ("local/w1:p1", "local/w1:p2")
    assert by[(None, 77)].repo == REPO


def test_collect_targets_repo_filter(tmp_path: Path) -> None:
    feature = make_repo(tmp_path / "a", "feat/x")
    assert collect_targets([make_pane(cwd=str(feature))], repos=["other/repo"]) == []


def test_pipeline_mode_on_reads_yaml(tmp_path: Path) -> None:
    assert pipeline_mode_on(None) is False
    assert pipeline_mode_on(tmp_path) is False
    (tmp_path / ".herdr").mkdir()
    (tmp_path / ".herdr" / "pipeline.yaml").write_text("mode: on\n")
    assert pipeline_mode_on(tmp_path) is True
    (tmp_path / ".herdr" / "pipeline.yaml").write_text("mode: off\n")
    assert pipeline_mode_on(tmp_path) is False


# --- the watch, over a small real reader that serves the captured rows ----------------------------------------------

class FixtureReader:
    """Serves the captured gh rows by PR number; implements the CiReader protocol for real, no patching."""

    def __init__(self, by_number: dict[int, dict[str, Any]], mode_on: bool = False) -> None:
        self.by_number = by_number
        self.mode_on = mode_on
        self.evidence_calls: list[str] = []

    def read_pr(self, target: Target) -> dict[str, Any] | None:
        return self.by_number.get(target.number or -1)

    def pipeline_mode_on(self, target: Target) -> bool:
        return self.mode_on

    def failure_evidence(self, repo: str, check: Check) -> LogEvidence | None:
        self.evidence_calls.append(check.name)
        return LogEvidence("unit-gates", ("collecting", "[log truncated]"), truncated=True)


def test_watch_ci_reports_findings_unread_and_dedupes() -> None:
    reader: CiReader = FixtureReader(rows())
    targets = [Target(REPO, None, 1082, None, ("local/w1:p1",)), Target(REPO, None, 1082, None, ("local/w1:p2",)),
               Target(REPO, None, 1087, None, ()), Target(REPO, None, 4242, None, ())]
    report = watch_ci(targets, reader, PROPOSE_ALL, NOW)
    assert [f.number for f in report.findings] == [1082]
    assert report.skipped_closed == 1 and report.unread == [f"{REPO}#4242"]
    assert report.findings[0].recommended is CiAction.RETRIGGER_EMPTY_COMMIT
    assert report.to_dict()["by_class"] == {"red": 1}


# --- live, read-only ----------------------------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("gh") is None, reason="gh not installed")
def test_live_reader_reads_a_real_pr_read_only() -> None:
    probe = subprocess.run(["gh", "pr", "list", "--repo", REPO, "--state", "all", "--limit", "1", "--json", "number"],
                           capture_output=True, text=True, timeout=30, check=False)
    if probe.returncode != 0:
        pytest.skip("gh is not logged in or the network is unreachable")
    number = json.loads(probe.stdout)[0]["number"]
    row = LiveCiReader().read_pr(Target(REPO, None, number, None, ()))
    assert row is not None and row["number"] == number
    facts = parse_pr(row, REPO)
    assert facts.repo == REPO


# --- the command and the digest --------------------------------------------------------------------------------------

def test_ci_command_and_digest_section_over_a_real_repo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from herdr_engineering.supervisor.cli import Services, execute, register
    from tests.supervisor.memory_fleet import MemoryFleet

    feature = make_repo(tmp_path / "wt", "feat/x")
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", cwd=str(feature)), "idle")

    class OneBranchReader(FixtureReader):
        def read_pr(self, target: Target) -> dict[str, Any] | None:
            return rows()[1082] if target.branch == "feat/x" else None

    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda pane: None,
                   clock=lambda: NOW, ci_reader=OneBranchReader({}))
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["supervisor", "ci", "--json", "--no-context"])
    assert execute(args, svc) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["prs"] == 1 and report["findings"][0]["pr"] == 1082
    assert report["findings"][0]["effective"] == "escalate"  # the default policy proposes nothing that pushes
    assert report["findings"][0]["panes"] == ["local/w1:p1"]

    args = parser.parse_args(["supervisor", "ci", "--no-context", "--repo", "someone/else"])
    assert execute(args, svc) == 0
    assert "0 open pull request(s)" in capsys.readouterr().out


def test_digest_renders_the_ci_section() -> None:
    from herdr_engineering.supervisor.digest import render_markdown
    from herdr_engineering.supervisor.scan import ScanResult
    report = watch_ci([Target(REPO, None, 1085, None, ())], FixtureReader(rows()), None, NOW).to_dict()
    from herdr_engineering.supervisor.digest import build_digest
    digest = build_digest(result=ScanResult(), findings=[], rows=[], contexts=[], breakers=[], now=NOW,
                          since_s=3600.0, ci=report)
    text = render_markdown(digest)
    assert "PR and CI watch (proposed actions; nothing is executed)" in text
    assert f"{REPO}#1085" in text
