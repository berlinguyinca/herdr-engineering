"""``fabric_partitioning.ensure_partitions`` against a real Postgres carrying migration 0057 (issue #1044).

This function shipped as a placeholder that returned invented partition names and created nothing, so every
assertion here is behavioural: what it creates, that a second call creates nothing, and that a write lands in
what it made.
"""
from __future__ import annotations

import asyncio
import shutil
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest

from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.fabric_partitioning import ensure_partitions
from tests.control_plane._private_pg import private_postgres

MIGRATION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "migrations"
NAME = "0057_inspector_telemetry_tables.sql"


@pytest.fixture()
def pg(tmp_path):
    """A private Postgres with 0057 applied."""
    asyncpg = pytest.importorskip("asyncpg")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    shutil.copyfile(MIGRATION_DIR / NAME, migrations / NAME)
    with private_postgres() as dsn:
        if dsn is None:
            pytest.skip("no postgres binaries and no docker")

        async def go(asyncpg):
            conn = await asyncpg.connect(dsn)
            try:
                try:
                    await Migrator(conn).apply(str(migrations))
                    return conn
                except BaseException:
                    await conn.close()
                    raise
            except BaseException:
                await conn.close()
                raise

        loop = asyncio.new_event_loop()
        conn = None
        try:
            conn = loop.run_until_complete(go(asyncpg))
            yield loop, asyncpg, dsn, conn
        finally:
            try:
                if conn is not None:
                    loop.run_until_complete(conn.close())
            finally:
                loop.close()


def _names(conn):
    return conn.fetch(
        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
        " WHERE i.inhparent = to_regclass('inspector_events') AND c.relname NOT LIKE '%default'")


def test_ensure_partitions_creates_nothing_new_when_the_migration_already_seeded(pg):
    """The common case: the migration seeded 30 days, so a call for the same window is a no-op."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        before = {r["relname"] for r in await _names(conn)}
        created = (await ensure_partitions(conn, 7)).created
        after = {r["relname"] for r in await _names(conn)}
        return created, before, after

    created, before, after = loop.run_until_complete(go(conn))
    assert list(created) == [], f"it should create nothing over an already-seeded range, got {created}"
    assert before == after


def test_ensure_partitions_extends_beyond_the_seeded_window(pg):
    """Asking past the migration's 30 days actually creates the extra days, with the right names."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        created = (await ensure_partitions(conn, 33)).created
        names = {r["relname"] for r in await _names(conn)}
        day = date.today() + timedelta(days=32)
        expected = ("inspector_events_y" + day.strftime("%Y") + "m" + day.strftime("%m")
                    + "d" + day.strftime("%d"))
        return created, names, expected

    created, names, expected = loop.run_until_complete(go(conn))
    assert created, "no partitions created past the seeded window"
    assert expected in created, f"{expected} is the name for day +32; got {created}"
    assert expected in names, f"{expected} was reported as created but is not attached"


def test_ensure_partitions_is_idempotent(pg):
    """Calling it twice in a row: the second call creates nothing."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        first = (await ensure_partitions(conn, 33)).created
        second = (await ensure_partitions(conn, 33)).created
        return first, second

    first, second = loop.run_until_complete(go(conn))
    assert first, "the first call should have created the extra days"
    assert list(second) == [], f"the second call must be a no-op, got {second}"


def test_a_write_lands_in_a_partition_ensure_partitions_made(pg):
    """The point of the function: a row for an unseeded day is accepted and routed, not rejected."""
    loop, asyncpg, dsn, conn = pg
    far = date.today() + timedelta(days=45)

    async def go(conn):
        await ensure_partitions(conn, 46)
        await conn.execute(
            "INSERT INTO inspector_events (event_id, ingest_time, session_id, agent_id, model_id, tool_name,"
            " event_kind, payload) VALUES ($1, $2, 's', 'a', 'm', 't', 'tool', '{}'::jsonb)",
            str(uuid.uuid4()), far)
        routed = await conn.fetchval(
            "SELECT c.relname FROM pg_class c JOIN pg_inherits i ON i.inhrelid = c.oid"
            " WHERE i.inhparent = to_regclass('inspector_events') AND c.relname = $1",
            "inspector_events_y" + far.strftime("%Y") + "m" + far.strftime("%m") + "d" + far.strftime("%d"))
        count = await conn.fetchval(
            "SELECT count(*) FROM inspector_events WHERE ingest_time::date = $1", far)
        return routed, count

    routed, count = loop.run_until_complete(go(conn))
    assert routed is not None, "the far-day partition was never created"
    assert count == 1, f"the row was not routed to the far-day partition; found {count}"


def test_a_negative_window_is_rejected(pg):
    """days_ahead < 0 would produce an empty range silently; better to say so."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        with pytest.raises(ValueError):
            await ensure_partitions(conn, -1)

    loop.run_until_complete(go(conn))


