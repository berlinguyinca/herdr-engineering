"""CI watch speed and cause: bounded concurrent reads, a call budget with partial results, a TTL cache that remembers
closed pull requests, per-call timing, and the distinct `ci_unreachable` cause. Readers here are small real classes
implementing the CiReader protocol (sleeps stand in for network latency); no patching."""

from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path
from typing import Any

from herdr_engineering.supervisor.ci_cache import CiCache
from herdr_engineering.supervisor.ci_watch import (
    Check,
    CiClass,
    LiveCiReader,
    LogEvidence,
    RedCause,
    Target,
    TimingReader,
    classify_cause,
    watch_ci,
)
from herdr_engineering.supervisor.models import CiAction
from tests.supervisor.test_ci_watch import NOW, REPO, rows


class SlowReader:
    """Serves captured gh rows by number after `delay_s`; counts calls per operation."""

    def __init__(self, by_number: dict[int, dict[str, Any]], delay_s: float = 0.0, *,
                 evidence: LogEvidence | None = None) -> None:
        self.by_number = by_number
        self.delay_s = delay_s
        self.evidence = evidence
        self.calls: dict[str, int] = {"read_pr": 0, "pipeline_mode_on": 0, "failure_evidence": 0}
        self._lock = threading.Lock()

    def _tick(self, op: str) -> None:
        with self._lock:
            self.calls[op] += 1
        time.sleep(self.delay_s)

    def read_pr(self, target: Target) -> dict[str, Any] | None:
        self._tick("read_pr")
        return copy.deepcopy(self.by_number.get(target.number or -1))

    def pipeline_mode_on(self, target: Target) -> bool:
        self.calls["pipeline_mode_on"] += 1
        return False

    def failure_evidence(self, repo: str, check: Check) -> LogEvidence | None:
        self._tick("failure_evidence")
        return self.evidence


def many_targets(n: int) -> tuple[dict[int, dict[str, Any]], list[Target]]:
    """n open pull requests (copies of the captured red 1082 row with distinct numbers)."""
    by_number = {}
    for i in range(n):
        row = copy.deepcopy(rows()[1082])
        row["number"] = 5000 + i
        by_number[5000 + i] = row
    return by_number, [Target(REPO, None, 5000 + i, None, ()) for i in range(n)]


# --- concurrency and the budget ---------------------------------------------------------------------------------------

def test_reads_run_concurrently_and_keep_input_order() -> None:
    by_number, targets = many_targets(12)
    reader = SlowReader(by_number, delay_s=0.2)
    started = time.monotonic()
    report = watch_ci(targets, reader, None, NOW, workers=6)
    elapsed = time.monotonic() - started
    assert [f.number for f in report.findings] == sorted(f.number for f in report.findings)
    assert len(report.findings) == 12 and not report.partial
    # 12 PR reads + 12 log reads of 0.2 s: 4.8 s serial, about 0.8 s on 6 workers
    assert elapsed < 2.5


def test_budget_returns_partial_results_flagged() -> None:
    by_number, targets = many_targets(10)
    reader = SlowReader(by_number, delay_s=0.4)
    started = time.monotonic()
    report = watch_ci(targets, reader, None, NOW, workers=2, max_seconds=0.7)
    assert time.monotonic() - started < 1.5
    assert report.partial is True
    assert report.not_read and len(report.findings) + len(report.not_read) <= 10
    payload = report.to_dict()
    assert payload["partial"] is True and payload["not_read"] == report.not_read


def test_without_a_budget_nothing_is_partial() -> None:
    by_number, targets = many_targets(3)
    report = watch_ci(targets, SlowReader(by_number), None, NOW)
    assert report.partial is False and report.not_read == []


# --- cache -------------------------------------------------------------------------------------------------------------

def test_cache_serves_a_second_run_until_the_ttl_expires(tmp_path: Path) -> None:
    by_number, targets = many_targets(4)
    clock = [1000.0]
    cache = CiCache(tmp_path / "ci-cache.json", ttl_s=120.0, clock=lambda: clock[0])
    first = SlowReader(by_number, evidence=LogEvidence("x", ("FAILED a", "1 failed, 2 passed in 1s")))
    watch_ci(targets, first, None, NOW, cache=cache)
    assert first.calls["read_pr"] == 4

    second = SlowReader(by_number)
    again = CiCache(tmp_path / "ci-cache.json", ttl_s=120.0, clock=lambda: clock[0] + 60)  # a new process, same file
    report = watch_ci(targets, second, None, NOW, cache=again)
    assert second.calls["read_pr"] == 0 and second.calls["failure_evidence"] == 0  # rows and logs both cached
    assert len(report.findings) == 4 and report.cache_hits == 4

    third = SlowReader(by_number)
    expired = CiCache(tmp_path / "ci-cache.json", ttl_s=120.0, clock=lambda: clock[0] + 500)
    watch_ci(targets, third, None, NOW, cache=expired)
    assert third.calls["read_pr"] == 4  # past the TTL the pull requests are read again


