"""Long-range token analytics against a private, migrated PostgreSQL instance."""

from datetime import UTC, datetime

import asyncpg
import pytest

from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.retention import sweep_token_usage
from herdr_engineering.control_plane.sink import DurableEventSink
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db
DAY = 86400
NOW = datetime(2026, 10, 23, 12, tzinfo=UTC).timestamp()


@pytest.fixture
def usage(database):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    sink = DurableEventSink(conn=conn, run=run, dsn=f"postgresql://t@/postgres?host={socket}")
    clock = [NOW - 12 * DAY]
    repo = ControlPlaneRepo(now=lambda: clock[0], sink=sink)
    try:
        yield repo, clock, conn, run
    finally:
        assert not conn.is_in_transaction()


def test_rollups_preserve_counts_across_sweeps_and_restarts(usage):
    repo, clock, conn, run = usage
    for request in ("one", "two", "one"):
        repo.record_token_usage(
            "proj",
            "model",
            5,
            2,
            request_id=request,
            session_id="s1",
            success=False,
        )
    clock[0] = NOW
    repo.record_token_usage("new", "other", 3, 2, session_id="m2", request_id="three")
    expected = repo.token_analytics()
    assert expected["total"]["requests"] == 3
    assert sweep_token_usage(repo, raw_retention_days=4) == 3
    assert ("token_usage", "proj") not in repo._events
    assert (
        run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='token_usage'"))
        == 1
    )
    assert repo.token_analytics() == expected
    assert run(conn.fetchval("SELECT count(*) FROM llm_usage_hourly")) == 1
    assert sweep_token_usage(repo, raw_retention_days=4) == 0
    fresh = ControlPlaneRepo(sink=repo._sink)
    assert fresh.token_analytics() == expected
    assert fresh.token_analytics(project="proj")["total"]["failed"] == 2
    assert fresh.token_analytics(since="2026-10-22T00:00:00Z")["total"]["requests"] == 1
    assert fresh.usage_analytics(session_id="s1")["tokens"]["total"]["input_tokens"] == 10
    repo.record_token_usage("proj", "model", 5, 2, session_id="s1", request_id="one")
    assert repo.token_analytics() == expected
    clock[0] += 6 * DAY
    sweep_token_usage(repo, raw_retention_days=4, rollup_retention_days=15)
    assert repo.token_analytics()["total"]["input_tokens"] == 3
    assert run(conn.fetchval("SELECT count(*) FROM llm_usage_hourly")) == 1


def test_rollup_failure_leaves_raw_data_intact(usage):
    repo, clock, conn, run = usage
    repo.record_token_usage("p", "model", 1)
    clock[0] = NOW
    run(conn.execute("ALTER TABLE llm_usage_hourly RENAME TO unavailable"))
    with pytest.raises(asyncpg.UndefinedTableError):
        sweep_token_usage(repo, raw_retention_days=4)
    assert (
        run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='token_usage'"))
        == 1
    )
    assert ("token_usage", "p") in repo._events


def test_rollup_retains_anonymous_requests_without_leaking_fields(usage):
    repo, clock, conn, run = usage
    for _ in range(2):
        repo.record_token_usage("p", "m", 3, 4, cache_write_tokens=5, key_id="unneeded")
    repo.add_token_usage({"request_id": "r", "input_tokens": 7, "session_id": "s3"})
    clock[0] = NOW
    sweep_token_usage(repo, raw_retention_days=4)
    total = repo.token_analytics()["total"]
    assert total["requests"] == 3 and total["cache_write_tokens"] == 10
    assert total["input_tokens"] == 13
    assert repo.usage_analytics(session_id="s3")["tokens"]["total"]["input_tokens"] == 7
    assert "unneeded" not in str(run(conn.fetch("SELECT * FROM llm_usage_hourly")))
    assert repo.token_analytics(since="2026-10-11")["by_project"]["p"]["requests"] == 2