def test_zero_creates_nothing_beyond_today(pg):
    """days_ahead=0 still covers today."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        return (await ensure_partitions(conn, 0)).created

    created = loop.run_until_complete(go(conn))
    assert list(created) == [], f"the migration already made today's partition; got {created}"


def test_a_day_the_default_partition_already_holds_does_not_stop_the_days_after_it(pg):
    """A day whose rows already sit in the DEFAULT partition cannot be created: the DEFAULT partition's implicit
    constraint would be violated, and Postgres raises CheckViolationError.

    One such day must not stop the days after it. Before this was handled the error escaped the loop, so every
    later day went uncreated and the job could not recover on its own -- which contradicts the docstring's claim
    that falling behind costs storage, not writes.

    The setup is a seeded day partition that was dropped after it had already taken rows, which is what a job
    that fell behind and was then restarted looks like from the catalog's side.
    """
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        ahead = date.today() + timedelta(days=1)  # a day the migration seeded
        name = f"inspector_events_y{ahead.year}m{ahead.month:02d}d{ahead.day:02d}"
        # Its rows move to DEFAULT (what dropping a partition that holds rows does not do, so drop it empty
        # first, then put rows in DEFAULT by removing the range that would have taken them).
        await conn.execute("DROP TABLE " + name)
        await conn.execute(
            "INSERT INTO inspector_events (event_id, event_kind, payload, ingest_time)"
            " VALUES ($1, 'tool', '{}'::jsonb, $2::timestamptz)", str(uuid.uuid4()), ahead)
        assert await conn.fetchval("SELECT count(*) FROM inspector_events_default") > 0, \
            "the row did not land in DEFAULT, so nothing is blocked and the test proves nothing"
        # A window beyond the seeded one, so the blocked day has uncreated days after it to be tested against.
        async with conn.transaction():
            outcome = await ensure_partitions(conn, 40)
        return name, outcome.created, outcome.blocked, bool(outcome)

    blocked, created, reported, covered = loop.run_until_complete(go(conn))
    assert blocked not in created, f"the blocked day was reported as created: {created}"
    assert reported == (blocked,), f"the blocked day was not reported to the caller: {reported}"
    assert covered is False, "a window with a blocked day reported itself as fully covered"
    # The days after it were still created, which is the whole point: the loop did not stop at the blocked one.
    ahead = date.today() + timedelta(days=40)
    ahead_name = f"inspector_events_y{ahead.year}m{ahead.month:02d}d{ahead.day:02d}"
    assert ahead_name in created, f"the days after the blocked one were never created: {created}"


def test_a_blocked_day_is_created_once_its_rows_are_moved_out(pg):
    """The refusal is a real constraint, not a bug to swallow, and ensure_partitions must not move the rows
    itself: they are telemetry, and which day they count towards is an operator decision.

    So the day stays blocked until the rows are gone, and is then created -- the recovery the docstring promises,
    without a restart or a hand fix.

    A single row cannot be moved out of the DEFAULT partition by UPDATE: Postgres routes a row to the partition
    its NEW key falls in, and that partition does not exist yet, so the row stays. Deleting it is what an
    operator does in practice (the ingest replays the day), so that is what this does.
    """
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        ahead = date.today() + timedelta(days=1)
        name = f"inspector_events_y{ahead.year}m{ahead.month:02d}d{ahead.day:02d}"
        await conn.execute("DROP TABLE " + name)
        await conn.execute(
            "INSERT INTO inspector_events (event_id, event_kind, payload, ingest_time)"
            " VALUES ($1, 'tool', '{}'::jsonb, $2::timestamptz)", str(uuid.uuid4()), ahead)
        first_blocked = (await ensure_partitions(conn, 40)).blocked
        while_blocked = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)
        # The operator gets the day's rows out of DEFAULT (the ingest replays them once the partition exists).
        await conn.execute("DELETE FROM inspector_events")
        assert await conn.fetchval("SELECT count(*) FROM inspector_events_default") == 0, \
            "DEFAULT still holds the row, so the day is legitimately still blocked"
        second = (await ensure_partitions(conn, 40)).created
        after_moved = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", name)
        return first_blocked, second, while_blocked, after_moved

    blocked_name = (
        f"inspector_events_y{(date.today() + timedelta(days=1)).year}"
        f"m{(date.today() + timedelta(days=1)).month:02d}d{(date.today() + timedelta(days=1)).day:02d}")
    first, second, while_blocked, after_moved = loop.run_until_complete(go(conn))
    assert first == (blocked_name,), f"the first call did not report the blocked day: {first}"
    assert while_blocked is False, "the day was created while DEFAULT still held its row"
    assert after_moved is True, f"the day was never created once DEFAULT was clear: {second}"


def test_detached_partition_is_not_proof_of_coverage(pg):
    loop, _, _, conn = pg
    async def go():
        name = await conn.fetchval("SELECT to_char(current_date, 'YYYY\"m\"MM\"d\"DD')")
        part = "inspector_events_y" + name
        await conn.execute(f'ALTER TABLE inspector_events DETACH PARTITION "{part}"')
        result = await ensure_partitions(conn, days_ahead=1)
        assert part in result.blocked
    loop.run_until_complete(go())
