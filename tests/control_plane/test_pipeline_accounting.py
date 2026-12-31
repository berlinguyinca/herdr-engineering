"""Real PostgreSQL receipts, replay, worker concurrency and Pacific accounting days."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import asyncpg
import pytest

from herdr_engineering.control_plane import pipeline_accounting as ledger
from tests.control_plane.test_decision_routes import decisions  # noqa: F401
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


def test_late_receipts_and_single_outcomes(database):
    _, conn, run = database
    outside_slurm = replace(worker(), cluster=None, job_id=None, issue=None, branch=None)
    with pytest.raises(ValueError):
        run(ledger.start(conn, replace(outside_slurm, cluster="compute")))
    assert run(ledger.start(conn, outside_slurm))
    with pytest.raises(ValueError):
        run(ledger.record(conn, "missing", event("claim", 1)))
    run(ledger.record(conn, "worker-1", event("claim", 3)))
    with pytest.raises(ledger.Conflict):
        run(ledger.record(conn, "worker-1", event("end", 2, state="cancelled")))
    with pytest.raises(ValueError):
        run(ledger.record(conn, "worker-1", event("end", 4, state="failed")))
    assert run(ledger.record(conn, "worker-1", event("end", 4, state="failed", cause="oom")))
    with pytest.raises(ledger.Conflict):
        run(ledger.record(conn, "worker-1", event("reap", 5, cause="heartbeat_timeout")))
    assert run(ledger.record(conn, "worker-1", event("usage", 2, provider="claude", tokens=0)))
    assert run(ledger.record(conn, "worker-1", event("merge", 6)))
    with pytest.raises(ledger.Conflict):
        run(ledger.record(conn, "worker-1", event("merge", 7)))
    with pytest.raises(ValueError):
        run(ledger.record(conn, "worker-1", event("revert", 5.5)))
    detail = run(ledger.history(conn, "worker-1"))
    assert [row["kind"] for row in detail["events"]] == ["spawn", "usage", "claim", "end", "merge"]
    assert detail["session"]["end_state"] == "failed"
    assert run(ledger.history(conn, "missing")) is None


def test_report_separates_no_observation_from_zero(database):
    _, conn, run = database
    empty = run(ledger.report(conn, START))
    assert empty["live"] == 0 and empty["reverts"] == {"merges": 0, "reverted": 0, "rate": None}
    assert empty["judges"] == empty["failures"] == empty["claude_nights"] == []
    run(ledger.start(conn, worker()))
    run(ledger.record(conn, "worker-1", event("usage", 1, provider="claude", tokens=0)))
    run(ledger.record(conn, "worker-1", event("usage", 2, provider="local", tokens=9)))
    run(ledger.record(conn, "worker-1", event("end", 3, state="failed", cause="oom")))
    found = run(ledger.report(conn, START + timedelta(days=1)))
    assert found["claude_nights"] == [{"night": "2026-10-31", "tokens": 0}]
    # 01:00 on Sunday 1 November still belongs to the week of Monday 26 October.
    assert found["failures"] == [{"week": "2026-10-26", "cause": "oom", "count": 1}]
    assert run(ledger.report(conn, START + timedelta(hours=1)))["live"] == 1


def test_only_operators_read_the_aggregates(decisions):  # noqa: F811
    server, _, conn, run = decisions

    def get(role, suffix="", body=None):
        key = next((k for k, v in server._keys.items() if v == role), None)
        request = Request(
            f"http://127.0.0.1:{server.port}/api/v1/scheduler/accounting{suffix}",
            data=body,
            headers={"Content-Type": "application/json", **({"X-API-Key": key} if key else {})},
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, None

    now = datetime.now(UTC)
    run(ledger.start(conn, replace(worker(), started_at=now - timedelta(hours=2))))
    run(ledger.record(conn, "worker-1", ledger.Event("m", ledger.Kind.MERGE, now)))
    status, found = get("operator")
    assert status == 200 and found["live"] == 1
    assert found["reverts"] == {"merges": 1, "reverted": 0, "rate": 0.0}
    assert "worker-1" not in json.dumps(found) and "org/app" not in json.dumps(found)
    assert get("viewer")[0] == 403 and get("anonymous")[0] in (401, 403)
    assert get("operator", "?limit=1")[0] == 400
    assert get("operator", body=b"{}")[0] in (400, 404)
    run(conn.execute("ALTER TABLE pipeline_sessions RENAME TO unavailable"))
    assert get("operator")[0] == 503


def test_a_replay_in_the_repeated_hour_is_the_same_receipt(database):
    from zoneinfo import ZoneInfo

    _, conn, run = database
    # 01:30 happens twice on 1 November; fold=1 is the second one, 09:30 UTC.
    pacific = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/Los_Angeles"), fold=1)
    session = replace(worker(), started_at=pacific)
    claim = ledger.Event("c", ledger.Kind.CLAIM, pacific)
    assert run(ledger.start(conn, session)) and not run(ledger.start(conn, session))
    assert run(ledger.record(conn, "worker-1", claim))
    assert not run(ledger.record(conn, "worker-1", claim))
    assert run(ledger.history(conn, "worker-1"))["session"]["started_at"] == datetime(
        2026, 11, 1, 9, 30, tzinfo=UTC
    )


@pytest.mark.parametrize("field", ["room_ref", "host", "worktree_ref"])
def test_network_addresses_are_not_references(field):
    for address in (
        "10.0.0.1",
        "10.0.0.1.",
        "node.10.0.0.1",
        "ssh:10.0.0.1:22",
        "fe80::1",
        "2001:db8:0:0:0:0:0:1",
        "2001:DB8:0:0:0:0:0:1",
    ):
        if field == "host" and ":" in address:
            continue
        with pytest.raises(ValueError):
            ledger._check_session(replace(worker(), **{field: address}))


def test_versions_and_ordinary_references_are_not_addresses():
    for reference in ("release-1.2.3", "build-1.2.3.4.5", "room:a1:b2:c3", "herdr:bender:eng:4"):
        ledger._check_session(replace(worker(), room_ref=reference))
