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
            await Migrator(conn).apply(str(migrations))
            return conn

        loop = asyncio.new_event_loop()
        try:
            conn = loop.run_until_complete(go(asyncpg))
            yield loop, asyncpg, dsn, conn
        finally:
            loop.run_until_complete(conn.close())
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
        created = await ensure_partitions(conn, 7)
        after = {r["relname"] for r in await _names(conn)}
        return created, before, after

    created, before, after = loop.run_until_complete(go(conn))
    assert created == [], f"it should create nothing over an already-seeded range, got {created}"
    assert before == after


def test_ensure_partitions_extends_beyond_the_seeded_window(pg):
    """Asking past the migration's 30 days actually creates the extra days, with the right names."""
    loop, asyncpg, dsn, conn = pg

    async def go(conn):
        created = await ensure_partitions(conn, 33)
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
        first = await ensure_partitions(conn, 33)
        second = await ensure_partitions(conn, 33)
        return first, second

    first, second = loop.run_until_complete(go(conn))
    assert first, "the first call should have created the extra days"
    assert second == [], f"the second call must be a no-op, got {second}"


def test_a_write_lands_in_a_partition_ensure_partitions_made(pg):
    """The point of the function: a row for an unseeded day is accepted and routed, not rejected."""
    loop, asyncpg, dsn, conn = pg
    far = date.today() + timedelta(days=45)

    async def go(conn):
        await ensure_partitions(conn, 46)
        await conn.execute(
            "INSERT INTO inspector_events (event_id, ingest_time, session_id, agent_id, model_id, tool_name,"
            " event_kind, payload) VALUES ($1::uuid, $2, 's', 'a', 'm', 't', 'tool', '{}'::jsonb)",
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
        return await ensure_partitions(conn, 0)

    created = loop.run_until_complete(go(conn))
    assert created == [], f"the migration already made today's partition; got {created}"
