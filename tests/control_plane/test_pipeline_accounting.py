"""Real PostgreSQL receipts, replay, worker concurrency and Pacific accounting days."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from herdr_engineering.control_plane import pipeline_accounting as ledger
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database
START = datetime(2026, 11, 1, 6, tzinfo=UTC)


def worker():
    return ledger.Session(
        session_id="worker-1",
        run_id="night-1",
        agent_id="agent-7",
        role="reviewer",
        pool="review",
        cluster="compute",
        host="node-2",
        job_id="123_5",
        room_ref="room-3",
        herdr_session="s-1",
        worktree_ref="tree-3",
        branch="fix/replay",
        repository="org/app",
        issue=42,
        task_ref="task-3",
        task_type="bug",
        started_at=START,
    )


def event(kind, hour, **payload):
    return ledger.Event(
        f"receipt-{hour}", ledger.Kind(kind), START + timedelta(hours=hour), **payload
    )


def test_reconstruction_and_seven_day_outcomes(database):
    _, conn, run = database
    session = worker()
    assert run(ledger.start(conn, session))
    assert not run(ledger.start(conn, session))
    with pytest.raises(ledger.Conflict):
        run(ledger.start(conn, replace(session, agent_id="other")))
    for item in (
        event("claim", 1),
        event("usage", 2, provider="claude", tokens=12),
        event("usage", 3, provider="claude", tokens=10),
        event("proof_posted", 4, artifact_ref="art-3"),
        event("verdict", 5, verdict="FAIL"),
        event("verdict", 6, verdict="PASS"),
        event("merge", 7),
        event("end", 8, state="completed"),
        event("revert", 10),
    ):
        assert run(ledger.record(conn, session.session_id, item))
        assert not run(ledger.record(conn, session.session_id, item))
    [found] = run(ledger.for_issue(conn, "org/app", 42))
    assert found["session_id"] == session.session_id and found["job_id"] == "123_5"
    assert run(ledger.for_issue(conn, "org/another", 42)) == []
    detail = run(ledger.history(conn, session.session_id))
    assert detail["session"]["room_ref"] == "room-3"
    assert detail["session"]["end_state"] == "completed"
    assert detail["session"]["ended_at"] == START + timedelta(hours=8)
    assert [row["kind"] for row in detail["events"]] == [
        "spawn",
        "claim",
        "usage",
        "usage",
        "proof_posted",
        "verdict",
        "verdict",
        "merge",
        "end",
        "revert",
    ]
    assert detail["events"][4]["artifact_ref"] == "art-3"
    before = run(ledger.report(conn, START + timedelta(hours=9)))
    assert before["reverts"] == {"merges": 1, "reverted": 0, "rate": 0.0}
    after = run(ledger.report(conn, START + timedelta(days=1)))
    assert after["reverts"] == {"merges": 1, "reverted": 1, "rate": 1.0}
    assert after["judges"] == [{"task_type": "bug", "total": 2, "failed": 1, "rate": 0.5}]
    assert after["claude_nights"] == [{"night": "2026-10-31", "tokens": 22}]
    old = run(ledger.report(conn, START + timedelta(days=8)))
    assert old["reverts"]["rate"] is None and not old["claude_nights"]


def test_terminal_receipts_and_invalid_input_fail_closed(database):
    _, conn, run = database
    session = worker()
    for invalid in (
        {"job_id": "123;echo"},
        {"branch": "../private"},
        {"issue": True},
        {"started_at": START.replace(tzinfo=None)},
        {"room_ref": "owner@example.org"},
    ):
        with pytest.raises(ValueError):
            run(ledger.start(conn, replace(session, **invalid)))
    assert run(ledger.for_issue(conn, "org/app", 42)) == []
    run(ledger.start(conn, session))
    for bad in (
        event("merge", -1),
        event("revert", 1),
        event("claim", 2, tokens=1),
        event("usage", 3, provider="claude", tokens=-1),
        event("verdict", 4, verdict="unknown"),
        event("proof_posted", 5, artifact_ref="https://host/private?token=abc"),
    ):
        with pytest.raises(ValueError):
            run(ledger.record(conn, "worker-1", bad))
    run(ledger.record(conn, "worker-1", event("heartbeat_lost", 1)))
    run(ledger.record(conn, "worker-1", event("reap", 2, cause="heartbeat_timeout")))
    with pytest.raises(ledger.Conflict):
        run(ledger.record(conn, "worker-1", event("claim", 3)))
    with pytest.raises(ledger.Conflict):
        run(ledger.record(conn, "worker-1", event("reap", 2, cause="different")))
    report = run(ledger.report(conn, START + timedelta(days=1)))
    assert report["failures"][0]["cause"] == "heartbeat_timeout"
    assert report["failures"][0]["count"] == 1
    assert report["live"] == 0


def test_competing_writers_commit_one_outcome(database):
    _, conn, run = database
    run(ledger.start(conn, worker()))
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def write():
        client = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        try:
            return await ledger.record(client, "worker-1", event("merge", 1))
        finally:
            await client.close()

    async def race():
        return await asyncio.gather(*(write() for _ in range(4)))

    assert sum(run(race())) == 1
    assert run(ledger.report(conn, START + timedelta(days=1)))["reverts"]["merges"] == 1
