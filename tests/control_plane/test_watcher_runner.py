"""Cancellation must reach the database operation before an attempt can settle."""

import asyncio
from dataclasses import replace

import asyncpg
import pytest

from herdr_engineering.control_plane.watcher_admission import WatcherGate
from herdr_engineering.control_plane.watcher_reports import watcher_digest, watcher_status
from herdr_engineering.control_plane.watcher_runner import Outcome, supervise
from tests.control_plane.test_inspector_write_modes import database as private_db
from tests.control_plane.test_watcher_admission import approved

database = private_db


@pytest.mark.parametrize("interrupt", ["stop", "suspend", "changed", "caller"])
def test_revocation_rolls_back_inflight_transaction_and_consumes_attempt(database, interrupt):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def exercise():
        nonlocal rule
        owner = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        action = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        started = asyncio.Event()
        try:
            await action.execute("CREATE TEMP TABLE changes (attempt uuid PRIMARY KEY)")

            async def perform(current, attempt):
                async with action.transaction():
                    await action.execute("INSERT INTO changes VALUES ($1)", attempt)
                    started.set()
                    await action.execute("SELECT pg_sleep(30)")
                return Outcome.SUCCEEDED

            task = asyncio.create_task(supervise(gate, "restart-1", lambda: rule, perform))
            try:
                await asyncio.wait_for(started.wait(), 3)
                if interrupt == "stop":
                    stopped = await WatcherGate(owner).set_stop(True, actor="owner")
                    await WatcherGate(owner).set_stop(
                        False, actor="owner", expected_generation=stopped["generation"]
                    )
                elif interrupt == "suspend":
                    from herdr_engineering.control_plane.class_lifecycle import _operation

                    await _operation(owner, "suspend", rule.policy.name, "owner", {"version": 2})
                elif interrupt == "changed":
                    rule = replace(rule, limit=2)
                else:
                    task.cancel()
                if interrupt == "caller":
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert (await asyncio.wait_for(task, 4)).outcome == Outcome.REVOKED
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert await action.fetchval("SELECT count(*) FROM changes") == 0
            row = await owner.fetchrow("SELECT failure_code, finished_at FROM watcher_attempt")
            assert row["finished_at"] and row["failure_code"] == (
                "cancelled" if interrupt == "caller" else "revoked"
            )
            assert (await gate.reserve(rule, "restart-1")).reason == "duplicate"
        finally:
            await action.close()
            await owner.close()

    run(exercise())


def test_denials_never_dispatch_and_failure_text_is_not_stored(database):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    run(conn.execute("CREATE TEMP TABLE executions (attempt uuid PRIMARY KEY)"))

    async def perform(current, attempt):
        await conn.execute("INSERT INTO executions VALUES ($1)", attempt)
        raise RuntimeError("private diagnostic")

    assert run(supervise(gate, "a", lambda: None, perform)).reason == "no_envelope"
    run(gate.set_stop(True, actor="owner"))
    assert run(supervise(gate, "a", lambda: rule, perform)).reason == "emergency_stop"
    assert run(conn.fetchval("SELECT count(*) FROM executions")) == 0
    run(gate.set_stop(False, actor="owner", expected_generation=1))
    assert run(supervise(gate, "a", lambda: rule, perform)).outcome == Outcome.ERROR
    assert run(supervise(gate, "a", lambda: rule, perform)).reason == "duplicate"
    assert run(conn.fetchval("SELECT count(*) FROM executions")) == 1
    assert run(conn.fetchval("SELECT failure_code FROM watcher_attempt")) == "error"


def test_changes_after_reservation_skip_execution_without_opening_failure_cards(database):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    run(conn.execute("CREATE TEMP TABLE executions (attempt uuid PRIMARY KEY)"))

    async def perform(current, attempt):
        await conn.execute("INSERT INTO executions VALUES ($1)", attempt)
        return Outcome.SUCCEEDED

    for key in ("one", "two"):
        policies = iter([rule, replace(rule, window_seconds=120)])
        result = run(supervise(gate, key, lambda: next(policies), perform))
        assert result.outcome == Outcome.REVOKED
    assert run(watcher_status(conn))["targets"][0]["state"] == "stopped"
    report = run(watcher_digest(conn))
    assert report["settlements"] == [
        {"class": rule.policy.name, "succeeded": 0, "failed": 0, "interrupted": 2}
    ]
    assert not any("failed attempts" in a for a in report["anomalies"])
    assert run(conn.fetchval("SELECT count(*) FROM watcher_attempt")) == 2
    assert run(conn.fetchval("SELECT count(*) FROM console_decision")) == 0
    assert run(conn.fetchval("SELECT count(*) FROM executions")) == 0
    result = run(supervise(gate, "three", lambda: rule, perform))
    assert result.outcome == Outcome.SUCCEEDED
    assert run(conn.fetchval("SELECT attempt FROM executions")) == result.attempt_id
    assert run(supervise(gate, "four", lambda: rule, perform)).reason == "cap_exhausted"
    assert run(conn.fetchval("SELECT count(*) FROM console_decision")) == 1
