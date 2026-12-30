"""Per-stream sequence counters (W2, issue #1062): ``record_event`` must not rescan a stream.

Sequence numbers are the public contract of an event stream (feed order, stream pages, CI history, delivery
rebuild). These tests pin the new counter against the old scan, across the paths that write an event: live
recording, a restored repo, trimmed streams, and the durable write path on a private throwaway Postgres.
No fakes: normal writes use ``ControlPlaneRepo()`` and durable writes use ``DurableEventSink``.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.repo import BUILD_CACHE_STREAM_MAX, ControlPlaneRepo
from herdr_engineering.control_plane.retention import apply_retention
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane._private_pg import private_postgres

CI_KINDS = frozenset({"ci_report", "ci_observation", "ci_telemetry", "ci_logtests"})


def legacy_sequence(repo, entity_type, entity_id):
    """The sequence ``record_event`` used to derive: a scan of the whole stream, the pending scheduler writes and
    the bounded CI counter."""
    stream = repo._events.get((entity_type, entity_id), [])
    seq = max((e.get("sequence", -1) for e in stream), default=-1) + 1
    if repo._pending_scheduler_events is not None:
        seq = max(
            seq,
            max(
                (
                    e["sequence"] + 1
                    for e, _feed, _publish in repo._pending_scheduler_events
                    if (e["entity_type"], e["entity_id"]) == (entity_type, entity_id)
                ),
                default=seq,
            ),
        )
    if entity_type in CI_KINDS:
        seq = max(seq, repo._ci_sequence)
    return seq


def sequences(stream):
    return [e["sequence"] for e in stream]


def test_counter_matches_the_old_scan_on_a_live_repo():
    repo = ControlPlaneRepo()
    for stream in (("mission", "m1"), ("session", "s1"), ("service", "sv1"), ("note", "n1")):
        for index in range(4):
            expected = legacy_sequence(repo, stream[0], stream[1])
            assert (
                repo.record_event(stream[0], stream[1], "Recorded", {"index": index})["sequence"]
                == expected
            )
        assert sequences(repo.stream(stream[0], stream[1])) == list(range(4))


def test_growing_stream_uses_a_counter_without_adding_keys_for_singletons():
    repo = ControlPlaneRepo()
    for i in range(1000):
        repo.record_event("task", str(i), "TaskCreated")
        repo.record_event("session", "growing", "ToolStarted")
    assert repo._stream_sequences == {("session", "growing"): 1000}


def test_restored_repo_seeds_counters_from_the_max_sequence_per_stream():
    source = ControlPlaneRepo()
    for stream in (("mission", "m1"), ("session", "s1")):
        for index in range(5):
            source.record_event(stream[0], stream[1], "Recorded", {"index": index})
    restored = ControlPlaneRepo()
    restored.import_state(source.export_state())
    for stream in (("mission", "m1"), ("session", "s1")):
        assert sequences(restored.stream(stream[0], stream[1])) == [0, 1, 2, 3, 4]
        for index in range(3):
            expected = legacy_sequence(restored, stream[0], stream[1])
            event = restored.record_event(stream[0], stream[1], "Recorded", {"index": 100 + index})
            assert event["sequence"] == expected == 5 + index


def test_restored_repo_keeps_gaps_and_duplicate_sequences():
    """A restore can carry duplicates and gaps: the bridge sorts rows by the sequence it read."""
    restored = ControlPlaneRepo()
    restored.import_state(
        {
            "version": 1,
            "events": {
                "session|s1": [
                    {
                        "event_id": f"e{i}",
                        "sequence": seq,
                        "event_type": "E",
                        "payload": {},
                        "source_timestamp": "2026-01-01T00:00:00+00:00",
                    }
                    for i, seq in enumerate((0, 9, 4, 4))
                ]
            },
            "event_order": [
                ("session", "s1", 0),
                ("session", "s1", 4),
                ("session", "s1", 4),
                ("session", "s1", 9),
            ],
        }
    )
    assert sequences(restored.stream("session", "s1")) == [0, 9, 4, 4]
    assert restored.record_event("session", "s1", "E")["sequence"] == 10


def test_retention_recomputes_max_when_a_backdated_tail_expires():
    now = datetime.now(UTC)
    times = [now.timestamp()]
    repo = ControlPlaneRepo(now=lambda: times[0])
    for age in (1, 1, 50):
        times[0] = (now - timedelta(days=age)).timestamp()
        repo.record_event("note", "n", "Recorded")
    apply_retention(repo, events_ttl_days=30, now=now.isoformat())
    assert repo.record_event("note", "n", "Recorded")["sequence"] == 2
    apply_retention(repo, events_ttl_days=30, now=(now + timedelta(days=100)).isoformat())
    assert not repo._stream_sequences
    assert repo.record_event("note", "n", "Recorded")["sequence"] == 0


def test_build_cache_stream_keeps_counting_past_its_bound():
    repo = ControlPlaneRepo()
    for index in range(2 * BUILD_CACHE_STREAM_MAX + 10):
        repo.record_event("build_cache", "bc1", "CacheStored", {"index": index})
    assert len(repo._events[("build_cache", "bc1")]) <= 2 * BUILD_CACHE_STREAM_MAX
    assert (
        repo.record_event("build_cache", "bc1", "CacheStored", {"index": 0})["sequence"]
        == 2 * BUILD_CACHE_STREAM_MAX + 10
    )


def test_ci_streams_keep_one_bounded_counter_across_export_and_import():
    source = ControlPlaneRepo()
    for index in range(3):
        source.record_event("ci_observation", f"run-{index}", "CIPipelineUpdated", {})
    source._events.pop(("ci_observation", "run-0"), None)  # CI history is trimmed wholesale
    assert source._ci_sequence == 3
    restored = ControlPlaneRepo()
    restored.import_state(source.export_state())
    assert restored._ci_sequence == source._ci_sequence
    assert restored.record_event("ci_logtests", "run-9", "CILogTestsAnalysed", {})["sequence"] == 3


# ------------------------------------------------------------- durable write path, real PostgreSQL


def test_scheduler_commit_and_rollback_with_postgres():
    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("PostgreSQL required")
        with asyncio.Runner() as runner:
            conn = runner.run(asyncpg.connect(dsn))
            try:
                runner.run(
                    Migrator(conn).apply(
                        str(Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations")
                    )
                )
                repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=runner.run))

                def append():
                    expected = legacy_sequence(repo, "task", "one")
                    event = repo.record_event("task", "one", "Recorded", require_durable=True)
                    assert event["sequence"] == expected
                    return event["sequence"]

                assert append() == 0
                with pytest.raises(ValueError, match="abort"), repo.scheduler_admission():
                    assert [append(), append()] == [1, 2]
                    raise ValueError("abort")
                with repo.scheduler_admission():
                    assert [append(), append()] == [1, 2]
                assert append() == 3
                persisted = runner.run(
                    conn.fetch(
                        "SELECT sequence FROM fabric_events WHERE entity_type='task' ORDER BY sequence"
                    )
                )
                assert [row["sequence"] for row in persisted] == [0, 1, 2, 3]
            finally:
                runner.run(conn.close())
