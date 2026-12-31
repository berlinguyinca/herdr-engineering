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


@pytest.mark.parametrize("claimed", [Outcome.REVOKED, Outcome.CANCELLED, asyncio.CancelledError])
def test_an_operation_cannot_report_its_own_failure_as_an_interruption(database, claimed):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)

    async def perform(current, attempt):
        if isinstance(claimed, Outcome):
            return claimed
        raise claimed

    for key in ("one", "two"):
        assert run(supervise(gate, key, lambda: rule, perform)).outcome == Outcome.ERROR
    assert run(conn.fetchval("SELECT reason FROM watcher_escalation")) == "repeated_failure"


@pytest.mark.parametrize("fault", ["policy", "gate"])
def test_an_unverifiable_authority_cancels_pending_work(database, fault):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def exercise():
        other = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        started, cancelled = asyncio.Event(), asyncio.Event()
        readable = True

        def read():
            if not readable:
                raise OSError("private diagnostic")
            return rule

        async def perform(current, attempt):
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                cancelled.set()
            return Outcome.SUCCEEDED

        task = asyncio.create_task(supervise(gate, "restart-1", read, perform))
        try:
            await asyncio.wait_for(started.wait(), 3)
            if fault == "policy":
                readable = False
                await asyncio.wait_for(cancelled.wait(), 3)
            else:
                async with other.transaction():
                    await other.execute("LOCK TABLE watcher_attempt, watcher_control")
                    await asyncio.wait_for(cancelled.wait(), 4)
            assert (await asyncio.wait_for(task, 4)).outcome == Outcome.UNVERIFIED
            row = await other.fetchrow("SELECT failure_code, finished_at FROM watcher_attempt")
            assert row["finished_at"] and row["failure_code"] == "unverified"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await other.close()

    run(exercise())


@pytest.mark.parametrize("cancellations", [1, 2])
def test_cancelling_settlement_once_waits_and_twice_abandons_it(database, cancellations):
    _, conn, run = database
    rule = approved(database)
    gate = WatcherGate(conn)
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def exercise():
        other = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        watch = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")

        async def perform(current, attempt):
            # Policy checks pass this row lock. Only the settlement waits for it.
            await other.execute("SELECT * FROM watcher_control FOR UPDATE")
            return Outcome.SUCCEEDED

        try:
            async with other.transaction():
                task = asyncio.create_task(supervise(gate, "restart-1", lambda: rule, perform))
                async with asyncio.timeout(4):
                    while not await watch.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock'"
                    ):
                        await asyncio.sleep(0.02)
                task.cancel()
                await asyncio.sleep(0.1)
                assert not task.done()
                if cancellations == 2:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(task), 2)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
            row = await watch.fetchrow("SELECT failure_code, finished_at FROM watcher_attempt")
            assert bool(row["finished_at"]) is (cancellations == 1)
            assert row["failure_code"] is None
            assert await conn.fetchval("SELECT 1") == 1
        finally:
            await other.close()
            await watch.close()

    run(exercise())


@pytest.mark.parametrize("interruption", ["revoked", "cancelled"])
def test_an_interruption_between_two_equal_failures_does_not_reset_the_streak(
    database, interruption
):
    _, conn, run = database
    rule = replace(approved(database), limit=9)
    gate = WatcherGate(conn)
    for key, code in (("one", "error"), ("two", interruption), ("three", "error")):
        held = run(gate.reserve(rule, key))
        run(gate.finish(held.attempt_id, failure_code=code))
    assert run(conn.fetchval("SELECT reason FROM watcher_escalation")) == "repeated_failure"


def outlive(database, key, change, *, rule=None, finish=False):
    """Supervise one operation whose attempt is changed while it is running."""
    _, conn, run = database
    rule = approved(database) if rule is None else rule
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def exercise():
        clock = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")

        async def perform(current, attempt):
            await clock.execute(change)
            if not finish:
                await asyncio.sleep(30)
            return Outcome.SUCCEEDED

        try:
            work = supervise(WatcherGate(conn), key, lambda: rule, perform)
            return (await asyncio.wait_for(work, 5)).outcome
        finally:
            await clock.close()

    return run(exercise())


# The shortest window is a minute, so move the open attempt back in time.
WINDOW_OVER = """UPDATE watcher_attempt SET expires_at=clock_timestamp(),
    admitted_at=clock_timestamp()-window_seconds*interval '1 second' WHERE finished_at IS NULL"""
APPROVAL_OVER = "UPDATE watcher_attempt SET expires_at=clock_timestamp() WHERE finished_at IS NULL"


def test_work_that_outlives_its_window_counts_as_a_failure_of_the_target(database):
    _, conn, run = database
    rule = approved(database)
    for key in ("one", "two"):
        assert outlive(database, key, WINDOW_OVER, rule=rule) == Outcome.EXPIRED
    assert run(conn.fetchval("SELECT reason FROM watcher_escalation")) == "repeated_failure"
    [settled] = run(watcher_digest(conn))["settlements"]
    assert settled["failed"] == 2 and "interrupted" not in settled


@pytest.mark.parametrize(
    ("change", "finish"),
    [
        (APPROVAL_OVER, False),
        (WINDOW_OVER + "; UPDATE watcher_control SET generation=generation+1", False),
        (WINDOW_OVER, True),
    ],
    ids=["approval-window-closed", "also-revoked", "already-finished"],
)
def test_only_running_approved_work_can_expire(database, change, finish):
    assert outlive(database, "one", change, finish=finish) == Outcome.REVOKED


def test_repeated_loss_of_the_authority_pauses_the_target(database):
    _, conn, run = database
    rule = approved(database)

    async def perform(current, attempt):
        await asyncio.sleep(30)
        return Outcome.SUCCEEDED

    for key in ("one", "two"):
        reads = iter([rule, rule])  # The third read raises, as an unreadable policy would.
        result = run(supervise(WatcherGate(conn), key, lambda: next(reads), perform))
        assert result.outcome == Outcome.UNVERIFIED
    assert run(conn.fetchval("SELECT failure_code FROM watcher_escalation")) == "unverified"