def test_bounded_sweep_reads_pending_raw_and_rolled_hours_once(usage):
    repo, clock, conn, run = usage
    run(
        conn.execute("""INSERT INTO fabric_events
        (event_id,sequence,entity_type,event_type,entity_id,source_timestamp,payload)
        SELECT 'id-'||n,n,'token_usage','token_usage.recorded','p','2026-10-11 12:00:00+00',
               jsonb_build_object('request_id','r-'||n,'input_tokens',2,'model','m','project','p')
        FROM generate_series(1,5001) n""")
    )
    clock[0] = NOW
    for left in (1, 0):
        sweep_token_usage(repo, raw_retention_days=4)
        assert (
            run(conn.fetchval("SELECT count(*) FROM fabric_events WHERE entity_type='token_usage'"))
            == left
        )
        assert repo.token_analytics()["total"]["input_tokens"] == 10002
        assert repo.usage_analytics()["tokens"]["by_model"]["m"]["input_tokens"] == 10002


def test_real_envelope_session_fractional_tokens_and_retries(usage):
    from herdr_engineering.control_plane.ingest import IngestService

    repo, clock, conn, run = usage
    event = {
        "schema_version": 2,
        "event_id": "ev-u",
        "source": "pi",
        "source_sequence": 0,
        "entity_type": "token_usage",
        "entity_id": "u",
        "event_type": "token_usage.recorded",
        "payload": {"request_id": "u", "session_id": "pi:M1", "input_tokens": 3.9, "model": "local"},
    }
    actor = {"kind": "agent", "id": "key:abc", "authenticated_by": "api_key"}
    IngestService(repo).ingest(event, actor)
    clock[0] += 6 * DAY
    for _ in range(2):
        assert repo.usage_analytics(session_id="pi:M1")["tokens"]["total"]["input_tokens"] == 3
        assert not repo.usage_analytics(session_id="M1")["tokens"]["total"]
        sweep_token_usage(repo, raw_retention_days=4)
    assert run(conn.fetchval("SELECT count(*) FROM llm_usage_hourly")) == 1


def test_database_matches_the_in_memory_breakdowns_before_and_after_retention(usage):
    repo, clock, _, _ = usage
    reference = ControlPlaneRepo(now=lambda: clock[0])
    for target in (repo, reference):
        for idx in range(5):
            target.record_token_usage(
                "p" + str(idx % 2),
                "m" + str(idx % 3),
                idx,
                2,
                session_id="s" + str(idx % 2),
                request_id=str(idx),
                cache_read_tokens=6,
                reasoning_tokens=2,
                success=idx > 0,
            )
    clock[0] = NOW
    for _ in range(2):
        assert repo.token_analytics() == reference.token_analytics()
        assert repo.usage_analytics() == reference.usage_analytics()
        for session in ("s0", "s1"):
            assert repo.usage_analytics(session_id=session) == reference.usage_analytics(session_id=session)
        assert repo.usage_analytics(session_id="s1")["tokens"]["total"]["input_tokens"] == 4
        sweep_token_usage(repo, raw_retention_days=4)


def test_unknown_telemetry_and_known_zero_remain_distinct_through_sweep(usage):
    repo, clock, conn, run = usage
    for known in (False, True):
        repo.record_token_usage_row(
            {
                "schema": 2,
                "project": "p",
                "model": "m",
                "session_id": "s",
                "usage_known": known,
                "status": 200,
                "input_tokens": 0,
                "output_tokens": 0,
            }
        )
    clock[0] = NOW
    for _ in range(2):
        rows = repo._sink.hourly_usage.read()
        assert sorted(row["usage_known"] for row in rows) == [False, True]
        sweep_token_usage(repo, raw_retention_days=4)


def test_archived_dimensions_cannot_create_session_attribution(usage):
    repo, clock, conn, run = usage
    repo.record_token_usage("p", "m", 8, 2, request_id="anonymous")
    clock[0] = NOW
    sweep_token_usage(repo, raw_retention_days=4)
    run(conn.execute("""UPDATE llm_usage_hourly
                        SET dimensions = dimensions || '{"mission_id":"former"}'::jsonb"""))
    rows = repo._sink.hourly_usage.read()
    assert len(rows) == 1 and "mission_id" not in rows[0]
    assert repo.usage_analytics()["tokens"]["total"]["input_tokens"] == 8
    assert repo.usage_analytics(session_id="former")["tokens"]["total"] == {}