def test_known_closed_pull_requests_are_never_read_again(tmp_path: Path) -> None:
    merged = rows()[1087]  # the captured merged PR
    assert merged["state"] != "OPEN"
    target = [Target(REPO, None, 1087, None, ())]
    path = tmp_path / "ci-cache.json"
    first = SlowReader({1087: merged})
    report = watch_ci(target, first, None, NOW, cache=CiCache(path))
    assert first.calls["read_pr"] == 1 and report.skipped_closed == 1

    second = SlowReader({1087: merged})
    report = watch_ci(target, second, None, NOW, cache=CiCache(path, ttl_s=0.001))  # even past the row TTL
    assert second.calls["read_pr"] == 0
    assert report.skipped_closed == 1 and report.skipped_closed_known == 1


def test_cache_file_survives_garbage_and_never_holds_a_token(tmp_path: Path) -> None:
    path = tmp_path / "ci-cache.json"
    path.write_text("{not json")
    by_number, targets = many_targets(1)
    ev = LogEvidence("run", ("Authorization: Bearer abcdefghijklmnop", "FAILED x"))
    watch_ci(targets, SlowReader(by_number, evidence=ev), None, NOW, cache=CiCache(path))
    data = json.loads(path.read_text())
    assert "abcdefghijklmnop" not in path.read_text() and "prs" in data


def test_unreachable_evidence_is_not_cached(tmp_path: Path) -> None:
    by_number, targets = many_targets(1)
    down = LogEvidence("", (), unreachable=True)
    path = tmp_path / "ci-cache.json"
    watch_ci(targets, SlowReader(by_number, evidence=down), None, NOW, cache=CiCache(path))
    again = SlowReader(by_number, evidence=LogEvidence("run", ("FAILED a", "1 failed, 2 passed in 1s")))
    report = watch_ci(targets, again, None, NOW, cache=CiCache(path, ttl_s=0.0001))
    assert again.calls["failure_evidence"] == 1 and report.findings[0].cause is RedCause.TEST


# --- cause ----------------------------------------------------------------------------------------------------------

def test_unreachable_woodpecker_is_its_own_cause_not_unknown() -> None:
    assert classify_cause("unit-gates", LogEvidence("", (), unreachable=True)) is RedCause.CI_UNREACHABLE
    assert classify_cause("unit-gates", None) is RedCause.UNKNOWN
    by_number, targets = many_targets(3)
    reader = SlowReader(by_number, evidence=LogEvidence("", (), unreachable=True, log_url="https://ci/x"))
    report = watch_ci(targets, reader, None, NOW)
    assert {f.cause for f in report.findings} == {RedCause.CI_UNREACHABLE}
    assert all(f.klass is CiClass.RED and f.recommended is CiAction.ESCALATE for f in report.findings)
    assert "unreachable" in report.findings[0].reason
    assert report.findings[0].to_dict()["cause"] == "ci_unreachable"
    assert report.to_dict()["ci_unreachable"] == 3


def test_evidence_reports_the_failing_step_and_the_log_url() -> None:
    by_number, targets = many_targets(1)
    ev = LogEvidence("pytest", ("FAILED tests/a.py", "=== 1 failed, 4 passed in 3s ==="), log_url="https://ci/r/1/2")
    finding = watch_ci(targets, SlowReader(by_number, evidence=ev), None, NOW).findings[0]
    assert finding.cause is RedCause.TEST
    blob = finding.to_dict()["evidence"]
    assert blob["step"] == "pytest" and blob["log_url"] == "https://ci/r/1/2" and blob["unreachable"] is False


# --- timing ---------------------------------------------------------------------------------------------------------

def test_timing_reader_records_every_call_by_operation() -> None:
    by_number, targets = many_targets(3)
    timed = TimingReader(SlowReader(by_number, delay_s=0.05, evidence=LogEvidence("r", ("FAILED a",))))
    report = watch_ci(targets, timed, None, NOW, workers=3)
    report.timing = timed.summary(wall_s=1.0)
    timing = report.to_dict()["timing"]
    assert timing["by_op"]["read_pr"]["n"] == 3 and timing["by_op"]["failure_evidence"]["n"] == 3
    assert timing["by_op"]["read_pr"]["total_s"] >= 0.15 and timing["wall_s"] == 1.0
    assert all({"op", "target", "seconds", "ok"} <= set(c) for c in timing["calls"])


# --- the live reader takes a Woodpecker log reader --------------------------------------------------------------------

def test_live_reader_reads_the_log_through_the_woodpecker_reader() -> None:
    class FakeSiteReader:
        """A log reader that answers by URL; a real class implementing the same `tail(url)` seam."""

        def __init__(self) -> None:
            self.urls: list[str | None] = []

        def tail(self, url: str | None) -> LogEvidence | None:
            self.urls.append(url)
            return LogEvidence("pytest", ("FAILED a", "1 failed, 1 passed in 1s"), log_url=url)

    logs = FakeSiteReader()
    reader = LiveCiReader(logs=logs)
    check = Check("ci/woodpecker/pr/unit-gates", __import__("herdr_engineering.supervisor.ci_watch",
                  fromlist=["CheckState"]).CheckState.FAILURE, None, "https://ci.metabolomics.us/repos/120/pipeline/2630/7")
    evidence = reader.failure_evidence(REPO, check)
    assert evidence is not None and evidence.step == "pytest"
    assert logs.urls == ["https://ci.metabolomics.us/repos/120/pipeline/2630/7"]
    assert reader.failure_evidence(REPO, Check("ci/woodpecker/pr/x", check.state, None, None)) is None


# --- the command flags ----------------------------------------------------------------------------------------------

def test_ci_command_timing_cache_and_budget_flags(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    import argparse

    from herdr_engineering.supervisor.cli import Services, execute, register
    from tests.supervisor.memory_fleet import MemoryFleet
    from tests.supervisor.test_ci_watch import make_pane, make_repo

    feature = make_repo(tmp_path / "wt", "feat/x")
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", cwd=str(feature)), "idle")
    reader = SlowReader({1082: rows()[1082]}, evidence=LogEvidence("pytest", ("FAILED a", "1 failed, 1 passed in 1s")))
    reader.read_pr = lambda target: copy.deepcopy(rows()[1082]) if target.branch == "feat/x" else None  # type: ignore[method-assign]
    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda pane: None, clock=lambda: NOW,
                   ci_reader=reader)
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["supervisor", "ci", "--json", "--no-context", "--timing", "--max-seconds", "30",
                              "--workers", "2"])
    assert execute(args, svc) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["partial"] is False and report["timing"]["by_op"]["failure_evidence"]["n"] == 1
    assert (tmp_path / "state" / "ci-cache.json").is_file()
    assert execute(args, svc) == 0
    assert json.loads(capsys.readouterr().out)["cache_hits"] == 1
    args = parser.parse_args(["supervisor", "ci", "--json", "--no-context", "--no-cache"])
    assert execute(args, svc) == 0
    assert "timing" not in json.loads(capsys.readouterr().out)


def test_digest_ci_section_gets_the_same_budget_as_the_ci_command(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    from herdr_engineering.cli import _build_parser
    from herdr_engineering.supervisor.cli import Services, execute
    from tests.supervisor.memory_fleet import MemoryFleet
    from tests.supervisor.test_ci_watch import make_pane, make_repo

    parser = _build_parser()
    assert parser.parse_args(["supervisor", "digest"]).max_seconds == 80.0  # same documented default as `supervisor ci`
    assert parser.parse_args(["supervisor", "ci"]).max_seconds == 80.0

    feature = make_repo(tmp_path / "wt", "feat/x")
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", cwd=str(feature)), "idle")
    reader = SlowReader({1082: rows()[1082]}, delay_s=3.0)
    reader.read_pr = lambda target: (time.sleep(3.0), copy.deepcopy(rows()[1082]))[1]  # type: ignore[method-assign]
    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda pane: None, clock=lambda: NOW,
                   ci_reader=reader)
    started = time.monotonic()
    args = parser.parse_args(["supervisor", "digest", "--json", "--no-context", "--max-seconds", "0.2"])
    assert execute(args, svc) == 0
    digest = json.loads(capsys.readouterr().out)
    assert time.monotonic() - started < 2.5  # did not wait for the 3 s read
    assert digest["ci"]["partial"] is True and digest["ci"]["not_read"]

    args = parser.parse_args(["supervisor", "digest", "--no-context", "--max-seconds", "0.2", "--no-ci"])
    assert execute(args, svc) == 0
    assert "PARTIAL" not in capsys.readouterr().out

    args = parser.parse_args(["supervisor", "digest", "--no-context", "--max-seconds", "0.2"])
    assert execute(args, svc) == 0
    assert "PARTIAL: time budget reached" in capsys.readouterr().out
